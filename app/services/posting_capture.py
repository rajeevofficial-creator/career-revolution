"""
Posting Capture — record what a job posting actually says, in one fetch.

Stage 1 of the finder pipeline used to store a *search snippet* in the
`description` column: `ingest_jobs` did `description=candidate.snippet`, and
`SearchResult` had no field capable of carrying a real posting body at all.
The measured consequence, on a real database of 1,528 jobs:

    93%  had under 200 characters of "description"
    96%  had no posted_at
    avg alignment score  64.0 for the 8% with real text, 12.1 for the rest

So the score was tracking whether we had bothered to fetch the posting, not
whether the job fitted anyone. Capturing the posting is not an enrichment
afterthought — it is the point of the fetch. If we are going to the source, we
record what is published there: the body text, the real publication date, and
whether it is still accepting applications.

Why one service rather than three
---------------------------------
`job_enrichment` and `job_liveness` each performed their own `requests.get()`
of the same URL, in separate sweeps, and each parsed the same
`<script type="application/ld+json">` block — enrichment for `datePosted`,
liveness for `validThrough`. Two fetches, two sweeps, neither at capture time.

This service performs the single fetch and delegates every parsing decision
back to those modules:

    liveness.check_url_shape()          is this even one posting?
    liveness.verdict_from_response()    tiers 1-4 closure rules
    enrichment._from_jsonld()           description, employer, location, date
    enrichment._readable_text()         body-text fallback

Nothing is re-implemented here. That matters more than the saved round trip:
if capture carried its own copy of the closure rules, the capture path and the
liveness sweep would eventually disagree about whether the same job is open.

Date confidence
---------------
`posted_at` is only ever set from a real source signal — schema.org
`datePosted`, or a publication date handed to us by a portal/ATS API. When the
source is silent we leave it None and let the caller fall back to
`first_seen_at`, recording that the age is `estimated` rather than `exact`.
A crawl time is a *conservative* stand-in: it can make a posting look younger
than it is (everything looks new on a source's first crawl) but never older.
Presenting that as a real posting date would be a lie the UI cannot detect.
"""

import asyncio
import logging
from dataclasses import dataclass
from datetime import datetime
from typing import Dict, List, Optional

import requests

from app.services.job_enrichment import JobEnrichmentService, MAX_DESCRIPTION_CHARS
from app.services.job_liveness import (
    ALIVE,
    DEAD,
    NOT_A_POSTING,
    UNKNOWN,
    JobLivenessService,
    LivenessVerdict,
)

logger = logging.getLogger(__name__)

from app.services.http_identity import browser_headers

# Confidence in a posting's age.
DATE_EXACT = "exact"          # the source told us when it was published
DATE_ESTIMATED = "estimated"  # we only know when we first saw it


@dataclass
class CapturedPosting:
    """Everything one fetch of a posting page can tell us."""

    url: str
    description: Optional[str] = None
    company: Optional[str] = None
    location: Optional[str] = None
    posted_at: Optional[datetime] = None
    accepting: str = UNKNOWN
    accepting_reason: str = ""
    tier: str = ""
    http_status: Optional[int] = None
    content_source: str = "none"   # jsonld | text | none
    fetched: bool = False          # did we actually reach the page?

    @property
    def has_description(self) -> bool:
        return bool(self.description and len(self.description) > 120)

    @property
    def date_confidence(self) -> str:
        return DATE_EXACT if self.posted_at else DATE_ESTIMATED

    @property
    def is_open(self) -> bool:
        """
        True only on positive evidence that the posting is reachable and shows
        no closure signal. UNKNOWN is not open and not closed — see verdict().
        """
        return self.accepting == ALIVE

    def verdict(self) -> LivenessVerdict:
        """
        Re-expose the closure decision in the liveness module's own vocabulary,
        so `JobLivenessService.apply_verdict()` can persist it. Capture and the
        liveness sweep therefore share one two-strike retirement rule rather
        than each inventing a policy for closed jobs.
        """
        return LivenessVerdict(
            status=self.accepting,
            reason=self.accepting_reason,
            tier=self.tier or "capture",
            http_status=self.http_status,
        )


class PostingCaptureService:
    """Fetch a posting once; return its content, its date and its open state."""

    def __init__(self, timeout: int = 20):
        self.timeout = timeout
        self._liveness = JobLivenessService(timeout=timeout)
        self._enrichment = JobEnrichmentService(timeout=timeout)

    # ── Single posting ───────────────────────────────────────────────────────

    def capture(self, url: str) -> CapturedPosting:
        """
        One HTTP GET, then every parser we have, over the same HTML.

        Never raises: a posting we could not reach yields UNKNOWN, which is
        explicitly not a closure verdict. Treating a network failure as a dead
        job would retire a live catalogue during an outage.
        """
        out = CapturedPosting(url=url)

        # Tier 0 — a search or index URL is not a posting, and fetching it
        # would store a listing page's text as a job description.
        shape = self._liveness.check_url_shape(url)
        if shape is not None:
            out.accepting = shape.status
            out.accepting_reason = shape.reason
            out.tier = shape.tier
            return out

        # A job-room ad's page is an SPA shell; its public API holds the full
        # text, the publication date and the ad's status in one response.
        from app.services import job_room
        if job_room.ad_id_from_url(url):
            ad = job_room.fetch_ad(url)
            if ad is not None:
                verdict = self._liveness.verdict_from_job_room_ad(ad)
                out.accepting, out.accepting_reason, out.tier = verdict.status, verdict.reason, verdict.tier
                out.fetched = ad.error is None
                out.http_status = verdict.http_status
                out.description = ad.description
                out.company = ad.company
                out.location = ad.city
                out.posted_at = ad.posted_at
                out.content_source = "api" if ad.description else "none"
                return out

        try:
            resp = requests.get(
                url, headers=browser_headers(),
                timeout=self.timeout, allow_redirects=True,
            )
        except requests.RequestException as e:
            out.accepting = UNKNOWN
            out.accepting_reason = f"Unreachable ({type(e).__name__})"
            out.tier = "T1"
            return out

        out.fetched = True
        out.http_status = resp.status_code
        html = resp.text or ""

        # Closure verdict — the liveness module's rules, not a second copy.
        verdict = self._liveness.verdict_from_response(
            url, resp.status_code, resp.url or "", html
        )
        out.accepting = verdict.status
        out.accepting_reason = verdict.reason
        out.tier = verdict.tier

        # Content. Parse it even for a closed posting: knowing what a job we
        # missed was asking for is useful, and re-fetching later is not free.
        if html:
            self._fill_content(out, html)

        return out

    def _fill_content(self, out: CapturedPosting, html: str) -> None:
        """Structured data first, readable body text as the fallback."""
        parsed = self._enrichment._from_jsonld(html)

        out.company = parsed.company
        out.location = parsed.location
        out.posted_at = parsed.posted_at

        if parsed.description and len(parsed.description) > 120:
            out.description = parsed.description
            out.content_source = "jsonld"
            return

        text = self._enrichment._readable_text(html)
        if text and len(text) > 120:
            out.description = text[:MAX_DESCRIPTION_CHARS]
            out.content_source = "text"
        elif parsed.description:
            # Short, but better than a search snippet.
            out.description = parsed.description
            out.content_source = "jsonld"

    # ── Batch ────────────────────────────────────────────────────────────────

    async def capture_many(
        self, urls: List[str], max_concurrent: int = 8,
        on_progress=None,
    ) -> Dict[str, CapturedPosting]:
        """
        Capture many postings concurrently, keyed by URL.

        Concurrency is bounded (§0.4): a weekly run over a few thousand
        postings must not open a few thousand sockets. Measured on this
        database, capture sustains roughly 3.4 postings/second, so ~1,500
        postings is about seven minutes of background work — which is why this
        belongs in a task, never in an HTTP request.
        """
        sem = asyncio.Semaphore(max_concurrent)
        loop = asyncio.get_event_loop()
        done = 0
        total = len(urls)

        async def one(u: str) -> CapturedPosting:
            nonlocal done
            async with sem:
                try:
                    result = await loop.run_in_executor(None, self.capture, u)
                except Exception as e:
                    logger.debug(f"Capture failed for {u}: {e}")
                    result = CapturedPosting(
                        url=u, accepting=UNKNOWN,
                        accepting_reason=f"Capture error: {type(e).__name__}",
                        tier="error",
                    )
                done += 1
                if on_progress and done % 10 == 0:
                    try:
                        on_progress(done, total)
                    except Exception:
                        pass
                return result

        results = await asyncio.gather(*[one(u) for u in urls])
        return {r.url: r for r in results}
