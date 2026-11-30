import sys
import os
import re

project_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if project_root not in sys.path:
    sys.path.insert(0, project_root)

from app.models.database import SessionLocal, JobSource

db = SessionLocal()
sources = db.query(JobSource).all()

count = 0
for s in sources:
    if not s.name:
        continue
    orig = s.name.strip()
    
    # Extract clean company name
    cleaned = re.split(r"(?:,\s*|\s+)(?:operates as|engages in|together with|manufactures|develops|produces|provides|delivers|is a|was founded|headquartered)", orig, flags=re.IGNORECASE)[0].strip()
    if len(cleaned) > 50:
        cleaned = re.split(r"[\.,]", cleaned)[0].strip()
    if len(cleaned) > 55:
        cleaned = cleaned[:50].rsplit(' ', 1)[0].strip()
    
    cleaned = cleaned.strip('"\',.- ')
    
    if cleaned and cleaned != orig:
        s.name = cleaned
        count += 1

db.commit()
db.close()
print(f"Successfully cleaned {count} company names in database.")
