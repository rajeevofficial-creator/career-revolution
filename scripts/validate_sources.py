#!/usr/bin/env python3
"""
Monthly source validation — keep the registry's health label honest.

The weekly capture answers "what is published?". This answers a different
question: **"are our sources still real?"** They decay on a different timescale,
which is why this is a separate, slower job. Job postings turn over weekly; a
careers URL changes maybe once a year, and when it does the source silently
produces nothing while still claiming to be qualified.

Measured on the live registry before this existed: 229 of 231 active sources
were labelled `qualified`; 29% had actually produced a job. Of the dead ones,
**33% were simply HTTP 404** — stale URLs, not scraping problems.

What one run does:

  Gate 1  REACHABILITY  does the registered URL still answer, and if not, why?
  Gate 6  YIELD         has it produced jobs inside YIELD_WINDOW_DAYS?

Gate 6 is the only one that may set `qualified`. Gate 1 explains failures so the
fix goes in the right direction — a 404 needs URL repair, a 403 needs different
headers, a JS shell needs a browser.

Country-agnostic: `--country` is matched against the registry, so the same run
serves Switzerland, the UAE, or anywhere else with sources registered.

Usage
    venv\\Scripts\\python.exe scripts\\validate_sources.py
    venv\\Scripts\\python.exe scripts\\validate_sources.py --country UAE
    venv\\Scripts\\python.exe scripts\\validate_sources.py --dry-run
    venv\\Scripts\\python.exe scripts\\validate_sources.py --no-http

Exit codes — Task Scheduler surfaces these as "Last Run Result":

    0  completed
    1  failed
    2  skipped (another validation run was already in flight)
    3  misconfigured (no active sources for the requested country)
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

EXIT_OK, EXIT_FAILED, EXIT_SKIPPED, EXIT_MISCONFIGURED = 0, 1, 2, 3

TASK_TYPE = "validate_sources"
STALE_RUN_AFTER = timedelta(hours=3)

logger = logging.getLogger("validate_sources")


def _setup_logging(verbose: bool) -> str:
    log_dir = os.path.join(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "logs"
    )
    os.makedirs(log_dir, exist_ok=True)
    path = os.path.join(log_dir, "validate_sources.log")

    root = logging.getLogger()
    root.setLevel(logging.DEBUG if verbose else logging.INFO)
    fmt = logging.Formatter("%(asctime)s %(levelname)-7s %(name)s: %(message)s")

    fh = RotatingFileHandler(path, maxBytes=3_000_000, backupCount=3, encoding="utf-8")
    fh.setFormatter(fmt)
    root.addHandler(fh)
    sh = logging.StreamHandler(sys.stdout)
    sh.setFormatter(fmt)
    root.addHandler(sh)

    for noisy in ("urllib3", "requests", "asyncio", "sqlalchemy.engine"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
    return path


def _claim_slot(db):
    """
    One validation run at a time.

    Unlike the capture crawl this does not write job rows, so an overlap would
    not corrupt anything — but it would double the outbound requests to every
    source we are trying not to annoy, and produce two contradictory verdicts
    for the same source in the same minute.
    """
    from app.models.database import BackgroundTask

    active = (
        db.query(BackgroundTask)
        .filter(BackgroundTask.task_type == TASK_TYPE,
                BackgroundTask.status.in_(["pending", "running"]))
        .all()
    )
    for row in active:
        started = row.started_at or row.created_at
        if started and datetime.utcnow() - started > STALE_RUN_AFTER:
            was = row.status
            row.status = "failed"
            row.error = (f"Abandoned: still '{was}' after {STALE_RUN_AFTER}. "
                         f"Reaped by validate_sources.")
            row.finished_at = datetime.utcnow()
            db.commit()
            logger.warning(f"Reaped stale {TASK_TYPE} task {row.id}")
            continue
        return None, f"{TASK_TYPE} task {row.id} is already {row.status}"

    row = BackgroundTask(
        user_id=None, task_type=TASK_TYPE, status="running",
        current=0, total=0, message="Validating job sources…",
        created_at=datetime.utcnow(), started_at=datetime.utcnow(),
    )
    db.add(row)
    db.commit()
    return row, ""


class _Handle:
    def __init__(self, db, row):
        self.db, self.row = db, row

    def set_total(self, total):
        self.row.total = total
        self.db.commit()

    def progress(self, current, message=None):
        self.row.current = current
        if message:
            self.row.message = message[:500]
        self.db.commit()
        logger.info(f"  [{current}/{self.row.total or '?'}] {message or ''}")


async def run(country=None, check_http=True, dry_run=False, db=None) -> int:
    import json

    from app.models.database import JobSource, SessionLocal
    from app.services import source_qualification as sq
    from app.services import system_issues as si

    own = db is None
    db = db if db is not None else SessionLocal()
    try:
        q = db.query(JobSource).filter(JobSource.is_active == True,
                                       JobSource.maturity_level != sq.INVALID)
        if country:
            q = q.filter(JobSource.country == country)
        n = q.count()

        if n == 0:
            logger.error(f"No active sources"
                         + (f" for {country!r}" if country else ""))
            return EXIT_MISCONFIGURED

        before = sq.registry_health(db, country)
        logger.info(
            f"Validating {n} sources"
            + (f" for {country}" if country else " (all countries)")
            + f" — currently {before['qualified']}/{before['active_sources']} "
              f"qualified ({before['qualified_pct']}%)"
        )

        if dry_run:
            logger.info(f"  DRY RUN would validate {n} sources; nothing written.")
            return EXIT_OK

        slot, why = _claim_slot(db)
        if slot is None:
            logger.warning(f"Skipping run — {why}")
            return EXIT_SKIPPED

        handle = _Handle(db, slot)
        try:
            result = await sq.qualify_all(db, country=country,
                                          check_http=check_http, task=handle)
            after = sq.registry_health(db, country)

            logger.info(f"  by level     : {after['by_level']}")
            logger.info(f"  by diagnosis : {after['by_diagnosis']}")
            logger.info(
                f"  qualified    : {before['qualified']} -> {after['qualified']} "
                f"({before['qualified_pct']}% -> {after['qualified_pct']}%)"
            )

            # Tell the operator when coverage is thin. This is the number that
            # previously required writing SQL to discover.
            if after["qualified_pct"] < 50 and after["active_sources"] >= 10:
                si.raise_issue(
                    db,
                    code=si.SOURCES_DEGRADED,
                    title=f"Only {after['qualified_pct']}% of job sources are producing jobs",
                    detail=(
                        f"{after['qualified']} of {after['active_sources']} active "
                        f"sources produced a job in the last "
                        f"{after['yield_window_days']} days. Breakdown: "
                        f"{after['by_diagnosis']}. Check the Job Sources tab — "
                        f"sources marked 'unreachable' usually need a corrected URL."
                    ),
                    severity=si.WARNING,
                )
            else:
                si.resolve_issue(db, si.SOURCES_DEGRADED)

            slot.status = "completed"
            slot.message = (f"{after['qualified']}/{after['active_sources']} "
                            f"sources qualified")
            slot.result = json.dumps({"before": before, "after": after,
                                      "sweep": result}, default=str)[:100000]
            slot.error = None
            slot.finished_at = datetime.utcnow()
            db.commit()
            return EXIT_OK

        except Exception as e:
            logger.error(f"Validation failed: {e}\n{traceback.format_exc()}")
            slot.status = "failed"
            slot.error = f"{type(e).__name__}: {e}"[:2000]
            slot.finished_at = datetime.utcnow()
            db.commit()
            return EXIT_FAILED
    finally:
        if own:
            db.close()


def main() -> int:
    ap = argparse.ArgumentParser(description="Validate job sources.")
    ap.add_argument("--country", help="Limit to one country (default: all)")
    ap.add_argument("--no-http", action="store_true",
                    help="Yield gate only; skip reachability probes.")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("-v", "--verbose", action="store_true")
    args = ap.parse_args()

    path = _setup_logging(args.verbose)
    logger.info("=" * 70)
    logger.info(f"validate_sources starting — log: {path}")

    try:
        code = asyncio.run(run(country=args.country,
                               check_http=not args.no_http,
                               dry_run=args.dry_run))
    except KeyboardInterrupt:
        logger.warning("Interrupted.")
        return EXIT_FAILED
    except Exception as e:
        logger.error(f"Fatal: {e}\n{traceback.format_exc()}")
        return EXIT_FAILED

    logger.info(f"validate_sources finished — exit {code}")
    return code


if __name__ == "__main__":
    sys.exit(main())
