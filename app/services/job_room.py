"""
job-room.ch — resolve an ad to its real status and its real application channel.

job-room.ch is the Swiss federal employment service's job board (SECO / RAV,
also published as work.swiss). It held **5,345 of 9,258 live jobs** — 56% of
the catalogue — and every one went to the `generic` apply strategy, which drove
the job-room page itself. That could never work: **a job-room ad is not an
application form.** It is an aggregated listing whose `applyChannel` names
where to apply: another portal, an employer's ATS, an e-mail address, a phone
number or a postal address.

Measured on a random 200 of the live job-room catalogue (2026-11-26):

* **36.5% were no longer open at the source** — `CANCELLED` 64, `ARCHIVED` 9 —
  while sitting live in My Matches. The liveness sweep fetched the page, got
  the Angular shell with HTTP 200, and called them alive. The API says
  otherwise in so many words, which is exactly the positive evidence §5
  invariant 11 requires before closing a job.
* Of the ads still published: **33% resolve to jobs.ch or a known ATS** (proven
  adapters), 33% to jobscout24.ch, 12% to jobup.ch, 20% to employer sites, and
  2% are e-mail or postal only.
* 38% of `formUrl` values have **no scheme** (`www.jobs.ch/de/...`), so a naive
  `urlparse` sees no host at all. :func:`normalise_url` exists for that.

So this module does not "apply on job-room". It answers two questions, once,
for both the apply path and the liveness sweep (§0.5, invariant 12):

1. **Is this ad still open?** — :attr:`JobRoomAd.is_open`
2. **Where does one actually apply?** — :attr:`JobRoomAd.apply_url`, else the
   e-mail / phone / post channel.

Deterministic and model-free: this is reading a public JSON API, not judging
anything.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from typing import Optional
from urllib.parse import urlparse

import requests

logger = logging.getLogger(__name__)

API_URL = "https://www.job-room.ch/jobadservice/api/jobAdvertisements/{id}"

#: Hosts that serve job-room ads. `work.swiss` is the same service.
JOB_ROOM_HOSTS = ("job-room.ch", "work.swiss")

#: An ad id is a UUID in the job-detail path.
_AD_ID = re.compile(
    r"/job-detail/([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})",
    re.IGNORECASE,
)

#: Statuses in which an ad can be applied to.
OPEN_STATUSES = frozenset({"PUBLISHED_PUBLIC", "PUBLISHED_RESTRICTED"})

#: Statuses that are the source saying, in its own words, the ad is over.
#: These are positive evidence — not absence, not a timeout.
CLOSED_STATUSES = frozenset({"CANCELLED", "ARCHIVED", "REJECTED"})

#: Anything else (CREATED, INSPECTING, APPROVED, REFINING, ...) is a pre-
#: publication workflow state. We do not know what it means for a listing we
#: already hold, so it is UNKNOWN rather than guessed in either direction.

_TIMEOUT = 15
from app.services.http_identity import browser_headers, JSON_ACCEPT


def is_job_room_url(url: Optional[str]) -> bool:
    """True for a job-room.ch / work.swiss URL, matched on the host.

    Host matching, not substring: `"job-room.ch" in url` would also fire on a
    tracking parameter that merely mentions it — and does, on every jobup.ch
    link job-room hands out (`utm_source=job-room.ch`).
    """
    host = _host(url)
    return bool(host) and any(host == h or host.endswith("." + h) for h in JOB_ROOM_HOSTS)


def ad_id_from_url(url: Optional[str]) -> Optional[str]:
    if not url or not is_job_room_url(url):
        return None
    m = _AD_ID.search(url)
    return m.group(1).lower() if m else None


def normalise_url(raw: Optional[str]) -> Optional[str]:
    """Make an employer-supplied URL usable, or return None.

    38% of sampled `formUrl` values carried no scheme (`www.jobs.ch/de/...`),
    which `urlparse` reads as a path with no host — so every downstream host
    check failed silently on them.
    """
    if not raw:
        return None
    u = str(raw).strip()
    if not u or u.lower().startswith(("mailto:", "tel:", "javascript:")):
        return None
    if "://" not in u:
        u = "https://" + u.lstrip("/")
    parsed = urlparse(u)
    if parsed.scheme not in ("http", "https") or "." not in (parsed.netloc or ""):
        return None
    return u


def _host(url: Optional[str]) -> str:
    if not url:
        return ""
    u = url if "://" in url else "https://" + url
    host = (urlparse(u).netloc or "").lower()
    return host[4:] if host.startswith("www.") else host


@dataclass
class JobRoomAd:
    """What the job-room API says about one ad."""

    ad_id: str
    status: Optional[str] = None          # API status, verbatim
    apply_url: Optional[str] = None       # normalised formUrl, else externalUrl
    email: Optional[str] = None
    phone: Optional[str] = None
    post_address: Optional[str] = None
    company: Optional[str] = None
    description: Optional[str] = None     # the full posting text (longest language)
    posted_at: Optional["datetime"] = None
    city: Optional[str] = None
    error: Optional[str] = None           # set when the API could not answer
    raw_channel: dict = field(default_factory=dict)

    @property
    def is_open(self) -> Optional[bool]:
        """True / False when the API was definite, None when it was not.

        Three-valued on purpose: an unanswered request is not evidence the ad
        is closed (§5 invariant 11), and a pre-publication status is not
        evidence either way.
        """
        if self.error or not self.status:
            return None
        if self.status in OPEN_STATUSES:
            return True
        if self.status in CLOSED_STATUSES:
            return False
        return None

    @property
    def channel(self) -> str:
        """How to apply: url | email | phone | post | none."""
        if self.apply_url:
            return "url"
        if self.email:
            return "email"
        if self.phone:
            return "phone"
        if self.post_address:
            return "post"
        return "none"


def _post_address(ch: dict) -> Optional[str]:
    raw = ch.get("rawPostAddress")
    if raw:
        return str(raw).strip() or None
    addr = ch.get("postAddress")
    if isinstance(addr, dict):
        parts = [addr.get(k) for k in ("name", "street", "houseNumber", "postalCode", "city")]
        text = " ".join(str(p) for p in parts if p)
        return text or None
    return None


def parse_ad(ad_id: str, payload: dict) -> JobRoomAd:
    """Build a :class:`JobRoomAd` from an API payload. Pure — no network."""
    content = (payload or {}).get("jobContent") or {}
    ch = content.get("applyChannel") or {}
    # Some ads put the destination only in `externalUrl` (26 of 200 sampled).
    apply_url = normalise_url(ch.get("formUrl")) or normalise_url(content.get("externalUrl"))
    company = (content.get("company") or {}).get("name")
    # The per-ad payload carries the full text. Rows captured from job-room's
    # old keyword search held only its highlighted extracts (~200 characters);
    # this is where they get their real body (§0.5: capture at the source).
    from app.services.ingestion_service import _clean_api_description, _parse_api_date
    texts = [_clean_api_description(d.get("description")) for d in (content.get("jobDescriptions") or [])
             if isinstance(d, dict)]
    texts = [t for t in texts if t]
    pub = (payload or {}).get("publication") or {}
    return JobRoomAd(
        description=max(texts, key=len) if texts else None,
        posted_at=_parse_api_date(pub.get("startDate") or (payload or {}).get("createdTime")),
        city=((content.get("location") or {}).get("city") or None),
        ad_id=ad_id,
        status=(payload or {}).get("status"),
        apply_url=apply_url,
        email=(str(ch.get("emailAddress")).strip() or None) if ch.get("emailAddress") else None,
        phone=(str(ch.get("phoneNumber")).strip() or None) if ch.get("phoneNumber") else None,
        post_address=_post_address(ch),
        company=company,
        raw_channel=ch,
    )


def fetch_ad(url_or_id: str, session: Optional[requests.Session] = None) -> Optional[JobRoomAd]:
    """Resolve a job-room URL (or bare ad id) through the public API.

    Returns None when the input is not a job-room ad at all. Network and HTTP
    failures return a :class:`JobRoomAd` with `error` set and `is_open is None`
    — never an exception, and never a guess.
    """
    ad_id = ad_id_from_url(url_or_id) or (
        url_or_id.lower() if _AD_ID.search("/job-detail/" + (url_or_id or "")) else None
    )
    if not ad_id:
        return None
    getter = session.get if session else requests.get
    try:
        r = getter(
            API_URL.format(id=ad_id),
            headers=browser_headers(JSON_ACCEPT),
            timeout=_TIMEOUT,
        )
    except requests.RequestException as e:
        return JobRoomAd(ad_id=ad_id, error=f"unreachable ({type(e).__name__})")
    if r.status_code != 200:
        # A 404 here could be a deleted ad or an API hiccup; we do not know
        # which, so it is not evidence of closure (see REG-3 / LI-LIVE-1).
        return JobRoomAd(ad_id=ad_id, error=f"HTTP {r.status_code}")
    try:
        return parse_ad(ad_id, r.json())
    except ValueError:
        return JobRoomAd(ad_id=ad_id, error="response was not JSON")
