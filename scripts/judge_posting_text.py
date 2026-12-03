r"""
Judge every stored posting's text (`text_defect`) and repair garbled text.

Dry run by default; --apply takes a timestamped backup first. Fetches nothing.
Run after any change to app/services/posting_text.py.

    venv\Scripts\python.exe scripts\judge_posting_text.py
    venv\Scripts\python.exe scripts\judge_posting_text.py --apply
"""
import argparse
import os
import sys
from collections import Counter

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "scripts"))
os.chdir(ROOT)
from dotenv import load_dotenv  # noqa: E402

load_dotenv(os.path.join(ROOT, ".env"))


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--apply", action="store_true")
    a = ap.parse_args()

    from app.models.database import JobOpportunity as J, JobSource, SessionLocal
    from app.services.job_store import refine_stored
    from app.services.posting_text import is_held, repair_mojibake, text_defect
    db = SessionLocal()
    if a.apply:
        from recapture_jobs import backup
        print("Backup:", backup("judge_text"))
    countries = dict(db.query(JobSource.id, JobSource.country).all())
    moves, n = Counter(), Counter()
    ids = [r[0] for r in db.query(J.id).order_by(J.id)]
    for i in range(0, len(ids), 500):
        for j in db.query(J).filter(J.id.in_(ids[i:i + 500])):
            title, desc = repair_mojibake(j.title), repair_mojibake(j.description)
            company = repair_mojibake(j.company)
            repaired = (title, desc, company) != (j.title, j.description, j.company)
            verdict = text_defect(desc, title)
            live = "live" if j.is_live else "closed"
            was = "shown" if len(j.description or "") >= 300 else "held"
            now = "held" if is_held(verdict) else "shown"
            moves[(live, was, now, verdict)] += 1
            n["repaired"] += repaired
            n["titles"] += title != j.title
            n["verdict changed"] += verdict != j.text_defect
            if a.apply:
                if repaired:
                    j.title, j.description, j.company = title, desc, company
                    j.description_clean = repair_mojibake(j.description_clean)
                    db.flush()
                    refine_stored(j, countries.get(j.source_id))
                if j.text_defect != verdict:
                    j.text_defect = verdict
        if a.apply:
            db.commit()
        db.expunge_all()
    print(dict(n))
    for k, v in sorted(moves.items(), key=lambda x: (x[0][:3], -x[1])):
        print(f"{v:>7}  {k[0]:<6} {k[1]:>5} -> {k[2]:<5}  {k[3] or 'posting body'}")
    if not a.apply:
        print("Dry run - nothing written. Add --apply.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
