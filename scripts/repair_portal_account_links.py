r"""
Repair "Portal Accounts Created" links that point at a bare host.

Account recording used to keep only scheme://host, which is a 404 on SAP
SuccessFactors (one host serves many employers; the tenant is `company=`) and a
406 on Workday (the site path is required). See app/services/portal_links.py.

For each account whose URL is a bare host, this finds the employer's tenant from
the linked application's own job page, builds the sign-in URL, and only proposes
it after verifying it answers HTTP 200 on the right page. Nothing unverified is
written.

Usage
-----
    venv\Scripts\python.exe scripts\repair_portal_account_links.py            # dry run
    venv\Scripts\python.exe scripts\repair_portal_account_links.py --apply    # commit (backs up the DB first)
"""

import argparse
import os
import shutil
import sys
from datetime import datetime

import requests

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.models.database import SessionLocal, AutoApplyAccount, JobApplication  # noqa: E402
from app.services.portal_links import (  # noqa: E402
    account_login_url, is_bare_host, is_successfactors, is_workday, sf_company_from, workday_site_url,
)

UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/124 Safari/537.36"}


def _get(url):
    try:
        r = requests.get(url, headers=UA, timeout=20, allow_redirects=True)
        return r.status_code, r.text
    except Exception as e:
        return None, str(e)


def propose(acct, job_url):
    """(new_url, evidence) or (None, reason)."""
    if is_successfactors(acct.platform_url):
        if not job_url:
            return None, "no linked job URL to read the tenant from"
        st, html = _get(job_url)
        company = sf_company_from(job_url, html if st == 200 else None)
        if not company:
            return None, f"tenant id not found on the job page (HTTP {st})"
        url = account_login_url(acct.platform_url, job_url=f"?company={company}")
        st2, body = _get(url)
        if st2 == 200 and "Career Opportunities" in body:
            return url, f"tenant {company}; sign-in page answers 200"
        return None, f"tenant {company} found but sign-in URL answered {st2}"
    if is_workday(acct.platform_url):
        url = workday_site_url(job_url or "")
        if not url or not is_workday(url):
            return None, "linked job URL is not a Workday site URL"
        st, _ = _get(url)
        return (url, "Workday site answers 200") if st == 200 else (None, f"site URL answered {st}")
    return None, "not a multi-tenant platform; left as is"


def run(apply: bool) -> int:
    db = SessionLocal()
    try:
        changes = []
        for acct in db.query(AutoApplyAccount).order_by(AutoApplyAccount.id).all():
            if not is_bare_host(acct.platform_url):
                continue
            app = db.query(JobApplication).filter(JobApplication.id == acct.application_id).first()
            job_url = (app.application_url if app else None) or (
                app.job_opportunity.application_url if app and app.job_opportunity else None)
            new, why = propose(acct, job_url)
            mark = "->" if new else "!!"
            print(f"#{acct.id:<3} {acct.platform_name[:45]:<45} {mark} {new or why}")
            if new:
                print(f"      ({why})")
                changes.append((acct, new))
        if not apply:
            print(f"\n{len(changes)} verified repair(s). Dry run — nothing written. Re-run with --apply.")
            return 0
        if not changes:
            print("\nNothing to apply.")
            return 0
        db_path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "career_revolution.db")
        dest = f"{db_path}.bak_{datetime.now():%Y%m%d_%H%M%S}"
        shutil.copy2(db_path, dest)
        print(f"Backup written: {dest}")
        for acct, new in changes:
            acct.platform_url = new
        db.commit()
        print(f"Applied {len(changes)} repair(s).")
        return 0
    finally:
        db.close()


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--apply", action="store_true")
    sys.exit(run(ap.parse_args().apply))
