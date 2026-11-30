"""
Backfill — re-derive job_type / work_mode / experience_level from posting text.

Background
----------
`_detect_job_metadata()` used to fall back to Permanent / Hybrid /
Mid-Senior Level whenever the posting text contained no signal. Because most
scraped rows carry no description, ~99% of the table ended up with invented
attributes (791 of 800 rows were "Hybrid"). The UI then filtered on those
values as though they were facts, hiding real matches.

The detector now returns None when there is no evidence. This script re-runs
it over every stored row so existing data matches the new semantics: a value
is present only where the text supports it.

Second purpose (24 Aug 2026): Stage 1b capture has since filled in real posting
bodies for 85% of live jobs, but the attributes were derived back in Stage 1
from the listing teaser and never revisited. Re-running over the captured text
recovers what we already fetched. `salary_range` is derived here too, by
`job_structure.extract_salary` — deterministic, no model call.

**Fill-only.** An existing value is never cleared. It was set from evidence at
the time, and a body that simply does not repeat it is not evidence against it
(CLAUDE.md §5 invariant 2). Only NULLs are filled.

Usage
-----
    venv\\Scripts\\python.exe scripts\\backfill_job_metadata.py            # dry run
    venv\\Scripts\\python.exe scripts\\backfill_job_metadata.py --apply    # commit
"""

import argparse
import os
import shutil
import sys
from collections import Counter
from datetime import datetime

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.models.database import SessionLocal, JobOpportunity  # noqa: E402
from agents.job_search_agent.job_finder_agent import JobFinderAgent  # noqa: E402
from app.services.job_structure import extract_salary  # noqa: E402

FIELDS = ("job_type", "work_mode", "experience_level")


def backup_database() -> None:
    db_path = os.path.join(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
        "career_revolution.db",
    )
    if not os.path.exists(db_path):
        print(f"! No database found at {db_path} — skipping backup")
        return
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    dest = f"{db_path}.bak_{stamp}"
    shutil.copy2(db_path, dest)
    print(f"Backup written: {dest}")


def backfill(apply: bool) -> None:
    db = SessionLocal()
    try:
        agent = JobFinderAgent(db)
        jobs = db.query(JobOpportunity).all()
        print(f"Re-deriving metadata for {len(jobs)} jobs\n")

        before = {f: Counter() for f in FIELDS}
        after = {f: Counter() for f in FIELDS}
        transitions = {f: Counter() for f in FIELDS}
        changed_rows = 0
        salaries_found = 0

        for job in jobs:
            meta = agent._detect_job_metadata(job.title or "", job.description or "")
            row_changed = False

            for field in FIELDS:
                old = getattr(job, field)
                new = meta[field]
                before[field][old or "<none>"] += 1
                # Fill-only: a known value survives a silent body.
                resolved = old if old is not None else new
                after[field][resolved or "<none>"] += 1
                if old != resolved:
                    transitions[field][(old or "<none>", resolved or "<none>")] += 1
                    row_changed = True
                    if apply:
                        setattr(job, field, resolved)

            if not (job.salary_range or "").strip():
                salary = extract_salary(job.description)
                if salary:
                    salaries_found += 1
                    row_changed = True
                    if apply:
                        job.salary_range = salary[:100]

            if row_changed:
                changed_rows += 1

        for field in FIELDS:
            print(f"--- {field} ---")
            print(f"  before: {dict(before[field].most_common())}")
            print(f"  after:  {dict(after[field].most_common())}")
            top = transitions[field].most_common(6)
            if top:
                print("  transitions:")
                for (old, new), n in top:
                    print(f"     {old!r} -> {new!r}  ({n})")
            print()

        print(f"salary_range newly extracted: {salaries_found}")
        print(f"rows affected: {changed_rows} / {len(jobs)}")

        if apply:
            db.commit()
            print("Committed.")
        else:
            db.rollback()
            print("Dry run — nothing written. Re-run with --apply to commit.")
    finally:
        db.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true", help="Commit changes.")
    parser.add_argument("--no-backup", action="store_true", help="Skip the pre-apply backup.")
    args = parser.parse_args()

    if args.apply and not args.no_backup:
        backup_database()

    backfill(apply=args.apply)
