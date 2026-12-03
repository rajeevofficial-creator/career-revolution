"""
Job Liveness Service — is this posting still accepting applications?

A third of the highest-scoring jobs in a real database were already dead
because `is_live` was set once at insert and never re-checked. Users applied
to closed postings.

Design (measured against 40 real job URLs from this database):

    Tier 0  URL shape          free      is this even a single posting?
    Tier 1  HTTP status        free      404 / 410 / 451          -> 10%
    Tier 2  Redirect analysis  free      bounced to a careers index
    Tier 3  JSON-LD validThrough free    schema.org JobPosting    -> 25%
    Tier 4  Closure phrases    free      EN / DE / FR             -> 22%
    Tier 5  LLM text call      ~$0.0001  ambiguous text pages     (opt-in)
    Tier 6  Vision on screenshot ~$0.002 JS-rendered, no text     (opt-in, 2.5%)

Tiers 0-4 resolved 97.5% of that sample. Vision is deliberately the LAST tier,
not the first: liveness is a fact-extraction question ("does this page contain
a closure marker?"), and text beats a screenshot at that — a closure banner
below the fold is invisible to vision but plain in the HTML. Vision earns its
place for STRUCTURAL questions, which is why source_discovery uses it to judge
whether a page is a job board at all.

Safety (see CLAUDE.md §0.2 and §5 invariant 3): a verdict of DEAD requires
positive evidence. Timeouts, 403s and connection resets are UNKNOWN, never
dead — treating absence of evidence as death would retire a live catalogue
during a network blip.
"""

import asyncio
import json
import logging
import re
from dataclasses import dataclass
from datetime import datetime
from typing import List, Optional
from urllib.parse import urlparse, parse_qs, unquote

import requests

logger = logging.getLogger(__name__)

# ── Verdict ──────────────────────────────────────────────────────────────────

ALIVE = "alive"
DEAD = "dead"
UNKNOWN = "unknown"
NOT_A_POSTING = "not_a_posting"


@dataclass
class LivenessVerdict:
    status: str          # ALIVE | DEAD | UNKNOWN | NOT_A_POSTING
    reason: str          # human-readable, stored in validation_notes
    tier: str            # which tier decided
    http_status: Optional[int] = None

    @property
    def is_definitive_dead(self) -> bool:
        return self.status in (DEAD, NOT_A_POSTING)


# ── Tier 0: URL shape ────────────────────────────────────────────────────────

# Query keys that indicate a search rather than a specific posting.
SEARCH_PARAM_KEYS = {"q", "query", "search", "keywords", "keyword", "term"}

# Path tails that are listing pages, not postings.
INDEX_PATH_TAILS = (
    "/jobs", "/careers", "/career", "/vacancies", "/stellen", "/stellenangebote",
    "/job-search", "/jobsearch", "/search", "/offres", "/emplois", "/opportunities",
    "/career-search", "/site/index", "/index", "/jobs-search", "/stellenmarkt",
    "/karriere", "/offene-stellen",
)

# Domains where /jobs/<slug-without-digits> is a category listing page rather than a posting.
_CATEGORY_SLUG_DOMAINS = (
    "jobscout24.ch",
    "michaelpage.ch",
    "pagepersonnel.ch",
    "stepstone.ch",
    "talent.com",
)

# Path fragments that identify editorial, advice, or category-tree pages rather than a job posting.
_NON_POSTING_PATH_FRAGMENTS = (
    "/insights/",
    "/hiring-advice/",
    "/what-we-do/functional-roles/",
    "/jobseekers/our-training-program",
    "/jobs/s-",
)

# ── Tier 4: closure phrases ──────────────────────────────────────────────────

CLOSURE_PHRASES = [
    # English
    "no longer accepting applications",
    "not currently accepting applications",
    "no longer accepting",
    "the job is no longer available",
    "this job is no longer available",
    "job is no longer available",
    "the position is no longer available",
    "this position is no longer available",
    "position is no longer available",
    "no longer available",
    "not available anymore",
    "no longer open",
    "not posted any longer",
    "position is not posted",
    "internally posted job only",
    "applications are closed",
    "application deadline has passed",
    "position has been filled",
    "this position is closed",
    "the position is closed",
    "position is closed",
    "job is closed",
    "this job has expired",
    "job has expired",
    "ad has expired",
    "job posting has expired",
    "this posting has expired",
    "posting has expired",
    "vacancy is closed",
    "vacancy has closed",
    "this job listing has been removed",
    "the ad you are looking for is not available",
    "page you requested could not be found",
    # German
    "nicht mehr verfügbar",
    "nicht mehr verfuegbar",
    "leider nicht mehr verfügbar",
    "stelle wurde besetzt",
    "stelle ist bereits besetzt",
    "bereits besetzt",
    "nicht mehr ausgeschrieben",
    "bewerbungsfrist abgelaufen",
    "bewerbungsfrist ist abgelaufen",
    "inserat ist abgelaufen",
    "inserat nicht mehr",
    "anzeige ist nicht mehr verfügbar",
    # French
    "n'est plus disponible",
    "n'est plus à pourvoir",
    "n'est plus a pourvoir",
    "plus à pourvoir",
    "plus a pourvoir",
    "cette offre a expiré",
    "offre expirée",
    "offre expiree",
    "candidatures sont closes",
    "n'est plus ouverte",
    "poste est pourvu",
    # Italian
    "non è più disponibile",
    "posizione chiusa",
]

from app.services.http_identity import browser_headers, response_text


class JobLivenessService:
    """Tiered liveness checking. Pure — no DB access; see validate_job()."""

    def __init__(self, timeout: int = 15):
        self.timeout = timeout

    # ── Tier 0 ───────────────────────────────────────────────────────────────

    @staticmethod
    def check_url_shape(url: str) -> Optional[LivenessVerdict]:
        """
        Reject URLs that are search/listing pages rather than a single posting.

        These never look dead — a search page returns 200 forever — so they
        would otherwise sit in the results permanently. Two such rows
        ("alpha.ch/en/jobs?q=Head+of+technology") were scoring 55% in a live
        database.
        """
        if not url or not url.strip():
            return LivenessVerdict(NOT_A_POSTING, "Empty application URL", "T0")

        try:
            p = urlparse(url)
        except Exception:
            return LivenessVerdict(NOT_A_POSTING, "Unparseable URL", "T0")

        host = (p.netloc or "").lower()
        path = (p.path or "").rstrip("/").lower()
        params = {k.lower() for k in parse_qs(p.query or "")}

        looks_like_index = any(path.endswith(t) for t in INDEX_PATH_TAILS)

        if looks_like_index and (params & SEARCH_PARAM_KEYS):
            return LivenessVerdict(
                NOT_A_POSTING,
                "URL is a search query, not a job posting",
                "T0",
            )
        if looks_like_index and not p.query:
            return LivenessVerdict(
                NOT_A_POSTING,
                "URL is a job index page, not a posting",
                "T0",
            )

        # Glassdoor keyword search results pages (e.g. /Job/...-jobs-SRCH_KO0,16.htm)
        if "_srch_" in path or "-jobs-srch" in path:
            return LivenessVerdict(
                NOT_A_POSTING,
                "URL is a Glassdoor search page, not a single posting",
                "T0",
            )

        # Known non-posting editorial, advice, or category hierarchy paths
        from app.services.listing_links import is_editorial_path
        if any(frag in path for frag in _NON_POSTING_PATH_FRAGMENTS) or is_editorial_path(path):
            return LivenessVerdict(
                NOT_A_POSTING,
                "URL is a category or editorial page, not a job posting",
                "T0",
            )

        # Portal category pages (e.g. jobscout24.ch/en/jobs/data%20protection%20officer/)
        # Real postings on these portals carry a numeric ID or /job-detail/ or /job/ path.
        if any(host == d or host.endswith("." + d) for d in _CATEGORY_SLUG_DOMAINS):
            if "/jobs/" in path and "/job-detail/" not in path and not p.query:
                tail = unquote(path.split("/jobs/", 1)[1])
                if tail and not any(ch.isdigit() for ch in tail):
                    return LivenessVerdict(
                        NOT_A_POSTING,
                        "URL is a portal category listing, not a single job posting",
                        "T0",
                    )

        return None

    # ── Tiers 1-4 ────────────────────────────────────────────────────────────

    def check(self, url: str) -> LivenessVerdict:
        """Run tiers 0-4. Returns the first definitive verdict."""
        shape = self.check_url_shape(url)
        if shape:
            return shape

        # Tier API — job-room.ch and jobs.ch state an ad's status in their
        # public APIs. The HTML route cannot see it: the page is an SPA shell
        # that answers 200 for a cancelled/expired ad exactly as for a live one.
        api = self._job_room_verdict(url)
        if api is not None:
            return api
        jch = self._jobs_ch_verdict(url)
        if jch is not None:
            return jch

        try:
            resp = requests.get(
                url, headers=browser_headers(),
                timeout=self.timeout, allow_redirects=True,
            )
        except requests.RequestException as e:
            # Absence of evidence is not evidence of death.
            return LivenessVerdict(
                UNKNOWN, f"Unreachable ({type(e).__name__})", "T1"
            )

        return self.verdict_from_response(
            url, resp.status_code, resp.url or "", response_text(resp)
        )

    def verdict_from_response(
        self, url: str, code: int, final_url: str, html: str
    ) -> LivenessVerdict:
        """
        Tiers 1-4 applied to an ALREADY-FETCHED response.

        Split out of `check()` so posting capture can reach the same verdict
        from the single fetch it already performs. The closure rules must exist
        in exactly one place: if capture re-implemented them, the capture path
        and the liveness sweep would drift and disagree about whether the same
        job is accepting applications.
        """
        # Tier 1 — definitive HTTP semantics
        if code in (404, 410, 451):
            return LivenessVerdict(
                DEAD, f"Posting returned HTTP {code}", "T1", code
            )
        if code in (401, 403, 429) or code >= 500:
            return LivenessVerdict(
                UNKNOWN, f"Inconclusive HTTP {code}", "T1", code
            )

        # Tier 2 — redirected away from the posting to a listing page
        final = (final_url or "").split("?")[0].rstrip("/").lower()
        if final and final != url.split("?")[0].rstrip("/").lower():
            if any(final.endswith(t) for t in INDEX_PATH_TAILS):
                return LivenessVerdict(
                    DEAD, "Redirected to a careers index — posting removed", "T2", code
                )

        html = html or ""

        # Tier 3 — schema.org JobPosting validThrough
        expired = self._jsonld_expired(html)
        if expired:
            return LivenessVerdict(
                DEAD, f"schema.org validThrough passed ({expired})", "T3", code
            )

        # Tier 4 — explicit closure phrase
        phrase = self._closure_phrase(html)
        if phrase:
            return LivenessVerdict(
                DEAD, f'Page states: "{phrase}"', "T4", code
            )

        return LivenessVerdict(ALIVE, f"Reachable, no closure signal (HTTP {code})", "T4", code)

    # ── Helpers ──────────────────────────────────────────────────────────────

    @staticmethod
    def _jsonld_expired(html: str) -> Optional[str]:
        """Return the validThrough value if it is in the past, else None."""
        for m in re.finditer(
            r'<script[^>]+type=["\']application/ld\+json["\'][^>]*>(.*?)</script>',
            html, re.S | re.I,
        ):
            try:
                data = json.loads(m.group(1).strip())
            except Exception:
                continue
            nodes = data if isinstance(data, list) else [data]
            for node in nodes:
                if not isinstance(node, dict):
                    continue
                if "JobPosting" not in str(node.get("@type", "")):
                    continue
                vt = node.get("validThrough")
                if not vt:
                    continue
                try:
                    cleaned = str(vt).replace("Z", "+00:00")
                    dt = datetime.fromisoformat(cleaned)
                    if dt.tzinfo:
                        dt = dt.replace(tzinfo=None)
                    if dt < datetime.utcnow():
                        return str(vt)
                except Exception:
                    continue
        return None

    @staticmethod
    def _closure_phrase(html: str) -> Optional[str]:
        """
        Look for a closure phrase in the page's visible text.

        Script and style blocks are stripped first so a phrase appearing inside
        a JS template (LinkedIn ships several) cannot mark a live job dead.
        """
        text = re.sub(r"<script.*?</script>|<style.*?</style>", " ", html,
                      flags=re.S | re.I)
        text = re.sub(r"<[^>]+>", " ", text).lower()
        text = re.sub(r"\s+", " ", text)
        for phrase in CLOSURE_PHRASES:
            if phrase in text:
                return phrase
        return None

    # ── DB application ───────────────────────────────────────────────────────

    # Consecutive DEAD verdicts required before a job is retired.
    # Set to 1: when a server positively returns 404/410, redirects to index, or
    # explicitly states the job is closed, it is retired immediately.
    # (Inconclusive network errors/timeouts are already safeguarded as UNKNOWN).
    STRIKES_TO_RETIRE = 1

    @staticmethod
    def _job_room_verdict(url: str) -> Optional[LivenessVerdict]:
        """Verdict from the job-room API, or None if `url` is not a job-room ad.

        The source's own status is positive evidence: `CANCELLED`/`ARCHIVED`
        close the job; an unanswered request or an unfamiliar workflow status
        is UNKNOWN and never counts as a strike (§5 invariant 11).
        """
        from app.services import job_room

        if not job_room.ad_id_from_url(url):
            return None
        ad = job_room.fetch_ad(url)
        if ad is None:
            return None
        return JobLivenessService.verdict_from_job_room_ad(ad)

    @staticmethod
    def verdict_from_job_room_ad(ad) -> LivenessVerdict:
        """The closure rule for a job-room ad already fetched. Capture calls this
        with the same response it reads the description from — one fetch, one
        rule (§0.5 rule 4)."""
        if ad.is_open is True:
            return LivenessVerdict(ALIVE, f"job-room status {ad.status}", "TAPI", 200)
        if ad.is_open is False:
            return LivenessVerdict(
                DEAD, f"job-room reports the ad as {ad.status}", "TAPI", 200
            )
        return LivenessVerdict(
            UNKNOWN,
            f"job-room API inconclusive ({ad.error or 'status ' + str(ad.status)})",
            "TAPI",
        )

    @staticmethod
    def _jobs_ch_verdict(url: str) -> Optional[LivenessVerdict]:
        """Verdict from the jobs.ch public API, or None if `url` is not a jobs.ch vacancy detail."""
        from app.services import consolidator_resolver as cr

        if not cr.jobs_ch_id_from_url(url):
            return None
        ad = cr.fetch_jobs_ch_ad(url)
        if ad is None:
            return None
        if ad.is_open is True:
            return LivenessVerdict(ALIVE, ad.status_reason, "TAPI", 200)
        if ad.is_open is False:
            return LivenessVerdict(DEAD, ad.status_reason, "TAPI", ad.http_status or 410)
        return LivenessVerdict(UNKNOWN, ad.status_reason, "TAPI", ad.http_status)

    def apply_verdict(self, db, job, verdict: LivenessVerdict) -> bool:
        """
        Record a verdict against a JobOpportunity. Returns True if the job was
        retired by this call.

        Never deletes: sets is_live=False and keeps the reason, so the decision
        is auditable and reversible.
        """
        now = datetime.utcnow()
        job.liveness_checked_at = now
        job.last_validated_at = now

        if verdict.status == ALIVE:
            job.liveness_failures = 0
            job.is_live = True
            job.validation_notes = None
            db.commit()
            return False

        if verdict.status == UNKNOWN:
            # Do not count an inconclusive check as a strike.
            db.commit()
            return False

        # NOT_A_POSTING is a property of the URL, not a transient condition —
        # no amount of retrying will turn a search page into a job posting.
        if verdict.status == NOT_A_POSTING:
            job.is_live = False
            job.liveness_failures = self.STRIKES_TO_RETIRE
            job.validation_notes = f"[{verdict.tier}] {verdict.reason}"
            job.closed_reason = "not_a_posting"
            job.closed_at = now
            db.commit()
            return True

        # DEAD — definitive positive evidence
        job.liveness_failures = (job.liveness_failures or 0) + 1
        job.validation_notes = f"[{verdict.tier}] {verdict.reason}"
        retired = job.liveness_failures >= self.STRIKES_TO_RETIRE
        if retired:
            job.is_live = False
            job.closed_reason = "liveness_check_failed"
            job.closed_at = now
        db.commit()
        return retired

    def validate_job(self, db, job) -> LivenessVerdict:
        """Check a single job and persist the result."""
        verdict = self.check(job.application_url)
        self.apply_verdict(db, job, verdict)
        return verdict

    # ── Batch ────────────────────────────────────────────────────────────────

    async def check_many(self, urls: List[str], max_concurrent: int = 10
                         ) -> List[LivenessVerdict]:
        """Check many URLs concurrently. Blocking IO runs in the thread pool."""
        sem = asyncio.Semaphore(max_concurrent)
        loop = asyncio.get_event_loop()

        async def one(u):
            async with sem:
                try:
                    return await loop.run_in_executor(None, self.check, u)
                except Exception as e:
                    return LivenessVerdict(UNKNOWN, f"Check failed: {e}", "error")

        return await asyncio.gather(*[one(u) for u in urls])
