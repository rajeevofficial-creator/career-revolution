"""
Consolidator / Aggregator Source Classification & Destination Resolver.

Architectural Rule (§0.5 & §5 Invariant 6/18):
----------------------------------------------
A job source is either:
  1. **Direct Employer ATS (`company_career_page`)**: The URL is the employer's own
     career portal (Workday, SAP SuccessFactors, SmartRecruiters, Greenhouse, Lever,
     Refline, Softfactors, etc.) where applications and candidate logins live.
  2. **Consolidator / Job Board (`standard_portal`, `global_with_local`,
     `government_portal`, `job_board`, `boutique_recruiter`)**: An aggregator or
     listing board (`job-room.ch`, `jobs.ch`, `jobup.ch`, `wearedevelopers.com`,
     `jobscout24.ch`, etc.).

Consolidators are **listing directories, NOT application forms**. Driving an
auto-apply browser inside a consolidator's shell (or creating candidate portal
accounts on `auth.jobs.ch` / `job-room.ch`) is an architectural error:
  - When a consolidator ad expires, its HTML shell often still returns HTTP 200
    with "similar jobs" or "optimise your CV", causing the browser agent to loop.
  - When a consolidator ad is open, its API or redirect button points to the
    employer's actual ATS URL (`application_url` / `external_url` / `formUrl`).

This module provides:
  1. Source-level classification (`is_consolidator_source`, `is_consolidator_url`).
  2. API-level liveness & destination resolution for `jobs.ch` (`fetch_jobs_ch_ad`)
     and `jobup.ch` (`fetch_jobup_ad`), complementing `app/services/job_room.py`.
  3. Unified pre-apply resolution (`resolve_consolidator_destination`) so
     `AutoApplyAgent.run_automation`, `JobLivenessService.check`, and
     `PostingCaptureService` resolve any consolidator URL to its real destination
     ATS URL (or retire it if HTTP 404/410) **before** launching a browser or
     spending a single LLM token.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from typing import Optional, Tuple
from urllib.parse import urlparse

import requests

from app.services import job_room

logger = logging.getLogger(__name__)

_TIMEOUT = 12
_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
)

#: `JobSource.source_type` values that are consolidators / job boards rather than
#: a single employer's own career portal.
CONSOLIDATOR_SOURCE_TYPES = frozenset({
    "standard_portal",
    "global_with_local",
    "job_board",
    "boutique_recruiter",
})

#: Known consolidator hosts (matched by registered host, never substring).
CONSOLIDATOR_HOSTS = (
    "job-room.ch",
    "work.swiss",
    "jobs.ch",
    "jobup.ch",
    "jobscout24.ch",
    "wearedevelopers.com",
    "stepstone.ch",
    "glassdoor.ch",
    "xing.com",
    "indeed.com",
    "indeed.ch",
    "monster.ch",
    "jobwinner.ch",
    "myjob.ch",
    "ostjob.ch",
    "job-point.ch",
    "jobs.nzz.ch",
    "alpha.ch",
    "ictjobs.ch",
    "itjobs.ch",
    "swissdevjobs.ch",
    "germantechjobs.de",
)

#: Known multi-tenant ATS hosts where multiple unrelated employers share the same
#: domain (`career2.successfactors.eu`, `career5.successfactors.eu`, etc.).
#: On these hosts, a stored `AutoApplyAccount` MUST match the company name (or
#: full tenant path), NEVER the bare hostname alone!
SHARED_TENANT_ATS_HOSTS = (
    "successfactors.eu",
    "successfactors.com",
    "softfactors.com",
    "refline.ch",
    "prospective.ch",
    "jobdesk.ch",
    "umantis.com",
    "smartrecruiters.com",
    "greenhouse.io",
    "lever.co",
    "workable.com",
    "personio.de",
    "personio.com",
)

#: jobs.ch serves the same ad under a path per site language. Only the English
#: one was recognised, so a German link handed over by job-room
#: (/de/stellenangebote/detail/<id>) was never resolved and the Stämpfli
#: application stopped as "unresolved" (2026-11-30). Data, not branches (§0.1).
_JOBS_CH_DETAIL_SEGMENTS = ("vacancies", "stellenangebote", "offres-emplois", "offerte-lavoro")
_JOBS_CH_ID_RE = re.compile(
    r"/(?:" + "|".join(_JOBS_CH_DETAIL_SEGMENTS) + r")/detail/"
    r"([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})",
    re.IGNORECASE,
)
_JOBS_CH_API_URL = "https://www.jobs.ch/api/v1/public/search/job/{id}"

_JOBUP_ID_RE = re.compile(
    r"/jobs/detail/([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}|\d+)",
    re.IGNORECASE,
)
_JOBUP_API_URL = "https://www.jobup.ch/api/v1/public/search/job/{id}"


def _host(url: Optional[str]) -> str:
    if not url:
        return ""
    u = url if "://" in url else "https://" + url
    h = (urlparse(u).netloc or "").lower().split(":")[0]
    return h[4:] if h.startswith("www.") else h


def is_consolidator_url(url: Optional[str]) -> bool:
    """True when `url` is hosted on a job-board consolidator rather than an employer ATS."""
    h = _host(url)
    return bool(h) and any(h == d or h.endswith("." + d) for d in CONSOLIDATOR_HOSTS)


def is_consolidator_source(source_type: Optional[str], url: Optional[str] = None) -> bool:
    """True when a source with this type/url classifies as a consolidator."""
    return classify_source_role(source_type, url)[0] == ROLE_CONSOLIDATOR


def source_is_consolidator(source) -> bool:
    """Read the STORED role of a `JobSource`; classify only if it was never set."""
    role = getattr(source, "source_role", None)
    if role:
        return role == ROLE_CONSOLIDATOR
    return is_consolidator_source(getattr(source, "source_type", None), getattr(source, "url", None))


def is_shared_tenant_ats_host(url_or_host: Optional[str]) -> bool:
    """
    True when the host is a shared multi-employer ATS domain (e.g.
    `career5.successfactors.eu`) where an account for Company A does NOT exist
    on Company B's tenant.
    """
    h = _host(url_or_host)
    return bool(h) and any(h == d or h.endswith("." + d) for d in SHARED_TENANT_ATS_HOSTS)


#: Source role labels stored on `JobSource.source_role`.
ROLE_EMPLOYER = "employer"
ROLE_CONSOLIDATOR = "consolidator"
SOURCE_ROLES = (ROLE_EMPLOYER, ROLE_CONSOLIDATOR)

#: Hosts that are aggregators for SOURCE classification only. Kept out of
#: CONSOLIDATOR_HOSTS on purpose: LinkedIn Easy Apply is a native apply flow, so
#: the apply path must not treat a linkedin.com job URL as a redirect shell.
_CLASSIFY_ONLY_BOARD_HOSTS = ("linkedin.com",)


def classify_source_role(
    source_type: Optional[str], url: Optional[str]
) -> Tuple[Optional[str], str]:
    """
    THE classifier for whether a `JobSource` is an employer's own board or a
    consolidator that lists other employers' jobs. Returns `(role, reason)`.

    Evidence order: the registered host first (a host is a fact; a type label
    was typed by whoever registered the source), then the declared type.
    `government_portal` is deliberately not decisive: it covers both job-room
    (a national consolidator) and the Federal Administration / ETH (employers
    publishing their own vacancies), so it falls through to host evidence and
    then to "employer". Unknown stays `None` — never a guess (§5 invariant 2).
    """
    h = _host(url)
    if h and any(h == d or h.endswith("." + d) for d in CONSOLIDATOR_HOSTS + _CLASSIFY_ONLY_BOARD_HOSTS):
        return ROLE_CONSOLIDATOR, f"host {h} is a known job board"
    t = (source_type or "").strip().lower()
    if t in CONSOLIDATOR_SOURCE_TYPES:
        return ROLE_CONSOLIDATOR, f"registered as {t} (lists other employers' jobs)"
    if t == "company_career_page":
        return ROLE_EMPLOYER, "registered as the employer's own career page"
    if t == "government_portal":
        return ROLE_EMPLOYER, "public body publishing its own vacancies (host is not a known job board)"
    if is_shared_tenant_ats_host(url):
        return ROLE_EMPLOYER, f"host {h} is an employer ATS"
    return None, f"unclassified: type {t or 'missing'!r} and host {h or 'missing'!r} give no evidence"


def jobs_ch_id_from_url(url: Optional[str]) -> Optional[str]:
    if not url:
        return None
    h = _host(url)
    if h != "jobs.ch" and not h.endswith(".jobs.ch"):
        return None
    m = _JOBS_CH_ID_RE.search(url)
    return m.group(1).lower() if m else None


def jobup_id_from_url(url: Optional[str]) -> Optional[str]:
    if not url:
        return None
    h = _host(url)
    if h != "jobup.ch" and not h.endswith(".jobup.ch"):
        return None
    m = _JOBUP_ID_RE.search(url)
    return m.group(1).lower() if m else None


@dataclass
class ConsolidatorAd:
    """Unified resolution of a consolidator ad (jobs.ch, jobup.ch, job-room.ch)."""

    platform: str                         # "jobs.ch" | "jobup.ch" | "job-room.ch"
    ad_id: str
    is_open: Optional[bool] = None        # True = open, False = closed (404/410/CANCELLED), None = inconclusive
    status_reason: str = ""
    apply_url: Optional[str] = None       # External employer ATS URL if available
    application_method: str = ""          # "application_url" | "form" | "email" | "phone" | "post" | "none"
    email: Optional[str] = None
    company: Optional[str] = None
    title: Optional[str] = None
    description: Optional[str] = None
    http_status: Optional[int] = None


def fetch_jobs_ch_ad(url_or_id: str, session: Optional[requests.Session] = None) -> Optional[ConsolidatorAd]:
    """
    Query `https://www.jobs.ch/api/v1/public/search/job/{id}`.
    - HTTP 404 / 410 -> `is_open = False` (definitively expired/withdrawn on jobs.ch).
    - HTTP 200 -> extracts `application_url` / `external_url` (the employer's real ATS),
      `application_method`, `company`, and full HTML description.
    """
    ad_id = jobs_ch_id_from_url(url_or_id)
    if not ad_id and url_or_id and _JOBS_CH_ID_RE.search("/vacancies/detail/" + url_or_id):
        ad_id = url_or_id.lower()
    if not ad_id:
        return None

    getter = session.get if session else requests.get
    try:
        r = getter(
            _JOBS_CH_API_URL.format(id=ad_id),
            headers={"User-Agent": _UA, "Accept": "application/json"},
            timeout=_TIMEOUT,
        )
    except requests.RequestException as e:
        return ConsolidatorAd(
            platform="jobs.ch",
            ad_id=ad_id,
            is_open=None,
            status_reason=f"jobs.ch API unreachable ({type(e).__name__})",
        )

    if r.status_code in (404, 410):
        return ConsolidatorAd(
            platform="jobs.ch",
            ad_id=ad_id,
            is_open=False,
            status_reason=f"jobs.ch API returned HTTP {r.status_code} (vacancy expired/removed)",
            http_status=r.status_code,
        )

    if r.status_code != 200:
        return ConsolidatorAd(
            platform="jobs.ch",
            ad_id=ad_id,
            is_open=None,
            status_reason=f"jobs.ch API returned HTTP {r.status_code}",
            http_status=r.status_code,
        )

    try:
        data = r.json() or {}
    except ValueError:
        return ConsolidatorAd(
            platform="jobs.ch",
            ad_id=ad_id,
            is_open=None,
            status_reason="jobs.ch API response was not JSON",
            http_status=r.status_code,
        )

    ext_url = (
        job_room.normalise_url(data.get("application_url"))
        or job_room.normalise_url(data.get("external_url"))
        or job_room.normalise_url(data.get("direct_application_link"))
    )
    # Never treat a self-link back to jobs.ch as an external ATS URL
    if ext_url and _host(ext_url).endswith("jobs.ch"):
        ext_url = None

    method = str(data.get("application_method") or ("application_url" if ext_url else "form")).strip()
    co_obj = data.get("company")
    company = co_obj.get("name") if isinstance(co_obj, dict) else (str(co_obj) if co_obj else None)
    desc = data.get("template_text") or data.get("text") or data.get("description") or None

    return ConsolidatorAd(
        platform="jobs.ch",
        ad_id=ad_id,
        is_open=True,
        status_reason="jobs.ch API HTTP 200 (published)",
        apply_url=ext_url,
        application_method="url" if ext_url else method,
        company=company,
        title=data.get("title"),
        description=desc,
        http_status=200,
    )
