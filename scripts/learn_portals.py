r"""
Learn how job portals work and store the recipes (app/services/portal_recipes.py).

Dry run by default: lists the sources that need learning. --apply takes a
timestamped backup first. Writes only `portal_recipes`; jobs arrive with the next
capture.

    venv\Scripts\python.exe scripts\learn_portals.py
    venv\Scripts\python.exe scripts\learn_portals.py --country Switzerland --apply
    venv\Scripts\python.exe scripts\learn_portals.py --ids 585,295 --apply
"""
import argparse
import os
import sys
from collections import Counter

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
os.chdir(ROOT)
from dotenv import load_dotenv  # noqa: E402

load_dotenv(os.path.join(ROOT, ".env"))


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--country", default=None)
    ap.add_argument("--ids", default="", help="these sources, whether due or not")
    ap.add_argument("--apply", action="store_true")
    a = ap.parse_args()
    from app.models.database import JobSource, SessionLocal
    from app.services import portal_recipes as rec
    from scripts.recapture_jobs import backup
    db = SessionLocal()
    due = (db.query(JobSource).filter(JobSource.id.in_([int(x) for x in a.ids.split(",")])).all()
           if a.ids else rec.sources_to_learn(db, a.country))
    print(f"{len(due)} sources to learn")
    if not a.apply:
        for s in due:
            print(f"  {s.id:4} {s.name[:40]:40} {s.url[:90]}")
        print("dry run; --apply learns and stores")
        return 0
    print("backup:", backup("portals"))
    got = rec.learn_sources(due, progress=lambda n: print(f"  {n}/{len(due)}", flush=True) if n % 10 == 0 else None)
    for x in sorted(got, key=lambda x: (x["status"], x["id"])):
        print(f"{x['id']:4} {x['name'][:32]:32} {x['status']:20} {(x['evidence'] or '')[:150]}")
    print(Counter(x["status"] for x in got))
    return 0


if __name__ == "__main__":
    sys.exit(main())
