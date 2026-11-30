"""
Grant admin to the instance owner.

Job source management (`/jobs/sources/run`, `/vet`, delete, toggle) mutates
GLOBAL state — JobSource rows have no user_id, so one user's actions affect
every user. Those endpoints are now behind `get_current_admin_user`.

On a single-user instance the owner already had unrestricted access, so
promoting them is access-neutral: it preserves exactly the access they have
today while making the guard meaningful once a second user exists.

Usage
-----
    venv\\Scripts\\python.exe scripts\\promote_owner_to_admin.py            # show status
    venv\\Scripts\\python.exe scripts\\promote_owner_to_admin.py --apply    # promote
    venv\\Scripts\\python.exe scripts\\promote_owner_to_admin.py --revoke ID

To reverse: --revoke <user_id>.
"""

import argparse
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.models.database import SessionLocal, User  # noqa: E402


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true",
                        help="Promote the owner (lowest user id) to admin.")
    parser.add_argument("--revoke", type=int, metavar="USER_ID",
                        help="Remove admin from the given user id.")
    args = parser.parse_args()

    db = SessionLocal()
    try:
        users = db.query(User).order_by(User.id.asc()).all()
        if not users:
            print("No users found.")
            return

        print("Current users:")
        for u in users:
            print(f"   id={u.id:<4} {u.email:<36} is_admin={bool(u.is_admin)}")

        if args.revoke is not None:
            target = db.query(User).filter(User.id == args.revoke).first()
            if not target:
                print(f"\nNo user with id={args.revoke}")
                return
            target.is_admin = False
            db.commit()
            print(f"\nRevoked admin from id={target.id} ({target.email})")
            return

        if not args.apply:
            print("\nDry run — pass --apply to promote the owner account.")
            return

        if any(u.is_admin for u in users):
            print("\nAn admin already exists — nothing to do.")
            return

        owner = users[0]
        owner.is_admin = True
        db.commit()
        print(f"\nPromoted id={owner.id} ({owner.email}) to admin.")
    finally:
        db.close()


if __name__ == "__main__":
    main()
