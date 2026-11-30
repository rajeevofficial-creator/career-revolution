"""Reset password for rajeev.sharma@mail.ch."""
import sys
import os

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.models.database import SessionLocal, User
from app.services.auth import get_password_hash, verify_password

def reset(email: str = "rajeev.sharma@mail.ch", new_password: str = "Password123!"):
    db = SessionLocal()
    try:
        user = db.query(User).filter(User.email == email).first()
        if not user:
            print(f"User {email} not found in database.")
            return
        
        user.password_hash = get_password_hash(new_password)
        db.commit()
        print(f"Successfully updated password for {email} to: {new_password}")
    finally:
        db.close()

if __name__ == "__main__":
    pwd = sys.argv[1] if len(sys.argv) > 1 else "Password123!"
    reset(new_password=pwd)
