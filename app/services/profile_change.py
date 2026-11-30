"""
Profile Change — make a profile edit actually reach the user's job matches.

Nothing is cached anywhere: `build_master_context()` and
`ProfileGovernanceService` both read the database on every call, so a profile
edit is visible to whatever runs *next*. The problem was that nothing ran next.

Alignment only happened on `POST /jobs/align`, `POST /jobs/score`, the post-crawl
worker, and the weekly capture. So a user could change their target title from
"IT Director" to something else, look at My Matches, see an identical list scored
against the old profile, and get no indication that anything needed clicking —
for up to seven days, until the weekly run.

Two mechanisms, because they fail differently:

`mark_alignment_stale()`   cheap, synchronous, always safe. Records that matches
                           no longer reflect the profile, so the banner can say
                           so even if the re-align never happens.
`request_realign()`        launches the real work in the background, debounced,
                           and refuses to pile up behind an in-flight run.

The banner mark is not merely a fallback. Re-alignment over a few thousand jobs
takes seconds, but it can fail — and a silent failure that leaves matches stale
is the failure mode this whole module exists to remove. The mark is cleared only
when a re-align actually completes.
"""

import logging
from datetime import datetime, timedelta
from typing import Optional

from sqlalchemy.orm import Session

from app.models.database import BackgroundTask, SystemSetting
from app.services import system_issues as si

logger = logging.getLogger(__name__)

#: Marker key, per user, recording when the profile last changed.
_STALE_KEY = "alignment_stale_since_user_{user_id}"

#: Do not launch another re-align if one started within this window. A user
#: editing five preference fields in a row should cause one re-align, not five
#: concurrent ones racing each other over the same JobMatch rows.
REALIGN_DEBOUNCE = timedelta(seconds=90)


def _key(user_id: int) -> str:
    return _STALE_KEY.format(user_id=user_id)


def mark_alignment_stale(db: Session, user_id: int, reason: str = "profile changed") -> None:
    """
    Record that this user's matches no longer reflect their profile.

    Deliberately cheap and synchronous: it runs inside the HTTP request that
    changed the profile, so it cannot be skipped by a background failure.
    """
    now = datetime.utcnow().isoformat()
    row = db.query(SystemSetting).filter(SystemSetting.key == _key(user_id)).first()
    if row:
        row.value = now
        row.updated_at = datetime.utcnow()
    else:
        db.add(SystemSetting(key=_key(user_id), value=now))

    try:
        db.commit()
    except Exception as e:
        db.rollback()
        logger.warning(f"Could not mark alignment stale for user {user_id}: {e}")
        return

    si.raise_issue(
        db,
        code=si.ALIGNMENT_STALE,
        title="Your job matches are out of date",
        detail=(
            f"Your profile changed ({reason}), so My Matches is still scored "
            f"against the previous version. Click Target Scoring on the Job "
            f"Finder tab to re-rank now — it takes a few seconds."
        ),
        severity=si.INFO,
    )


def clear_alignment_stale(db: Session, user_id: int) -> None:
    """Called after a re-align completes. Safe to call when nothing was stale."""
    row = db.query(SystemSetting).filter(SystemSetting.key == _key(user_id)).first()
    if row is not None:
        db.delete(row)
    try:
        db.commit()
    except Exception:
        db.rollback()
    si.resolve_issue(db, si.ALIGNMENT_STALE)


def is_alignment_stale(db: Session, user_id: int) -> Optional[str]:
    """The timestamp of the last unapplied profile change, or None."""
    row = db.query(SystemSetting).filter(SystemSetting.key == _key(user_id)).first()
    return row.value if row else None


def request_realign(db: Session, user_id: int, reason: str = "profile changed") -> dict:
    """
    Mark matches stale and launch a debounced background re-align.

    Always marks first. If the launch is skipped or fails, the banner still tells
    the user what to do — the outcome degrades to "you must click Target Scoring",
    never to "your matches are silently wrong".
    """
    mark_alignment_stale(db, user_id, reason)

    # Never run alongside a crawl or another alignment: they write the same
    # JobMatch rows, and the last writer would win arbitrarily.
    cutoff = datetime.utcnow() - REALIGN_DEBOUNCE
    active = (
        db.query(BackgroundTask)
        .filter(
            BackgroundTask.task_type.in_(
                ["realign_profile", "ingest_jobs", "weekly_capture"]
            ),
            BackgroundTask.status.in_(["pending", "running"]),
        )
        .first()
    )
    if active:
        return {"launched": False, "reason": f"{active.task_type} already running"}

    recent = (
        db.query(BackgroundTask)
        .filter(
            BackgroundTask.task_type == "realign_profile",
            BackgroundTask.user_id == user_id,
            BackgroundTask.created_at >= cutoff,
        )
        .first()
    )
    if recent:
        return {"launched": False, "reason": "debounced"}

    try:
        from app.services.task_runner import create_task, launch

        task = create_task(db, user_id, "realign_profile",
                           message="Re-ranking your matches…")
        launch(task.id, lambda handle, session: _realign_worker(handle, session, user_id))
        return {"launched": True, "task_id": task.id}
    except Exception as e:
        # The banner mark already happened, so the user is still informed.
        logger.warning(f"Could not launch re-align for user {user_id}: {e}")
        return {"launched": False, "reason": f"launch failed: {e}"}


async def _realign_worker(handle, db: Session, user_id: int) -> dict:
    """Re-run eligibility and alignment for one user against the current profile."""
    from agents.job_search_agent.job_finder_agent import JobFinderAgent

    handle.progress(0, "Re-ranking against your updated profile…")
    agent = JobFinderAgent(db)
    result = await agent.align_jobs_to_user(user_id)

    clear_alignment_stale(db, user_id)
    handle.progress(1, "Matches updated")
    logger.info(f"Re-aligned user {user_id} after profile change: {result}")
    return result
