"""
Migration — canonicalise JobSource.country / location_focus.

Background
----------
`_derive_country()` used to fall back to the last comma-separated segment of
the user's postal address. For a profile with location
"Arisdörferstrasse 7, 4414 Füllinsdorf" it produced the country string
"4414 Füllinsdorf", which was then written to JobSource.country by the
sourcing pipeline. Every country-scoped query joins on that column, so those
sources became invisible to job ingestion and to /jobs/search.

This script rewrites those values through the country resolver.

Usage
-----
    venv\\Scripts\\python.exe scripts\\migrate_source_countries.py            # dry run
    venv\\Scripts\\python.exe scripts\\migrate_source_countries.py --apply    # commit
"""

import argparse
import os
import shutil
import sys
from collections import Counter
from datetime import datetime

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.models.database import SessionLocal, JobSource  # noqa: E402
from app.services.country_resolver import normalize_country  # noqa: E402


def backup_database() -> str | None:
    """Copy the sqlite file next to itself with a timestamp suffix."""
    db_path = os.path.join(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
        "career_revolution.db",
    )
    if not os.path.exists(db_path):
        print(f"! No database found at {db_path} — skipping backup")
        return None
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    dest = f"{db_path}.bak_{stamp}"
    shutil.copy2(db_path, dest)
    print(f"Backup written: {dest}")
    return dest


def migrate(apply: bool) -> int:
    db = SessionLocal()
    try:
        sources = db.query(JobSource).all()
        print(f"Inspecting {len(sources)} job sources\n")

        country_changes: list[tuple] = []
        unresolved: list[tuple] = []

        for src in sources:
            # --- country ---
            current = (src.country or "").strip()
            resolved = normalize_country(current)

            if not resolved:
                # Fall back to location_focus, then to the source name/URL hints.
                resolved = normalize_country(src.location_focus)

            if resolved and resolved != current:
                country_changes.append((src.id, src.name, current or "<empty>", resolved))
                if apply:
                    src.country = resolved
            elif not resolved and current:
                unresolved.append((src.id, src.name, current))

        # location_focus is deliberately left alone: it is a free-text
        # descriptor ("Basel, Switzerland") and is no longer used as a query
        # key — run_sourcing_pipeline now keys its freshness check on
        # `country` instead.

        # ---- report ----
        print(f"country rewrites: {len(country_changes)}")
        by_transition = Counter((old, new) for _, _, old, new in country_changes)
        for (old, new), n in by_transition.most_common():
            print(f"   {old!r} -> {new!r}   ({n} sources)")
        for sid, name, old, new in country_changes[:10]:
            print(f"      id={sid:<5} {name[:44]:<44} {old!r} -> {new!r}")
        if len(country_changes) > 10:
            print(f"      ... and {len(country_changes) - 10} more")

        if unresolved:
            print(f"\n! unresolved ({len(unresolved)}) — left untouched, review manually:")
            for sid, name, val in unresolved[:15]:
                print(f"      id={sid:<5} {name[:44]:<44} country={val!r}")

        if apply:
            db.commit()
            print("\nCommitted.")
            print("\nPost-migration country distribution:")
            after = Counter(s.country for s in db.query(JobSource).all())
            for country, n in after.most_common():
                print(f"   {country!r}: {n}")
        else:
            db.rollback()
            print("\nDry run — nothing written. Re-run with --apply to commit.")

        return len(country_changes)
    finally:
        db.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--apply", action="store_true",
        help="Commit the changes (default is a dry run).",
    )
    parser.add_argument(
        "--no-backup", action="store_true",
        help="Skip the database backup taken before --apply.",
    )
    args = parser.parse_args()

    if args.apply and not args.no_backup:
        backup_database()

    changed = migrate(apply=args.apply)
    sys.exit(0)
