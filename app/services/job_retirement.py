"""
Job Retirement — close postings that have disappeared from their source.

Stage 2 of the capture pipeline. Jobs used to accumulate forever: `is_live` was
set once at insert, and nothing ever noticed when an employer took a posting
down. A weekly capture run gives us the signal — a job still on its board is
re-seen and gets a fresh `last_seen_at`; a job that stops appearing has almost
certainly been withdrawn.

"Almost certainly" is why this module is mostly safety rules.

Why absence is weak evidence
----------------------------
A source that times out, rate-limits us, or silently changes its HTML returns
zero results. Naively, every job it owns then looks withdrawn, and one bad crawl
would close an entire employer's catalogue in a single pass. That is the
catastrophic version of the failure mode CLAUDE.md §0.2 warns about: not an
error, just a screen that quietly empties.

Absence never retires anything by itself
----------------------------------------
The first version of this module closed jobs on absence alone. Run twice in one
afternoon, 23 minutes apart, it retired **714 jobs — and a liveness-checked
sample found 25 of 25 still accepting applications.** Two compounding mistakes:

- Strikes counted *observations*, not *occasions*. Two runs minutes apart see the
  same state twice, so both strikes were spent on one observation.
- "Absent from a listing" is not "withdrawn". The worst-hit sources were
  paginated portals — Jobscout24, Jobs.ch, Alpha-Jobs — which show only the most
  recent results. A posting scrolls off page 5 long before it closes.

It also broke the project's own rule that a job is retired only on positive
evidence (§5 invariant 3). Absence now merely nominates a **suspect**;
`confirm_and_retire_suspects()` fetches the posting and defers to
`JobLivenessService` for the verdict. A page must say it is closed.

Five guards:

1. **Per-source gating.** Only jobs belonging to a source that crawled
   *successfully* in this run are considered. A source we could not read tells
   us nothing about its jobs.
2. **A zero-result crawl is not a success.** We cannot distinguish "this board
   is empty today" from "our selectors broke", so zero results is treated as a
   failed crawl.
3. **Two strikes, separated by `MIN_STRIKE_INTERVAL`.** One absence is recorded,
   not acted on, and a second only counts on a later occasion.
4. **Positive evidence to close.** Suspects are retired only when their own page
   proves it. ALIVE resets the strikes; UNKNOWN changes nothing.
5. **Applied-to jobs are never retired.** They are the user's history and
   remain referenced by `job_applications`.

Nothing is ever deleted. Retirement sets `is_live = False` and records
`closed_reason` / `closed_at`, so the decision is auditable and reversible — and
`revive_reappeared_job()` reverses it automatically if the posting comes back.
"""

import logging
from datetime import datetime, timedelta
from typing import Any, Dict, Iterable, Optional, Set

from sqlalchemy.orm import Session

from app.models.database import JobApplication, JobOpportunity

logger = logging.getLogger(__name__)

# Reason codes written to JobOpportunity.closed_reason. Stable strings, because
# revive() has to recognise its own verdict and must not revive a job that was
# closed on stronger evidence (a page that says applications are closed).
CLOSED_ABSENT = "absent_from_source"

# Successful, TIME-SEPARATED crawls of a source in which a job must be missing
# before it becomes a retirement suspect.
ABSENCE_STRIKES_TO_RETIRE = 2

# Minimum gap between two absence strikes against the same job.
#
# Without this, strikes count observations rather than occasions: running the
# capture twice 23 minutes apart burned both strikes on what was effectively one
# observation and retired 714 jobs, 25 of 25 sampled still accepting
# applications. On a weekly schedule a real second strike is 7 days later, so
# 3 days is comfortably permissive while still rejecting back-to-back runs.
MIN_STRIKE_INTERVAL = timedelta(days=3)


def successful_source_ids(results: Iterable[Any]) -> Set[int]:
    """
    Source ids that returned at least one usable listing in this run.

    Deliberately derived from *results*, not from "we called the source without
    raising": an exception-free crawl that yielded nothing is exactly what a
    broken selector looks like, and treating it as authoritative is how a sweep
    would empty the catalogue.
    """
    ok: Set[int] = set()
    for r in results:
        sid = getattr(r, "source_db_id", None)
        if sid:
            ok.add(sid)
    return ok


def sweep_absent_jobs(
    db: Session,
    ok_source_ids: Set[int],
    run_started_at: datetime,
    protect_applied: bool = True,
) -> Dict[str, Any]:
    """
    Record an absence strike against live jobs that were not re-seen this run,
    and close the ones that have now missed `ABSENCE_STRIKES_TO_RETIRE` runs.

    `run_started_at` must be the single timestamp stamped onto every job seen in
    this run. Jobs from a successful source whose `last_seen_at` is older than
    it were not on the board this time.
    """
    if not ok_source_ids:
        logger.info("Retirement sweep skipped — no source crawled successfully")
        return {
            "considered": 0, "struck": 0, "retired": 0, "protected": 0,
            "sources_ok": 0, "skipped_reason": "no_successful_source",
        }

    candidates = (
        db.query(JobOpportunity)
        .filter(
            JobOpportunity.is_live == True,
            JobOpportunity.source_id.in_(ok_source_ids),
            JobOpportunity.last_seen_at < run_started_at,
        )
        .all()
    )

    protected_ids: Set[int] = set()
    if protect_applied and candidates:
        # One query for the whole batch, never one per row (§0.4).
        rows = (
            db.query(JobApplication.job_opportunity_id)
            .filter(JobApplication.job_opportunity_id.in_([c.id for c in candidates]))
            .all()
        )
        protected_ids = {r[0] for r in rows if r[0]}

    struck = retired = 0
    now = datetime.utcnow()

    suspects = []

    for job in candidates:
        if job.id in protected_ids:
            # The user has an application against this posting. It is their
            # history; hiding it would break the Applying Engine's view.
            continue

        # Strikes must be separated in TIME, not merely in count. Two runs
        # minutes apart observe the same state twice; counting that as two
        # independent strikes retired 714 live jobs in a single afternoon when
        # this ran twice in 23 minutes. A strike is only recorded if the last one
        # is older than MIN_STRIKE_INTERVAL.
        last = job.last_absence_strike_at
        if last is not None and (now - last) < MIN_STRIKE_INTERVAL:
            continue

        job.absence_strikes = (job.absence_strikes or 0) + 1
        job.last_absence_strike_at = now
        struck += 1

        if job.absence_strikes >= ABSENCE_STRIKES_TO_RETIRE:
            suspects.append(job)

    # Absence is NOT positive evidence, so it does not retire anything on its
    # own — it only nominates suspects. This module previously closed jobs here,
    # which violated the project's own rule that a job is retired only on
    # positive evidence (§5 invariant 3). A liveness-checked sample of what it
    # closed found 25 of 25 still accepting applications: the top sources are
    # paginated portals that show only the most recent results, so a posting
    # scrolls off the listing long before it closes.
    #
    # The caller runs `confirm_and_retire_suspects()` to get the positive
    # evidence. Kept separate because it performs network I/O and this function
    # must stay a pure database pass.
    stats = {
        "considered": len(candidates),
        "struck": struck,
        "suspects": [j.id for j in suspects],
        "retired": 0,
        "protected": len(protected_ids),
        "sources_ok": len(ok_source_ids),
    }

    try:
        db.commit()
    except Exception as e:
        db.rollback()
        logger.error(f"Retirement sweep commit failed: {e}")
        return {"error": str(e), "considered": len(candidates)}

    logger.info(f"Absence sweep — {stats}")
    return stats


async def confirm_and_retire_suspects(db: Session, suspect_ids, max_concurrent: int = 8):
    """
    Retire only those suspects whose own posting page proves they are closed.

    This is the positive-evidence half of retirement. `sweep_absent_jobs()`
    nominates jobs that have been missing from their source across separated
    runs; this fetches each one and defers entirely to
    `JobLivenessService` — the same rules the liveness sweep uses, so the two
    paths cannot disagree.

    Verdict handling:
      DEAD / NOT_A_POSTING  retire, recording the page's own words as the reason
      ALIVE                 still open, so absence was a listing artefact
                            (pagination, a rotated feed). Strikes reset.
      UNKNOWN               unreachable. Neither retire nor reset — try again
                            next run rather than punishing a network blip.
    """
    from app.services.job_liveness import ALIVE, JobLivenessService, UNKNOWN

    if not suspect_ids:
        return {"checked": 0, "retired": 0, "kept_alive": 0, "inconclusive": 0}

    jobs = (
        db.query(JobOpportunity)
        .filter(JobOpportunity.id.in_(list(suspect_ids)))
        .all()
    )
    by_url = {j.application_url: j for j in jobs if j.application_url}
    if not by_url:
        return {"checked": 0, "retired": 0, "kept_alive": 0, "inconclusive": 0}

    svc = JobLivenessService()
    verdicts = await svc.check_many(list(by_url.keys()), max_concurrent=max_concurrent)

    now = datetime.utcnow()
    retired = kept = unknown = 0

    for url, verdict in zip(by_url.keys(), verdicts):
        job = by_url[url]

        if verdict.status == ALIVE:
            job.absence_strikes = 0
            job.last_absence_strike_at = None
            kept += 1
        elif verdict.status == UNKNOWN:
            unknown += 1
        else:
            job.is_live = False
            job.closed_reason = f"{CLOSED_ABSENT}; {verdict.reason}"[:255]
            job.closed_at = now
            retired += 1

    try:
        db.commit()
    except Exception as e:
        db.rollback()
        logger.error(f"Suspect confirmation commit failed: {e}")
        return {"error": str(e)}

    stats = {"checked": len(by_url), "retired": retired,
             "kept_alive": kept, "inconclusive": unknown}
    logger.info(f"Retirement confirmation — {stats}")
    return stats


def revive_reappeared_job(job: JobOpportunity) -> bool:
    """
    A posting we had closed for absence is back on its source. Re-open it.

    Self-healing (§0.2 rule 6): the sweep works on inference, so it will
    sometimes be wrong — a source that broke for two consecutive runs would
    retire live jobs. When the evidence reverses, so must the verdict, without
    anyone having to notice and intervene.

    Only absence is reversed this way. A job closed because its page positively
    stated that applications are closed stays closed: appearing on a stale
    listing index is weaker evidence than the posting's own words, and capture
    will re-check the page on its own schedule.

    Returns True if the job was revived.
    """
    job.absence_strikes = 0

    if job.is_live:
        return False
    if job.closed_reason != CLOSED_ABSENT:
        return False

    job.is_live = True
    job.closed_reason = None
    job.closed_at = None
    return True
