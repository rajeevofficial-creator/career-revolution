"""
Liveness sweep — retire job postings that are no longer accepting applications.

`is_live` was set once at insert and never re-checked, so dead postings
accumulated indefinitely. A probe of 40 real high-scoring jobs found a third
already closed.

Runs tiers 0-4 (all free: URL shape, HTTP status, redirect, schema.org
validThrough, closure phrases). Honours the two-strike rule — a single DEAD
verdict is recorded but does not retire the job, so a network blip cannot
retire a live catalogue. NOT_A_POSTING (search/index URLs) retires
immediately, since retrying will never make a search page into a posting.

Usage
-----
    venv\\Scripts\\python.exe scripts\\sweep_job_liveness.py                  # dry run, all live jobs
    venv\\Scripts\\python.exe scripts\\sweep_job_liveness.py --apply
    venv\\Scripts\\python.exe scripts\\sweep_job_liveness.py --apply --limit 300
    venv\\Scripts\\python.exe scripts\\sweep_job_liveness.py --apply --matched-only
"""

import argparse
import asyncio
import os
import shutil
import sys
from collections import Counter
from datetime import datetime

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from dotenv import load_dotenv  # noqa: E402
load_dotenv()

from app.models.database import SessionLocal, JobOpportunity, JobMatch  # noqa: E402
from app.services.job_liveness import (  # noqa: E402
    JobLivenessService, ALIVE, DEAD, UNKNOWN, NOT_A_POSTING,
)


def backup_database() -> None:
    db_path = os.path.join(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
        "career_revolution.db",
    )
    if not os.path.exists(db_path):
        return
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    dest = f"{db_path}.bak_{stamp}"
    shutil.copy2(db_path, dest)
    print(f"Backup written: {dest}\n")


def w(s: str) -> None:
    sys.stdout.buffer.write((s + "\n").encode("utf-8", "replace"))


async def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--apply", action="store_true", help="Commit changes.")
    ap.add_argument("--limit", type=int, default=0, help="Max jobs to check (0 = all).")
    ap.add_argument("--matched-only", action="store_true",
                    help="Only jobs matched to user 1 (the cost-efficient sweep).")
    ap.add_argument("--no-backup", action="store_true")
    ap.add_argument("--host", default="",
                    help="Only jobs whose URL is on this host, e.g. job-room.ch "
                         "(job-room is checked through its API, not its HTML).")
    args = ap.parse_args()

    if args.apply and not args.no_backup:
        backup_database()

    db = SessionLocal()
    try:
        q = db.query(JobOpportunity).filter(JobOpportunity.is_live == True)
        if args.matched_only:
            q = (q.join(JobMatch, JobMatch.job_opportunity_id == JobOpportunity.id)
                  .filter(JobMatch.user_id == 1)
                  .order_by(JobMatch.alignment_score.desc()))
        if args.host:
            q = q.filter(JobOpportunity.application_url.like(f"%{args.host}%"))
        if args.limit:
            q = q.limit(args.limit)
        jobs = q.all()

        w(f"Checking {len(jobs)} live jobs "
          f"({'matched only' if args.matched_only else 'all'})\n")

        svc = JobLivenessService()
        verdicts = await svc.check_many([j.application_url for j in jobs],
                                        max_concurrent=10)

        by_status = Counter(v.status for v in verdicts)
        by_tier = Counter(f"{v.tier}:{v.status}" for v in verdicts
                          if v.status in (DEAD, NOT_A_POSTING))

        retired = 0
        first_strike = 0
        for job, verdict in zip(jobs, verdicts):
            if args.apply:
                if svc.apply_verdict(db, job, verdict):
                    retired += 1
                elif verdict.status == DEAD:
                    first_strike += 1
            else:
                if verdict.status == NOT_A_POSTING:
                    retired += 1
                elif verdict.status == DEAD:
                    if (job.liveness_failures or 0) + 1 >= svc.STRIKES_TO_RETIRE:
                        retired += 1
                    else:
                        first_strike += 1

        w("--- verdicts ---")
        for status, n in by_status.most_common():
            pct = 100.0 * n / max(1, len(jobs))
            w(f"   {status:<15} {n:>5}   ({pct:.1f}%)")

        w("\n--- which tier decided the dead ones ---")
        for tier, n in by_tier.most_common():
            w(f"   {tier:<22} {n}")

        w(f"\nretired now      : {retired}")
        w(f"first strike only: {first_strike}  (retired on next sweep if still dead)")

        dead_samples = [(j, v) for j, v in zip(jobs, verdicts)
                        if v.status in (DEAD, NOT_A_POSTING)][:12]
        if dead_samples:
            w("\n--- sample retirements ---")
            for j, v in dead_samples:
                w(f"   [{v.tier}] {(j.title or '')[:38]:<38} {v.reason[:44]:<44}")

        if args.apply:
            db.commit()
            live = db.query(JobOpportunity).filter(JobOpportunity.is_live == True).count()
            total = db.query(JobOpportunity).count()
            w(f"\nCommitted. Live jobs now {live} of {total}.")
        else:
            db.rollback()
            w("\nDry run — nothing written. Re-run with --apply to commit.")
    finally:
        db.close()


if __name__ == "__main__":
    asyncio.run(main())
