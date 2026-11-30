"""
Refine — re-derive the secondary fields from posting bodies we already hold.

Stage 1c over the whole catalogue. Fetches nothing: every posting body was
captured once and stored (§0.5), so a parser improvement can be re-run across
2,583 jobs in seconds instead of re-crawling for hours.

What it fills, and how honestly
-------------------------------
Each value is written with its provenance — `observed`, `inferred` or
`assumed` — into `job_opportunities.field_provenance`. Only the first two may
ever be acted on by a filter. An `assumed` value exists so the Inspect view can
say "Permanent (assumed — the posting does not say)" instead of showing a blank;
it must never narrow a result set, or this reintroduces the defect where 791 of
800 rows carried an invented "Hybrid" that the UI filtered on as fact.

Usage
-----
    venv\\Scripts\\python.exe scripts\\refine_jobs.py                 # dry run
    venv\\Scripts\\python.exe scripts\\refine_jobs.py --apply         # commit
    venv\\Scripts\\python.exe scripts\\refine_jobs.py --no-assume     # evidence only
    venv\\Scripts\\python.exe scripts\\refine_jobs.py --limit 50 -v   # inspect a sample
"""

import argparse
import json
import os
import shutil
import sys
from collections import Counter, defaultdict
from datetime import datetime

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.models.database import SessionLocal, JobOpportunity, JobSource  # noqa: E402
from app.services.job_refinement import (  # noqa: E402
    ASSUMED, FILTERABLE, apply_refinement, build_document_frequency, refine,
)
from app.services.text_boilerplate import (  # noqa: E402
    build_line_frequency, strip_boilerplate,
)

FIELDS = ("experience_level", "job_type", "employment_type", "workload_pct",
          "city", "keywords")


def backup_database() -> None:
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    db_path = os.path.join(root, "career_revolution.db")
    if not os.path.exists(db_path):
        print(f"! No database at {db_path} — skipping backup")
        return
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    dest = f"{db_path}.bak_refine_{stamp}"
    shutil.copy2(db_path, dest)
    print(f"Backup written: {dest}\n")


def run(apply: bool, assume: bool, limit: int, verbose: bool,
        redo: bool = False) -> int:
    db = SessionLocal()
    try:
        countries = {s.id: s.country for s in db.query(JobSource).all()}

        q = db.query(JobOpportunity).filter(JobOpportunity.is_live == True)  # noqa: E712
        if limit:
            q = q.limit(limit)
        jobs = q.all()
        print(f"Refining {len(jobs)} live jobs "
              f"({'market defaults ON' if assume else 'evidence only'})\n")

        # Corpus statistics first. Keyword extraction scores a term by how
        # common it is HERE against how common it is everywhere, so it needs the
        # whole catalogue before it can judge one posting. Without this half the
        # extractor returned "their", "through", "einem" and "sowie" — words on
        # every posting, which separate nothing.
        # Boilerplate first: a keyword built on a cookie banner describes the
        # website, not the job. Two frequency passes — the catalogue catches
        # text shared across sites, each source catches its own template.
        cat_lines, cat_n = build_line_frequency(j.description or "" for j in jobs)
        by_source = defaultdict(list)
        for j in jobs:
            by_source[j.source_id].append(j)
        src_lines = {
            sid: build_line_frequency(x.description or "" for x in rows)
            for sid, rows in by_source.items()
        }

        clean_text = {}
        removed_total = 0
        for j in jobs:
            slf, sn = src_lines.get(j.source_id, ({}, 0))
            cleaned, removed = strip_boilerplate(
                j.description or "", cat_lines, cat_n, slf, sn)
            clean_text[j.id] = cleaned
            removed_total += removed
            if apply and (j.description or ""):
                j.description_clean = cleaned
                j.boilerplate_pct = int(round(100 * removed / len(j.description)))
        raw_chars = sum(len(j.description or "") for j in jobs)
        print(f"Boilerplate: {removed_total:,} of {raw_chars:,} characters removed "
              f"({100 * removed_total / max(1, raw_chars):.1f}%)")

        # Keywords are derived from the CLEANED text.
        df, n_docs = build_document_frequency(clean_text[j.id] for j in jobs)
        print(f"Corpus: {n_docs} documents, {len(df):,} distinct terms" + chr(10))

        before = Counter()
        after = Counter()
        prov_counts = Counter()
        touched = 0

        for job in jobs:
            for f in FIELDS:
                col = "decision_keywords" if f == "keywords" else f
                if getattr(job, col, None):
                    before[f] += 1

            if redo:
                # Clear the fields refinement owns so they are re-derived from
                # the CLEANED text. Needed because the first sweep read raw
                # pages: the "similar jobs" sidebar was donating another job's
                # Pensum and contract type, recorded as `observed` because a
                # sidebar states things just as confidently as a posting does.
                # It is the same sidebar that had three unrelated postings
                # sharing one salary figure.
                #
                # `experience_level` is deliberately NOT cleared: Stage 1 reads
                # it from the title, which no amount of page furniture affects,
                # and clearing it would lose a signal this pass cannot rebuild.
                for col in ("job_type", "employment_type", "workload_pct",
                            "city", "decision_keywords"):
                    setattr(job, col, None)
                job.field_provenance = None

            r = refine(
                title=job.title or "",
                description=clean_text.get(job.id) or job.description,
                country=countries.get(job.source_id),
                salary_range=job.salary_range,
                existing_level=job.experience_level,
                market_defaults=assume,
                df=df,
                n_docs=n_docs,
            )

            for f, how in r.provenance.items():
                prov_counts[(f, how)] += 1

            changed = apply_refinement(job, r)
            if changed:
                touched += 1
                job.refined_at = datetime.utcnow()
                if verbose:
                    print(f"  #{job.id} {(job.title or '')[:48]:50s} {'; '.join(changed)}")

            for f in FIELDS:
                col = "decision_keywords" if f == "keywords" else f
                if getattr(job, col, None):
                    after[f] += 1

        n = max(1, len(jobs))
        print(f"\n{'field':18s} {'before':>8s} {'after':>8s}   "
              f"{'observed':>9s} {'inferred':>9s} {'assumed':>8s}")
        print("-" * 68)
        for f in FIELDS:
            o = prov_counts[(f, "observed")]
            i = prov_counts[(f, "inferred")]
            a = prov_counts[(f, ASSUMED)]
            print(f"{f:18s} {before[f]:5d}/{100*before[f]//n:3d}% "
                  f"{after[f]:5d}/{100*after[f]//n:3d}%   "
                  f"{o:9d} {i:9d} {a:8d}")

        filterable = sum(v for (f, how), v in prov_counts.items() if how in FILTERABLE)
        assumed = sum(v for (f, how), v in prov_counts.items() if how == ASSUMED)
        print(f"\nvalues a filter may act on: {filterable}")
        print(f"values marked as assumptions (display only): {assumed}")
        print(f"rows changed: {touched} / {len(jobs)}")

        if apply:
            db.commit()
            print("\nCommitted.")
        else:
            db.rollback()
            print("\nDry run — nothing written. Re-run with --apply to commit.")
        return 0
    finally:
        db.close()


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--apply", action="store_true", help="Commit changes.")
    p.add_argument("--no-assume", action="store_true",
                   help="Derive only from evidence; write no market defaults.")
    p.add_argument("--no-backup", action="store_true", help="Skip the pre-apply backup.")
    p.add_argument("--limit", type=int, default=0, help="Only the first N jobs.")
    p.add_argument("--redo", action="store_true",
                   help="Clear refinement-owned fields first, so values derived "
                        "from uncleaned pages are rebuilt from cleaned text.")
    p.add_argument("-v", "--verbose", action="store_true", help="Print every row changed.")
    a = p.parse_args()

    if a.apply and not a.no_backup:
        backup_database()

    sys.exit(run(apply=a.apply, assume=not a.no_assume,
                 limit=a.limit, verbose=a.verbose, redo=a.redo))
