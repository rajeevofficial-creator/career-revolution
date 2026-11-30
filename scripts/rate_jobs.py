#!/usr/bin/env python3
"""
AL2 — build the ground truth the alignment score is validated against.

Every weight in the scorer was chosen by judgement. Without labels a change can
be shown to move the ranking but never to improve it, so "better matching" is
unfalsifiable. This produces the labels.

Three steps, and the middle one is yours:

    export    a stratified sample of jobs to a CSV
    (you)     put good / marginal / bad in the `rating` column
    import    read it back, then report how well the score separates them

The sample is **stratified across the score range**, not the top N. Rating only
high scorers would measure precision at the top and say nothing about what the
scorer is burying — and a matcher's expensive failures are usually the good jobs
it ranked low, which nobody ever sees.

Usage
    venv\\Scripts\\python.exe scripts\\rate_jobs.py export
    venv\\Scripts\\python.exe scripts\\rate_jobs.py export --size 60 --out ratings.csv
    venv\\Scripts\\python.exe scripts\\rate_jobs.py import ratings.csv
    venv\\Scripts\\python.exe scripts\\rate_jobs.py report
"""

import argparse
import csv
import os
import random
import sys
from collections import Counter, defaultdict
from datetime import datetime

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from dotenv import load_dotenv
load_dotenv()

VALID = {"good", "marginal", "bad"}
DEFAULT_CSV = "job_ratings.csv"

#: Score bands to sample from. Deliberately even coverage: the interesting
#: question is not "are the top ones good?" but "does the score track quality
#: across its whole range?"
BANDS = [(0, 29), (30, 49), (50, 69), (70, 84), (85, 100)]


def _rows(db, user_id):
    from app.models.database import JobMatch, JobOpportunity
    return (db.query(JobOpportunity, JobMatch)
              .join(JobMatch, JobMatch.job_opportunity_id == JobOpportunity.id)
              .filter(JobMatch.user_id == user_id,
                      JobOpportunity.is_live == True,
                      JobMatch.alignment_score.isnot(None))
              .all())


def do_export(user_id: int, size: int, out: str) -> int:
    from app.models.database import SessionLocal

    db = SessionLocal()
    try:
        rows = _rows(db, user_id)
        if not rows:
            print("No scored live jobs to sample. Run Target Scoring first.")
            return 1

        by_band = defaultdict(list)
        for job, match in rows:
            for lo, hi in BANDS:
                if lo <= match.alignment_score <= hi:
                    by_band[(lo, hi)].append((job, match))
                    break

        per_band = max(1, size // len(BANDS))
        random.seed(20260824)
        sample = []
        for band in BANDS:
            pool = by_band.get(band, [])
            sample += random.sample(pool, min(per_band, len(pool)))

        # Top up from the largest bands if some were thin.
        if len(sample) < size:
            rest = [r for r in rows if r not in sample]
            sample += random.sample(rest, min(size - len(sample), len(rest)))

        random.shuffle(sample)   # rate blind to the score's ordering

        with open(out, "w", newline="", encoding="utf-8-sig") as fh:
            w = csv.writer(fh)
            w.writerow(["job_id", "rating", "title", "company", "location",
                        "score", "eligible", "url", "note"])
            for job, match in sample:
                w.writerow([job.id, "", job.title, job.company, job.location,
                            match.alignment_score,
                            "yes" if match.is_eligible else "no",
                            job.application_url, ""])

        print(f"Wrote {len(sample)} jobs to {out}")
        print()
        print("Put one of good / marginal / bad in the `rating` column:")
        print("  good      you would apply, or be pleased to see it")
        print("  marginal  plausible but you probably would not apply")
        print("  bad       wrong field, wrong level, or irrelevant")
        print()
        print("Leave rows blank to skip them. Then:")
        print(f"  venv\\Scripts\\python.exe scripts\\rate_jobs.py import {out}")
        return 0
    finally:
        db.close()


def do_import(user_id: int, path: str) -> int:
    from app.models.database import JobRating, SessionLocal

    if not os.path.exists(path):
        print(f"No such file: {path}")
        return 1

    db = SessionLocal()
    try:
        saved = skipped = bad_value = 0
        with open(path, newline="", encoding="utf-8-sig") as fh:
            for row in csv.DictReader(fh):
                raw = (row.get("rating") or "").strip().lower()
                if not raw:
                    skipped += 1
                    continue
                if raw not in VALID:
                    print(f"  ignoring unrecognised rating {raw!r} "
                          f"for job {row.get('job_id')}")
                    bad_value += 1
                    continue

                job_id = int(row["job_id"])
                existing = (db.query(JobRating)
                              .filter(JobRating.user_id == user_id,
                                      JobRating.job_opportunity_id == job_id)
                              .first())
                score = int(row["score"]) if (row.get("score") or "").strip() else None
                if existing:
                    existing.rating = raw
                    existing.note = (row.get("note") or "")[:500] or None
                    existing.score_when_rated = score
                else:
                    db.add(JobRating(
                        user_id=user_id, job_opportunity_id=job_id, rating=raw,
                        note=(row.get("note") or "")[:500] or None,
                        score_when_rated=score, created_at=datetime.utcnow(),
                    ))
                saved += 1
        db.commit()
        print(f"Saved {saved} ratings ({skipped} blank, {bad_value} unrecognised)")
        print()
        return do_report(user_id)
    finally:
        db.close()


def do_report(user_id: int) -> int:
    """Does the score actually separate good jobs from bad ones?"""
    from app.models.database import JobMatch, JobOpportunity, JobRating, SessionLocal

    db = SessionLocal()
    try:
        rated = (db.query(JobRating, JobOpportunity, JobMatch)
                   .join(JobOpportunity, JobOpportunity.id == JobRating.job_opportunity_id)
                   .join(JobMatch, (JobMatch.job_opportunity_id == JobOpportunity.id)
                                   & (JobMatch.user_id == JobRating.user_id))
                   .filter(JobRating.user_id == user_id)
                   .all())
        if not rated:
            print("No ratings yet. Run `export`, fill in the CSV, then `import`.")
            return 1

        buckets = defaultdict(list)
        for r, job, match in rated:
            if match.alignment_score is not None:
                buckets[r.rating].append(match.alignment_score)

        print(f"=== {len(rated)} rated jobs ===")
        print()
        print(f"  {'verdict':10} {'n':>4}  {'mean':>6} {'min':>4} {'max':>4}")
        for verdict in ("good", "marginal", "bad"):
            v = buckets.get(verdict, [])
            if v:
                print(f"  {verdict:10} {len(v):>4}  {sum(v)/len(v):>6.1f} "
                      f"{min(v):>4} {max(v):>4}")
            else:
                print(f"  {verdict:10}    0")

        good, bad = buckets.get("good", []), buckets.get("bad", [])
        print()
        if good and bad:
            # Separation: does a randomly chosen good job outscore a randomly
            # chosen bad one? This is the AUC, and it is the number that decides
            # whether the scorer works. 0.5 is a coin flip.
            wins = sum(1 for g in good for b in bad if g > b)
            ties = sum(1 for g in good for b in bad if g == b)
            auc = (wins + 0.5 * ties) / (len(good) * len(bad))
            print(f"  separation (AUC good vs bad) : {auc:.2f}")
            print("     1.00 = perfect, 0.50 = no better than chance")
            verdict = ("strong" if auc >= 0.85 else
                       "usable" if auc >= 0.70 else
                       "weak" if auc >= 0.60 else "no better than chance")
            print(f"     verdict: {verdict}")

            from app.config import ALIGNMENT_SCORE_FLOOR as FLOOR
            missed = [g for g in good if g < FLOOR]
            admitted = [b for b in bad if b >= FLOOR]
            print()
            print(f"  at the current floor of {FLOOR}:")
            print(f"     good jobs HIDDEN below it   : {len(missed)} of {len(good)}"
                  f"  <- the expensive failure; nobody ever sees these")
            print(f"     bad jobs shown above it     : {len(admitted)} of {len(bad)}")
        else:
            print("  Need both 'good' and 'bad' ratings to measure separation.")
        return 0
    finally:
        db.close()


def main() -> int:
    ap = argparse.ArgumentParser(description="Rate jobs to validate the scorer.")
    ap.add_argument("command", choices=["export", "import", "report"])
    ap.add_argument("path", nargs="?", default=DEFAULT_CSV)
    ap.add_argument("--user-id", type=int, default=1)
    ap.add_argument("--size", type=int, default=50)
    ap.add_argument("--out", default=DEFAULT_CSV)
    args = ap.parse_args()

    if args.command == "export":
        return do_export(args.user_id, args.size, args.out)
    if args.command == "import":
        return do_import(args.user_id, args.path)
    return do_report(args.user_id)


if __name__ == "__main__":
    sys.exit(main())
