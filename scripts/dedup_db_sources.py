import sys
import os
from urllib.parse import urlparse

project_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if project_root not in sys.path:
    sys.path.insert(0, project_root)

from app.models.database import SessionLocal, JobSource

db = SessionLocal()
sources = db.query(JobSource).filter(JobSource.country == 'Switzerland', JobSource.is_active == True).order_by(JobSource.id.asc()).all()

seen_urls = {}
deactivated_count = 0

for s in sources:
    if not s.url:
        continue
    p = urlparse(s.url.lower().strip())
    clean_url_key = f"{p.scheme}://{p.netloc}{p.path.rstrip('/')}"
    
    if clean_url_key in seen_urls:
        s.is_active = False
        deactivated_count += 1
        print(f"Deactivating duplicate ID {s.id} ({s.name}) -> keeping ID {seen_urls[clean_url_key]}")
    else:
        seen_urls[clean_url_key] = s.id

db.commit()
db.close()
print(f"Deduplication complete! Deactivated {deactivated_count} duplicate URL sources.")
