"""
LLM Bridge — the single gate every agent LLM call passes through.

Provider policy (fixed, not configurable — see app/services/llm_budget.py):

    DeepSeek   ALL text work      deepseek-chat / deepseek-reasoner
    Gemini     vision ONLY        screenshots, scanned documents

Two providers with one job each, because LLM calls are the only per-operation
cost in this system and a legible bill matters more than provider choice. The
previous design offered Gemini *or* Claude for everything, selectable at
runtime, which meant the same task could bill to different vendors on different
days and no one could answer "what did this feature cost". Claude has been
removed entirely rather than left as a dormant option: an unused code path that
can still spend money is a liability, not flexibility.

Every call is metered and capped (200/provider/day by default) and refused if it
looks like a retry loop. Refusal returns an error dict carrying `llm_refused`
and raises a SystemIssue for the admin banner — it never fails silently, because
a budget that quietly disables features leaves the operator with a broken app
and no explanation.

Cost tiers select model size, not provider:
  MICRO  — text, cheapest        → deepseek-chat
  VISION — screenshot + DOM      → Gemini Flash
  POWER  — complex planning      → deepseek-reasoner

Rule of thumb: MICRO unless the task genuinely cannot be done from text. VISION
costs more and is only correct when the answer is visual — a closure banner
below the fold is plain in the HTML and invisible to a screenshot. Use POWER
sparingly, for multi-document strategic reasoning only.
"""

import asyncio
import json
import logging
import re
from enum import Enum
from typing import Any, Dict, Optional

import requests

from app.services.llm_budget import (
    DEEPSEEK,
    GEMINI,
    check_and_reserve,
    record_tokens,
)

logger = logging.getLogger(__name__)


# ─────────────────────────────────────────────────────────────────────────────
# Tier enum
# ─────────────────────────────────────────────────────────────────────────────

class LLMTier(str, Enum):
    MICRO  = "micro"   # DOM-only, text tasks — lowest cost
    VISION = "vision"  # Screenshot + DOM context — standard cost
    POWER  = "power"   # Complex multi-step planning — use sparingly


# ─────────────────────────────────────────────────────────────────────────────
# Model registry
# ─────────────────────────────────────────────────────────────────────────────

# Gemini is kept ONLY for vision. There is deliberately no Gemini text entry:
# routing text here is the mistake the policy exists to prevent.
_GEMINI_VISION_MODELS = ["gemini-3.5-flash", "gemini-2.5-flash", "gemini-2.5-pro"]

# DeepSeek is OpenAI-compatible, so it is called over plain HTTP rather than
# pulling in another SDK.
_DEEPSEEK_BASE_URL = "https://api.deepseek.com/chat/completions"
_DEEPSEEK_MODELS = {
    LLMTier.MICRO:  "deepseek-chat",
    LLMTier.VISION: "deepseek-chat",   # unreachable: vision routes to Gemini
    LLMTier.POWER:  "deepseek-reasoner",
}


# ─────────────────────────────────────────────────────────────────────────────
# JSON parsing helper (shared by both providers)
# ─────────────────────────────────────────────────────────────────────────────

def _parse_json(text: str) -> Dict[str, Any]:
    """Extract and parse the first JSON object or array from a text response."""
    # Strip markdown fences
    text = re.sub(r"```(?:json)?\s*", "", text).strip()
    text = text.rstrip("`").strip()

    obj_pos = text.find('{')
    arr_pos = text.find('[')

    # Order pairs so we try the outermost bracket type first
    if arr_pos != -1 and (obj_pos == -1 or arr_pos < obj_pos):
        pairs = [('[', ']'), ('{', '}')]
    else:
        pairs = [('{', '}'), ('[', ']')]

    for start_char, end_char in pairs:
        start = text.find(start_char)
        if start == -1:
            continue
        depth = 0
        for i, ch in enumerate(text[start:], start):
            if ch == start_char:
                depth += 1
            elif ch == end_char:
                depth -= 1
                if depth == 0:
                    try:
                        return json.loads(text[start:i + 1])
                    except json.JSONDecodeError:
                        break

    logger.warning(f"Could not parse JSON from response: {text[:200]}")
    return {"error": "Could not parse JSON", "raw": text[:500]}


# ─────────────────────────────────────────────────────────────────────────────
# LLMBridge
# ─────────────────────────────────────────────────────────────────────────────

class LLMBridge:
    """
    The only way agents talk to a model.

    Usage:
        bridge = build_bridge_from_settings()
        result = await bridge.text("Return JSON: {...}", tier=LLMTier.MICRO)
        result = await bridge.vision("Describe this form", png_bytes, dom_context="fields: ...")

    Text goes to DeepSeek, vision to Gemini. There is no provider argument:
    the routing is a property of the task, not a runtime choice.
    """

    def __init__(
        self,
        deepseek_api_key=None,
        gemini_api_key=None,
    ):
        self._deepseek_key = deepseek_api_key
        self._gemini_key = gemini_api_key
        self._gemini_vision_model = None
        self._setup()

    # -- Initialisation -------------------------------------------------------

    def _setup(self):
        if self._gemini_key:
            try:
                import google.generativeai as genai
                genai.configure(api_key=self._gemini_key)
                for name in _GEMINI_VISION_MODELS:
                    try:
                        self._gemini_vision_model = genai.GenerativeModel(name)
                        logger.info(f"LLMBridge: Gemini vision ready - {name}")
                        break
                    except Exception:
                        continue
            except ImportError:
                logger.warning("LLMBridge: google-generativeai not installed - vision unavailable.")

        if self._deepseek_key:
            logger.info("LLMBridge: DeepSeek ready for text.")
        else:
            logger.warning("LLMBridge: DEEPSEEK_API_KEY missing - text calls will fail.")

    def is_available(self) -> bool:
        """Text capability, which is what almost every caller needs."""
        return bool(self._deepseek_key)

    def vision_available(self) -> bool:
        return self._gemini_vision_model is not None

    # -- Public API -----------------------------------------------------------

    async def text(self, prompt: str, tier: LLMTier = LLMTier.MICRO) -> Dict[str, Any]:
        """
        Text-only call, routed to DeepSeek. Always returns a parsed dict; on
        refusal or failure the dict carries an `error` key rather than raising,
        because every existing caller treats this as data.
        """
        if not self._deepseek_key:
            return _report_unconfigured("deepseek", "DEEPSEEK_API_KEY is not set")

        decision = check_and_reserve(DEEPSEEK, prompt=prompt)
        if not decision.allowed:
            return decision.as_error()

        return await self._deepseek_text(prompt, tier)

    async def vision(
        self,
        prompt: str,
        image_bytes: bytes,
        tier: LLMTier = LLMTier.VISION,
        dom_context: str = "",
    ) -> Dict[str, Any]:
        """
        Vision call, routed to Gemini. Pass a PNG and optional DOM context.

        Vision is the expensive path. Prefer `text()` whenever the answer is
        present in the HTML - a closure banner below the fold is plain in the
        markup and invisible to a screenshot.
        """
        if not self.vision_available():
            return _report_unconfigured(
                "gemini", "GEMINI_API_KEY is not set or the SDK is missing"
            )

        full_prompt = f"{dom_context}\n\n{prompt}" if dom_context else prompt

        decision = check_and_reserve(GEMINI, prompt=full_prompt)
        if not decision.allowed:
            return decision.as_error()

        return await self._gemini_vision(full_prompt, image_bytes)

    async def multimodal(
        self,
        prompt: str,
        data: bytes,
        mime_type: str,
        tier: LLMTier = LLMTier.VISION,
    ) -> Dict[str, Any]:
        """
        Send arbitrary non-text content (PDF, JPEG, PNG) to Gemini.

        `vision()` handles PNG screenshots; this exists because scanned CVs and
        certificates arrive as PDFs and JPEGs, and the SDK takes those natively
        rather than as an image. Both route to Gemini and both are metered.

        This method is why `analyze_file()` and `validate_job_page_image()` no
        longer hold their own `genai.GenerativeModel` — those called the SDK
        directly and so spent money without passing the budget guard, which is
        the one thing no code path may do (CLAUDE.md invariant 12).
        """
        if not self.vision_available():
            return _report_unconfigured(
                "gemini", "GEMINI_API_KEY is not set or the SDK is missing"
            )

        decision = check_and_reserve(GEMINI, prompt=f"{mime_type}:{prompt}")
        if not decision.allowed:
            return decision.as_error()

        model = self._gemini_vision_model
        try:
            loop = asyncio.get_event_loop()
            response = await loop.run_in_executor(
                None,
                lambda: model.generate_content([
                    prompt,
                    {"mime_type": mime_type, "data": data},
                ]),
            )
        except Exception as e:
            logger.error(f"Gemini multimodal ({mime_type}): {e}")
            return {"error": str(e)}

        # A safety filter or truncation yields a candidate with a non-normal
        # finish reason and often no usable text. Report that as an explicit
        # error rather than letting `.text` raise, so callers can treat it as
        # inconclusive instead of as a failure.
        try:
            candidate = response.candidates[0] if response.candidates else None
            if candidate is not None:
                reason = getattr(candidate, "finish_reason", None)
                if reason is not None and reason not in (0, 1):
                    msg = f"Gemini non-standard finish_reason={reason}"
                    logger.warning(f"multimodal: {msg}")
                    return {"error": msg, "finish_reason": str(reason)}
        except Exception:
            pass   # introspection is best-effort; fall through to parsing

        try:
            return _parse_json(response.text)
        except Exception as e:
            logger.error(f"Gemini multimodal returned no usable text: {e}")
            return {"error": f"No usable response text: {e}"}

    # -- DeepSeek (text) ------------------------------------------------------

    async def _deepseek_text(self, prompt: str, tier: LLMTier) -> Dict[str, Any]:
        model = _DEEPSEEK_MODELS.get(tier, _DEEPSEEK_MODELS[LLMTier.MICRO])
        payload = {
            "model": model,
            "messages": [{"role": "user", "content": prompt}],
            "max_tokens": 4096,
            "stream": False,
        }
        headers = {
            "Authorization": f"Bearer {self._deepseek_key}",
            "Content-Type": "application/json",
        }

        try:
            loop = asyncio.get_event_loop()
            resp = await loop.run_in_executor(
                None,
                lambda: requests.post(
                    _DEEPSEEK_BASE_URL, json=payload, headers=headers, timeout=120
                ),
            )
        except requests.RequestException as e:
            logger.error(f"DeepSeek transport error ({tier}/{model}): {e}")
            return {"error": f"DeepSeek unreachable: {type(e).__name__}"}

        if resp.status_code != 200:
            logger.error(f"DeepSeek HTTP {resp.status_code} ({model}): {resp.text[:300]}")
            return {"error": f"DeepSeek HTTP {resp.status_code}"}

        try:
            body = resp.json()
            # Attribute real token usage where the API reports it, so the admin
            # surface shows spend rather than only a call count.
            usage = body.get("usage") or {}
            if usage:
                record_tokens(
                    DEEPSEEK,
                    tokens_in=usage.get("prompt_tokens", 0) or 0,
                    tokens_out=usage.get("completion_tokens", 0) or 0,
                )
            content = body["choices"][0]["message"]["content"]
        except (KeyError, IndexError, ValueError) as e:
            logger.error(f"DeepSeek malformed response: {e}")
            return {"error": "DeepSeek returned an unexpected response shape"}

        return _parse_json(content)

    # -- Gemini (vision only) -------------------------------------------------

    async def _gemini_vision(self, prompt: str, image_bytes: bytes) -> Dict[str, Any]:
        model = self._gemini_vision_model
        if not model:
            return {"error": "No Gemini vision model available"}
        try:
            loop = asyncio.get_event_loop()
            response = await loop.run_in_executor(
                None,
                lambda: model.generate_content([
                    prompt,
                    {"mime_type": "image/png", "data": image_bytes},
                ]),
            )
            return _parse_json(response.text)
        except Exception as e:
            logger.error(f"Gemini vision: {e}")
            return {"error": str(e)}


def _report_unconfigured(provider: str, detail: str) -> Dict[str, Any]:
    """
    A missing key is an operator problem, so it belongs on the banner rather
    than only in a log line nobody reads.
    """
    try:
        from app.models.database import SessionLocal
        from app.services import system_issues

        db = SessionLocal()
        try:
            system_issues.raise_issue(
                db,
                code=system_issues.LLM_NOT_CONFIGURED,
                title=f"AI provider not configured - {provider}",
                detail=(
                    f"{detail}. Features that depend on {provider} will not work "
                    f"until this is set in .env and the app restarted."
                ),
                severity=system_issues.CRITICAL,
            )
        finally:
            db.close()
    except Exception:
        pass   # never let diagnostics break the caller
    return {"error": f"{provider} not configured: {detail}"}


# ─────────────────────────────────────────────────────────────────────────────
# Factory — builds a bridge from app settings
# ─────────────────────────────────────────────────────────────────────────────

def build_bridge_from_settings() -> LLMBridge:
    """
    Build the bridge from app settings.

    Takes no provider argument by design: the previous factory read
    `settings.llm_provider`, which is what allowed the same task to bill to
    different vendors on different days.
    """
    from app.config import settings
    return LLMBridge(
        deepseek_api_key=getattr(settings, "deepseek_api_key", None),
        gemini_api_key=getattr(settings, "gemini_api_key", None),
    )
