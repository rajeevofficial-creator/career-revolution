"""
Ingestion Service — fetches actual job listings from all active sources.

Tier strategy (fastest/most reliable first):
  Tier 1  Portal JSON APIs        jobs.ch, Jobup.ch (known internal APIs)
  Tier 2  ATS Public APIs         Greenhouse (boards.greenhouse.io/v1/boards/{co}/jobs)
                                  Lever      (api.lever.co/v0/postings/{co}?mode=json)
                                  Workday    (search API via known pattern)
  Tier 3  Structured HTML         BeautifulSoup on static/SSR pages
  Tier 4  JS-rendered (Playwright) Only when Tiers 1-3 return nothing

All portals (standard_portal, global_with_local, government_portal, boutique_recruiter)
are queried via Tier 3/4, not just company pages.
"""

import logging
import requests
import asyncio
import re
import time
from datetime import datetime
from html import unescape
from typing import List, Dict, Any, Optional, Tuple
from urllib.parse import quote_plus, urljoin, urlparse, urlunparse, parse_qsl, urlencode
from bs4 import BeautifulSoup
from app.services.discovery_engine import SearchResult
from app.config import settings

logger = logging.getLogger(__name__)


# ── ATS detection patterns ────────────────────────────────────────────────────
ATS_PATTERNS = {
    "workday":      r"([\w-]+)\.wd\d+\.myworkdayjobs\.com",
    "greenhouse":   r"boards\.greenhouse\.io/([\w-]+)",
    "lever":        r"jobs\.lever\.co/([\w-]+)",
}

# Description text longer than this is truncated to match the storage cap used
# by posting capture, so an API-sourced body and a fetched one behave alike.
_MAX_API_DESCRIPTION_CHARS = 20000


def _clean_api_description(raw: Any) -> Optional[str]:
    """
    Normalise a description handed to us by a portal or ATS API.

    Greenhouse returns HTML-escaped markup in `content`, Lever returns plain
    text in `descriptionPlain`. Both arrive here; neither should reach the DB
    as raw markup. Returns None for anything too short to be a real body, so a
    one-line teaser is never mistaken for a captured description.
    """
    if not raw:
        return None
    text = str(raw)
    if "&lt;" in text or "&gt;" in text or "&amp;" in text:
        text = unescape(text)
    if "<" in text and ">" in text:
        text = BeautifulSoup(text, "html.parser").get_text(" ")
    text = re.sub(r"\s+", " ", text).strip()
    if len(text) < 120:
        return None
    return text[:_MAX_API_DESCRIPTION_CHARS]


def _parse_api_date(value: Any) -> Optional[datetime]:
    """
    Parse a publication date from an API payload.

    Handles ISO-8601 (jobs.ch `publicationDate`, Greenhouse `first_published`)
    and epoch milliseconds (Lever `createdAt`). Returns None on anything else —
    a wrong date is worse than a missing one, because a missing one falls back
    to crawl time and is honestly labelled `estimated`.
    """
    if value in (None, "", 0):
        return None

    # Epoch seconds or milliseconds.
    if isinstance(value, (int, float)) or str(value).isdigit():
        try:
            n = float(value)
        except (TypeError, ValueError):
            return None
        if n > 1e11:      # milliseconds
            n /= 1000.0
        try:
            dt = datetime.utcfromtimestamp(n)
        except (OverflowError, OSError, ValueError):
            return None
        return dt if 2000 < dt.year < 2100 else None

    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    dt = dt.replace(tzinfo=None) if dt.tzinfo else dt
    return dt if 2000 < dt.year < 2100 else None


#: A page whose ads are at least this share already in the catalogue means the
#: sync has caught up with what an earlier run captured.
KNOWN_SHARE_TO_STOP = 0.9


def catalogue_page_already_known(page_results) -> bool:
    """True when most of this page is already in the catalogue (one IN query).
    Shared by every incrementally paged source (job-room, jobs.ch)."""
    urls = [r.url for r in page_results if getattr(r, "url", None)]
    if not urls:
        return False
    try:
        from app.models.database import SessionLocal, JobOpportunity
        db = SessionLocal()
        try:
            known = db.query(JobOpportunity.application_url).filter(JobOpportunity.application_url.in_(urls)).count()
        finally:
            db.close()
    except Exception:
        return False
    return known / len(urls) >= KNOWN_SHARE_TO_STOP



#: Portals read through their own JSON API, keyed by registered host.
#: jobcloud.ch is JobCloud's corporate site (jobup's owner).
_PORTAL_API_HOSTS = {
    "jobs.ch": "jobs.ch",
    "jobup.ch": "jobup",
    "jobcloud.ch": "jobup",
    "job-room.ch": "job-room",
    "work.swiss": "job-room",
}
#: Portals whose capture pages incrementally (and so needs a longer timeout).
PAGED_PORTALS = {"jobs.ch", "job-room"}


def portal_api_for(url: Optional[str]) -> Optional[str]:
    """The portal API serving this source URL, by host — or None.

    "www.jobs.ch" and "jobs.ch" are jobs.ch; "itjobs.ch", "financejobs.ch" and
    "jobs.chmedia.ch" are not (§5 invariant 18)."""
    u = (url or "").strip()
    if u and "://" not in u:
        u = "https://" + u
    host = (urlparse(u).hostname or "").lower()
    for domain, portal in _PORTAL_API_HOSTS.items():
        if host == domain or host.endswith("." + domain):
            return portal
    return None

class IngestionService:
    """Fetch job listings from all active sources in the DB."""

    def __init__(self):
        from app.services.http_identity import USER_AGENT
        self.user_agent = USER_AGENT
        self._playwright_browser = None  # Shared browser instance across calls

    # ── Public API ─────────────────────────────────────────────────────────────

    async def ingest_from_source(
        self,
        source_name: str,
        source_url: str,
        source_type: str,
        location_filter: str = "",
        keyword: str = "",
        max_pages: int = 5,
        source_role: Optional[str] = None,
        source_id: Optional[int] = None,
    ) -> List[SearchResult]:
        """
        Route a single source to the best available ingestion strategy.
        Called for every active source in the DB during Refresh Jobs.
        """
        url_lower = source_url.lower()

        # Tier 1 — Portal JSON APIs (instant, structured), by HOST (§5 inv. 18).
        # '"jobs.ch" in url' routed itjobs.ch, ict-jobs.ch, financejobs.ch,
        # pharmajobs.ch, publicjobs.ch, swissdevjobs.ch, tech-jobs.ch,
        # zentralschweizjobs.ch and jobs.chmedia.ch to the jobs.ch API: their
        # own boards were never read, and each run queried jobs.ch ten times.
        portal = portal_api_for(source_url)
        if portal == "jobs.ch":
            return await self._ingest_jobs_ch(location_filter, keyword)
        if portal == "jobup":
            return await self._ingest_jobup(location_filter, keyword)
        if portal == "job-room":
            return await self._ingest_job_room(location_filter, keyword)

        # Tier 1b — what we learned about this source (portal_recipes). A working
        # recipe is replayed; a site that refuses automated access is left alone;
        # an employer we cannot read is captured from the market's public portal.
        from app.services import portal_recipes
        from app.services.country_resolver import normalize_country
        market = normalize_country(location_filter or "Switzerland")
        loop = asyncio.get_event_loop()
        recipe = portal_recipes.load(source_id)
        fallback: List[SearchResult] = []
        if recipe and market:
            if recipe["status"] == portal_recipes.reader.WORKING:
                from app.services.career_sites import employer_from_source_name
                hint = employer_from_source_name(source_name) if source_role == "employer" else None
                found = await loop.run_in_executor(None, lambda: portal_recipes.replay_source(
                    source_id, recipe["spec"], source_url, market, hint))
                if found:
                    return found
            elif source_role == "employer":
                fallback = await loop.run_in_executor(
                    None, lambda: portal_recipes.fallback_for(source_name, market))
            # A moved address leads to someone else's site: what it lists is not this source's.
            if recipe["status"] in (portal_recipes.reader.REFUSED, portal_recipes.reader.MOVED):
                return fallback
        own = await self._ingest_with_built_in_readers(
            source_name, source_url, source_type, location_filter, max_pages, source_role, source_id)
        if source_role == "employer":
            foreign = portal_recipes.reader.another_boards_postings(source_name, [x.url for x in own])
            if foreign:
                logger.warning(f"[ingest] {source_name}: {len(foreign)} postings of other companies dropped - "
                               f"{source_url} is a platform's directory, not this employer's board")
                own = [x for x in own if x.url not in foreign]
        return own + fallback

    async def _ingest_with_built_in_readers(
        self, source_name: str, source_url: str, source_type: str, location_filter: str,
        max_pages: int, source_role: Optional[str], source_id: Optional[int],
    ) -> List[SearchResult]:
        # Tier 2 — ATS Public APIs (structured, no scraping needed)
        ats = self._detect_ats(source_url)
        if ats and ats["type"] != "workday":
            return await self._ingest_ats(source_name, source_url, ats, location_filter)

        # Tier 2b — the employer's own career site, through the platform behind
        # it (Workday, SmartRecruiters, SuccessFactors) or its sitemap +
        # JobPosting data (app/services/career_sites.py). 75 of 106 employer
        # sources had produced nothing: their listings are rendered from a
        # platform API the link scraper never sees. A platform that answers
        # The posting's own data decides the market.
        # A recruiter's own board (Hays, Robert Walters, a search boutique) is
        # read the same way; its postings name the client or nobody, never the
        # recruiter as the employer (§5 invariant 6).
        is_recruiter = source_type == "boutique_recruiter"
        if source_role != "consolidator" or is_recruiter:
            from app.services.career_sites import capture_career_site, employer_from_source_name
            hint = employer_from_source_name(source_name) if not is_recruiter and (
                source_role == "employer" or source_type == "company_career_page") else None
            loop = asyncio.get_event_loop()
            report = await loop.run_in_executor(
                None, lambda: capture_career_site(source_name, source_url, location_filter or "Switzerland",
                                                  company_hint=hint, source_id=source_id,
                                                  recruiter_name=source_name if is_recruiter else None))
            if report.results:
                return report.results
            # Nothing from the career-site route: the link scraper still runs, so
            # a source it served before (Swissquote, Syngenta) never regresses.

        # Tier 3/4 — Generic HTML/JS scraping with pagination.
        # On a company career page the source *is* the employer; on a portal or
        # recruiter site it is not, and the employer is unknown at link-scrape
        # time. Passing the source name through as the company in that case is
        # what produced 135 jobs "at" Jobscout24.ch.
        # A source stored as a consolidator never names the employer, whatever
        # type label it was registered with.
        company_hint = (
            source_name
            if source_type == "company_career_page" and source_role != "consolidator"
            else None
        )
        return await self._ingest_generic_page(
            source_name, source_url, max_pages, company_hint=company_hint
        )

    async def ingest_all_sources(
        self,
        sources: List[Dict],
        location_filter: str = "Switzerland",
        keywords: List[str] = None,
        max_concurrent: int = 8,
    ) -> List[SearchResult]:
        """
        Ingest jobs from all provided sources concurrently.
        `sources` is a list of dicts: {name, url, source_type}
        `keywords` is a list of dynamic target keywords (e.g. ["IT Director", "Digital Transformation"])
        """
        semaphore = asyncio.Semaphore(max_concurrent)
        PER_SOURCE_TIMEOUT = 110  # seconds (a recipe replay and its postings: 2 x REPLAY_BUDGET_S) — prevents any one source hanging the whole pipeline
        # A paged portal stops itself at PAGED_SOURCE_BUDGET_S and returns what
        # it read; cancelling it from outside DISCARDS everything collected.
        # Measured 2026-12-01: jobs.ch hit the 60 s limit on page ~30 and the
        # run kept none of its ~3,000 ads.
        from app.config import PAGED_SOURCE_BUDGET_S
        PAGED_SOURCE_TIMEOUT = PAGED_SOURCE_BUDGET_S + 30

        async def safe_ingest(src):
            async with semaphore:
                try:
                    # If keyword search is available and source is a portal API, query for each target keyword
                    kw_to_use = keywords[0] if keywords and isinstance(keywords, list) and len(keywords) > 0 else ""
                    limit = PAGED_SOURCE_TIMEOUT if portal_api_for(src["url"]) in PAGED_PORTALS else PER_SOURCE_TIMEOUT
                    return await asyncio.wait_for(
                        self.ingest_from_source(
                            src["name"], src["url"], src.get("source_type", ""),
                            source_role=src.get("source_role"),
                            source_id=src.get("id"),
                            location_filter=location_filter,
                            keyword=kw_to_use,
                        ),
                        timeout=limit,
                    )
                except asyncio.TimeoutError:
                    logger.warning(f"Ingestion timed out after {limit}s: {src['name']} ({src['url']})")
                    return []
                except Exception as e:
                    logger.error(f"Ingestion failed for {src['name']}: {e}")
                    return []

        results = await asyncio.gather(*[safe_ingest(s) for s in sources])
        # Flatten and tag each result with its source DB id
        flat = []
        for src, batch in zip(sources, results):
            if isinstance(batch, list):
                for r in batch:
                    if r.source_db_id is None and src.get("id"):
                        r.source_db_id = src["id"]
                flat.extend(batch)
        return flat

    # ── Tier 1: Portal JSON APIs ───────────────────────────────────────────────

    async def _ingest_jobs_ch(self, location: str = "", keyword: str = "") -> List[SearchResult]:
        """
        jobs.ch public search API — every ad published in the last 7 days,
        newest first, paged incrementally.

        Measured 2026-12-02: 40,402 ads in 7 days; the capture read ONE page of
        100 (0.25%) and made a detail-API call per ad to find the employer link.
        Now it pages until a page is already in the catalogue, jobs.ch runs out,
        or JOBS_CH_MAX_PAGES. The listing is what is published (§5 Stage 1): the
        employer link is resolved at apply time by AutoApplyAgent._resolve_target
        through the same API (§0.14), once, when it matters.
        """
        from app.config import JOBS_CH_MAX_PAGES
        base = "https://job-search-api.jobs.ch/search?rows=100&publication-date=7d&sort=date"
        if keyword:
            base += f"&term={quote_plus(keyword)}"
        if location and location.lower() not in ("switzerland", ""):
            loc = "Geneva" if "romandie" in location.lower() else location
            base += f"&location={quote_plus(loc)}"

        headers = {
            "User-Agent": self.user_agent,
            "Accept": "application/json",
            "Referer": "https://www.jobs.ch/",
        }
        loop = asyncio.get_event_loop()
        results: List[SearchResult] = []
        from app.config import PAGED_SOURCE_BUDGET_S
        pages_read, total, stop_reason = 0, None, "page cap"
        started = time.monotonic()
        try:
            for page_no in range(1, max(1, JOBS_CH_MAX_PAGES) + 1):
                if time.monotonic() - started > PAGED_SOURCE_BUDGET_S:
                    stop_reason = "time budget"
                    break
                url = f"{base}&page={page_no}"
                resp = await loop.run_in_executor(None, lambda u=url: requests.get(u, headers=headers, timeout=15))
                if resp.status_code != 200:
                    stop_reason = f"HTTP {resp.status_code}"
                    break
                data = resp.json()
                pages_read += 1
                total = data.get("totalHits", total)
                page_results: List[SearchResult] = []
                for doc in data.get("documents", []):
                    job_id = doc.get("id")
                    if not job_id:
                        continue
                    place = doc.get("place") or ""
                    page_results.append(SearchResult(
                        title=doc.get("title") or "Unknown",
                        company=(doc.get("company") or {}).get("name") or None,   # never the source (inv. 6)
                        url=f"https://www.jobs.ch/en/vacancies/detail/{job_id}/",
                        snippet=f"{place} · {doc.get('publicationDate', '')}",
                        source="api_jobs.ch",
                        location=place,
                        description=_clean_api_description(doc.get("text") or doc.get("description")),
                        # publicationDate is a real source signal (invariant 10).
                        posted_at=_parse_api_date(doc.get("publicationDate")),
                    ))
                results.extend(page_results)
                num_pages = data.get("numPages") or 0
                if not page_results or (num_pages and page_no >= num_pages):
                    stop_reason = "end of results"
                    break
                if catalogue_page_already_known(page_results):
                    stop_reason = "reached ads already captured"
                    break
            logger.info(f"jobs.ch API: {len(results)} ads from {pages_read} page(s) of {total or '?'} "
                        f"published in 7 days — stopped: {stop_reason}")
            return results
        except Exception as e:
            logger.error(f"jobs.ch API error after {pages_read} page(s): {e}")
            return results

    async def _ingest_jobup(self, location: str = "", keyword: str = "") -> List[SearchResult]:
        """Jobup.ch / JobCloud API."""
        url = "https://api.jobup.ch/v1/jobs?limit=100"
        if keyword:
            url += f"&query={quote_plus(keyword)}"
        if location and location.lower() not in ("switzerland", ""):
            url += f"&location={quote_plus(location)}"
        headers = {"User-Agent": self.user_agent, "Accept": "application/json"}
        try:
            loop = asyncio.get_event_loop()
            resp = await loop.run_in_executor(
                None, lambda: requests.get(url, headers=headers, timeout=15)
            )
            if resp.status_code != 200:
                return []
            results = []
            for job in resp.json().get("jobs", []):
                job_id = job.get("id")
                title = job.get("title", "Unknown")
                company = job.get("company", {}).get("name", "Unknown")
                place = job.get("location", {}).get("city", "Switzerland")
                if job_id:
                    results.append(SearchResult(
                        title=title,
                        company=company,
                        url=f"https://www.jobup.ch/en/jobs/detail/{job_id}/",
                        snippet=place,
                        source="api_jobup.ch",
                        location=place,
                        description=_clean_api_description(
                            job.get("text") or job.get("description")
                        ),
                        posted_at=_parse_api_date(
                            job.get("publicationDate") or job.get("createdAt")
                        ),
                    ))
            logger.info(f"Jobup.ch API: {len(results)} results")
            return results
        except Exception as e:
            logger.error(f"Jobup API error: {e}")
            return []

    async def _ingest_job_room(self, location: str = "", keyword: str = "") -> List[SearchResult]:
        """
        SECO / RAV official Swiss public job portal (job-room.ch). Reads PUBLIC
        ads only (`displayRestricted: False`, no login): the ads reserved for
        RAV-registered job seekers for 5 working days (Stellenmeldepflicht,
        Art. 21a AVG) are invisible without a RAV-linked account, so this is not
        an early-access feed. Downloads recent ads via Job-Room's public
        `jobadservice` REST API (with Playwright SPA interception fallback if blocked),
        returning full job descriptions and exact publication dates so the 4-Stage
        JobFinderAgent pipeline can filter, refine, and align every posting.
        """
        from app.config import JOB_ROOM_PAGE_SIZE, JOB_ROOM_MAX_PAGES
        api_base = "https://www.job-room.ch/jobadservice/api/jobAdvertisements/_search"
        # Capture records what is PUBLISHED (§5 Stage 1); relevance is decided per
        # user by eligibility and alignment. A keyword filter here is the wrong
        # layer: a fixed IT list was one user's field (2,441 of 12,576 ads a week),
        # and the users' own titles as phrases found only 33. An explicit keyword
        # (a manual search) is still honoured.
        search_keywords = [keyword.strip()] if keyword and keyword.strip() else []
        payload = {
            "workloadPercentageMin": 50,
            "workloadPercentageMax": 100,
            "permanent": None,
            "companyName": None,
            "onlineSince": 7,
            "displayRestricted": False,
            "professionCodes": [],
            "keywords": search_keywords,
            "communalCodes": [],
            "cantonCodes": [],
        }
        headers = {
            "User-Agent": self.user_agent,
            "Accept": "application/json, text/plain, */*",
            "Content-Type": "application/json",
            "Origin": "https://www.job-room.ch",
            "Referer": "https://www.job-room.ch/home/job-seeker",
        }

        def _parse_job_room_items(items_list: list) -> List[SearchResult]:
            out: List[SearchResult] = []
            for item in (items_list or []):
                ad = item.get("jobAdvertisement", item) if isinstance(item, dict) else {}
                job_id = ad.get("id")
                if not job_id:
                    continue
                content = ad.get("jobContent", {}) or {}
                descs = content.get("jobDescriptions", []) or [{}]
                title = descs[0].get("title") or ad.get("title") or "Unknown"
                desc_raw = descs[0].get("description") or ""
                comp_obj = content.get("company", {}) or {}
                company = comp_obj.get("name") or "Swiss Employer (RAV Job-Room)"
                loc_obj = content.get("location", {}) or {}
                place = loc_obj.get("city") or "Switzerland"
                pub_date = _parse_api_date(
                    (ad.get("publication", {}) or {}).get("startDate") or ad.get("createdTime")
                )
                # Resolve job-room.ch consolidator listing to its declared external apply URL
                # (`applyChannel.formUrl` / `externalUrl`) at ingestion time when available!
                from app.services import job_room as _jr
                ch = content.get("applyChannel", {}) or {}
                dest_url = (
                    _jr.normalise_url(ch.get("formUrl"))
                    or _jr.normalise_url(content.get("externalUrl"))
                    or f"https://www.job-room.ch/home/job-seeker/job-detail/{job_id}"
                )
                out.append(SearchResult(
                    title=title,
                    company=company,
                    url=dest_url,
                    snippet=f"{place} · SECO/RAV Official Portal",
                    source="api_job-room.ch",
                    location=place,
                    # A keyword search returns ~300-character extracts with the hit
                    # marked <em>…</em>, not the body. An extract is a snippet
                    # (invariant 8): stored as text, 1,554 of them passed the
                    # length test and were never captured (2026-12-02).
                    description=None if "<em>" in desc_raw else _clean_api_description(desc_raw),
                    posted_at=pub_date,
                ))
            return out

        # Incremental paging, newest first: stop at the page where the ads are
        # already in the catalogue, when job-room runs out, or at the page cap.
        # It read one page of 80 and never paged — every sync after a gap
        # (downtime, a failed hour) silently lost everything beyond page 1.
        api_url = f"{api_base}?page=0&size={JOB_ROOM_PAGE_SIZE}&sort=date_desc"   # also used by the browser fallback
        try:
            loop = asyncio.get_event_loop()
            collected: List[SearchResult] = []
            from app.config import PAGED_SOURCE_BUDGET_S
            pages_read, total_reported, stop_reason = 0, None, "page cap"
            started = time.monotonic()
            for page_no in range(max(1, JOB_ROOM_MAX_PAGES)):
                if time.monotonic() - started > PAGED_SOURCE_BUDGET_S:
                    stop_reason = "time budget"
                    break
                url_p = f"{api_base}?page={page_no}&size={JOB_ROOM_PAGE_SIZE}&sort=date_desc"
                resp = await loop.run_in_executor(
                    None, lambda u=url_p: requests.post(u, json=payload, headers=headers, timeout=15))
                if resp.status_code != 200:
                    stop_reason = f"HTTP {resp.status_code}"
                    break
                pages_read += 1
                total_reported = resp.headers.get("x-total-count") or total_reported
                data = resp.json()
                items = data if isinstance(data, list) else data.get("content", data.get("jobAdvertisements", []))
                page_results = _parse_job_room_items(items)
                collected.extend(page_results)
                if len(items or []) < JOB_ROOM_PAGE_SIZE:
                    stop_reason = "end of results"
                    break
                if catalogue_page_already_known(page_results):
                    stop_reason = "reached ads already captured"
                    break
            if collected:
                logger.info(f"SECO Job-Room API: {len(collected)} ads from {pages_read} page(s) "
                            f"of {total_reported or '?'} published in 7 days — stopped: {stop_reason}")
                self.last_job_room_stats = {"ads": len(collected), "pages": pages_read,
                                            "total_reported": total_reported, "stop_reason": stop_reason}
                return collected
        except Exception as e:
            logger.debug(f"Job-Room direct HTTP API query skipped ({e}); trying Playwright XHR capture")

        # Fallback: Job-Room is an Angular SPA and behind a WAF; open the search page
        # in headless Playwright and either execute the fetch inside the page context
        # or intercept the XHR response.
        try:
            from playwright.async_api import async_playwright
            captured_items: list = []
            async with async_playwright() as pw:
                browser = await pw.chromium.launch(headless=True, args=["--no-sandbox", "--disable-dev-shm-usage"])
                ctx = await browser.new_context(user_agent=self.user_agent, locale="en-CH")
                page = await ctx.new_page()

                async def _on_response(response):
                    if "jobAdvertisements/_search" in response.url and response.status == 200:
                        try:
                            j = await response.json()
                            arr = j if isinstance(j, list) else j.get("content", j.get("jobAdvertisements", []))
                            if isinstance(arr, list):
                                captured_items.extend(arr)
                        except Exception:
                            pass

                page.on("response", _on_response)
                await page.goto("https://www.job-room.ch/home/job-seeker", wait_until="domcontentloaded", timeout=20000)
                await asyncio.sleep(2.5)

                if not captured_items:
                    in_page_data = await page.evaluate(
                        """async ({url, body}) => {
                            try {
                                const r = await fetch(url, {
                                    method: 'POST',
                                    headers: {'Content-Type': 'application/json', 'Accept': 'application/json'},
                                    body: JSON.stringify(body)
                                });
                                if (!r.ok) return [];
                                return await r.json();
                            } catch (e) { return []; }
                        }""",
                        {"url": api_url, "body": payload},
                    )
                    if isinstance(in_page_data, list):
                        captured_items.extend(in_page_data)
                    elif isinstance(in_page_data, dict):
                        captured_items.extend(in_page_data.get("content", in_page_data.get("jobAdvertisements", [])))

                await browser.close()

            results = _parse_job_room_items(captured_items)
            if results:
                logger.info(f"SECO Job-Room Playwright SPA API: {len(results)} results")
                return results
        except Exception as e:
            logger.debug(f"Job-Room Playwright SPA capture skipped: {e}")

        return []

    # ── Tier 2: ATS APIs ───────────────────────────────────────────────────────

    def _detect_ats(self, url: str) -> Optional[Dict]:
        """Return ATS type and company slug if URL matches a known ATS pattern."""
        for ats_name, pattern in ATS_PATTERNS.items():
            m = re.search(pattern, url, re.IGNORECASE)
            if m:
                return {"type": ats_name, "slug": m.group(1)}
        return None

    async def _ingest_ats(
        self, source_name: str, url: str, ats: Dict, location_filter: str
    ) -> List[SearchResult]:
        ats_type = ats["type"]
        slug = ats["slug"]
        if ats_type == "greenhouse":
            return await self._ingest_greenhouse(source_name, slug, location_filter)
        if ats_type == "lever":
            return await self._ingest_lever(source_name, slug, location_filter)
        if ats_type == "workday":
            # Workday has no public API — fall through to generic scraping
            return await self._ingest_generic_page(source_name, url, max_pages=3)
        return []

    async def _ingest_greenhouse(
        self, company_name: str, slug: str, location_filter: str
    ) -> List[SearchResult]:
        """Greenhouse public API — no auth required."""
        api_url = f"https://boards-api.greenhouse.io/v1/boards/{slug}/jobs?content=true"
        try:
            loop = asyncio.get_event_loop()
            resp = await loop.run_in_executor(
                None, lambda: requests.get(api_url, timeout=15)
            )
            if resp.status_code != 200:
                return []
            results = []
            loc_lower = location_filter.lower()
            for job in resp.json().get("jobs", []):
                job_loc = (job.get("location", {}).get("name", "") or "").lower()
                # Filter by location if specified
                if loc_lower and loc_lower not in ("", "worldwide") and loc_lower not in job_loc and "remote" not in job_loc:
                    continue
                # The API is already called with `content=true`, so the full
                # posting body is in this payload — it was being dropped and
                # the location string stored as the "description" instead.
                results.append(SearchResult(
                    title=job["title"],
                    company=company_name,
                    url=job.get("absolute_url", ""),
                    snippet=job.get("location", {}).get("name", ""),
                    source=f"ats_greenhouse_{slug}",
                    location=job.get("location", {}).get("name", ""),
                    description=_clean_api_description(job.get("content")),
                    posted_at=_parse_api_date(
                        job.get("first_published") or job.get("updated_at")
                    ),
                ))
            logger.info(f"Greenhouse {slug}: {len(results)} results")
            return results
        except Exception as e:
            logger.error(f"Greenhouse API error for {slug}: {e}")
            return []

    async def _ingest_lever(
        self, company_name: str, slug: str, location_filter: str
    ) -> List[SearchResult]:
        """Lever public API — no auth required."""
        api_url = f"https://api.lever.co/v0/postings/{slug}?mode=json"
        try:
            loop = asyncio.get_event_loop()
            resp = await loop.run_in_executor(
                None, lambda: requests.get(api_url, timeout=15)
            )
            if resp.status_code != 200:
                return []
            results = []
            loc_lower = location_filter.lower()
            for job in resp.json():
                job_loc = (job.get("categories", {}).get("location", "") or "").lower()
                if loc_lower and loc_lower not in ("", "worldwide") and loc_lower not in job_loc and "remote" not in job_loc:
                    continue
                results.append(SearchResult(
                    title=job["text"],
                    company=company_name,
                    url=job.get("hostedUrl", ""),
                    snippet=job.get("categories", {}).get("location", ""),
                    source=f"ats_lever_{slug}",
                    location=job.get("categories", {}).get("location", ""),
                    description=_clean_api_description(
                        job.get("descriptionPlain") or job.get("description")
                    ),
                    # Lever reports createdAt as epoch milliseconds.
                    posted_at=_parse_api_date(job.get("createdAt")),
                ))
            logger.info(f"Lever {slug}: {len(results)} results")
            return results
        except Exception as e:
            logger.error(f"Lever API error for {slug}: {e}")
            return []

    # ── Tier 3/4: Generic Scraping ─────────────────────────────────────────────

    async def _ingest_generic_page(
        self, source_name: str, url: str, max_pages: int = 5,
        company_hint: Optional[str] = None,
    ) -> List[SearchResult]:
        """
        Paginated scraper. Tries requests first; falls back to Playwright if
        the page has no job links (probable JS-rendered SPA).
        """
        all_results: List[SearchResult] = []
        seen_links: set = set()
        pages_visited: set = set()
        pages_to_visit = [url]

        while pages_to_visit and len(pages_visited) < max_pages:
            current_url = pages_to_visit.pop(0)
            if current_url in pages_visited:
                continue
            pages_visited.add(current_url)

            html = await self._fetch_html_requests(current_url)
            page_results, next_pages = self._parse_job_links(
                html, current_url, source_name, seen_links, company_hint
            )

            # If static HTML returns nothing, try Playwright once for this page
            if not page_results and not next_pages:
                html = await self._fetch_html_playwright(current_url)
                page_results, next_pages = self._parse_job_links(
                    html, current_url, source_name, seen_links, company_hint
                )

            all_results.extend(page_results)
            for np in next_pages:
                if np not in pages_visited and np not in pages_to_visit:
                    pages_to_visit.append(np)

            await asyncio.sleep(0.4)  # Polite delay

        logger.info(f"{source_name}: {len(all_results)} jobs from {len(pages_visited)} page(s)")
        return all_results

    async def _fetch_html_requests(self, url: str) -> str:
        from app.services.http_identity import browser_headers, response_text
        headers = browser_headers()
        try:
            loop = asyncio.get_event_loop()
            resp = await loop.run_in_executor(
                None, lambda: requests.get(url, headers=headers, timeout=15, allow_redirects=True)
            )
            return response_text(resp) if resp.status_code == 200 else ""
        except Exception as e:
            logger.debug(f"requests failed for {url}: {e}")
            return ""

    async def _fetch_html_playwright(self, url: str) -> str:
        """Render a single URL with Playwright. Reuses browser if already open."""
        # Firecrawl first (if configured) — handles anti-bot better
        if settings.firecrawl_api_key:
            try:
                loop = asyncio.get_event_loop()
                resp = await loop.run_in_executor(None, lambda: requests.post(
                    "https://api.firecrawl.dev/v1/scrape",
                    headers={
                        "Authorization": f"Bearer {settings.firecrawl_api_key}",
                        "Content-Type": "application/json",
                    },
                    json={"url": url, "formats": ["html"]},
                    timeout=30,
                ))
                if resp.status_code == 200:
                    html = resp.json().get("data", {}).get("html", "")
                    if html:
                        return html
            except Exception as e:
                logger.debug(f"Firecrawl error for {url}: {e}")

        # Playwright fallback — hard 30s cap via wait_for so it can't stall the pipeline
        async def _playwright_fetch():
            from playwright.async_api import async_playwright
            async with async_playwright() as pw:
                browser = await pw.chromium.launch(headless=True)
                ctx = await browser.new_context(
                    user_agent=self.user_agent, viewport={"width": 1280, "height": 900}
                )
                page = await ctx.new_page()
                try:
                    await page.goto(url, wait_until="domcontentloaded", timeout=15000)
                except Exception:
                    pass
                await asyncio.sleep(2)
                html = await page.content()
                await browser.close()
                return html

        try:
            return await asyncio.wait_for(_playwright_fetch(), timeout=30)
        except asyncio.TimeoutError:
            logger.warning(f"Playwright timed out for {url}")
            return ""
        except Exception as e:
            logger.debug(f"Playwright error for {url}: {e}")
            return ""

    def _parse_job_links(
        self,
        html: str,
        page_url: str,
        source_name: str,
        seen_links: set,
        company_hint: Optional[str] = None,
    ) -> Tuple[List[SearchResult], List[str]]:
        """
        Extract individual job links and pagination links from a rendered HTML page.
        Allows cross-domain links to handle ATS redirects (Workday, Greenhouse, etc.).
        """
        if not html:
            return [], []

        def normalize(u: str) -> str:
            p = urlparse(u)
            q = [(k, v) for k, v in parse_qsl(p.query)
                 if k.lower() not in ("lang", "utm_source", "utm_medium", "utm_campaign", "ref")]
            return urlunparse((p.scheme, p.netloc, p.path, p.params, urlencode(q), ""))

        soup = BeautifulSoup(html, "html.parser")
        results, next_pages = [], []
        seen_before = set(seen_links)   # links from earlier pages of this source

        # Known ATS external domains — always allow links to these even if cross-domain
        ats_domains = {
            "myworkdayjobs.com", "greenhouse.io", "lever.co",
            "successfactors.eu", "successfactors.com", "icims.com",
            "taleo.net", "jobvite.com", "smartrecruiters.com",
            "recruitee.com", "ashbyhq.com", "bamboohr.com",
        }

        job_kw = [
            "job", "vacancy", "vacancies", "position", "opening", "role",
            "stellen", "offene", "detail", "requisition", "/careers/",
            "/en/job", "/en/vacancies", "apply", "workday", "greenhouse",
            "lever.co", "successfactors", "/careersection/", "jobdetail",
        ]
        bad_kw = [
            "about", "culture", "benefits", "leadership", "story", "teams",
            "working-at", "diversity", "contact", "login", "register",
            "newsletter", "subscribe", "cookies", "terms", "privacy",
            "settings", "find-job", "explore", "work-at",
        ]
        page_kw = ["next", "weiter", "suivant", "page=", "/page/", "?p=", "&page=", "offset="]

        generic_labels = {
            "apply now", "view job", "read more", "learn more", "apply",
            "mehr erfahren", "details", "click here", "show more", "zur stelle",
            "job details", "view details",
        }

        base_netloc = urlparse(page_url).netloc

        for a in soup.find_all("a", href=True):
            href = a["href"].strip()
            text = " ".join(a.get_text().split())

            if not href or href.startswith("#") or href.startswith("mailto:"):
                continue

            absolute = normalize(urljoin(page_url, href))
            parsed = urlparse(absolute)
            link_domain = parsed.netloc

            # Allow: same domain OR known ATS domain
            is_same_domain = link_domain == base_netloc
            is_ats = any(ats in link_domain for ats in ats_domains)
            if not is_same_domain and not is_ats:
                continue

            hl = absolute.lower()
            tl = text.lower()

            # Pagination detection
            if any(pk in hl or pk in tl for pk in page_kw):
                next_pages.append(absolute)
                continue

            is_job = any(k in hl or k in tl for k in job_kw)
            is_bad = any(b in hl or b in tl for b in bad_kw)
            if not is_job or is_bad:
                continue

            # Clean title
            title = text.strip()
            if not title or tl in generic_labels or len(title) < 5:
                # Try URL slug as fallback title
                parts = [p for p in parsed.path.split("/") if p]
                if parts:
                    slug = parts[-1].replace("-", " ").replace("_", " ")
                    slug = re.sub(r"\.(html?|php|aspx?)$", "", slug, flags=re.I)
                    if len(slug) > 10:
                        title = slug.title()
                    else:
                        continue
            if len(title) > 8 and absolute not in seen_links:
                seen_links.add(absolute)
                results.append(SearchResult(
                    title=title[:120],
                    company=company_hint,
                    url=absolute,
                    snippet="",
                    source=f"direct_{source_name}",
                    source_db_id=None,
                ))

            if len(results) >= 60:
                break

        # Structure first (app/services/listing_links.py): the postings are the
        # largest group of same-shaped, identified links. The keyword pass above
        # stays as a second opinion so no source that works today loses a job;
        # its menu links are refused at storage, as before.
        from app.services.listing_links import anchors_from_html, posting_links

        def same_site(netloc: str) -> bool:
            a, b = netloc.lower().split("."), base_netloc.lower().split(".")
            return a[-2:] == b[-2:] or any(ats in netloc for ats in ats_domains)

        structural = []
        for post in posting_links(anchors_from_html(soup, page_url), page_url):
            url = normalize(post.url)
            if not same_site(urlparse(url).netloc) or url in seen_before or url in {r.url for r in structural}:
                continue
            seen_links.add(url)
            structural.append(SearchResult(title=post.title[:120], company=company_hint, url=url,
                                           snippet="", source=f"direct_{source_name}", source_db_id=None))
        if structural:
            known = {r.url for r in structural}
            results = structural + [r for r in results if r.url not in known]
        return results, next_pages
