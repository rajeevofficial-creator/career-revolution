r"""
Backfill — classify every JobSource as `employer` or `consolidator`.

New and updated sources are classified automatically on save (an ORM listener
in app/models/database.py). This script fills the rows that existed before the
`source_role` column did. Operator overrides are left untouched.

Usage
-----
    venv\Scripts\python.exe scripts\classify_source_roles.py            # dry run
    venv\Scripts\python.exe scripts\classify_source_roles.py --apply    # commit (backs up the DB first)
"""

import argparse
import os
import shutil
import sys
from collections import Counter
from datetime import datetime

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.models.database import SessionLocal, JobSource  # noqa: E402
from app.services.consolidator_resolver import classify_source_role  # noqa: E402


def backup_database() -> str | None:
    db_path = os.path.join(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
        "career_revolution.db",
    )
    if not os.path.exists(db_path):
        print(f"! No database found at {db_path} — skipping backup")
        return None
    dest = f"{db_path}.bak_{datetime.now().strftime('%Y%m%d_%H%M%S')}"
    shutil.copy2(db_path, dest)
    print(f"Backup written: {dest}")
    return dest


def run(apply: bool) -> int:
    db = SessionLocal()
    try:
        sources = db.query(JobSource).all()
        changes, totals, unclassified = [], Counter(), []
        for src in sources:
            if src.source_role_set_by == "operator":
                totals[f"{src.source_role} (operator)"] += 1
                continue
            role, reason = classify_source_role(src.source_type, src.url)
            totals[role or "unclassified"] += 1
            if role is None:
                unclassified.append((src.id, src.name, src.source_type, src.url))
            if (src.source_role, src.source_role_reason) != (role, reason[:300]):
                changes.append((src, role, reason))

        print(f"{len(sources)} sources: " + ", ".join(f"{k}={v}" for k, v in totals.most_common()))
        print(f"{len(changes)} would change\n")
        for src, role, reason in changes[:40]:
            print(f"  #{src.id:<4} {src.source_role or '-':>12} -> {role or 'unclassified':<12} {src.name[:40]:<40} ({reason})")
        if len(changes) > 40:
            print(f"  ... and {len(changes) - 40} more")
        if unclassified:
            print("\nUnclassified (set a source type, or a role via PUT /jobs/sources/{id}/role):")
            for row in unclassified:
                print(f"  #{row[0]} {row[1]} type={row[2]!r} {row[3]}")

        if not apply:
            print("\nDry run — nothing written. Re-run with --apply to commit.")
            return 0
        if not changes:
            print("\nNothing to apply.")
            return 0
        backup_database()
        for src, role, reason in changes:
            src.source_role = role
            src.source_role_reason = reason[:300]
            src.source_role_set_by = "auto"
        db.commit()
        print(f"\nApplied {len(changes)} change(s).")
        return 0
    finally:
        db.close()


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--apply", action="store_true", help="commit changes (default: dry run)")
    sys.exit(run(ap.parse_args().apply))
