r"""
Backfill: strip markup from stored job titles.

job-room's search API embeds its highlighting in titles ("<em>Head</em> Global
<em>IT</em>"). Ingest now cleans every title (`JobFinderAgent.clean_job_title`);
this fixes the rows stored before that. A title flows straight into the CV, the
cover letter and the role-name consistency check, so markup there reaches an
employer.

Usage
-----
    venv\Scripts\python.exe scripts\clean_job_titles.py            # dry run
    venv\Scripts\python.exe scripts\clean_job_titles.py --apply    # commit (backs up the DB first)
"""

import argparse
import os
import shutil
import sys
from datetime import datetime

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from app.models.database import SessionLocal, JobOpportunity  # noqa: E402
from agents.job_search_agent.job_finder_agent import clean_job_title  # noqa: E402


def candidates(db):
    rows = db.query(JobOpportunity).filter(
        (JobOpportunity.title.like("%<%")) | (JobOpportunity.title.like("%&%;%"))).all()
    return [(j, clean_job_title(j.title)) for j in rows if clean_job_title(j.title) != j.title]


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--apply", action="store_true", help="commit (a timestamped DB backup is taken first)")
    args = ap.parse_args()
    db = SessionLocal()
    rows = candidates(db)
    print(f"{len(rows)} title(s) carry markup or entities.")
    for j, new in rows[:15]:
        print(f"  #{j.id:<6} {j.title[:60]!r} -> {new[:60]!r}")
    if not rows or not args.apply:
        if rows:
            print("\nDry run — nothing written. Re-run with --apply to commit.")
        return
    db_path = os.path.join(ROOT, "career_revolution.db")
    backup = f"{db_path}.bak_{datetime.now():%Y%m%d_%H%M%S}"
    shutil.copy2(db_path, backup)
    print(f"Backup written: {backup}")
    for j, new in rows:
        j.title = new
    db.commit()
    print(f"Updated {len(rows)} title(s).")


if __name__ == "__main__":
    main()
