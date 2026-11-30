r"""
Backfill: applications whose JOB closed before anything was submitted get the
`closed` status (app/services/application_status.py).

Before that status existed, the batch run wrote `rejected` when a posting had
closed, a cleanup wrote `rejected` with a "Retired: ..." note, and the agent put
an expired/withdrawn ad back to `draft`. `rejected` everywhere else means an
employer turned the candidate down, so the Applying Engine showed nine jobs as
REJECTED, with a Run Auto button, that had never been applied to.

Only rows with no sign of a submission are touched: no `applied_at`, and no
employer e-mail evidence. A real rejection ("Rejected by email: ...") is never
changed.

Usage
-----
    venv\Scripts\python.exe scripts\reclassify_closed_applications.py            # dry run
    venv\Scripts\python.exe scripts\reclassify_closed_applications.py --apply    # commit (backs up the DB first)
"""

import argparse
import os
import re
import shutil
import sys
from datetime import datetime

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from app.models.database import SessionLocal, JobApplication  # noqa: E402
from app.services.application_status import JOB_CLOSED  # noqa: E402

#: How each earlier path described a job that had gone away.
CLOSED_MESSAGES = re.compile(
    r"(?i)^(retired:|posting closed before apply|this vacancy has expired|this posting was withdrawn)")
EMAIL_EVIDENCE = re.compile(r"(?i)\bby email\b")


def candidates(db):
    out = []
    for a in db.query(JobApplication).filter(JobApplication.status.in_(("rejected", "draft"))).all():
        msg = (a.intervention_message or "").strip()
        if a.applied_at is not None or EMAIL_EVIDENCE.search(msg) or EMAIL_EVIDENCE.search(a.notes or ""):
            continue
        if CLOSED_MESSAGES.search(msg):
            out.append(a)
    return out


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--apply", action="store_true", help="commit the change (a timestamped DB backup is taken first)")
    args = ap.parse_args()

    db = SessionLocal()
    rows = candidates(db)
    print(f"{len(rows)} application(s) whose job closed before anything was submitted:")
    for a in rows:
        print(f"  #{a.id:<4} {a.status:>9} -> {JOB_CLOSED}   {(a.intervention_message or '')[:90]}")
    if not rows or not args.apply:
        if rows:
            print("\nDry run — nothing written. Re-run with --apply to commit.")
        return

    db_path = os.path.join(ROOT, "career_revolution.db")
    backup = f"{db_path}.bak_{datetime.now():%Y%m%d_%H%M%S}"
    shutil.copy2(db_path, backup)
    print(f"Backup written: {backup}")
    for a in rows:
        a.status = JOB_CLOSED
        a.intervention_message = "[job_closed] " + (a.intervention_message or "").strip() + " Nothing was submitted."
    db.commit()
    print(f"Updated {len(rows)} application(s).")


if __name__ == "__main__":
    main()
