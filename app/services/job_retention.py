"""
Job retention — when a job stops being open, and how long its row is kept.

Three questions, kept apart because conflating them broke two features:

| Question | Decided by | Effect |
|---|---|---|
| Is the job open? | evidence from its source only (listing, page, API status) | age never closes a job |
| Worth applying to now? | age (`FRESH_JOB_DAYS`) | ranking in My Matches — fresh first |
| Useful as market evidence? | open, or closed within `MARKET_CORPUS_DAYS` | market intelligence, ontology, profile audit |

Measured 2026-12-02: a 60-day age-out closed 1,175 jobs, 638 of which their
source had listed within the last three days — real openings — and every one
left market intelligence, which read only open jobs. Age is a ranking signal and
a corpus boundary, never a closure.

What this module still retires or deletes:

| Rule | Effect | Setting |
|---|---|---|
| no full text after capture was tried | retired `no_description` | `INCOMPLETE_GRACE_DAYS` (3) |
| closed longer than the corpus window | **deleted** with its matches | `CLOSED_JOB_RETENTION_DAYS` (365), only when `JOB_PURGE_ENABLED` |

A job the user has an application for is never retired or deleted here.
"""

import logging
from datetime import datetime, timedelta
from typing import Dict, Optional

from sqlalchemy import and_, func, or_
from sqlalchemy.orm import Query, Session

from app.config import (CLOSED_JOB_RETENTION_DAYS, INCOMPLETE_GRACE_DAYS,
                        JOB_PURGE_ENABLED, MARKET_CORPUS_DAYS, MIN_DESCRIPTION_CHARS)
from app.models.database import JobApplication, JobMatch, JobOpportunity

logger = logging.getLogger(__name__)

CLOSED_NO_DESCRIPTION = "no_description"
#: Retired before age stopped being a closure reason; reopened by the 2026-12-02
#: backfill and never written again.
CLOSED_AGED_OUT = "aged_out"

#: Closure reasons that say the row was never a real job — not market evidence.
NOT_A_JOB_REASONS = ("not_a_posting", "foreign_aggregator_leak", CLOSED_NO_DESCRIPTION)


def _applied_job_ids(db: Session):
    return db.query(JobApplication.job_opportunity_id).filter(
        JobApplication.job_opportunity_id.isnot(None))


def market_corpus(db: Session, now: Optional[datetime] = None) -> Query:
    """Jobs that count as market evidence: full text, and open now or closed
    within MARKET_CORPUS_DAYS for a reason other than "this was never a job".

    The one definition, read by market intelligence, the ontology sync and the
    profile audit — three copies of "is_live == True" made each of them shrink
    whenever a job closed.
    """
    now = now or datetime.utcnow()
    since = now - timedelta(days=MARKET_CORPUS_DAYS)
    real_closure = and_(*[~func.coalesce(JobOpportunity.closed_reason, "").like(f"{r}%")
                          for r in NOT_A_JOB_REASONS])
    return db.query(JobOpportunity).filter(
        func.length(JobOpportunity.description) >= MIN_DESCRIPTION_CHARS,
        or_(JobOpportunity.is_live == True,
            and_(func.coalesce(JobOpportunity.closed_at, JobOpportunity.last_seen_at) >= since,
                 real_closure)),
    )


def retire_incomplete(db: Session, now: Optional[datetime] = None, apply: bool = True) -> int:
    """Retire live jobs that still have no full text INCOMPLETE_GRACE_DAYS after
    capture was tried. A job never captured is left for capture to reach."""
    now = now or datetime.utcnow()
    q = db.query(JobOpportunity).filter(
        JobOpportunity.is_live == True,
        JobOpportunity.enriched_at < now - timedelta(days=INCOMPLETE_GRACE_DAYS),
        or_(JobOpportunity.description.is_(None),
            func.length(JobOpportunity.description) < MIN_DESCRIPTION_CHARS),
        ~JobOpportunity.id.in_(_applied_job_ids(db)),
    )
    n = q.count()
    if apply and n:
        q.update({JobOpportunity.is_live: False, JobOpportunity.closed_reason: CLOSED_NO_DESCRIPTION,
                  JobOpportunity.closed_at: now}, synchronize_session=False)
        db.commit()
    return n


def purge_closed(db: Session, now: Optional[datetime] = None, apply: bool = False) -> int:
    """Delete jobs closed more than CLOSED_JOB_RETENTION_DAYS ago, with their
    matches. Never a job with an application. Permanent: `apply` must be True
    (and the capture run passes it only when JOB_PURGE_ENABLED)."""
    now = now or datetime.utcnow()
    cutoff = now - timedelta(days=CLOSED_JOB_RETENTION_DAYS)
    ids = [r[0] for r in db.query(JobOpportunity.id).filter(
        JobOpportunity.is_live == False,
        func.coalesce(JobOpportunity.closed_at, JobOpportunity.last_seen_at,
                      JobOpportunity.first_seen_at) < cutoff,
        ~JobOpportunity.id.in_(_applied_job_ids(db)),
    ).all()]
    if apply and ids:
        for i in range(0, len(ids), 500):
            chunk = ids[i:i + 500]
            db.query(JobMatch).filter(JobMatch.job_opportunity_id.in_(chunk)).delete(synchronize_session=False)
            db.query(JobOpportunity).filter(JobOpportunity.id.in_(chunk)).delete(synchronize_session=False)
        db.commit()
    return len(ids)


def enforce(db: Session, now: Optional[datetime] = None, apply: bool = True,
            purge: Optional[bool] = None) -> Dict[str, int]:
    """Run the whole policy. `purge` defaults to JOB_PURGE_ENABLED."""
    purge = JOB_PURGE_ENABLED if purge is None else purge
    out = {
        "no_description": retire_incomplete(db, now, apply),
        "purge_candidates": purge_closed(db, now, apply=False),
    }
    out["purged"] = purge_closed(db, now, apply=True) if (apply and purge) else 0
    logger.info(f"[retention] {out}")
    return out
