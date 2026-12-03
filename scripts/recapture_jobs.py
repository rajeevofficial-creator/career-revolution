r"""
Re-capture live jobs whose stored text is not the posting's own body.

Dry run by default; --apply takes a timestamped backup first. Uses the pipeline's
own capture (JobFinderAgent._capture_posting_details), so closure verdicts,
refinement and the fill-only rules are the same as in a normal run.

    venv\Scripts\python.exe scripts\recapture_jobs.py --job-room-extracts
    venv\Scripts\python.exe scripts\recapture_jobs.py --ids 12,34 --apply
"""
import argparse
import asyncio
import os
import sqlite3
import sys
from datetime import datetime

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
os.chdir(ROOT)
from dotenv import load_dotenv  # noqa: E402

load_dotenv(os.path.join(ROOT, ".env"))


def backup(tag: str) -> str:
    dest = f"career_revolution.db.bak_{tag}_{datetime.now():%Y%m%d_%H%M%S}"
    src, dst = sqlite3.connect("career_revolution.db"), sqlite3.connect(dest)
    with dst:
        src.backup(dst)          # consistent while the server is writing (WAL)
    src.close(), dst.close()
    return dest


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--job-room-extracts", action="store_true",
                    help="job-room rows of 300-399 characters, never captured")
    ap.add_argument("--short", action="store_true",
                    help="every live job under 1,000 characters or held, except job-room's own ads")
    ap.add_argument("--ids", default="")
    ap.add_argument("--country", default=None, help="market the selected jobs belong to (for refinement)")
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--apply", action="store_true")
    a = ap.parse_args()

    from sqlalchemy import func
    from agents.job_search_agent.job_finder_agent import JobFinderAgent
    from app.models.database import JobOpportunity as J, SessionLocal
    db = SessionLocal()
    q = db.query(J.id).filter(J.is_live == True)  # noqa: E712
    if a.ids:
        q = q.filter(J.id.in_([int(x) for x in a.ids.split(",")]))
    elif a.job_room_extracts:
        q = q.filter(J.application_url.like("%job-room.ch/%"), J.enriched_at.is_(None),
                     func.length(J.description).between(300, 399))
    elif a.short:
        q = q.filter(~J.application_url.like("%job-room.ch/%"),
                     func.length(func.coalesce(J.description, "")) < 1000)
    else:
        ap.error("choose --job-room-extracts, --short or --ids")
    ids = [r[0] for r in q.order_by(J.id)]
    if a.limit:
        ids = ids[:a.limit]
    print(f"{len(ids)} jobs selected")
    if not a.apply:
        print("Dry run - nothing fetched or written. Add --apply.")
        return 0
    print("Backup:", backup("recapture"))
    total: dict = {}
    for i in range(0, len(ids), 200):
        s = asyncio.run(JobFinderAgent(db)._capture_posting_details(ids[i:i + 200], country=a.country))
        for k, v in s.items():
            total[k] = total.get(k, 0) + v
        print(i + 200, s, flush=True)
        db.expire_all()
    print("TOTAL", total)
    return 0


if __name__ == "__main__":
    sys.exit(main())
