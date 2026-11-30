r"""
Daily auto-apply retry — picks up applications the daily LLM cap left waiting.

When the 200-calls/day cap refuses a call mid-batch, batch_apply_worker stops
and puts the untouched applications back to `prepared`. Nothing used to pick
them up again: the user had to notice and click. This runs once a day, after
the cap resets (UTC midnight), and applies every `prepared` application.

Only `prepared` is retried. Applications stopped by the PORTAL
(`requires_intervention` — a required field, a CAPTCHA, the per-application
no-progress guard) are not: rerunning them unchanged would fail the same way
every day and spend the budget doing it.

Exit codes (Task Scheduler only surfaces the code):
    0  completed, or nothing to do
    1  failed
    2  skipped — an apply browser was already running for the user
    4  skipped — not enough of today's LLM budget left to finish one application

Usage
-----
    venv\Scripts\python.exe scripts\daily_apply_retry.py
    venv\Scripts\python.exe scripts\daily_apply_retry.py --dry-run
"""

import argparse
import asyncio
import logging
import os
import sqlite3
import sys
from logging.handlers import RotatingFileHandler

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
os.chdir(ROOT)

from dotenv import load_dotenv  # noqa: E402

load_dotenv(os.path.join(ROOT, ".env"))

os.makedirs(os.path.join(ROOT, "logs"), exist_ok=True)
log = logging.getLogger("daily_apply_retry")
log.setLevel(logging.INFO)
_h = RotatingFileHandler(os.path.join(ROOT, "logs", "daily_apply_retry.log"), maxBytes=2_000_000, backupCount=3, encoding="utf-8")
_h.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
log.addHandler(_h)
log.addHandler(logging.StreamHandler())

TASK_TYPE = "scheduled_batch_apply"


def remaining_budget() -> int:
    from app.services.llm_budget import DAILY_CALL_CAP
    c = sqlite3.connect(os.path.join(ROOT, "career_revolution.db"))
    try:
        row = c.execute("select calls from llm_usage where day = date('now') and provider = 'deepseek'").fetchone()
    finally:
        c.close()
    return DAILY_CALL_CAP - (row[0] if row else 0)


def main(dry_run: bool) -> int:
    from app.models.database import SessionLocal, JobApplication
    from app.services import task_runner
    from app.services.job_tasks import APPLY_BROWSER_TASK_TYPES, batch_apply_worker

    # Headroom for at least one full application (its hard per-application cap).
    from agents.apply_engine.orchestrator import ApplyOrchestrator
    headroom = ApplyOrchestrator.MAX_LLM_CALLS_PER_APP
    left = remaining_budget()
    if left < headroom:
        log.warning(f"Only {left} LLM calls left today (need {headroom} for one application) — skipping.")
        return 4

    db = SessionLocal()
    try:
        rows = (db.query(JobApplication.user_id)
                .filter(JobApplication.status == "prepared",
                        JobApplication.tailored_cv.isnot(None),
                        JobApplication.cover_letter.isnot(None))
                .distinct().all())
        users = [r[0] for r in rows]
        if not users:
            log.info("No prepared applications waiting — nothing to do.")
            return 0

        result_code = 0
        for uid in users:
            n = db.query(JobApplication).filter(JobApplication.user_id == uid, JobApplication.status == "prepared").count()
            if task_runner.find_active(db, uid, APPLY_BROWSER_TASK_TYPES):
                log.warning(f"User {uid}: an apply browser is already running — skipped.")
                result_code = max(result_code, 2)
                continue
            if dry_run:
                log.info(f"DRY RUN user {uid}: would apply to {n} prepared application(s); {left} LLM calls left today.")
                continue
            task = task_runner.create_task(db, uid, TASK_TYPE, message=f"Daily retry of {n} prepared application(s)")
            tid = task.id

            async def _run():
                task_runner.launch(tid, lambda h, s: batch_apply_worker(h, s, uid, limit=n))
                await task_runner._running[tid]

            asyncio.run(_run())
            db.expire_all()
            from app.models.database import BackgroundTask
            row = db.get(BackgroundTask, tid)
            log.info(f"User {uid}: task {tid} {row.status} — {row.result or row.error}")
            if row.status != "completed":
                result_code = 1
        return result_code
    except Exception as e:
        log.exception(f"Daily apply retry failed: {e}")
        return 1
    finally:
        db.close()


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--dry-run", action="store_true")
    sys.exit(main(ap.parse_args().dry_run))
