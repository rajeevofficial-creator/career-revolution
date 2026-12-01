r"""
Backfill: encrypt portal account passwords that were stored in plaintext.

`auto_apply_accounts.password` is now an `EncryptedText` column
(app/utils/security.py): written encrypted, read back as plaintext. Rows written
before that change are still plaintext on disk; this re-saves them so every
password is encrypted at rest. Nothing is printed except counts and row ids.

Usage
-----
    venv\Scripts\python.exe scripts\encrypt_portal_passwords.py            # dry run
    venv\Scripts\python.exe scripts\encrypt_portal_passwords.py --apply    # commit (backs up the DB first)
"""

import argparse
import os
import shutil
import sqlite3
import sys
from datetime import datetime

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from dotenv import load_dotenv  # noqa: E402
load_dotenv(os.path.join(ROOT, ".env"))

from sqlalchemy.orm.attributes import flag_modified  # noqa: E402
from app.models.database import SessionLocal, AutoApplyAccount  # noqa: E402
from app.utils.security import is_encrypted_at_rest  # noqa: E402

DB_PATH = os.path.join(ROOT, "career_revolution.db")


def plaintext_ids() -> list:
    con = sqlite3.connect(DB_PATH)
    try:
        return [i for i, raw in con.execute("select id, password from auto_apply_accounts")
                if raw and not is_encrypted_at_rest(raw)]
    finally:
        con.close()


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--apply", action="store_true", help="commit (a timestamped DB backup is taken first)")
    args = ap.parse_args()
    ids = plaintext_ids()
    print(f"{len(ids)} portal account password(s) stored in plaintext: {ids}")
    if not ids or not args.apply:
        if ids:
            print("Dry run — nothing written. Re-run with --apply to encrypt them.")
        return
    backup = f"{DB_PATH}.bak_{datetime.now():%Y%m%d_%H%M%S}"
    shutil.copy2(DB_PATH, backup)
    print(f"Backup written: {backup}")
    db = SessionLocal()
    for acct in db.query(AutoApplyAccount).filter(AutoApplyAccount.id.in_(ids)).all():
        flag_modified(acct, "password")   # re-write: the column type encrypts on the way in
    db.commit()
    left = plaintext_ids()
    print(f"Encrypted {len(ids) - len(left)} password(s); {len(left)} left in plaintext.")


if __name__ == "__main__":
    main()
