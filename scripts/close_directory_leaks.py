r"""
Close live jobs stored under an employer that does not publish them.

An employer source whose address is a hiring platform's directory stores every
company's jobs as its own (portal_reader.another_boards_postings). Closed with
reason `foreign_aggregator_leak`, which market features ignore; nothing is deleted
and a job with an application is left alone. Dry run by default.

    venv\\Scripts\\python.exe scripts\\close_directory_leaks.py [--apply]
"""
import os
import sys
from collections import defaultdict
from datetime import datetime

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
os.chdir(ROOT)
from dotenv import load_dotenv  # noqa: E402

load_dotenv(os.path.join(ROOT, ".env"))


def main() -> int:
    from app.models.database import JobApplication, JobOpportunity as J, JobSource as S, SessionLocal
    from app.services.portal_reader import another_boards_postings
    from scripts.recapture_jobs import backup
    apply = "--apply" in sys.argv
    db = SessionLocal()
    rows = defaultdict(list)
    for job, name in db.query(J, S.name).join(S, S.id == J.source_id).filter(J.is_live == True, S.source_role == "employer"):  # noqa: E712
        rows[name].append(job)
    applied = {i for (i,) in db.query(JobApplication.job_opportunity_id)}
    todo = []
    for name, jobs in rows.items():
        foreign = another_boards_postings(name, [j.application_url for j in jobs])
        hit = [j for j in jobs if j.application_url in foreign and j.id not in applied]
        kept = sum(j.application_url in foreign and j.id in applied for j in jobs)
        if hit:
            print(f"{name}: {len(hit)} of {len(jobs)} live jobs are other companies' ({kept} kept: applied to)")
            todo += hit
    print(f"{len(todo)} jobs to close")
    if apply and todo:
        print("backup:", backup("leaks"))
        for j in todo:
            j.is_live, j.closed_reason, j.closed_at = False, "foreign_aggregator_leak", datetime.utcnow()
        db.commit()
        print("closed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
