"""
ATS identity — which applicant-tracking system a company portal runs, and which
tenant of it.

Production symptom (2026-11-30): ATS detection read the host only, so
careers.ey.com, careers.swissre.com, careers.clariant.com and
jobdetails.nestle.com — all SAP SuccessFactors career sites on the employer's
own domain — were labelled GENERIC. Everything the app knew about
SuccessFactors then had to be re-discovered page by page with `"successfactors"
in page.url` checks, and accounts were matched by company name because nothing
knew the tenant.

An identity is two facts:

* **platform** — successfactors, workday, smartrecruiters, ... or "unknown";
* **tenant** — the employer's own instance on that platform (EY = EYHRISPRD1 on
  SuccessFactors; Lonza = lonza on Workday). An account exists per tenant, so
  the tenant — not the company label, not the host — is the account's identity.

Evidence order: the host (decisive for platform hosts), then the page's own
fingerprints (custom-domain career sites), then outbound apply links. Unknown
stays unknown — never a guess (§5 invariant 2). Data, not logic (§0.1): add a
platform to the tables, not a branch.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field, asdict
from typing import Callable, List, Optional, Tuple
from urllib.parse import urljoin, urlparse

_UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36"}


@dataclass
class AtsIdentity:
    platform: str = "unknown"
    tenant: Optional[str] = None
    site: Optional[str] = None
    host: str = ""
    via: str = "none"                 # "host" | "page" | "link" | "none"
    login_url: Optional[str] = None
    evidence: List[str] = field(default_factory=list)

    @property
    def known(self) -> bool:
        return self.platform != "unknown"

    def label(self) -> str:
        if not self.known:
            return "unknown portal"
        return f"{self.platform}" + (f" (tenant {self.tenant})" if self.tenant else "")

    def to_dict(self) -> dict:
        return asdict(self)


def fetch_page(url: str, timeout: int = 15):
    """(final_url, html) of a public page, or (url, None). The single network
    door for identity and target resolution — sealed in tests (conftest)."""
    try:
        import requests
        r = requests.get(url, headers=_UA, timeout=timeout, allow_redirects=True)
        return (r.url or url), (r.text if r.status_code == 200 else None)
    except Exception:
        return url, None


def _host(url: str) -> str:
    u = url if "://" in (url or "") else "https://" + (url or "")
    h = (urlparse(u).netloc or "").lower().split(":")[0]
    return h


def _path_segment(url: str, i: int) -> Optional[str]:
    segs = [s for s in urlparse(url if "://" in url else "https://" + url).path.split("/") if s]
    return segs[i] if len(segs) > i else None


def _sf_tenant(url: str, html: Optional[str]) -> Optional[str]:
    from app.services.portal_links import sf_company_from
    return sf_company_from(url, html)


def _workday_tenant(url: str, html: Optional[str]) -> Optional[str]:
    return _host(url).split(".")[0] or None


def _workday_site(url: str) -> Optional[str]:
    segs = [s for s in urlparse(url).path.split("/") if s]
    if segs and re.fullmatch(r"[a-z]{2}-[A-Z]{2}", segs[0]):
        segs = segs[1:]
    return segs[0] if segs else None


def _first_label(url: str, html: Optional[str]) -> Optional[str]:
    return _host(url).split(".")[0] or None


#: (host suffix, platform, tenant extractor). Matched by host suffix — never a
#: substring of the whole URL (§5 invariant 18).
HOST_RULES: List[Tuple[str, str, Callable[[str, Optional[str]], Optional[str]]]] = [
    ("successfactors.eu", "successfactors", _sf_tenant),
    ("successfactors.com", "successfactors", _sf_tenant),
    ("sapsf.eu", "successfactors", _sf_tenant),
    ("sapsf.com", "successfactors", _sf_tenant),
    ("myworkdayjobs.com", "workday", _workday_tenant),
    ("myworkdaysite.com", "workday", _workday_tenant),
    ("smartrecruiters.com", "smartrecruiters", lambda u, h: _path_segment(u, 0)),
    ("greenhouse.io", "greenhouse", lambda u, h: _path_segment(u, 0)),
    ("lever.co", "lever", lambda u, h: _path_segment(u, 0)),
    # Softfactors: the first host label is a data centre (emea2); the employer
    # code is the prefix of the job-opening id ("rgum-1ljlco06…" → rgum).
    ("softfactors.com", "softfactors", lambda u, h: ((_path_segment(u, 1) or "").split("-")[0] or None)),
    ("refline.ch", "refline", _first_label),
    ("umantis.com", "umantis", _first_label),
    ("personio.de", "personio", _first_label),
    ("personio.com", "personio", _first_label),
    ("taleo.net", "taleo", _first_label),
    ("icims.com", "icims", _first_label),
    ("jobdesk.ch", "jobdesk", _first_label),
    ("linkedin.com", "linkedin", lambda u, h: None),
]

#: Umantis behind prospective.ch's connector: atsconnector.prospective.ch/umantis/<id>/...
_PATH_RULES = [
    (re.compile(r"atsconnector\.prospective\.ch/umantis/(\d+)", re.I), "umantis"),
]

#: Page fingerprints for career sites on the employer's own domain.
PAGE_RULES: List[Tuple[str, re.Pattern]] = [
    # SAP SuccessFactors Recruiting Marketing (RMK): careers.ey.com, careers.swissre.com ...
    ("successfactors", re.compile(r"rmkcdn\.successfactors|jobs2web|/talentcommunity/apply/|successfactors\.(eu|com)/career", re.I)),
    ("workday", re.compile(r"\.myworkdayjobs\.com|wd\d+\.myworkdaysite", re.I)),
    ("smartrecruiters", re.compile(r"jobs\.smartrecruiters\.com|smartrecruiters\.com/[A-Za-z0-9]+/", re.I)),
    ("greenhouse", re.compile(r"boards\.greenhouse\.io|grnhse_app", re.I)),
    ("lever", re.compile(r"jobs\.lever\.co", re.I)),
    ("personio", re.compile(r"\.jobs\.personio\.(de|com)", re.I)),
    ("softfactors", re.compile(r"softfactors\.com/job-opening", re.I)),
    ("refline", re.compile(r"\.refline\.ch", re.I)),
    ("umantis", re.compile(r"umantis\.com|atsconnector\.prospective\.ch/umantis", re.I)),
]


def _login_url(platform: str, url: str, tenant: Optional[str], html: Optional[str]) -> Optional[str]:
    from app.services.portal_links import account_login_url
    if platform == "successfactors" and tenant:
        host = _host(url)
        if not host.endswith(("successfactors.eu", "successfactors.com")):
            return None  # custom domain: the tenant's career host is learned at sign-in
        return account_login_url(url, f'<input name="company" value="{tenant}">')
    if platform == "workday":
        return account_login_url(url)
    return None


def identify_from_host(url: str, html: Optional[str] = None) -> AtsIdentity:
    if not url:
        return AtsIdentity()
    host = _host(url)
    for pat, platform in _PATH_RULES:
        m = pat.search(url)
        if m:
            return AtsIdentity(platform, m.group(1), None, host, "host", None, [f"path {m.group(0)}"])
    for suffix, platform, tenant_fn in HOST_RULES:
        if host == suffix or host.endswith("." + suffix):
            tenant = None
            try:
                tenant = tenant_fn(url, html)
            except Exception:
                tenant = None
            ident = AtsIdentity(platform, tenant, _workday_site(url) if platform == "workday" else None,
                                host, "host", None, [f"host {host}"])
            ident.login_url = _login_url(platform, url, tenant, html)
            return ident
    return AtsIdentity(host=host)


def identify(url: str, html: Optional[str] = None, fetch: bool = True, timeout: int = 15) -> AtsIdentity:
    """Platform + tenant for `url`. Fetches the page when the host alone does not
    decide it (custom-domain career sites) and `fetch` is True."""
    ident = identify_from_host(url, html)
    if ident.known and (ident.tenant or ident.platform in ("linkedin",)):
        return ident
    if html is None and fetch and url:
        final_url, html = fetch_page(url, timeout)
        if final_url and final_url != url:
            redirected = identify_from_host(final_url, html)
            if redirected.known:
                redirected.evidence.append(f"redirected from {_host(url)}")
                return redirected
    if not html:
        return ident
    if ident.known:  # host decided the platform; the page may supply the tenant
        if not ident.tenant and ident.platform == "successfactors":
            ident.tenant = _sf_tenant(url, html)
            ident.login_url = _login_url(ident.platform, url, ident.tenant, html)
        return ident
    for platform, pat in PAGE_RULES:
        m = pat.search(html)
        if m:
            tenant = _sf_tenant(url, html) if platform == "successfactors" else None
            out = AtsIdentity(platform, tenant, None, _host(url), "page", None, [f"page fingerprint '{m.group(0)}'"])
            out.login_url = _login_url(platform, url, tenant, html)
            return out
    return ident


def external_apply_links(html: str, base_url: str) -> List[str]:
    """Outbound links from a listing page to a KNOWN applicant-tracking system —
    how a consolidator ad points at the employer's real application form."""
    out: List[str] = []
    for href in re.findall(r"""href=["']([^"'#]+)["']""", html or "", flags=re.I):
        absu = urljoin(base_url, href.replace("&amp;", "&"))
        if not absu.lower().startswith("http"):
            continue
        ident = identify_from_host(absu)
        if ident.known and ident.platform != "linkedin" and absu not in out:
            out.append(absu)
    return out
