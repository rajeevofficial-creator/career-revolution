"""
LLM Budget — the spend guard in front of every model call.

LLM calls are the only part of this system that costs money per operation, so
they are the one resource that must be bounded by default rather than by
attention. Two things are being defended against:

  1. **Volume.** A daily ceiling per provider, persisted in the database. A
     process restart must not hand the app a fresh allowance — that would make
     the cap meaningless precisely when something is crash-looping.
  2. **Loops.** An agent that retries the same prompt is the failure mode that
     turns a small bug into a large bill overnight. Identical prompts inside a
     short window are refused.

Policy, per the direction of 2026-08-19:

    DeepSeek   all text work        cap 200 calls/day
    Gemini     vision only          cap 200 calls/day

No other provider may be configured. The point is not that DeepSeek and Gemini
are the only good options — it is that two providers with one job each makes the
bill legible. Three configurable providers with overlapping roles does not.

Refusal is loud, never silent
-----------------------------
Hitting the cap raises a `SystemIssue`, which the in-app banner shows to the
admin with the number of refused calls. A budget that quietly disables features
is worse than no budget: the operator sees a broken app and no reason for it.
`BudgetDecision.allowed == False` always carries a human-readable reason, and
callers surface it rather than swallowing it.
"""

import hashlib
import logging
import os
import threading
import time
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Dict, Optional, Tuple

from sqlalchemy.orm import Session

from app.models.database import LLMUsage, SessionLocal
from app.services import system_issues

logger = logging.getLogger(__name__)

# ── Providers ────────────────────────────────────────────────────────────────
# The complete, closed set. Anything else is a configuration error, not a
# fallback — see `assert_provider_allowed`.
DEEPSEEK = "deepseek"
GEMINI = "gemini"
ALLOWED_PROVIDERS = (DEEPSEEK, GEMINI)

# ── Limits ───────────────────────────────────────────────────────────────────
DAILY_CALL_CAP = int(os.getenv("LLM_DAILY_CALL_CAP", "200"))

# Loop detection: the same prompt this many times inside the window is treated
# as a retry loop rather than legitimate repetition.
LOOP_REPEAT_THRESHOLD = int(os.getenv("LLM_LOOP_REPEAT_THRESHOLD", "5"))
LOOP_WINDOW_SECONDS = int(os.getenv("LLM_LOOP_WINDOW_SECONDS", "300"))

# Prompt fingerprints seen recently, per process. In-memory on purpose: a loop
# is a burst inside one run, and persisting every prompt hash would cost a write
# per call to catch something a dictionary catches for free. The persisted daily
# cap is the backstop if a loop somehow spans restarts.
_recent: Dict[str, list] = {}
_recent_lock = threading.Lock()


@dataclass
class BudgetDecision:
    allowed: bool
    reason: str = ""
    provider: str = ""
    calls_today: int = 0
    cap: int = DAILY_CALL_CAP

    def as_error(self) -> Dict[str, Any]:
        """Shape returned to callers when a call is refused."""
        return {
            "error": self.reason,
            "llm_refused": True,
            "provider": self.provider,
            "calls_today": self.calls_today,
            "cap": self.cap,
        }


def assert_provider_allowed(provider: str) -> str:
    """
    Normalise and validate a provider name.

    Raises rather than falling back. A silent fallback to a different provider
    is exactly how cost becomes untraceable — the bill arrives from a model
    nobody configured.
    """
    p = (provider or "").strip().lower()
    if p not in ALLOWED_PROVIDERS:
        raise ValueError(
            f"Unsupported LLM provider {provider!r}. "
            f"This app is configured for exactly {ALLOWED_PROVIDERS}: "
            f"DeepSeek for text, Gemini for vision."
        )
    return p


def _today() -> str:
    return datetime.utcnow().strftime("%Y-%m-%d")


def _usage_row(db: Session, provider: str, day: Optional[str] = None) -> LLMUsage:
    day = day or _today()
    row = (
        db.query(LLMUsage)
        .filter(LLMUsage.day == day, LLMUsage.provider == provider)
        .first()
    )
    if row is None:
        row = LLMUsage(day=day, provider=provider, calls=0, refused=0)
        db.add(row)
        db.commit()
    return row


def _prompt_fingerprint(provider: str, prompt: str) -> str:
    return hashlib.sha256(f"{provider}:{prompt}".encode("utf-8", "replace")).hexdigest()


def _loop_detected(fingerprint: str) -> Tuple[bool, int]:
    """
    Has this exact prompt been sent LOOP_REPEAT_THRESHOLD times in the window?

    Prunes as it goes, so the dictionary cannot grow without bound over a long
    running process.
    """
    now = time.time()
    cutoff = now - LOOP_WINDOW_SECONDS

    with _recent_lock:
        hits = [t for t in _recent.get(fingerprint, []) if t >= cutoff]
        hits.append(now)
        _recent[fingerprint] = hits

        # Opportunistic prune of unrelated stale entries.
        if len(_recent) > 512:
            for k in [k for k, v in _recent.items() if not v or max(v) < cutoff]:
                _recent.pop(k, None)

        return len(hits) > LOOP_REPEAT_THRESHOLD, len(hits)


def check_and_reserve(
    provider: str,
    prompt: str = "",
    db: Optional[Session] = None,
) -> BudgetDecision:
    """
    Decide whether one call may proceed, and count it if so.

    Reserves BEFORE the call rather than recording after it. A call that is made
    and then fails still cost money, and a crash between call and bookkeeping
    must not create free allowance.

    Owns its own session when none is passed, so an agent deep in a background
    task does not have to thread a session through to reach the budget.
    """
    provider = assert_provider_allowed(provider)

    own_session = db is None
    db = db or SessionLocal()
    try:
        row = _usage_row(db, provider)

        # ── Loop guard ────────────────────────────────────────────────────────
        if prompt:
            looping, seen = _loop_detected(_prompt_fingerprint(provider, prompt))
            if looping:
                row.refused = (row.refused or 0) + 1
                db.commit()
                reason = (
                    f"Identical {provider} prompt sent {seen} times in "
                    f"{LOOP_WINDOW_SECONDS // 60} minutes — refused as a retry loop."
                )
                logger.error(f"LLM loop guard: {reason}")
                system_issues.raise_issue(
                    db,
                    code=system_issues.LLM_LOOP_SUSPECTED,
                    title="Repeated identical LLM prompt blocked",
                    detail=(
                        f"{reason} This usually means an agent is retrying a call "
                        f"that keeps failing. The call was not sent, so no cost "
                        f"was incurred, but the feature behind it is not working."
                    ),
                    severity=system_issues.CRITICAL,
                )
                return BudgetDecision(False, reason, provider, row.calls or 0)

        # ── Daily cap ─────────────────────────────────────────────────────────
        if (row.calls or 0) >= DAILY_CALL_CAP:
            row.refused = (row.refused or 0) + 1
            db.commit()
            reason = (
                f"Daily {provider} limit of {DAILY_CALL_CAP} calls reached "
                f"({row.refused} refused so far today)."
            )
            logger.warning(f"LLM budget: {reason}")
            system_issues.raise_issue(
                db,
                code=system_issues.LLM_DAILY_CAP,
                title=f"Daily LLM limit reached — {provider}",
                detail=(
                    f"{DAILY_CALL_CAP} calls to {provider} have been used today and "
                    f"{row.refused} further call(s) were refused. AI features are "
                    f"paused until UTC midnight. Raise LLM_DAILY_CALL_CAP if the "
                    f"workload genuinely needs more."
                ),
                severity=system_issues.WARNING,
            )
            return BudgetDecision(False, reason, provider, row.calls or 0)

        # ── Allowed ───────────────────────────────────────────────────────────
        row.calls = (row.calls or 0) + 1
        db.commit()
        return BudgetDecision(True, "", provider, row.calls)

    finally:
        if own_session:
            db.close()


def record_tokens(provider: str, tokens_in: int = 0, tokens_out: int = 0,
                  db: Optional[Session] = None) -> None:
    """Attribute token counts to today's row when a provider reports them."""
    try:
        provider = assert_provider_allowed(provider)
    except ValueError:
        return

    own_session = db is None
    db = db or SessionLocal()
    try:
        row = _usage_row(db, provider)
        row.tokens_in = (row.tokens_in or 0) + max(0, tokens_in)
        row.tokens_out = (row.tokens_out or 0) + max(0, tokens_out)
        db.commit()
    except Exception as e:
        db.rollback()
        logger.debug(f"Token accounting skipped: {e}")
    finally:
        if own_session:
            db.close()


def usage_today(db: Optional[Session] = None) -> Dict[str, Any]:
    """Current spend picture, for the admin surface."""
    own_session = db is None
    db = db or SessionLocal()
    try:
        day = _today()
        out = {"day": day, "cap_per_provider": DAILY_CALL_CAP, "providers": {}}
        for provider in ALLOWED_PROVIDERS:
            row = (
                db.query(LLMUsage)
                .filter(LLMUsage.day == day, LLMUsage.provider == provider)
                .first()
            )
            out["providers"][provider] = {
                "calls": (row.calls if row else 0) or 0,
                "refused": (row.refused if row else 0) or 0,
                "remaining": max(0, DAILY_CALL_CAP - ((row.calls if row else 0) or 0)),
                "tokens_in": (row.tokens_in if row else 0) or 0,
                "tokens_out": (row.tokens_out if row else 0) or 0,
            }
        return out
    finally:
        if own_session:
            db.close()


def reset_loop_state() -> None:
    """Clear in-memory loop tracking. For tests and for a deliberate re-run."""
    with _recent_lock:
        _recent.clear()
