"""
System Issues — the channel for telling the operator something is wrong.

Until now the only place a problem surfaced was the server log. Every failure in
this app's history presented to the user as a blank screen with a 200 OK, or a
feature that quietly did nothing: a capture run that died, an expired LinkedIn
session, an alignment window that silently excluded the whole catalogue. §0.2
rule 7 requires that an empty state diagnose itself. This module is where that
diagnosis is recorded so the in-app banner can show it.

Design
------
Issues are keyed by a stable `code`, not by message text. Raising the same
condition twice must update one row and bump its counter, never append a second
row — "the LLM cap was hit 40 times today" is one problem with a magnitude, not
40 problems. That also means a resolved condition can be cleared by code
(`resolve`) without having to match on wording that may have changed.

Dismissal is separate from resolution: the operator can clear the banner
(`dismiss`), but if the underlying condition re-raises the issue it reappears.
A problem the app still has must not be permanently hideable.
"""

import logging
from datetime import datetime
from typing import Any, Dict, List, Optional

from sqlalchemy.orm import Session

from app.models.database import SystemIssue

logger = logging.getLogger(__name__)

CRITICAL = "critical"
WARNING = "warning"
INFO = "info"

_SEVERITY_ORDER = {CRITICAL: 0, WARNING: 1, INFO: 2}

# ── Stable issue codes ───────────────────────────────────────────────────────
# Defined here rather than as string literals at each call site, so a typo
# cannot silently create a second, parallel issue for the same condition.
LLM_DAILY_CAP = "llm_daily_cap_reached"
LLM_LOOP_SUSPECTED = "llm_loop_suspected"
LLM_NOT_CONFIGURED = "llm_not_configured"
CAPTURE_RUN_FAILED = "capture_run_failed"
CAPTURE_DATA_STALE = "capture_data_stale"
LINKEDIN_SESSION_INVALID = "linkedin_session_invalid"
ALIGNMENT_STALE = "alignment_stale"
SOURCES_DEGRADED = "sources_degraded"


def raise_issue(
    db: Session,
    code: str,
    title: str,
    detail: Optional[str] = None,
    severity: str = WARNING,
) -> SystemIssue:
    """
    Record or re-raise an issue.

    Idempotent by `code`: an existing active row is updated and its occurrence
    count incremented. Re-raising also clears any dismissal, because the
    operator dismissed a condition that has since recurred.
    """
    now = datetime.utcnow()
    row = db.query(SystemIssue).filter(SystemIssue.code == code).first()

    if row is None:
        row = SystemIssue(
            code=code, title=title, detail=detail, severity=severity,
            occurrences=1, first_seen_at=now, last_seen_at=now, is_active=True,
        )
        db.add(row)
    else:
        # A previously resolved issue that recurs starts a fresh episode.
        if not row.is_active:
            row.first_seen_at = now
            row.occurrences = 0
            row.resolved_at = None
        row.title = title
        row.detail = detail
        row.severity = severity
        row.occurrences = (row.occurrences or 0) + 1
        row.last_seen_at = now
        row.is_active = True
        row.dismissed_at = None

    try:
        db.commit()
    except Exception as e:
        db.rollback()
        logger.error(f"Failed to record system issue {code}: {e}")
    return row


def resolve_issue(db: Session, code: str) -> bool:
    """
    Mark a condition as no longer true. Safe to call when no such issue exists —
    callers should be able to assert health unconditionally without first
    checking whether they had previously complained.
    """
    row = db.query(SystemIssue).filter(
        SystemIssue.code == code, SystemIssue.is_active == True
    ).first()
    if row is None:
        return False
    row.is_active = False
    row.resolved_at = datetime.utcnow()
    try:
        db.commit()
    except Exception as e:
        db.rollback()
        logger.error(f"Failed to resolve system issue {code}: {e}")
        return False
    return True


def dismiss_issue(db: Session, code: str) -> bool:
    """
    Hide an issue from the banner without claiming it is fixed. It returns the
    moment the condition raises it again.
    """
    row = db.query(SystemIssue).filter(SystemIssue.code == code).first()
    if row is None:
        return False
    row.dismissed_at = datetime.utcnow()
    try:
        db.commit()
    except Exception:
        db.rollback()
        return False
    return True


def active_issues(db: Session, include_dismissed: bool = False) -> List[Dict[str, Any]]:
    """Active issues, most severe first, then most recent."""
    q = db.query(SystemIssue).filter(SystemIssue.is_active == True)
    if not include_dismissed:
        q = q.filter(SystemIssue.dismissed_at.is_(None))
    rows = q.all()

    rows.sort(key=lambda r: (
        _SEVERITY_ORDER.get(r.severity, 9),
        -(r.last_seen_at or datetime.min).timestamp(),
    ))

    return [
        {
            "code": r.code,
            "severity": r.severity,
            "title": r.title,
            "detail": r.detail,
            "occurrences": r.occurrences,
            "first_seen_at": r.first_seen_at.isoformat() if r.first_seen_at else None,
            "last_seen_at": r.last_seen_at.isoformat() if r.last_seen_at else None,
        }
        for r in rows
    ]
