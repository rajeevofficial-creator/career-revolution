#!/usr/bin/env python3
"""
Weekly capture run — the engine behind the 7-day freshness model.

The whole "apply within the first 7 days" workflow assumes the catalogue is
refreshed weekly. Until now nothing refreshed it: `/admin/sources/sync-schedule`
stored a frequency string that no code read, so the app looked like it had a
scheduler and did not. The banner would warn that data was stale; nothing acted.

This is that engine. It runs OUTSIDE the web process, invoked by Windows Task
Scheduler (see scripts/register_weekly_capture.ps1), so it survives app restarts
and runs whether or not anyone has the browser open.

What one run does, in order:

  1. Stage 1  capture   — discover listings, fetch each posting's real text,
                          publication date and accepting-applications status
  2. Stage 2  sweep     — retire postings that have left their source
  3. Stages 3-4         — eligibility + alignment, for every active user
  4. Report             — resolve or raise the SystemIssues the banner reads

Usage
    venv\\Scripts\\python.exe scripts\\weekly_capture.py
    venv\\Scripts\\python.exe scripts\\weekly_capture.py --country Switzerland
    venv\\Scripts\\python.exe scripts\\weekly_capture.py --dry-run
    venv\\Scripts\\python.exe scripts\\weekly_capture.py --no-capture-details

Exit codes — Task Scheduler surfaces these in "Last Run Result", so they carry
the outcome rather than just success/failure:

    0  completed
    1  failed (exception, or every source returned nothing)
    2  skipped, another capture run was already in flight
    3  misconfigured (no active sources for any country)
"""

import argparse
import asyncio
import logging
import os
import sys
import traceback
from datetime import datetime, timedelta
from logging.handlers import RotatingFileHandler

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from dotenv import load_dotenv
load_dotenv()

# Playwright needs the Proactor loop on Windows — Tier 4 ingestion drives a real
# browser, and the default selector loop cannot spawn subprocesses. run.py does
# the same thing for the server.
if sys.platform == "win32":
    try:
        asyncio.set_event_loop_policy(asyncio.WindowsProactorEventLoopPolicy())
    except Exception:
        pass

EXIT_OK, EXIT_FAILED, EXIT_SKIPPED, EXIT_MISCONFIGURED = 0, 1, 2, 3

TASK_TYPE = "weekly_capture"

#: A run in "running" state older than this is treated as dead rather than
#: in-flight. Without it, one crashed run would block every future run forever —
#: the scheduler has no way to notice that it should clean up after itself.
STALE_RUN_AFTER = timedelta(hours=6)

logger = logging.getLogger("weekly_capture")


def _setup_logging(verbose: bool) -> str:
    """
    Log to a rotating file as well as stdout.

    Scheduled runs have no console attached, so the file is the only record of
    what happened at 06:00 on a Monday.
    """
    log_dir = os.path.join(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "logs"
    )
    os.makedirs(log_dir, exist_ok=True)
    log_path = os.path.join(log_dir, "weekly_capture.log")

    root = logging.getLogger()
    root.setLevel(logging.DEBUG if verbose else logging.INFO)
    fmt = logging.Formatter("%(asctime)s %(levelname)-7s %(name)s: %(message)s")

    fh = RotatingFileHandler(log_path, maxBytes=5_000_000, backupCount=5, encoding="utf-8")
    fh.setFormatter(fmt)
    root.addHandler(fh)

    sh = logging.StreamHandler(sys.stdout)
    sh.setFormatter(fmt)
    root.addHandler(sh)

    # Third-party chatter would bury our own lines in a file nobody tails.
    for noisy in ("httpx", "urllib3", "playwright", "asyncio", "sqlalchemy.engine"):
        logging.getLogger(noisy).setLevel(logging.WARNING)

    return log_path


# ── Overlap guard ────────────────────────────────────────────────────────────

def _claim_run_slot(db) -> "tuple[object, str]":
    """
    Claim the right to run, or refuse.

    Two concurrent crawls over the same sources would double the load on every
    employer's site, race each other's writes, and — worse — corrupt the
    retirement sweep: the second run stamps `last_seen_at` while the first is
    still deciding what is absent, so jobs the first run had not yet reached
    would look present and never be swept.

    Registers as a `BackgroundTask` row, which is the same mechanism the UI polls
    for manual runs, so a scheduled run is visible on the Job Finder tab exactly
    like a manual one.
    """
    from app.models.database import BackgroundTask

    # Any capture-shaped task counts, including a manual one launched from the
    # UI. The point is that the CRAWL is exclusive, not this script.
    active = (
        db.query(BackgroundTask)
        .filter(
            BackgroundTask.task_type.in_([TASK_TYPE, "ingest_jobs"]),
            BackgroundTask.status.in_(["pending", "running"]),
        )
        .order_by(BackgroundTask.created_at.desc())
        .all()
    )

    for row in active:
        started = row.started_at or row.created_at
        if started and datetime.utcnow() - started > STALE_RUN_AFTER:
            # Almost certainly a killed process. Close it out so this run can
            # proceed, and say so — a crash that silently blocks the scheduler
            # forever is the failure mode this avoids.
            was = row.status          # captured before overwriting it
            row.status = "failed"
            row.error = (
                f"Abandoned: still '{was}' after {STALE_RUN_AFTER} "
                f"(started {started:%Y-%m-%d %H:%M} UTC). Reaped by weekly_capture."
            )
            row.finished_at = datetime.utcnow()
            db.commit()
            logger.warning(f"Reaped stale {row.task_type} task {row.id}")
            continue
        return None, f"{row.task_type} task {row.id} is already {row.status}"

    row = BackgroundTask(
        user_id=None,
        task_type=TASK_TYPE,
        status="running",
        current=0,
        total=0,
        message="Starting weekly capture…",
        created_at=datetime.utcnow(),
        started_at=datetime.utcnow(),
    )
    db.add(row)
    db.commit()
    return row, ""


class _TaskHandle:
    """Progress reporter with the shape `ingest_jobs(task=...)` expects."""

    def __init__(self, db, row):
        self.db, self.row = db, row

    def set_total(self, total: int) -> None:
        self.row.total = total
        self.db.commit()

    def progress(self, current: int, message: str = None) -> None:
        self.row.current = current
        if message:
            self.row.message = message[:500]
        self.db.commit()
        logger.info(f"  [{current}/{self.row.total or '?'}] {message or ''}")


# ── The run ──────────────────────────────────────────────────────────────────

async def run(country: str = None, capture_details: bool = True,
              dry_run: bool = False, db=None,
              productive_only: bool = False) -> int:
    """
    Perform one capture run. Returns an exit code.

    `db` is injectable so this is testable without a real database, following the
    same own-session pattern as the background workers: when we open the session
    we close it, when the caller supplies one we leave it alone.
    """
    import json

    from app.models.database import JobSource, SessionLocal, User, SystemSetting
    from app.services import system_issues as si
    from agents.job_search_agent.job_finder_agent import JobFinderAgent

    own_session = db is None
    db = db if db is not None else SessionLocal()
    try:
        # Which countries have anything to crawl? Derived from the registry, never
        # hardcoded (§0.1) — adding a second country must be a data change only.
        q = (
            db.query(JobSource.country)
            .filter(JobSource.is_active == True,
                    JobSource.maturity_level != "invalid",
                    JobSource.country.isnot(None))
        )
        if productive_only:
            q = q.filter(JobSource.maturity_level.in_(["qualified", "validated", "new"]))
        q = q.distinct()
        countries = sorted({c[0] for c in q.all() if c[0]})
        if country:
            if country not in countries:
                logger.error(
                    f"No active sources for {country!r}. Available: {countries}"
                )
                return EXIT_MISCONFIGURED
            countries = [country]

        if not countries:
            logger.error("No active sources for any country — nothing to capture.")
            si.raise_issue(
                db, code=si.CAPTURE_RUN_FAILED,
                title="Weekly capture has no sources to crawl",
                detail=("No active job sources are configured, so the scheduled "
                        "run had nothing to do. Add or enable sources on the Job "
                        "Sources tab."),
                severity=si.CRITICAL,
            )
            return EXIT_MISCONFIGURED

        users = db.query(User).filter(User.is_active == True).all()
        logger.info(
            f"Weekly capture — countries={countries}, users={len(users)}, "
            f"capture_details={capture_details}, productive_only={productive_only}, "
            f"dry_run={dry_run}"
        )

        if dry_run:
            for c in countries:
                sq = db.query(JobSource).filter(
                    JobSource.is_active == True,
                    JobSource.maturity_level != "invalid",
                    JobSource.country == c,
                )
                if productive_only:
                    sq = sq.filter(JobSource.maturity_level.in_(["qualified", "validated", "new"]))
                n = sq.count()
                logger.info(f"  DRY RUN would crawl {n} sources for {c}")
            logger.info(f"  DRY RUN would align for {len(users)} active user(s)")
            return EXIT_OK

        slot, why = _claim_run_slot(db)
        if slot is None:
            logger.warning(f"Skipping run — {why}")
            return EXIT_SKIPPED

        handle = _TaskHandle(db, slot)
        agent = JobFinderAgent(db)
        summary = {"countries": {}, "alignment": {}, "productive_only": productive_only}
        total_found = 0

        try:
            for c in countries:
                logger.info(f"── Capturing {c} ───────────────────────────────")
                handle.progress(0, f"Capturing {c} ({'productive sources' if productive_only else 'all sources'})…")
                res = await agent.ingest_jobs(
                    c, capture_details=capture_details, task=handle,
                    productive_only=productive_only,
                )
                summary["countries"][c] = res
                total_found += res.get("raw_found", 0) or 0
                logger.info(
                    f"   {c}: new={res.get('new_jobs')} updated={res.get('updated_jobs')} "
                    f"revived={res.get('revived_jobs')} "
                    f"captured={(res.get('capture') or {}).get('described')} "
                    f"retired={(res.get('retirement') or {}).get('retired')}"
                )

            # Stages 3-4 per user. Every active user, not just user 1 — a
            # scheduled job that only served the first account would silently
            # break the moment a second person signed up (§0.4).
            for u in users:
                handle.progress(0, f"Aligning for {u.email}…")
                al = await agent.align_jobs_to_user(u.id)
                summary["alignment"][u.email] = al
                logger.info(
                    f"   aligned {u.email}: scored={al.get('jobs_scored')} "
                    f"eligible={al.get('eligible_count')} top={al.get('top_score')}"
                )

            # A run where nothing came back is a failure, not an empty market —
            # see job_tasks.ingest_jobs_worker for the same reasoning.
            if total_found == 0:
                si.raise_issue(
                    db, code=si.CAPTURE_RUN_FAILED,
                    title="Weekly capture returned no listings",
                    detail=("The scheduled run crawled every active source and "
                            "none returned a listing. This is usually a network "
                            "problem or changed page structures, not an empty "
                            "market. Existing jobs were left untouched."),
                    severity=si.CRITICAL,
                )
                slot.status = "failed"
                slot.error = "No listings returned by any source"
                slot.finished_at = datetime.utcnow()
                db.commit()
                return EXIT_FAILED

            si.resolve_issue(db, si.CAPTURE_RUN_FAILED)
            si.resolve_issue(db, si.CAPTURE_DATA_STALE)

            setting = db.query(SystemSetting).filter(
                SystemSetting.key == "last_job_refresh_at"
            ).first()
            stamp = datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S")
            if setting:
                setting.value = stamp
                setting.updated_at = datetime.utcnow()
            else:
                db.add(SystemSetting(key="last_job_refresh_at", value=stamp))

            slot.status = "completed"
            slot.message = "Weekly capture complete"
            # Clear any error left by something else touching this row mid-run —
            # a server restart used to stamp "Interrupted by a server restart"
            # here, and a completed run carrying an error message is a confusing
            # thing to hand an operator.
            slot.error = None
            slot.result = json.dumps(summary, default=str)[:100000]
            slot.finished_at = datetime.utcnow()
            db.commit()

            logger.info("Weekly capture completed.")
            return EXIT_OK

        except Exception as e:
            logger.error(f"Weekly capture failed: {e}\n{traceback.format_exc()}")
            slot.status = "failed"
            slot.error = f"{type(e).__name__}: {e}"[:2000]
            slot.finished_at = datetime.utcnow()
            db.commit()
            si.raise_issue(
                db, code=si.CAPTURE_RUN_FAILED,
                title="Weekly capture run failed",
                detail=(f"The scheduled run stopped with {type(e).__name__}: {e}. "
                        f"Job data is as old as the last successful run. See "
                        f"logs/weekly_capture.log."),
                severity=si.CRITICAL,
            )
            return EXIT_FAILED
    finally:
        if own_session:
            db.close()


def main() -> int:
    ap = argparse.ArgumentParser(description="Weekly / twice-daily job capture run.")
    ap.add_argument("--country", help="Limit to one country (default: all with active sources)")
    ap.add_argument("--productive-only", action="store_true",
                    help="Crawl only qualified/validated/new sources (fast twice-daily refresh).")
    ap.add_argument("--no-capture-details", action="store_true",
                    help="Discovery only — skip the per-posting fetch. Faster, but "
                         "leaves jobs without text and therefore unscoreable.")
    ap.add_argument("--dry-run", action="store_true",
                    help="Report what would be crawled and exit without writing.")
    ap.add_argument("-v", "--verbose", action="store_true")
    args = ap.parse_args()

    log_path = _setup_logging(args.verbose)
    logger.info("=" * 70)
    logger.info(f"weekly_capture starting — log: {log_path}")

    try:
        code = asyncio.run(run(
            country=args.country,
            capture_details=not args.no_capture_details,
            dry_run=args.dry_run,
            productive_only=args.productive_only,
        ))
    except KeyboardInterrupt:
        logger.warning("Interrupted.")
        return EXIT_FAILED
    except Exception as e:
        logger.error(f"Fatal: {e}\n{traceback.format_exc()}")
        return EXIT_FAILED

    logger.info(f"weekly_capture finished — exit {code}")
    return code


if __name__ == "__main__":
    sys.exit(main())
