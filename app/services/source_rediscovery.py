"""
Source Rediscovery — find where a job listing moved to, and PROPOSE it.

Gate 1 of source qualification found that **38 of 231 active sources return HTTP
404** — the single largest failure mode, ahead of JavaScript rendering. Probing
those confirmed the sites are alive: every site root returned 200, and Hays' root
even exposed job links. The path moved; the source did not die.

That makes this the highest yield-per-effort item in the registry. Writing a
Playwright adapter for a page that simply relocated is wasted work.

Propose, never rewrite
----------------------
Nothing here changes `JobSource.url`. A candidate is written to `proposed_url`
with the evidence that produced it, and an operator accepts or rejects it.

That constraint is the whole design. URL rediscovery is inference — a heuristic
walk over a site's navigation — and inference is exactly what must not be applied
silently to a shared registry. A wrong guess that overwrites a working URL
converts a *diagnosable* dead source into an invisible one, and nobody would know
which of the 459 rows had been quietly rewritten. Retirement has the same rule
for the same reason: mark, never delete.

How a candidate is found
------------------------
Ordered cheapest-first, stopping as soon as something convincing appears:

  1. **Follow the registered URL.** Sometimes it redirects to the new location
     and the 404 came from a stale sub-path.
  2. **Read the site root's navigation** for links whose text or href looks like
     careers/jobs, in several languages.
  3. **Probe well-known paths** (`/careers`, `/jobs`, `/en/careers`, `/stellen`…).
     Bounded and ordered so a typical repair costs a handful of requests.

Candidates are scored on the evidence that matters: how many job links the page
actually exposes. A careers landing page with three links loses to a search
results page with forty. Country hints break ties, because for a multinational
the country-scoped listing is the one worth crawling — a measured 45% of sources
with a country parameter are productive versus 29% without.
"""

import logging
import re
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Dict, List, Optional, Sequence
from urllib.parse import urljoin, urlparse

import requests
from sqlalchemy.orm import Session

from app.models.database import JobSource

logger = logging.getLogger(__name__)

_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
       "(KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36")

#: Any href on the page. Job-shaped ones are selected by JOB_HREF_RE below.
#:
#: These are deliberately two patterns. A single regex that captured the href
#: only as far as the job marker counted DISTINCT PREFIXES, not distinct links:
#: `/jobs/1` and `/jobs/2` both captured `/jobs/`, so a listing page with forty
#: postings scored 1. Every ranking decision was made on that number.
HREF_RE = re.compile(r'href="([^"]+)"', re.I)

#: The shape of a link to an individual posting. Matched against the WHOLE href.
JOB_HREF_RE = re.compile(
    r'(/job[s]?/|/vacanc|/stelle|/position|/offre|/empleo|'
    r'jobid=|/opening|requisition|/apply|/karriere/)',
    re.I,
)

#: Anchor text or href fragments that lead TO a careers section. Multi-language
#: on purpose: a German or French careers link is a first-class input (§0.1).
CAREERS_HINTS = [
    "careers", "career", "jobs", "job-search", "jobsearch", "vacancies",
    "vacancy", "openings", "opportunities", "join-us", "join", "work-with-us",
    "working-at", "stellen", "stellenangebote", "karriere", "jobboerse",
    "emploi", "emplois", "carrieres", "carrières", "offres",
    "lavora-con-noi", "carriere", "trabaja", "empleo",
]

#: Well-known paths, cheapest and most likely first. Bounded deliberately: a
#: repair should cost a handful of requests, not a crawl.
COMMON_PATHS = [
    "/careers", "/careers/", "/jobs", "/jobs/", "/career", "/en/careers",
    "/en/jobs", "/de/karriere", "/karriere", "/stellenangebote",
    "/careers/jobs", "/jobs/search", "/en/job-search", "/vacancies",
    "/join-us", "/about/careers", "/company/careers",
]

#: Country hints in a URL. Used only to break ties between candidates that are
#: otherwise equally good.
COUNTRY_URL_HINTS: Dict[str, List[str]] = {
    "Switzerland": ["/ch", "-ch", "ch/", "switzerland", "schweiz", "suisse"],
    "UAE": ["/ae", "-ae", "uae", "dubai", "abu-dhabi", "emirates"],
    "Germany": ["/de", "-de", "germany", "deutschland"],
    "UK": ["/uk", "-uk", "united-kingdom", "/gb"],
    "USA": ["/us", "-us", "united-states"],
    "France": ["/fr", "-fr", "france"],
    "India": ["/in", "-in", "india"],
    "Singapore": ["/sg", "-sg", "singapore"],
}

#: A page must expose at least this many posting links to be proposed at all.
#: Below it we are probably looking at a marketing page with one "see our jobs"
#: link, which is no better than what we already have.
MIN_JOBLINKS = 3

#: Text that says "this is a job listing" even when the listings themselves are
#: rendered by JavaScript and so invisible to a static fetch.
#:
#: This matters more than it sounds. Hays' real job page exposes only 3 static
#: links because the results load client-side; judged on link count alone the
#: correct replacement would have been rejected. A result count or a search
#: control is strong evidence of a listing page regardless of what the static
#: HTML contains.
LISTING_SIGNAL_RE = re.compile(
    r"(\d[\d,.']*\s*(?:jobs|stellen|vacancies|positions|offres|results|"
    r"treffer|ergebnisse)\b)"
    r"|(?:job|stellen|vacancy)[-_ ]?(?:search|suche|alert)"
    r"|(?:search|filter)[-_ ]?(?:jobs|stellen|vacancies)"
    r"|<form[^>]+(?:job|stellen|search|suche)",
    re.I,
)


#: Path tokens that say the URL itself is a listing or search, not a landing
#: page about careers. The strongest cheap signal available: Hays' real job page
#: is /jobsuche/stellenangebote-jobs, while /hayscareer is advice content.
PATH_LISTING_TOKENS = [
    "jobsuche", "job-search", "jobsearch", "stellensuche", "stellenangebote",
    "search-results", "searchresults", "all-jobs", "alle-jobs", "job-list",
    "joblist", "vacancies", "vacancy", "offene-stellen", "current-openings",
    "/jobs", "/stellen", "/emplois", "recherche-emploi",
]


def foreign_country(url: str, own_country: Optional[str]) -> Optional[str]:
    """
    Which OTHER country this URL is scoped to, if any.

    The failure this prevents, from a real sweep: a Swiss source registered at
    `/jobs/switzerland` was offered `/de-de/job-search/` — the German site — and
    a Swiss IT source at `/en-ch/it-jobs` was offered a US veterans page. Both
    look plausible on link count alone. Replacing a country-scoped URL with
    another country's is never a repair; it silently moves the source to the
    wrong market.
    """
    if not own_country:
        return None
    low = url.lower()

    # Locale segments first, and authoritatively. In `de-ch` the language is
    # German and the COUNTRY is Switzerland — reading the language half made
    # jobcloud.ch/c/de-ch/ look German and suppressed the best proposal in the
    # whole sweep (47 job links on a correct Swiss page).
    from app.services.country_resolver import ISO_CODES
    locales = re.findall(r"(?<![a-z])([a-z]{2})-([a-z]{2})(?![a-z])", low)
    if locales:
        resolved = [ISO_CODES.get(cc.upper()) for _lang, cc in locales]
        named = [r for r in resolved if r]
        if named:
            # If ANY locale segment names our own country, this URL is ours.
            if own_country in named:
                return None
            return named[0]

    for country, hints in COUNTRY_URL_HINTS.items():
        if country == own_country:
            continue
        for hint in hints:
            # Word-ish boundaries so "/in" does not match inside
            # "/international" and "-ch" does not match inside "-charity"
            # (§5 invariant 4). The boundary is only applied on the side where
            # the hint actually starts or ends with a letter: a hint like "/de"
            # is already delimited by its slash, and demanding a non-letter
            # BEFORE the slash made every hint fail, since a slash normally
            # follows a domain name.
            pattern = re.escape(hint)
            if hint[0].isalpha():
                pattern = r"(?<![a-z])" + pattern
            if hint[-1].isalpha():
                pattern = pattern + r"(?![a-z])"
            if re.search(pattern, low):
                return country
    return None


def same_registered_domain(a: str, b: str) -> bool:
    """
    Do two URLs share a registered domain?

    A proposal on a different domain (wittigonia.com -> wittigonia.net) may be a
    genuine move, but it is a much bigger claim than "the path changed" and
    deserves a human's attention rather than a silent accept.
    """
    def _root(u: str) -> str:
        host = (urlparse(u).netloc or "").lower().replace("www.", "")
        parts = host.split(".")
        return ".".join(parts[-2:]) if len(parts) >= 2 else host
    return _root(a) == _root(b)


def has_path_signal(url: str) -> bool:
    """Does the URL's own path claim to be a job listing or search?"""
    path = (urlparse(url).path or "").lower()
    return any(tok in path for tok in PATH_LISTING_TOKENS)


def strip_fragment(url: str) -> str:
    """
    Drop the #fragment.

    A fragment is the same document, so `/#collapse_Jobs` is not a different
    candidate from `/` — proposing it would hand the operator a URL that changes
    nothing.
    """
    return url.split("#")[0]


def has_listing_signal(html: str) -> bool:
    """Does this page present itself as a job listing, JS-rendered or not?"""
    return bool(html) and bool(LISTING_SIGNAL_RE.search(html))


@dataclass
class Candidate:
    url: str
    job_links: int = 0
    http_status: Optional[int] = None
    how: str = ""              # which strategy produced it
    country_hint: bool = False
    listing_signal: bool = False
    path_signal: bool = False
    # Set by propose_replacement, which knows the source being repaired.
    foreign_country_hint: Optional[str] = None
    cross_domain: bool = False
    country_regression: bool = False

    @property
    def score(self) -> float:
        """
        Evidence first: the number of posting links the page actually exposes.
        A country hint is a tie-breaker worth about three links — enough to
        prefer the Swiss listing over the global one, never enough to prefer a
        thin country page over a rich global one. A listing signal is worth
        slightly less, because it says "this looks like a search page" rather
        than "these are the jobs".
        """
        base = (self.job_links
                + (4 if self.path_signal else 0)
                + (3 if self.country_hint else 0)
                + (2 if self.listing_signal else 0))
        # Losing country scope is a downgrade, not a repair: the whole point of
        # a country-specific portal is that the generic one returns the wrong
        # market's jobs, which our filters then discard.
        if self.country_regression:
            base -= 6
        if self.cross_domain:
            base -= 4
        return base

    @property
    def is_suppressed(self) -> bool:
        """
        Never show this candidate. Reserved for the one case that is not a
        judgement call: the proposal is scoped to a DIFFERENT country.
        """
        return self.foreign_country_hint is not None

    @property
    def confidence(self) -> str:
        """
        How much a reviewer should trust this candidate.

        Link count is the honest discriminator. Measured across a real sweep:
        Computer Futures' correct page exposed 337 links and Hays' 28, while a
        wrong proposal (TEKsystems, which surfaced a US veterans page for a Swiss
        IT source) had 3. A reviewer should be able to accept the obvious ones in
        bulk and look hard only at the rest, so the tier is part of the proposal
        rather than something they must infer from a number.
        """
        # A structural doubt caps confidence regardless of link count: a rich
        # page on the wrong domain, or one that dropped the country scope, is
        # exactly the kind of plausible-looking proposal that needs eyes on it.
        if self.cross_domain or self.country_regression:
            return "low"
        if self.job_links >= 20:
            return "high"
        if self.job_links >= 5:
            return "medium"
        return "low"

    @property
    def is_proposable(self) -> bool:
        """
        Good enough to put in front of an operator.

        Either it exposes real posting links, or it presents itself as a job
        search page and has at least one — which is what a JS-rendered listing
        looks like to a static fetch.
        """
        if self.is_suppressed:
            return False
        return (self.job_links >= MIN_JOBLINKS
                or ((self.listing_signal or self.path_signal)
                    and self.job_links >= 1))

    def as_dict(self) -> Dict[str, Any]:
        return {"url": self.url, "job_links": self.job_links,
                "http_status": self.http_status, "how": self.how,
                "country_hint": self.country_hint,
                "listing_signal": self.listing_signal,
                "path_signal": self.path_signal, "score": self.score,
                "confidence": self.confidence,
                "foreign_country_hint": self.foreign_country_hint,
                "cross_domain": self.cross_domain,
                "country_regression": self.country_regression}


# ── Pure helpers ─────────────────────────────────────────────────────────────

def count_job_links(html: str, base_url: str = "") -> int:
    """
    Distinct posting-shaped links on a page.

    Counts whole hrefs. Counting the matched fragment instead collapses every
    posting under a common path into one — the bug that made a forty-job listing
    page score 1 and let a careers landing page outrank it.
    """
    if not html:
        return 0
    norm = set()
    for m in HREF_RE.finditer(html):
        href = m.group(1)
        if not JOB_HREF_RE.search(href):
            continue
        full = urljoin(base_url, href) if base_url else href
        norm.add(strip_fragment(full).rstrip("/"))
    return len(norm)


def has_country_hint(url: str, country: Optional[str]) -> bool:
    if not country:
        return False
    low = url.lower()
    return any(h in low for h in COUNTRY_URL_HINTS.get(country, []))


def extract_careers_links(html: str, base_url: str) -> List[str]:
    """
    Links from a page that lead to a careers/jobs section.

    Matches both the href and the anchor text, because plenty of sites label the
    link "Karriere" while the path is an opaque id.
    """
    if not html:
        return []
    out: List[str] = []
    seen = set()
    for m in re.finditer(r'<a\b[^>]*href="([^"]+)"[^>]*>(.*?)</a>',
                         html, re.I | re.S):
        href, text = m.group(1), re.sub(r"<[^>]+>", " ", m.group(2)).strip().lower()
        low_href = href.lower()
        if any(h in low_href for h in CAREERS_HINTS) or \
           any(h in text for h in CAREERS_HINTS):
            full = strip_fragment(urljoin(base_url, href))
            if not full.startswith(("http://", "https://")):
                continue
            # Stay on the same site: an off-site "jobs" link is usually an
            # aggregator ad, not this employer's listing.
            if urlparse(full).netloc.replace("www.", "") != \
               urlparse(base_url).netloc.replace("www.", ""):
                continue
            key = full.split("#")[0].rstrip("/")
            if key in seen:
                continue
            seen.add(key)
            out.append(full)
    return out[:12]


def site_root(url: str) -> str:
    p = urlparse(url)
    return f"{p.scheme}://{p.netloc}/"


# ── Discovery ────────────────────────────────────────────────────────────────

def _fetch(url: str, timeout: int = 15):
    try:
        return requests.get(url, headers={"User-Agent": _UA},
                            timeout=timeout, allow_redirects=True)
    except requests.RequestException:
        return None


def _evaluate(url: str, country: Optional[str], how: str,
              timeout: int = 15) -> Optional[Candidate]:
    """Fetch one candidate and measure it. None if it cannot be used."""
    resp = _fetch(url, timeout)
    if resp is None or resp.status_code != 200:
        return None
    final = str(resp.url)
    html = resp.text or ""
    return Candidate(
        url=final,
        job_links=count_job_links(html, final),
        http_status=resp.status_code,
        how=how,
        country_hint=has_country_hint(final, country),
        listing_signal=has_listing_signal(html),
        path_signal=has_path_signal(final),
    )


def discover_candidates(url: str, country: Optional[str] = None,
                        max_probes: int = 10,
                        timeout: int = 15) -> List[Candidate]:
    """
    Find plausible replacements for a dead job-listing URL.

    Bounded by `max_probes` so one broken source cannot turn into a crawl of a
    whole site. Returns candidates sorted best-first; the caller decides whether
    any is good enough to propose.
    """
    candidates: List[Candidate] = []
    probes = 0
    # URLs we have already REQUESTED, so we do not fetch the same page twice.
    seen = {url.rstrip("/").lower()}
    # Final URLs already ACCEPTED as candidates. Kept separate from `seen`:
    # checking a final URL against the request set rejected every candidate that
    # did not redirect, because its own request URL was already in there.
    accepted: set = set()

    def _try(candidate_url: str, how: str) -> None:
        nonlocal probes
        candidate_url = strip_fragment(candidate_url)
        key = candidate_url.rstrip("/").lower()
        if key in seen or probes >= max_probes:
            return
        seen.add(key)
        probes += 1
        c = _evaluate(candidate_url, country, how, timeout)
        if not c or c.job_links < 1:
            return
        # Dedup on the FINAL url: several navigation links commonly redirect to
        # the same page, and proposing it twice makes the operator's list noise.
        final_key = c.url.rstrip("/").lower()
        if final_key in accepted:
            return
        accepted.add(final_key)
        candidates.append(c)

    root = site_root(url)

    # 1. The registered URL may simply redirect to the new home.
    resp = _fetch(url, timeout)
    probes += 1
    if resp is not None and resp.status_code == 200:
        final = str(resp.url)
        if final.rstrip("/").lower() != url.rstrip("/").lower():
            links = count_job_links(resp.text or "", final)
            if links >= 1:
                candidates.append(Candidate(
                    url=final, job_links=links, http_status=200,
                    how="redirect", country_hint=has_country_hint(final, country),
                    listing_signal=has_listing_signal(resp.text or ""),
                ))
                seen.add(final.rstrip("/").lower())
                accepted.add(final.rstrip("/").lower())

    # 2. The site root's navigation.
    root_resp = _fetch(root, timeout)
    probes += 1
    if root_resp is not None and root_resp.status_code == 200:
        root_html = root_resp.text or ""
        root_final = str(root_resp.url)

        root_links = count_job_links(root_html, root_final)
        if root_links >= MIN_JOBLINKS:
            candidates.append(Candidate(
                url=root_final, job_links=root_links, http_status=200,
                how="site_root",
                country_hint=has_country_hint(root_final, country),
                listing_signal=has_listing_signal(root_html),
            ))
            seen.add(root_final.rstrip("/").lower())
            accepted.add(root_final.rstrip("/").lower())

        for link in extract_careers_links(root_html, root_final):
            _try(link, "nav_link")

    # 3. Well-known paths, only if nothing convincing turned up yet.
    if not any(c.is_proposable for c in candidates):
        for path in COMMON_PATHS:
            if probes >= max_probes:
                break
            _try(urljoin(root, path), "common_path")

    candidates.sort(key=lambda c: c.score, reverse=True)
    return candidates


# ── Proposal ─────────────────────────────────────────────────────────────────

def propose_replacement(db: Session, source: JobSource,
                        max_probes: int = 10) -> Dict[str, Any]:
    """
    Find a replacement for one dead source and record it as a PROPOSAL.

    Never touches `source.url`. See the module docstring: applying inference
    silently to a shared registry is how a diagnosable dead source becomes an
    invisible one.
    """
    candidates = discover_candidates(source.url, source.country,
                                     max_probes=max_probes)

    # Annotate each candidate against the source it would replace. Only here do
    # we know the original URL, so these checks cannot live in discovery.
    original_had_country = has_country_hint(source.url, source.country)
    for c in candidates:
        c.foreign_country_hint = foreign_country(c.url, source.country)
        c.cross_domain = not same_registered_domain(c.url, source.url)
        c.country_regression = original_had_country and not c.country_hint

    candidates.sort(key=lambda c: c.score, reverse=True)
    good = [c for c in candidates if c.is_proposable]

    if not good:
        source.proposed_url = None
        source.proposed_at = None
        source.proposal_evidence = (
            f"No replacement found ({len(candidates)} weak candidate(s), "
            f"none with >= {MIN_JOBLINKS} job links)."
        )[:500]
        return {"source_id": source.id, "proposed": False,
                "candidates": [c.as_dict() for c in candidates]}

    best = good[0]
    source.proposed_url = best.url[:1000]
    source.proposed_at = datetime.utcnow()
    source.proposal_evidence = (
        f"[{best.confidence} confidence] "
        f"{best.job_links} job link(s), found via {best.how}"
        + (", listing-shaped URL" if best.path_signal else "")
        + (" — WARNING: different domain" if best.cross_domain else "")
        + (" — WARNING: the old URL was country-scoped and this one is not"
           if best.country_regression else "")
        + (", presents as a job search page" if best.listing_signal else "")
        + (f", country-scoped for {source.country}" if best.country_hint else "")
        + f". Current URL diagnosis: {source.diagnosis or 'unknown'}."
    )[:500]

    return {"source_id": source.id, "proposed": True,
            "proposed_url": best.url, "job_links": best.job_links,
            "how": best.how, "confidence": best.confidence,
            "candidates": [c.as_dict() for c in good[:3]]}


def accept_proposal(db: Session, source: JobSource) -> Dict[str, Any]:
    """
    Apply a proposed URL. Operator-initiated only.

    Keeps the previous URL in `validation_notes` so an accepted-in-error repair
    can be undone by hand — a registry edit should always be reversible.
    """
    if not source.proposed_url:
        return {"ok": False, "reason": "no proposal to accept"}

    old = source.url
    source.url = source.proposed_url
    source.validation_notes = (
        f"URL repaired {datetime.utcnow():%Y-%m-%d}. Previous: {old}"
    )[:1000]
    source.proposed_url = None
    source.proposed_at = None
    source.proposal_evidence = None
    # Re-qualification is the next validation run's job — accepting a URL is not
    # evidence it produces anything, and only yield may set `qualified`.
    source.maturity_level = "new"
    source.diagnosis = None
    source.validation_failures = 0
    return {"ok": True, "old_url": old, "new_url": source.url}


def reject_proposal(db: Session, source: JobSource) -> Dict[str, Any]:
    """Discard a proposal without touching the source."""
    had = source.proposed_url
    source.proposed_url = None
    source.proposed_at = None
    source.proposal_evidence = "Rejected by operator."
    return {"ok": True, "rejected": had}


async def rediscover_dead_sources(db: Session, country: Optional[str] = None,
                                  limit: int = 50, task=None) -> Dict[str, Any]:
    """
    Propose replacements for sources whose URL is dead.

    Scoped to the diagnoses where a URL repair is the plausible fix. A `blocked`
    source does not need a new URL — it needs different headers — and proposing
    one would be noise.
    """
    from app.services import source_qualification as sq

    q = db.query(JobSource).filter(
        JobSource.is_active == True,
        JobSource.diagnosis.in_([sq.DIAG_NOT_FOUND, sq.DIAG_HTTP_ERROR]),
    )
    if country:
        q = q.filter(JobSource.country == country)
    sources = q.limit(limit).all()

    if not sources:
        return {"checked": 0, "proposed": 0, "country": country,
                "skipped_reason": "no_dead_sources"}

    if task:
        task.set_total(len(sources))
        task.progress(0, f"Rediscovering {len(sources)} dead sources…")

    proposed = 0
    by_confidence: Dict[str, int] = {}
    results = []
    for i, s in enumerate(sources, start=1):
        try:
            out = propose_replacement(db, s)
        except Exception as e:
            logger.warning(f"Rediscovery failed for source {s.id}: {e}")
            out = {"source_id": s.id, "proposed": False, "error": str(e)}
        if out.get("proposed"):
            proposed += 1
            tier = out.get("confidence", "low")
            by_confidence[tier] = by_confidence.get(tier, 0) + 1
        results.append(out)
        if i % 5 == 0 or i == len(sources):
            db.commit()
            if task:
                task.progress(i, f"{proposed} replacement(s) proposed from {i}")
    db.commit()

    out = {"checked": len(sources), "proposed": proposed,
           "by_confidence": by_confidence, "country": country}
    logger.info(f"Source rediscovery — {out}")
    return out


def pending_proposals(db: Session, country: Optional[str] = None) -> List[Dict[str, Any]]:
    """Proposals awaiting an operator decision."""
    q = db.query(JobSource).filter(JobSource.proposed_url.isnot(None))
    if country:
        q = q.filter(JobSource.country == country)
    return [
        {
            "id": s.id,
            "name": s.name,
            "country": s.country,
            "current_url": s.url,
            "current_diagnosis": s.diagnosis,
            "proposed_url": s.proposed_url,
            "evidence": s.proposal_evidence,
            "confidence": (
                (s.proposal_evidence or "").split("]")[0].lstrip("[").split()[0]
                if (s.proposal_evidence or "").startswith("[") else "unknown"
            ),
            "proposed_at": s.proposed_at.isoformat() if s.proposed_at else None,
        }
        for s in q.all()
    ]
