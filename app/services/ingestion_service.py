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


class IngestionService:
    """Fetch job listings from all active sources in the DB."""

    def __init__(self):
        self.user_agent = (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36"
        )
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
    ) -> List[SearchResult]:
        """
        Route a single source to the best available ingestion strategy.
        Called for every active source in the DB during Refresh Jobs.
        """
        url_lower = source_url.lower()

        # Tier 1 — Portal JSON APIs (instant, structured)
        if "jobs.ch" in url_lower:
            return await self._ingest_jobs_ch(location_filter, keyword)
        if "jobup.ch" in url_lower or "jobcloud.ch" in url_lower:
            return await self._ingest_jobup(location_filter, keyword)
        if "job-room.ch" in url_lower or "work.swiss" in url_lower:
            return await self._ingest_job_room(location_filter, keyword)

        # Tier 2 — ATS Public APIs (structured, no scraping needed)
        ats = self._detect_ats(source_url)
        if ats:
            return await self._ingest_ats(source_name, source_url, ats, location_filter)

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
        PER_SOURCE_TIMEOUT = 60  # seconds — prevents any one source hanging the whole pipeline

        async def safe_ingest(src):
            async with semaphore:
                try:
                    # If keyword search is available and source is a portal API, query for each target keyword
                    kw_to_use = keywords[0] if keywords and isinstance(keywords, list) and len(keywords) > 0 else ""
                    return await asyncio.wait_for(
                        self.ingest_from_source(
                            src["name"], src["url"], src.get("source_type", ""),
                            source_role=src.get("source_role"),
                            location_filter=location_filter,
                            keyword=kw_to_use,
                        ),
                        timeout=PER_SOURCE_TIMEOUT,
                    )
                except asyncio.TimeoutError:
                    logger.warning(f"Ingestion timed out after {PER_SOURCE_TIMEOUT}s: {src['name']} ({src['url']})")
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
        """Jobs.ch internal search API — returns up to 100 jobs per call."""
        url = "https://job-search-api.jobs.ch/search?rows=100&publication-date=7d"
        if keyword:
            url += f"&term={quote_plus(keyword)}"
        if location and location.lower() not in ("switzerland", ""):
            loc = "Geneva" if "romandie" in location.lower() else location
            url += f"&location={quote_plus(loc)}"

        headers = {
            "User-Agent": self.user_agent,
            "Accept": "application/json",
            "Referer": "https://www.jobs.ch/",
        }
        try:
            loop = asyncio.get_event_loop()
            resp = await loop.run_in_executor(
                None, lambda: requests.get(url, headers=headers, timeout=15)
            )
            if resp.status_code != 200:
                return []
            results = []
            for doc in resp.json().get("documents", []):
                job_id = doc.get("id")
                if not job_id:
                    continue
                title = doc.get("title", "Unknown")
                company = doc.get("company", {}).get("name", "Unknown")
                place = doc.get("place", "Switzerland")
                # publicationDate was already being read and formatted into the
                # snippet for display, then discarded as data — which is why
                # 96% of stored jobs had no posted_at.
                published = _parse_api_date(doc.get("publicationDate"))
                # Resolve jobs.ch consolidator listing to its real employer ATS URL
                # (`application_url` / `external_url`) at ingestion time whenever the detail API
                # provides one, so the database stores the employer's actual application portal!
                dest_url = f"https://www.jobs.ch/en/vacancies/detail/{job_id}/"
                try:
                    from app.services import consolidator_resolver as cr
                    ad_info = cr.fetch_jobs_ch_ad(str(job_id))
                    if ad_info and ad_info.is_open is False:
                        continue
                    if ad_info and ad_info.apply_url:
                        dest_url = ad_info.apply_url
                except Exception:
                    pass
                results.append(SearchResult(
                    title=title,
                    company=company,
                    url=dest_url,
                    snippet=f"{place} · {doc.get('publicationDate', '')}",
                    source="api_jobs.ch",
                    location=place,
                    description=_clean_api_description(
                        doc.get("text") or doc.get("description")
                    ),
                    posted_at=published,
                ))
            logger.info(f"jobs.ch API: {len(results)} results")
            return results
        except Exception as e:
            logger.error(f"jobs.ch API error: {e}")
            return []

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
        SECO / RAV Official Swiss Job-Room (job-room.ch) — Swiss Federal 5-day
        early-access portal (Stellenmeldepflicht Art. 21a AVG).
        Downloads the broad IT & Management early-access feed via Job-Room's public
        `jobadservice` REST API (with Playwright SPA interception fallback if blocked),
        returning full job descriptions and exact publication dates so the 4-Stage
        JobFinderAgent pipeline can filter, refine, and align every posting.
        """
        api_url = "https://www.job-room.ch/jobadservice/api/jobAdvertisements/_search?page=0&size=80&sort=date_desc"
        search_keywords = (
            [keyword]
            if keyword and keyword.strip()
            else ["IT", "Informatik", "Director", "Head of IT", "CIO", "CTO", "Digital", "Cloud", "AI", "ServiceNow", "SAP", "Project Manager"]
        )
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
                    description=_clean_api_description(desc_raw),
                    posted_at=pub_date,
                ))
            return out

        try:
            loop = asyncio.get_event_loop()
            resp = await loop.run_in_executor(
                None, lambda: requests.post(api_url, json=payload, headers=headers, timeout=12)
            )
            if resp.status_code == 200:
                data = resp.json()
                items = data if isinstance(data, list) else data.get("content", data.get("jobAdvertisements", []))
                results = _parse_job_room_items(items)
                if results:
                    logger.info(f"SECO Job-Room API: {len(results)} results")
                    return results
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
        headers = {"User-Agent": self.user_agent}
        try:
            loop = asyncio.get_event_loop()
            resp = await loop.run_in_executor(
                None, lambda: requests.get(url, headers=headers, timeout=15, allow_redirects=True)
            )
            return resp.text if resp.status_code == 200 else ""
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

        return results, next_pages
