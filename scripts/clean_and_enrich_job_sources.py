"""
Clean and Enrich Job Sources Script.

Sanitizes existing JobSource records in career_revolution.db:
1. Strips long multi-paragraph corporate descriptions from company names (e.g. Phoenix Mecano AG).
2. Cleans descriptions to concise 1-sentence notes.
3. Resolves root/home URLs (e.g., /home, root domains) to direct career pages or ATS portals.
4. Removes duplicate sources for the same company/country.
"""

import sys
import os
import re
import asyncio
import json
import logging
from urllib.parse import urlparse, urljoin
import requests

# Ensure project root is in sys.path
project_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if project_root not in sys.path:
    sys.path.insert(0, project_root)

from app.models.database import SessionLocal, JobSource
from app.services.source_discovery import SourceDiscoveryService
from app.services.llm_analysis import LLMAnalysisService

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
logger = logging.getLogger("clean_sources")


def clean_company_name(name: str) -> str:
    """Extract a clean, concise company name from potentially long text."""
    if not name:
        return "Unknown Source"
    
    name = name.strip()
    
    # Split on common corporate bio transition verbs/phrases regardless of string length
    split_pattern = r"(?:,\s*|\s+)(?:operates as|engages in|together with|manufactures|develops|produces|provides|delivers|is a|was founded|headquartered)"
    first_part = re.split(split_pattern, name, flags=re.IGNORECASE)[0].strip()
    if 3 < len(first_part) < len(name):
        name = first_part

    # If still > 50 chars, split on first period or comma
    if len(name) > 50:
        first_part = re.split(r"[\.,]", name)[0].strip()
        if 3 < len(first_part) < 55:
            name = first_part

    # Truncate if still long
    if len(name) > 55:
        name = name[:50].rsplit(' ', 1)[0].strip()

    # Remove trailing/leading punctuation
    name = name.strip('"\',.- ')
    return name


def clean_description(desc: str, name: str, sector: str = None) -> str:
    """Ensure description is crisp (1 sentence, max 120 chars)."""
    if not desc or len(desc.strip()) == 0:
        return f"Official career portal for {name}."
    
    desc = desc.strip()
    if desc.startswith("Imported from stock profile"):
        return f"Company career portal. Sector: {sector or 'General'}"
        
    if len(desc) > 120:
        sentence = desc.split('.')[0].strip()
        if len(sentence) > 10 and len(sentence) <= 120:
            return sentence + "."
        return desc[:117] + "..."
    return desc


def test_url_active(url: str) -> bool:
    """Check if URL resolves with HTTP 200/301/302."""
    if not url or not url.startswith("http"):
        return False
    try:
        r = requests.head(url, timeout=5, allow_redirects=True, headers={
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"
        })
        return r.status_code < 400
    except Exception:
        try:
            r = requests.get(url, timeout=5, allow_redirects=True, headers={
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"
            })
            return r.status_code < 400
        except Exception:
            return False


def probe_career_url(base_url: str) -> str | None:
    """Try common career sub-paths on a base URL."""
    if not base_url or not base_url.startswith("http"):
        return None
        
    p = urlparse(base_url)
    root = f"{p.scheme}://{p.netloc}"
    
    candidates = [
        f"{root}/en/careers",
        f"{root}/careers",
        f"{root}/karriere",
        f"{root}/de/karriere",
        f"{root}/jobs",
        f"{root}/en/jobs",
        f"https://careers.{p.netloc.replace('www.', '')}",
    ]
    
    for cand in candidates:
        if cand != base_url and test_url_active(cand):
            return cand
    return None


async def main():
    db = SessionLocal()
    llm_service = LLMAnalysisService()
    discovery = SourceDiscoveryService(llm_service)
    
    sources = db.query(JobSource).filter(JobSource.country == 'Switzerland').all()
    logger.info(f"Loaded {len(sources)} Swiss job sources from database.")
    
    cleaned_count = 0
    url_fixed_count = 0
    deactivated_count = 0
    
    for src in sources:
        # 1. Clean Name
        original_name = src.name
        cleaned_name = clean_company_name(src.name)
        if cleaned_name != original_name:
            src.name = cleaned_name
            cleaned_count += 1
            logger.info(f"Cleaned Name [ID {src.id}]: '{original_name[:30]}...' -> '{cleaned_name}'")
            
        # 2. Clean Description
        src.description = clean_description(src.description, src.name, src.sector)
        
        # 3. Fix Homepage URLs to Direct Careers URLs
        if src.url:
            url_lower = src.url.lower()
            is_generic_home = '/home' in url_lower or '/index' in url_lower or url_lower.count('/') <= 3
            if is_generic_home and src.source_type == 'company_career_page':
                probed = probe_career_url(src.url)
                if probed:
                    logger.info(f"Upgraded URL [ID {src.id} {src.name}]: '{src.url}' -> '{probed}'")
                    src.url = probed
                    src.maturity_level = 'qualified'
                    src.is_active = True
                    url_fixed_count += 1
                else:
                    # Ask LLM for exact career URL
                    llm_url = await discovery.discover_career_url_by_name(src.name, "Switzerland")
                    if llm_url:
                        logger.info(f"LLM Discovered URL [ID {src.id} {src.name}]: '{src.url}' -> '{llm_url}'")
                        src.url = llm_url
                        src.maturity_level = 'qualified'
                        src.is_active = True
                        url_fixed_count += 1

    db.commit()
    
    # 4. Deduplicate by Cleaned Name + Source Type
    logger.info("Running Deduplication...")
    all_sources = db.query(JobSource).filter(JobSource.is_active == True).all()
    seen = {}
    dupes_removed = 0
    
    for src in all_sources:
        key = (src.name.lower().strip()[:40], src.source_type)
        if key in seen:
            keeper = seen[key]
            # Deactivate duplicate with lower quality score or less specific URL
            if len(src.url or '') > len(keeper.url or ''):
                keeper.is_active = False
                seen[key] = src
            else:
                src.is_active = False
            dupes_removed += 1
        else:
            seen[key] = src
            
    db.commit()
    db.close()
    
    logger.info(f"Cleanup finished! Names cleaned: {cleaned_count}, URLs upgraded: {url_fixed_count}, Dupes removed: {dupes_removed}")


if __name__ == "__main__":
    asyncio.run(main())
