"""
Career-site capture — an employer's own jobs, read through the platform behind
its career site.

Why this exists (measured 2026-12-01): of 106 active Swiss employer sources, 75
had produced no job in 35 days — UBS, Swisscom, SBB, Roche, Novartis, Geberit,
Clariant, Endress+Hauser, Julius Bär, Logitech. 89% of new jobs came from
consolidators. The generic crawler reads HTML links, and these career sites
render their listings in JavaScript from a platform API. One adapter per
PLATFORM covers every employer on it, in every country (§0.1):

  Tier A  Workday          public CXS JSON (the API the site itself calls),
                           filtered by the site's own country facet
  Tier B  SmartRecruiters  public postings API, filtered by country
  Tier C  SuccessFactors   classic search page + RSS feed (newest, full text)
  Tier D  any site         sitemap + schema.org JobPosting on each job page —
                           the data employers publish for Google for Jobs.
                           Covers Phenom (Roche, Straumann), Novartis and custom
                           sites. Pages already examined are remembered
                           (CareerSiteUrl) and never fetched twice (§0.5).

Rules:
- Capture records what is published in the market; relevance is Stages 3–4.
- Country comes from the posting's own data; a value that IS a country picks a
  facet (country_from_name), never a city that happens to resolve to one.
- Unknown location on a market-filtered listing is kept (§5 invariant 2);
  a posting that positively names another country is not.
- Every adapter stops at its deadline and returns what it read.
- posted_at only from a real source date (§5 invariant 10).
"""

from __future__ import annotations

import json
import logging
import re
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from email.utils import parsedate_to_datetime
from typing import Dict, Iterable, List, Optional, Set, Tuple
from urllib.parse import quote_plus, urljoin, urlparse

import requests

from app.services.country_resolver import country_from_name, iso2_for, normalize_country
from app.services.discovery_engine import SearchResult

logger = logging.getLogger(__name__)

from app.services.http_identity import browser_headers, response_text
from app.services.posting_text import best_body
_TIMEOUT = 12
_LOCALE_SEG = re.compile(r"^[a-z]{2}(?:[-_][A-Za-z]{2})?$")


# ── Plumbing ────────────────────────────────────────────────────────────────

@dataclass
class CaptureReport:
    platform: Optional[str] = None
    tier: Optional[str] = None
    results: List[SearchResult] = field(default_factory=list)
    examined: int = 0
    stop_reason: str = "complete"

    def summary(self) -> str:
        return (f"{self.platform or 'no platform'} via {self.tier or '-'}: "
                f"{len(self.results)} in market, {self.examined} examined, stopped: {self.stop_reason}")


class _Deadline:
    def __init__(self, seconds: float):
        self.end = time.monotonic() + seconds

    @property
    def passed(self) -> bool:
        return time.monotonic() >= self.end


def _host(url: Optional[str]) -> str:
    u = (url or "").strip()
    if u and "://" not in u:
        u = "https://" + u
    return (urlparse(u).hostname or "").lower()


def _host_is(url: str, domain: str) -> bool:
    h = _host(url)
    return h == domain or h.endswith("." + domain)


def _get(session: requests.Session, url: str, **kw) -> Optional[requests.Response]:
    try:
        r = session.get(url, timeout=_TIMEOUT, **kw)
        return r if r.status_code == 200 else None
    except requests.RequestException:
        return None


def _session() -> requests.Session:
    s = requests.Session()
    s.headers.update(browser_headers())
    return s


def _clean(html_text: Optional[str]) -> Optional[str]:
    from app.services.ingestion_service import _clean_api_description
    return _clean_api_description(html_text)


def _date(value) -> Optional[datetime]:
    if not value:
        return None
    s = str(value).strip()
    try:                                   # 2026-12-01, 2026-12-01T10:00:00Z
        return datetime.fromisoformat(s.replace("Z", "+00:00")).replace(tzinfo=None)
    except ValueError:
        pass
    for fmt in ("%m/%d/%y", "%d.%m.%Y", "%d.%m.%y", "%b %d, %Y", "%d %b %Y"):
        try:
            return datetime.strptime(s, fmt)
        except ValueError:
            continue
    try:                                   # RSS: Tue, 01 Dec 2026 2:00:00 GMT
        return parsedate_to_datetime(s).replace(tzinfo=None)
    except (TypeError, ValueError):
        return None


def _in_market(location_text: Optional[str], market: str, *, unknown_ok: bool) -> bool:
    """True if the text names the market, or names nothing and unknown is allowed."""
    country = normalize_country(location_text) if location_text else None
    if country is None:
        return unknown_ok
    return country == market


# ── Platform detection ──────────────────────────────────────────────────────

@dataclass
class Platform:
    name: str                 # workday | smartrecruiters | successfactors | sitemap
    base: str                 # site root or API root
    params: Dict[str, str] = field(default_factory=dict)


def workday_from_url(url: str) -> Optional[Platform]:
    """https://<tenant>.wdN.myworkdayjobs.com/[<locale>/]<site>[...]"""
    h = _host(url)
    if not h.endswith(".myworkdayjobs.com"):
        return None
    tenant = h.split(".")[0]
    segs = [s for s in urlparse(url if "://" in url else "https://" + url).path.split("/") if s]
    segs = [s for s in segs if not _LOCALE_SEG.match(s)]
    if not segs or segs[0] in ("job", "wday"):
        return None
    return Platform("workday", f"https://{h}", {"tenant": tenant, "site": segs[0]})


def smartrecruiters_from_url(url: str) -> Optional[Platform]:
    h = _host(url)
    if h not in ("careers.smartrecruiters.com", "jobs.smartrecruiters.com"):
        return None
    segs = [s for s in urlparse(url).path.split("/") if s]
    if not segs:
        return None
    return Platform("smartrecruiters", "https://api.smartrecruiters.com", {"company": segs[0]})


_WORKDAY_LINK = re.compile(r"https?://([\w-]+\.wd\d+\.myworkdayjobs\.com/[\w/-]+)", re.I)
_SR_LINK = re.compile(r"https?://(?:careers|jobs)\.smartrecruiters\.com/([\w-]+)", re.I)
# SuccessFactors Recruiting Marketing ("j2w") sites run on the employer's own host.
_SF_MARKERS = ("/services/rss/job", "j2w.", "jobTitle-link", "rmk-", "successfactors")


def detect_platform(url: str, html: Optional[str]) -> Optional[Platform]:
    """The platform behind a career site: by host, then by the page's own links."""
    for f in (workday_from_url, smartrecruiters_from_url):
        p = f(url)
        if p:
            return p
    if not html:
        return None
    m = _WORKDAY_LINK.search(html)
    if m:
        p = workday_from_url("https://" + m.group(1))
        if p:
            return p
    m = _SR_LINK.search(html)
    if m and m.group(1).lower() not in ("js", "static", "img"):
        return Platform("smartrecruiters", "https://api.smartrecruiters.com", {"company": m.group(1)})
    low = html.lower()
    if sum(1 for k in _SF_MARKERS if k.lower() in low) >= 2:
        u = urlparse(url if "://" in url else "https://" + url)
        return Platform("successfactors", f"{u.scheme}://{u.netloc}")
    return None


# ── Tier A: Workday ─────────────────────────────────────────────────────────

def _workday_country_facet(facets: Iterable[dict], market: str) -> Optional[Tuple[str, str]]:
    """(facetParameter, id) of the value that IS the market country. Recurses into
    grouped facets (Logitech nests countries under locationMainGroup)."""
    for f in facets or []:
        param = f.get("facetParameter")
        for v in f.get("values") or []:
            if v.get("facetParameter") and v.get("values"):
                hit = _workday_country_facet([v], market)
                if hit:
                    return hit
            elif country_from_name(v.get("descriptor")) == market and v.get("id"):
                return param, v["id"]
    return None


def _workday_detail_country(info: dict) -> Optional[str]:
    """The posting's own country: ISO code first, then the descriptor. Returns
    the raw country (canonical if supported, else its descriptor) or None."""
    jp = info.get("jobPostingInfo") or {}
    req_c = ((jp.get("jobRequisitionLocation") or {}).get("country") or {})
    for v in (req_c.get("alpha2Code"), req_c.get("descriptor"), (jp.get("country") or {}).get("descriptor")):
        if v:
            return country_from_name(v) or str(v)
    return None


def parallel_until(fn, jobs: list, deadline: "_Deadline", report: "CaptureReport", workers: int = 6):
    """Run fn over jobs on a small pool, yielding results as they finish, and
    stop submitting at the deadline. Six per source keeps a portal's load polite
    while a 1,200-job site converges in days, not weeks."""
    from concurrent.futures import ThreadPoolExecutor, as_completed
    if not jobs:
        return
    with ThreadPoolExecutor(max_workers=workers) as pool:
        it = iter(jobs)
        running = set()
        for job in it:
            running.add(pool.submit(fn, job))
            if len(running) >= workers:
                break
        while running:
            done = next(as_completed(running))
            running.discard(done)
            report.examined += 1
            yield done.result()
            if deadline.passed:
                report.stop_reason = "time budget (the rest next run)"
                continue
            nxt = next(it, None)
            if nxt is not None:
                running.add(pool.submit(fn, nxt))


#: Workday site ids tried when the one in the source URL publishes nothing
#: (Julius Bär's /en/jobs is an empty board; its public one is "External").
_WORKDAY_SITE_FALLBACKS = ("External", "external", "Careers", "careers", "ExternalCareers")


def _workday_post(s: requests.Session, cxs: str, body: dict) -> Optional[dict]:
    try:
        r = s.post(f"{cxs}/jobs", json=body, timeout=_TIMEOUT)
        return r.json() if r.status_code == 200 else None
    except (requests.RequestException, ValueError):
        return None


def capture_workday(p: Platform, market: str, deadline: _Deadline, known: Set[str],
                    max_jobs: int, company_hint: Optional[str], report: CaptureReport,
                    source_id: Optional[int] = None, recheck_days: int = 30) -> List[SearchResult]:
    s = _session()
    s.headers.update({"Accept": "application/json", "Content-Type": "application/json"})
    body = {"appliedFacets": {}, "limit": 20, "offset": 0, "searchText": ""}
    site = p.params["site"]
    cxs = f"{p.base}/wday/cxs/{p.params['tenant']}/{site}"
    first = _workday_post(s, cxs, body)
    if first is not None and not first.get("total"):
        for alt in _WORKDAY_SITE_FALLBACKS:
            if alt == site:
                continue
            alt_cxs = f"{p.base}/wday/cxs/{p.params['tenant']}/{alt}"
            alt_first = _workday_post(s, alt_cxs, body)
            if alt_first and alt_first.get("total"):
                site, cxs, first = alt, alt_cxs, alt_first
                break
    if not first:
        report.stop_reason = "Workday API unavailable"
        return []
    facet = _workday_country_facet(first.get("facets"), market)
    if facet:
        body["appliedFacets"] = {facet[0]: [facet[1]]}
    report.tier = "workday_cxs" + ("" if facet else " (country from each posting)")

    listings: List[dict] = []
    offset = 0
    while not deadline.passed and len(listings) < max_jobs * (1 if facet else 4):
        body["offset"] = offset
        data = _workday_post(s, cxs, body)
        page = (data or {}).get("jobPostings") or []
        if not page:
            break
        listings.extend(page)
        offset += len(page)
        if len(page) < 20:
            break

    def url_of(item):
        return f"{p.base}/{site}{item.get('externalPath')}"
    urls = [url_of(i) for i in listings if i.get("externalPath")]
    known.preload(urls)
    remembered = set() if facet else _remembered([u for u in urls if u not in known], recheck_days)

    results: List[SearchResult] = []
    memory: List[Tuple[str, Optional[int], str, Optional[str]]] = []
    pending: List[tuple] = []
    for item in listings:
        path = item.get("externalPath")
        if not path or len(results) >= max_jobs:
            continue
        url = url_of(item)
        loc = item.get("locationsText") or ""
        listed = normalize_country(loc) if loc else None
        if listed and listed != market:          # the listing itself names another country
            continue
        if url in remembered:
            continue
        res = SearchResult(title=item.get("title") or "Unknown", company=company_hint, url=url,
                           snippet=loc, source="career_site:workday", location=loc)
        if url in known:                         # captured as in-market by an earlier run
            results.append(res)
            continue
        pending.append((res, path, listed))

    def fetch(job):
        d = _get(s, f"{cxs}{job[1]}")
        try:
            return job, (d.json() if d else {}) or {}
        except ValueError:
            return job, {}

    for (res, path, listed), info in parallel_until(fetch, pending, deadline, report):
        if len(results) >= max_jobs:
            break
        url, loc = res.url, res.location
        country = _workday_detail_country(info)
        if country and country != market:
            memory.append((url, source_id, "out_of_market", country[:100]))
            continue
        if not country and not facet and listed != market:
            memory.append((url, source_id, "no_data", None))   # never assert a market we cannot see
            continue
        jp = info.get("jobPostingInfo") or {}
        res.description = _clean(jp.get("jobDescription"))
        res.posted_at = _date(jp.get("startDate"))
        res.location = jp.get("location") or loc
        res.company = (info.get("hiringOrganization") or {}).get("name") or company_hint or None
        results.append(res)
    _remember(memory)
    return results


# ── Tier B: SmartRecruiters ─────────────────────────────────────────────────

def capture_smartrecruiters(p: Platform, market: str, deadline: _Deadline, known: Set[str],
                            max_jobs: int, company_hint: Optional[str], report: CaptureReport) -> List[SearchResult]:
    s = _session()
    company = p.params["company"]
    cc = (iso2_for(market) or "").lower()
    probe = _get(s, f"{p.base}/v1/companies/{company}/postings?limit=1")
    try:
        exists = bool((probe.json() if probe else {}).get("totalFound"))
    except ValueError:
        exists = False
    if not exists:
        report.stop_reason = f"SmartRecruiters company {company!r} has no postings — source URL needs checking"
        return []
    report.tier = "smartrecruiters_api"
    results: List[SearchResult] = []
    offset = 0
    while not deadline.passed and len(results) < max_jobs:
        q = f"{p.base}/v1/companies/{company}/postings?limit=100&offset={offset}" + (f"&country={cc}" if cc else "")
        r = _get(s, q)
        try:
            content = (r.json() if r else {}).get("content") or []
        except ValueError:
            content = []
        if not content:
            break
        known.preload([f"https://jobs.smartrecruiters.com/{company}/{i.get('id')}" for i in content])
        for item in content:
            report.examined += 1
            loc = item.get("location") or {}
            if country_from_name(loc.get("country")) not in (None, market):
                continue
            url = f"https://jobs.smartrecruiters.com/{company}/{item.get('id')}"
            res = SearchResult(
                title=item.get("name") or "Unknown",
                company=(item.get("company") or {}).get("name") or company_hint or None,
                url=url, snippet=loc.get("city") or "", source="career_site:smartrecruiters",
                location=", ".join(x for x in (loc.get("city"), loc.get("region")) if x),
                posted_at=_date(item.get("releasedDate")))
            if url not in known and not deadline.passed:
                d = _get(s, f"{p.base}/v1/companies/{company}/postings/{item.get('id')}")
                try:
                    secs = ((d.json() if d else {}).get("jobAd") or {}).get("sections") or {}
                except ValueError:
                    secs = {}
                text = " ".join((secs.get(k) or {}).get("text") or "" for k in
                                ("companyDescription", "jobDescription", "qualifications", "additionalInformation"))
                res.description = _clean(text)
            results.append(res)
        offset += len(content)
        if len(content) < 100:
            break
    if deadline.passed:
        report.stop_reason = "time budget"
    return results


# ── Tier C: SuccessFactors (Recruiting Marketing) ───────────────────────────

_RSS_LOC = re.compile(r"\(([^()]*)\)\s*$")


def sf_country_from_title(title: str) -> Tuple[str, Optional[str]]:
    """'Head of ESHA (Pratteln, CH)' -> ('Head of ESHA', 'Switzerland').
    The trailing parenthesis lists city, region, country code, zip; the country
    is the token that IS a country (exact), never a city match."""
    m = _RSS_LOC.search(title or "")
    if not m:
        return title, None
    tokens = [t.strip() for t in m.group(1).split(",")]
    country = next((country_from_name(t) for t in reversed(tokens) if country_from_name(t)), None)
    clean = title[:m.start()].strip() if country else title
    return clean, country


def capture_successfactors(p: Platform, market: str, deadline: _Deadline, known: Set[str],
                           max_jobs: int, company_hint: Optional[str], report: CaptureReport) -> List[SearchResult]:
    from bs4 import BeautifulSoup
    s = _session()
    by_url: Dict[str, SearchResult] = {}

    # Classic search page: server-rendered rows, paged by startrow, filtered by market.
    startrow = 0
    while not deadline.passed and len(by_url) < max_jobs:
        r = _get(s, f"{p.base}/search/?q=&locationsearch={quote_plus(market)}&startrow={startrow}")
        if not r:
            break
        soup = BeautifulSoup(response_text(r), "html.parser")
        rows = soup.select("tr.data-row")
        new = 0
        for row in rows:
            a = row.select_one("a.jobTitle-link")
            if not a or not a.get("href"):
                continue
            url = urljoin(p.base + "/", a["href"].split("?")[0])
            if url in by_url:
                continue
            loc_el = row.select_one("span.jobLocation")
            loc = loc_el.get_text(" ", strip=True) if loc_el else ""
            report.examined += 1
            if not _in_market(loc, market, unknown_ok=True):
                continue
            date_el = row.select_one("span.jobDate")
            by_url[url] = SearchResult(title=a.get_text(" ", strip=True), company=company_hint, url=url,
                                       snippet=loc, source="career_site:successfactors", location=loc,
                                       posted_at=_date(date_el.get_text(strip=True)) if date_el else None)
            new += 1
        if not rows or not new:
            break
        startrow += len(rows)
    if by_url:
        report.tier = "successfactors_search"
    elif not deadline.passed:
        # Career Site Builder: the newer SuccessFactors front end renders its
        # results in the browser from a JSON API, so the classic page has no
        # rows at all (SIG, 2026-12-02). Same platform, same employers.
        for res in capture_sf_csb(p, market, deadline, max_jobs, company_hint, report):
            by_url.setdefault(res.url, res)
        if by_url:
            report.tier = "successfactors_csb"

    # RSS: the newest postings with full text, polled every run (incremental).
    r = None if deadline.passed else _get(s, f"{p.base}/services/rss/job/?locale=en_US&keywords=")
    if r:
        items = re.findall(r"<item>(.*?)</item>", response_text(r), re.S)
        for it in items:
            def tag(name):
                m = re.search(rf"<{name}>(?:<!\[CDATA\[)?(.*?)(?:\]\]>)?</{name}>", it, re.S)
                return m.group(1).strip() if m else None
            title, country = sf_country_from_title(tag("title") or "")
            link = (tag("link") or "").replace("&amp;", "&").split("?")[0]
            if not link:
                continue
            report.examined += 1
            if country != market:      # the feed is worldwide; keep only what names the market
                continue
            res = by_url.get(link) or SearchResult(title=title, company=company_hint, url=link, snippet="",
                                                   source="career_site:successfactors")
            res.description = res.description or _clean(tag("description"))
            res.posted_at = res.posted_at or _date(tag("pubDate"))
            by_url[link] = res
        report.tier = (report.tier + "+rss") if report.tier else "successfactors_rss"
    if deadline.passed:
        report.stop_reason = "time budget"
    return list(by_url.values())


_CSB_LOCALES = ("en_US", "de_DE", "fr_FR", "it_IT", "en_GB")
_ISO_PREFIX = re.compile(r"^\s*([A-Z]{2})-\d")


def sf_location_country(location: str) -> Tuple[Optional[str], bool]:
    """Country of a Career Site Builder location, and whether one was named.

    The format is fixed — "CH-8212, Neuhausen am Rheinfall, Schweiz" — so its
    last segment IS the country: an unmappable last segment ("Niederlande")
    is a named foreign country, not silence. Only an empty location is unknown.
    """
    parts = [t.strip() for t in (location or "").split(",") if t.strip()]
    if not parts:
        return None, False
    m = _ISO_PREFIX.match(parts[0])
    for cand in (parts[-1], m.group(1) if m else None):
        c = country_from_name(cand) if cand else None
        if c:
            return c, True
    return None, len(parts) > 1


def capture_sf_csb(p: Platform, market: str, deadline: _Deadline, max_jobs: int,
                   company_hint: Optional[str], report: CaptureReport) -> List[SearchResult]:
    """SuccessFactors Career Site Builder: POST /services/recruiting/v1/jobs,
    ten per page, one posting list per locale. The listing names each job's
    location, so the market is decided without a detail fetch."""
    s = _session()
    api = f"{p.base}/services/recruiting/v1/jobs"
    out: Dict[str, SearchResult] = {}
    for locale in _CSB_LOCALES:
        page_no = 0
        while not deadline.passed and len(out) < max_jobs:
            body = {"locale": locale, "pageNumber": page_no, "sortBy": "", "keywords": "", "location": "",
                    "facetFilters": {}, "brand": "", "skills": [], "categoryId": 0, "alertId": "",
                    "rcmCandidateId": ""}
            try:
                r = s.post(api, json=body, timeout=_TIMEOUT, headers={"Accept": "application/json"})
                data = r.json() if r.status_code == 200 else {}
            except (requests.RequestException, ValueError):
                data = {}
            items = data.get("jobSearchResult") or []
            for it in items:
                job = it.get("response") or {}
                if not job.get("id") or not job.get("urlTitle"):
                    continue
                url = f"{p.base}/job/{job['urlTitle']}/{job['id']}-{locale}/"
                loc = ((job.get("jobLocationShort") or [""])[0] or "").strip()
                report.examined += 1
                country, named = sf_location_country(loc)
                if (country or named) and country != market:
                    continue
                key = str(job["id"])
                if key in out:
                    continue
                out[key] = SearchResult(title=job.get("unifiedStandardTitle") or job["urlTitle"],
                                        company=company_hint, url=url, snippet=loc,
                                        source="career_site:successfactors", location=loc,
                                        posted_at=_date(job.get("unifiedStandardStart")))
            if len(items) < 10:
                break
            page_no += 1
    return list(out.values())


# ── Tier D: sitemap + schema.org JobPosting ─────────────────────────────────

_JOB_PATH = re.compile(r"/(?:jobs?|stellen?|stellenangebote|vacanc[a-z]*|offres?|offre-emploi|"
                       r"positions?|opportunit[a-z]*|career-search/job|details)/", re.I)


def looks_like_job_url(url: str) -> bool:
    """A job page, not a listing: a job-ish path segment followed by an
    identifier (a digit, or a long hyphenated slug)."""
    path = urlparse(url).path
    from app.services.listing_links import is_editorial_path
    if is_editorial_path(path):      # /news/details/<slug>-1/ (ARYZTA's sitemap, 58 "jobs")
        return False
    m = _JOB_PATH.search(path)
    if not m:
        return False
    rest = path[m.end():].strip("/")
    return bool(rest) and (bool(re.search(r"\d", rest)) or rest.count("-") >= 3)


def _locs(xml: str) -> List[str]:
    return [u.strip().replace("&amp;", "&") for u in re.findall(r"<loc>\s*([^<]+?)\s*</loc>", xml)]


def sitemap_job_urls(s: requests.Session, site_url: str, deadline: _Deadline,
                     max_sitemaps: int = 25) -> List[str]:
    """Job-page URLs from the site's sitemaps (robots.txt first). Where a site
    keeps one sitemap per language, those under the source URL's own path
    prefix are preferred, so each job is read once rather than once per locale."""
    u = urlparse(site_url if "://" in site_url else "https://" + site_url)
    root = f"{u.scheme}://{u.netloc}"
    robots = _get(s, f"{root}/robots.txt")
    queue = re.findall(r"(?im)^\s*sitemap:\s*(\S+)", response_text(robots)) if robots else []
    if not queue:
        queue = [f"{root}/sitemap.xml", f"{root}/sitemap_index.xml"]
    prefix = "/".join(x for x in u.path.split("/")[:3] if x)
    if prefix:
        preferred = [q for q in queue if urlparse(q).path.lstrip("/").startswith(prefix)]
        queue = preferred or queue
    seen_maps: Set[str] = set()
    jobs: List[str] = []
    while queue and len(seen_maps) < max_sitemaps and not deadline.passed:
        sm = queue.pop(0)
        if sm in seen_maps:
            continue
        seen_maps.add(sm)
        r = _get(s, sm)
        if not r:
            continue
        locs = _locs(response_text(r))
        if "<sitemapindex" in response_text(r):
            queue.extend(locs)
            continue
        jobs.extend(x for x in locs if looks_like_job_url(x))
    return dedupe_locales(jobs)


def _locale_free_key(url: str) -> str:
    """The URL with language/locale path segments removed ("/de-li/", "/en/", "-en/")."""
    u = urlparse(url)
    segs = [re.sub(r"-[a-z]{2}(?:-[a-z]{2})?$", "", x) for x in u.path.split("/")
            if x and not _LOCALE_SEG.match(x)]
    return u.netloc + "/" + "/".join(segs)


def dedupe_locales(urls: List[str]) -> List[str]:
    """Hilti lists every job once per locale (10,231 URLs for ~1,000 jobs); a
    job is read once, from the first locale the sitemap lists."""
    seen: Set[str] = set()
    out: List[str] = []
    for u in urls:
        k = _locale_free_key(u)
        if k not in seen:
            seen.add(k)
            out.append(u)
    return out


def jsonld_postings(html: str) -> List[dict]:
    """The page's schema.org JobPosting nodes."""
    from app.services.job_enrichment import JobEnrichmentService
    out: List[dict] = []
    for m in re.finditer(r'<script[^>]+application/ld\+json[^>]*>(.*?)</script>', html, re.S | re.I):
        try:
            data = json.loads(m.group(1).strip())
        except Exception:
            continue
        out.extend(n for n in JobEnrichmentService._iter_nodes(data)
                   if "JobPosting" in str(n.get("@type", "")))
    return out


def jsonld_countries(html: str) -> List[str]:
    """Countries named by a page's JobPosting jobLocation(s): the canonical name
    when supported, otherwise the country as written ("CN", "Philippines") — a
    named foreign country is evidence the job is out of market, not "no data"."""
    out: List[str] = []
    for node in jsonld_postings(html):
        locs = node.get("jobLocation")
        for loc in (locs if isinstance(locs, list) else [locs]):
            addrs = (loc or {}).get("address") if isinstance(loc, dict) else None
            for addr in (addrs if isinstance(addrs, list) else [addrs]):
                if not isinstance(addr, dict):
                    continue
                c = addr.get("addressCountry")
                c = c.get("name") if isinstance(c, dict) else c
                found = country_from_name(c) or normalize_country(
                    ", ".join(str(addr.get(k) or "") for k in ("addressLocality", "addressRegion"))) \
                    or (str(c).strip() if c and str(c).strip() else None)
                if found:
                    out.append(found)
    return out


def _remembered(urls: List[str], recheck_days: int) -> Set[str]:
    """URLs examined recently and not in market (one IN query)."""
    if not urls:
        return set()
    from app.models.database import SessionLocal, CareerSiteUrl
    db = SessionLocal()
    try:
        cutoff = datetime.utcnow() - timedelta(days=recheck_days)
        out: Set[str] = set()
        for i in range(0, len(urls), 500):
            out.update(u for (u,) in db.query(CareerSiteUrl.url).filter(
                CareerSiteUrl.url.in_(urls[i:i + 500]), CareerSiteUrl.checked_at >= cutoff))
        return out
    finally:
        db.close()


def _remember(rows: List[Tuple[str, Optional[int], str, Optional[str]]]) -> None:
    if not rows:
        return
    from app.models.database import SessionLocal, CareerSiteUrl
    db = SessionLocal()
    try:
        for url, source_id, verdict, country in rows:
            db.merge(CareerSiteUrl(url=url[:1000], source_id=source_id, verdict=verdict,
                                   country=country, checked_at=datetime.utcnow()))
        db.commit()
    except Exception as e:
        db.rollback()
        logger.warning(f"[career-site] could not record examined pages: {e}")
    finally:
        db.close()


def capture_sitemap(site_url: str, market: str, deadline: _Deadline, known: Set[str], max_fetches: int,
                    company_hint: Optional[str], source_id: Optional[int], report: CaptureReport,
                    recheck_days: int, allow_local_fallback: bool = True) -> List[SearchResult]:
    from app.services.job_enrichment import JobEnrichmentService
    s = _session()
    urls = sitemap_job_urls(s, site_url, deadline)
    if not urls:
        report.stop_reason = "no job pages in sitemap"
        return []
    report.tier = "sitemap_jsonld"
    known.preload(urls)
    todo = [u for u in urls if u not in known]
    # Known postings are still in the sitemap: report them, or every one of them
    # looks withdrawn and the source looks unproductive (City of Zurich: 462
    # live jobs, all struck as absent, 2026-12-03).
    still_listed = [SearchResult(title=t, url=u, snippet="", source="career_site:sitemap")
                    for u, t in _known_titles([u for u in urls if u in known]).items()]
    skip = _remembered(todo, recheck_days)
    todo = [u for u in todo if u not in skip]
    parser = JobEnrichmentService()
    results: List[SearchResult] = []
    memory: List[Tuple[str, Optional[int], str, Optional[str]]] = []
    def fetch(url):
        return url, _get(s, url)

    # Recruiter boards never use it: their sitemaps mix postings with category
    # pages, and an unknown employer plus an unknown place asserts too little.
    local_site = allow_local_fallback and is_local_site(site_url, market) and not _has_foreign_verdicts(source_id)
    for url, r in parallel_until(fetch, todo[:max_fetches], deadline, report):
        if not r:
            continue
        countries = jsonld_countries(response_text(r))
        if not countries and local_site:
            # A site on the market's own domain that has never shown a foreign
            # job (a city, a canton, a Swiss SME): unknown location is not a
            # reason to exclude (§5 invariant 2). The page text is the body.
            res = page_listing(response_text(r), url, company_hint, parser)
            if res:
                results.append(res)
            continue
        if not countries:
            memory.append((url, source_id, "no_data", None))
            continue
        if market not in countries:
            memory.append((url, source_id, "out_of_market", countries[0]))
            continue
        e = parser._from_jsonld(response_text(r))
        title = next((str(n.get("title")).strip() for n in jsonld_postings(response_text(r)) if n.get("title")), None)
        results.append(SearchResult(
            title=title or "Unknown",
            company=e.company or company_hint, url=url, snippet=e.location or "",
            source="career_site:sitemap", location=e.location,
            description=best_body(e.description, parser._readable_text(response_text(r)), title),
            posted_at=e.posted_at))
    if len(todo) > max_fetches and not deadline.passed:
        report.stop_reason = f"page cap ({len(todo) - max_fetches} left for the next run)"
    _remember(memory)
    return results + still_listed


#: The market's own country-code top-level domain.
def _cctld(market: str) -> Optional[str]:
    code = iso2_for(market)
    return {"GB": "uk"}.get(code, (code or "").lower()) or None


def is_local_site(url: str, market: str) -> bool:
    """A career site on the market's ccTLD (stadt-zuerich.ch for Switzerland)."""
    tld = _cctld(market)
    return bool(tld) and _host(url).endswith("." + tld)


def _has_foreign_verdicts(source_id: Optional[int]) -> bool:
    if source_id is None:
        return False
    from app.models.database import SessionLocal, CareerSiteUrl
    db = SessionLocal()
    try:
        return db.query(CareerSiteUrl).filter(CareerSiteUrl.source_id == source_id,
                                              CareerSiteUrl.verdict == "out_of_market").first() is not None
    finally:
        db.close()


#: Words that make a page title a LISTING of jobs, not one posting — plural and
#: category forms, multilingual (data, not logic: §0.1). Michael Page's
#: "Engineering Manufacturing jobs in …" and Randstad's "<Employer> Jobs &
#: Stellen" pages sit in the same sitemap as the postings.
LISTING_TITLE_WORDS = (
    "jobs", "stellen", "stellenangebote", "stellenanzeigen", "vacancies", "offres d'emploi",
    "offres", "emplois", "offerte di lavoro", "karriere", "careers", "job search", "jobsuche",
)
_LISTING_TITLE = re.compile(r"(?<![\w-])(" + "|".join(re.escape(w) for w in LISTING_TITLE_WORDS) + r")(?![\w-])", re.I)


def reads_like_listing(title: str) -> bool:
    return bool(_LISTING_TITLE.search(title or ""))


def page_listing(html: str, url: str, company_hint: Optional[str], parser) -> Optional[SearchResult]:
    """A listing from a job page without structured data: title from og:title,
    <h1> or <title>; the readable text as the body."""
    title = None
    for pat in (r'<meta[^>]+property="og:title"[^>]+content="([^"]+)"', r"<h1[^>]*>(.*?)</h1>",
                r"<title[^>]*>(.*?)</title>"):
        m = re.search(pat, html, re.S | re.I)
        if m:
            title = re.sub(r"<[^>]+>|\s+", " ", m.group(1)).strip()
            if title:
                break
    text = parser._readable_text(html)
    if not title or not text or len(text) < 200 or reads_like_listing(title):
        return None
    return SearchResult(title=title[:300], company=company_hint, url=url, snippet="",
                        source="career_site:sitemap", description=text[:20000])


#: Workday's legal-entity prefixes: "CH12 Lonza AG", "CH10 - BJB Bank …", "442 LEU - Logitech Europe SA".
_ENTITY_CODE = re.compile(r"^\s*(?:[A-Z]{2}\d{1,4}|\d{2,5}(?:\s+[A-Z]{2,5})?)\s*(?:-\s*(?:[A-Z]{2,5}\s+)?)?(?=\S)")


def clean_employer_name(name: Optional[str]) -> Optional[str]:
    """The employer as a person would write it: no internal entity code, no
    "Careers" suffix ("Hilti Careers" -> "Hilti")."""
    if not name or not str(name).strip():
        return None
    n = _ENTITY_CODE.sub("", str(name).strip())
    n = re.sub(r"\s+(?:careers?|jobs?|karriere)\s*$", "", n, flags=re.I).strip(" -–|")
    return n or None


def is_same_org(a: Optional[str], b: Optional[str]) -> bool:
    """'Hays AG' and 'Hays Switzerland' are one organisation (employer_core)."""
    from app.services.application_status import employer_core
    ca = employer_core(employer_from_source_name(a) or a or "")
    cb = employer_core(employer_from_source_name(b) or b or "")
    if not ca or not cb:
        return False
    ta, tb = ca.split()[:2], cb.split()[:2]
    n = min(len(ta), len(tb))
    # The leading name tokens must agree: "Swiss Re" is not "Swiss IT Recruitment".
    return ta[:n] == tb[:n] and len(" ".join(ta[:n])) >= 4


def dedupe_results(results: List[SearchResult]) -> List[SearchResult]:
    """One job, one result: the same posting reached under two locale URLs
    (Hilti /de-ch/ and /en-ch/) is kept once. Same title and place but a
    different body are different jobs and both stay."""
    seen: Set[tuple] = set()
    out: List[SearchResult] = []
    for r in results:
        key = ((r.title or "").strip().lower(), (r.location or "").strip().lower(),
               re.sub(r"\s+", " ", (r.description or "")[:300]).strip().lower())
        if key in seen:
            continue
        seen.add(key)
        out.append(r)
    return out


_SOURCE_NAME_NOISE = re.compile(
    r"\b(careers?|jobs?|karriere|stellen(?:angebote)?|emplois?|offres?|vacancies|"
    r"open positions|recruiting|portal)\b", re.I)


def employer_from_source_name(name: Optional[str]) -> Optional[str]:
    """'UBS Careers Switzerland' -> 'UBS'; 'Julius Bär Gruppe AG' unchanged.
    Only a fallback: the posting's own hiringOrganization wins when present.
    A country is dropped only by its full name — "IT" is a department, not Italy."""
    if not name:
        return None
    if re.search(r"\w\.\w{2,}", name.split("(")[0]):   # "Jobs.zh.ch" is a site, not an employer
        return None
    cleaned = _SOURCE_NAME_NOISE.sub(" ", re.sub(r"\([^)]*\)", " ", name))
    words = [w for w in re.split(r"\s+", cleaned)
             if w and not (len(w.strip("(),-")) > 3 and country_from_name(w.strip("(),-")))]
    out = re.sub(r"\(\s*\)", "", " ".join(words)).strip(" -–|(),")
    return out or None


# ── Entry point ─────────────────────────────────────────────────────────────

def _known_urls(urls: List[str]) -> Set[str]:
    """Which of these posting URLs are already in the catalogue."""
    return set(_known_titles(urls))


def _known_titles(urls: List[str]) -> Dict[str, str]:
    """{url: stored title} for the URLs already in the catalogue (one IN query per 500)."""
    if not urls:
        return {}
    from app.models.database import SessionLocal, JobOpportunity
    db = SessionLocal()
    try:
        out: Dict[str, str] = {}
        for i in range(0, len(urls), 500):
            out.update((u, t) for u, t in db.query(JobOpportunity.application_url, JobOpportunity.title).filter(
                JobOpportunity.application_url.in_(urls[i:i + 500])))
        return out
    finally:
        db.close()


def capture_career_site(source_name: str, url: str, market_hint: str, company_hint: Optional[str] = None,
                        source_id: Optional[int] = None, recruiter_name: Optional[str] = None) -> CaptureReport:
    """Capture an employer career site's in-market jobs. Never raises."""
    from app.config import (CAREER_SITE_BUDGET_S, CAREER_SITE_MAX_JOBS,
                            CAREER_SITE_MAX_PAGE_FETCHES, CAREER_SITE_RECHECK_DAYS)
    report = CaptureReport()
    market = normalize_country(market_hint)
    if not market:
        report.stop_reason = f"unsupported market {market_hint!r}"
        return report
    deadline = _Deadline(CAREER_SITE_BUDGET_S)
    try:
        s = _session()
        page = None if (workday_from_url(url) or smartrecruiters_from_url(url)) else _get(s, url)
        # Detect on the address the site actually answered from: group.schindler.com
        # redirects to job.schindler.com, where the platform lives.
        platform = detect_platform(page.url if page else url, response_text(page) if page else None)
        report.platform = platform.name if platform else None
        known = _KnownSet()
        if platform and platform.name == "workday":
            report.results = capture_workday(platform, market, deadline, known, CAREER_SITE_MAX_JOBS,
                                             company_hint, report, source_id, CAREER_SITE_RECHECK_DAYS)
        elif platform and platform.name == "smartrecruiters":
            report.results = capture_smartrecruiters(platform, market, deadline, known, CAREER_SITE_MAX_JOBS,
                                                     company_hint, report)
        elif platform and platform.name == "successfactors":
            report.results = capture_successfactors(platform, market, deadline, known, CAREER_SITE_MAX_JOBS,
                                                    company_hint, report)
        if not report.results and not deadline.passed and (not platform or platform.name == "successfactors"):
            report.platform = report.platform or "sitemap"
            report.results = capture_sitemap(page.url if page else url, market, deadline, known,
                                             CAREER_SITE_MAX_PAGE_FETCHES, company_hint, source_id,
                                             report, CAREER_SITE_RECHECK_DAYS,
                                             allow_local_fallback=not recruiter_name)
        for r in report.results:
            r.company = clean_employer_name(r.company)
        report.results = dedupe_results(report.results)
        if recruiter_name:
            for r in report.results:
                if r.company and is_same_org(r.company, recruiter_name):
                    r.company = None      # the recruiter is not the employer (inv. 6)
    except Exception as e:      # a capture failure must not break the run
        logger.warning(f"[career-site] {source_name}: {e}")
        report.stop_reason = f"error: {e}"
    logger.info(f"[career-site] {source_name}: {report.summary()}")
    return report


class _KnownSet:
    """Membership against the catalogue, batched: the first test of a URL loads
    it with its neighbours rather than one query per URL (§0.4)."""

    def __init__(self):
        self._cache: Dict[str, bool] = {}

    def preload(self, urls: List[str]) -> None:
        missing = [u for u in urls if u not in self._cache]
        hits = _known_urls(missing)
        for u in missing:
            self._cache[u] = u in hits

    def __contains__(self, url: str) -> bool:
        if url not in self._cache:
            self.preload([url])
        return self._cache[url]
