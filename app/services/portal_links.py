"""
Portal links — the URL a user opens to sign in to an account the agent created.

Production symptom (2026-11-29): "Portal Accounts Created" linked EY to
`https://career5.successfactors.eu`, which returns HTTP 404, and Novartis to
`https://novartis.wd3.myworkdayjobs.com`, which returns 406. Account recording
kept only `scheme://host`. That is not an address on either platform:

* **SAP SuccessFactors** serves many employers from one host. The employer is
  the `company=` tenant id (EY = `EYHRISPRD1`), and without it there is no page.
* **Workday** needs the site path (`/en-US/Novartis_Careers`).

The bare host was also used as the identity of an account, so EY and
Endress+Hauser (both `career5.successfactors.eu`) looked like the same account —
a new EY password would have overwritten Endress+Hauser's.
"""

from __future__ import annotations

import re
from typing import Optional
from urllib.parse import parse_qs, urlparse

#: Candidate sign-in / profile page of an SF tenant (verified for EYHRISPRD1:
#: 200, "Career Opportunities: Sign In").
_SF_LOGIN = "https://{host}/career?company={company}&career_ns=job_listing_summary&navBarLevel=MY_PROFILE"

_SF_COMPANY_PATTERNS = (
    re.compile(r"[?&]company=([A-Za-z0-9_]+)"),
    re.compile(r"""CompanyId["']?\s*[:=]\s*["']([A-Za-z0-9_]+)["']""", re.IGNORECASE),
    re.compile(r"""name=["']company["'][^>]*value=["']([A-Za-z0-9_]+)["']""", re.IGNORECASE),
)


def _host(url: str) -> str:
    u = url if "://" in (url or "") else "https://" + (url or "")
    return (urlparse(u).netloc or "").lower()


def is_successfactors(url: str) -> bool:
    h = _host(url)
    return h.endswith(".successfactors.eu") or h.endswith(".successfactors.com")


def is_workday(url: str) -> bool:
    return _host(url).endswith(".myworkdayjobs.com")


def sf_company_from(*texts: Optional[str]) -> Optional[str]:
    """The SuccessFactors tenant id found in a URL or page HTML, if any."""
    for t in texts:
        if not t:
            continue
        for pat in _SF_COMPANY_PATTERNS:
            m = pat.search(t)
            if m:
                return m.group(1)
    return None


def workday_site_url(url: str) -> Optional[str]:
    """'https://x.wd3.myworkdayjobs.com/en-US/Site/job/...' -> 'https://x.wd3.myworkdayjobs.com/en-US/Site'."""
    p = urlparse(url)
    segs = [s for s in p.path.split("/") if s]
    if not segs:
        return None
    if re.fullmatch(r"[a-z]{2}-[A-Z]{2}", segs[0]):
        return f"https://{p.netloc}/{segs[0]}/{segs[1]}" if len(segs) > 1 else None
    return f"https://{p.netloc}/{segs[0]}"


def account_login_url(page_url: str, page_html: Optional[str] = None,
                      job_url: Optional[str] = None, job_html: Optional[str] = None) -> str:
    """
    The best sign-in URL for an account created on `page_url`.

    Never a bare host on a multi-tenant platform. If the tenant cannot be
    determined, the page the account was created on is returned — it at least
    belongs to the right employer, which a bare host does not.
    """
    if is_successfactors(page_url):
        company = sf_company_from(page_url, page_html, job_url, job_html)
        if company:
            return _SF_LOGIN.format(host=_host(page_url), company=company)
        return page_url
    if is_workday(page_url):
        return workday_site_url(page_url) or workday_site_url(job_url or "") or page_url
    return page_url


_COMPANY_STOP = {"careers", "career", "jobs", "job", "switzerland", "schweiz", "suisse", "ag", "sa", "gmbh",
                 "ltd", "inc", "corp", "group", "gruppe", "co", "the", "portal", "karriere", "international",
                 "holding", "and", "amp"}


def company_core(name: Optional[str]) -> str:
    """'EY Switzerland Jobs (career5.successfactors.eu)' -> 'ey'; 'CH12 Lonza AG' -> 'lonza'.

    Short names are names: dropping words under 3 letters reduced "EY" to
    nothing, so EY never matched its own saved account and the agent tried to
    register again."""
    n = re.sub(r"\(.*?\)", " ", (name or "").lower())
    n = n.replace("&amp;", "&")
    toks = [t for t in re.split(r"[^a-z0-9äöüéèàç+]+", n)
            if t and t not in _COMPANY_STOP and not re.fullmatch(r"ch\d*", t)]
    return " ".join(toks[:3])


def same_company(a: Optional[str], b: Optional[str]) -> bool:
    """Whole-token comparison of two company labels; short names must match exactly as tokens."""
    ca, cb = company_core(a).split(), company_core(b).split()
    if not ca or not cb:
        return False
    first_a, first_b = ca[0], cb[0]
    return first_a == first_b or (len(first_a) >= 4 and first_a in cb) or (len(first_b) >= 4 and first_b in ca)


def is_bare_host(url: Optional[str]) -> bool:
    if not url:
        return True
    p = urlparse(url if "://" in url else "https://" + url)
    return p.path in ("", "/") and not p.query
