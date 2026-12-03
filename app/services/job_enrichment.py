"""
Job Enrichment — fetch the real posting text for stored jobs.

Bulk ingestion captures a link and a title but never the posting body: only
2 of 1,161 live jobs in a real database had a description. That starves four
of the seven ranking signals (skills, experience overlap, domain, location),
so scores clustered at the base value and ranking was effectively
title-matching. It also left 393 jobs with company "Unknown", because a portal
scrape cannot see the employer from a listing page.

schema.org JobPosting JSON-LD is the high-value path — roughly a quarter of
pages carry it, and one parse yields description, employer, location AND the
real posting date (which the app has never captured; "Posted Within" filters
on scrape time instead). Falls back to readable page text.

Deliberately runs as a background task over a bounded set: enrichment is only
worth paying for on jobs that passed the eligibility gate.
"""

import asyncio
import json
import logging
import re
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Dict, List, Optional

import requests
from bs4 import BeautifulSoup

from app.config import MIN_DESCRIPTION_CHARS

logger = logging.getLogger(__name__)

from app.services.http_identity import browser_headers, response_text

MAX_DESCRIPTION_CHARS = 20000


@dataclass
class EnrichedJob:
    description: Optional[str] = None
    company: Optional[str] = None
    location: Optional[str] = None
    posted_at: Optional[datetime] = None
    source: str = "none"        # jsonld | text | none

    @property
    def has_content(self) -> bool:
        return bool(self.description and len(self.description) > 120)


class JobEnrichmentService:
    """Fetch and parse a single job posting page."""

    def __init__(self, timeout: int = 20):
        self.timeout = timeout

    # ── Public ───────────────────────────────────────────────────────────────

    def fetch(self, url: str) -> EnrichedJob:
        try:
            resp = requests.get(url, headers=browser_headers(),
                                timeout=self.timeout, allow_redirects=True)
        except requests.RequestException as e:
            logger.debug(f"Enrichment fetch failed for {url}: {e}")
            return EnrichedJob()

        if resp.status_code != 200 or not resp.text:
            return EnrichedJob()

        html = response_text(resp)

        # Preferred: structured data. Authoritative and cheap.
        enriched = self._from_jsonld(html)
        text = self._readable_text(html)
        from app.services.posting_text import best_body
        if enriched.has_content and best_body(enriched.description, text) == enriched.description.strip():
            return enriched

        # The page text: no structured data, or only a summary in it.
        if text and len(text) > 120:
            return EnrichedJob(
                description=text[:MAX_DESCRIPTION_CHARS],
                company=enriched.company,
                location=enriched.location,
                posted_at=enriched.posted_at,
                source="text",
            )
        return enriched

    # ── Parsing ──────────────────────────────────────────────────────────────

    def _from_jsonld(self, html: str) -> EnrichedJob:
        """Parse schema.org JobPosting — description, employer, location, date."""
        out = EnrichedJob()
        for m in re.finditer(
            r'<script[^>]+type=["\']application/ld\+json["\'][^>]*>(.*?)</script>',
            html, re.S | re.I,
        ):
            try:
                data = json.loads(m.group(1).strip())
            except Exception:
                continue

            for node in self._iter_nodes(data):
                if "JobPosting" not in str(node.get("@type", "")):
                    continue

                desc = node.get("description")
                if desc and not out.description:
                    # JSON-LD descriptions are usually HTML fragments.
                    out.description = self._strip_html(str(desc))[:MAX_DESCRIPTION_CHARS]
                    out.source = "jsonld"

                org = node.get("hiringOrganization")
                if isinstance(org, dict) and org.get("name") and not out.company:
                    out.company = str(org["name"]).strip()[:255]
                elif isinstance(org, str) and not out.company:
                    out.company = org.strip()[:255]

                loc = node.get("jobLocation")
                if not out.location:
                    out.location = self._location_from(loc)

                if not out.posted_at:
                    out.posted_at = self._parse_date(node.get("datePosted"))
        return out

    @staticmethod
    def _iter_nodes(data: Any):
        """JSON-LD may be an object, a list, or an @graph wrapper."""
        stack = [data]
        while stack:
            node = stack.pop()
            if isinstance(node, list):
                stack.extend(node)
            elif isinstance(node, dict):
                yield node
                if "@graph" in node:
                    stack.append(node["@graph"])

    @staticmethod
    def _location_from(loc: Any) -> Optional[str]:
        if isinstance(loc, list):
            loc = loc[0] if loc else None
        if isinstance(loc, dict):
            addr = loc.get("address")
            if isinstance(addr, dict):
                for key in ("addressLocality", "addressRegion", "addressCountry"):
                    val = addr.get(key)
                    if isinstance(val, dict):
                        val = val.get("name")
                    if val:
                        return str(val).strip()[:255]
            if loc.get("name"):
                return str(loc["name"]).strip()[:255]
        elif isinstance(loc, str):
            return loc.strip()[:255]
        return None

    @staticmethod
    def _parse_date(value: Any) -> Optional[datetime]:
        """
        Real posting date. The app has never captured this — "Posted Within"
        filters first_seen_at (scrape time), so a three-month-old posting
        scraped today looks brand new.
        """
        if not value:
            return None
        try:
            dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
            return dt.replace(tzinfo=None) if dt.tzinfo else dt
        except Exception:
            return None

    @staticmethod
    def _strip_html(fragment: str) -> str:
        text = BeautifulSoup(fragment, "html.parser").get_text(" ")
        return re.sub(r"\s+", " ", text).strip()

    @staticmethod
    def _readable_text(html: str) -> str:
        """Body text with chrome removed."""
        soup = BeautifulSoup(html, "html.parser")
        for tag in soup(["script", "style", "nav", "header", "footer",
                         "noscript", "form", "aside"]):
            tag.decompose()

        def text_of(node) -> str:
            return re.sub(r"\s+", " ", node.get_text(" ")).strip()

        # Prefer a main/article container when the page offers one — and when it
        # holds the posting. The first such box is often a title or a ticker:
        # akros.ch's was 29 characters and yellowshark.com's "JOB-TICKER", so
        # every posting there was stored without text (2026-12-03).
        first = (soup.find("main") or soup.find("article")
                 or soup.find(attrs={"class": re.compile(r"job|vacancy|posting", re.I)}))
        text = text_of(first) if first else ""
        if len(text) >= MIN_DESCRIPTION_CHARS:
            return text
        boxes = soup.find_all(["main", "article"])
        largest = max((text_of(b) for b in boxes), key=len, default="")
        return largest if len(largest) >= MIN_DESCRIPTION_CHARS else text_of(soup.body or soup)

    # ── Batch ────────────────────────────────────────────────────────────────

    async def fetch_many(self, urls: List[str], max_concurrent: int = 8
                         ) -> List[EnrichedJob]:
        sem = asyncio.Semaphore(max_concurrent)
        loop = asyncio.get_event_loop()

        async def one(u):
            async with sem:
                try:
                    return await loop.run_in_executor(None, self.fetch, u)
                except Exception as e:
                    logger.debug(f"enrichment error {u}: {e}")
                    return EnrichedJob()

        return await asyncio.gather(*[one(u) for u in urls])
