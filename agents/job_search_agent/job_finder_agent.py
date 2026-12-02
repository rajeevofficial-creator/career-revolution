"""
Job Finder Agent — two-phase pipeline.

Phase 1  ingest_jobs(country)          — country-level, no user context
         Download all jobs from validated sources, apply quality filters,
         persist raw JobOpportunity records (user_id=None).

Phase 2  align_jobs_to_user(user_id)   — user-specific
         Score recent JobOpportunity records against profile,
         create / update JobMatch records.
"""

import json
import logging
import asyncio
import re
from urllib.parse import urlparse
from datetime import datetime, timedelta
from typing import Dict, List, Any, Optional, Tuple
from sqlalchemy import func, or_, and_
from sqlalchemy.orm import Session

from app.models.database import JobOpportunity, JobSource, User, UserProfile, JobMatch
from app.services.llm_analysis import LLMAnalysisService
from app.services.job_liveness import JobLivenessService, UNKNOWN as LIVENESS_UNKNOWN
from app.services.job_retirement import (
    confirm_and_retire_suspects,
    revive_reappeared_job,
    successful_source_ids,
    sweep_absent_jobs,
)
from app.services.posting_capture import DATE_ESTIMATED, DATE_EXACT
from app.config import settings, ALIGNMENT_SCORE_FLOOR

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Country-level city blacklists for Phase 1 noise reduction
# ---------------------------------------------------------------------------
CITY_BLACKLISTS: Dict[str, List[str]] = {
    "Switzerland": ["taipei", "shanghai", "hyderabad", "bangalore", "bengaluru",
                    "mumbai", "hong kong", "tokyo", "seoul", "new delhi", "beijing",
                    "jakarta", "kuala lumpur", "dubai", "abu dhabi"],
    "Germany":     ["taipei", "shanghai", "hyderabad", "bangalore", "bengaluru",
                    "mumbai", "hong kong", "tokyo", "seoul", "new delhi", "beijing"],
    "UK":          ["taipei", "shanghai", "hyderabad", "bangalore", "bengaluru",
                    "mumbai", "hong kong", "tokyo", "seoul", "new delhi", "beijing"],
    "India":       ["taipei", "shanghai", "hong kong", "tokyo", "seoul", "beijing",
                    "london", "new york", "san francisco", "dubai"],
    "Singapore":   ["taipei", "shanghai", "beijing", "new delhi", "tokyo"],
    "Netherlands": ["taipei", "shanghai", "hyderabad", "bangalore", "mumbai", "beijing"],
    "France":      ["taipei", "shanghai", "hyderabad", "bangalore", "mumbai", "beijing"],
    "USA":         ["taipei", "shanghai", "hyderabad", "bangalore", "mumbai", "beijing"],
}

# Job-title nouns used to judge whether a short title is a real job
JOB_NOUNS = {
    'engineer', 'manager', 'lead', 'developer', 'consultant', 'analyst',
    'specialist', 'assistant', 'director', 'officer', 'architect', 'expert',
    'coordinator', 'intern', 'praktikum', 'lehre', 'leiter', 'techniker',
    'verkäufer', 'monteur', 'mitarbeiter', 'accountant', 'hr', 'nurse',
    'doctor', 'teacher', 'admin', 'clerk', 'head', 'representative',
    'scientist', 'technician', 'designer', 'researcher', 'strategist',
    'executive', 'president', 'vp', 'cto', 'cfo', 'coo', 'ceo',
}

# Page furniture that a link scraper picks up as a "job". Two tables, because a
# title and a URL fail differently — and both are matched as WHOLE tokens
# (§5 invariant 4). Until 2026-12-02 one table was matched as substrings of the
# title AND the URL: "karriere" is in nearly every German career-site job URL
# (all 100 KSBL and 42 Interroll postings were discarded after being read),
# "home" is in every Federal Administration and Swiss Life URL (/de/home/…),
# "abo" is inside "Laborant/in", and "policy" / "dashboard" are real job titles.
JUNK_TITLE_PHRASES = {
    "cookie", "cookies", "cookie settings", "faq", "privacy", "privacy policy", "cookie policy",
    "terms of use", "terms and conditions", "newsletter", "contact us", "login", "log in",
    "sign in", "forgot password", "results for", "search categories", "bestellen", "subscribe",
    "sort ascending", "sort descending", "sort by", "view all", "next page", "previous page",
    "navigation", "footer", "this month", "last two weeks", "last 24h", "anytime",
    "posted within", "relevance", "imprint", "impressum", "legal notice", "copyright",
    "search for", "finde deinen job", "find your job", "jetzt bewerben", "kategorien",
    "search jobs", "vacancies at", "search open", "open positions", "current openings",
    "all jobs", "explore jobs", "search and apply", "date posted", "this week", "view jobs in",
    "apply now", "work at", "job alert", "job alerts", "jobabo", "merkliste", "saved jobs",
}

# A URL is junk only when one of its path segments IS a utility page.
JUNK_URL_SEGMENTS = {
    "login", "logout", "signin", "sign-in", "register", "registration", "privacy",
    "privacy-policy", "datenschutz", "cookie", "cookies", "cookie-policy", "impressum",
    "imprint", "legal-notice", "newsletter", "faq", "contact", "kontakt", "terms", "agb",
    "settings", "dashboard", "feedback", "subscribe", "sitemap", "merkliste", "saved-jobs",
}

_TOKEN = re.compile(r"[^\W_]+", re.UNICODE)


def junk_reason(title: str, url: str) -> Optional[str]:
    """Why a scraped (title, url) is page furniture rather than a posting, or
    None. Whole tokens only: a phrase must occur as a run of whole words in the
    title; a URL must have a path segment that is exactly a utility page."""
    words = _TOKEN.findall((title or "").lower())
    padded = " " + " ".join(words) + " "
    for phrase in JUNK_TITLE_PHRASES:
        if " " + phrase + " " in padded:
            return f"title: {phrase}"
    path = urlparse(url or "").path.lower()
    for seg in path.split("/"):
        if seg in JUNK_URL_SEGMENTS:
            return f"url: /{seg}"
    return None

# Professional domains unrelated to a technology career. Matched against the
# job TITLE only, as positive evidence, by the Stage 2 eligibility gate.
#
# Two groups, because they fail differently:
#   - worker roles      — wrong discipline AND wrong level
#   - leadership roles  — right level, wrong discipline. These are the dangerous
#     ones: "Creative Director" collects the seniority bonus and matches
#     "director" from an "IT Director" target, scoring high on a role that has
#     nothing to do with technology.
UNRELATED_DOMAINS = [
    # Worker / individual-contributor roles in other disciplines
    "küchenmitarbeiter", "gastronomie", "gastronomy", "verkaufsmitarbeiter",
    "verkäufer", "reinigung", "pflegedienst", "pflegekraft", "bauleiter",
    "bauarbeiter", "audit manager", "financial advisory", "restrukturierung",
    "sozialpädagogische", "social institution director", "payroll expert",

    # Leadership roles in other disciplines — the title carries a seniority
    # word, so only the discipline qualifier distinguishes them.
    "creative director", "art director", "artistic director",
    "sales director", "marketing director", "brand director",
    "hr director", "human resources director", "people director",
    "finance director", "legal director", "medical director",
    "nursing director", "clinical director", "facilities director",
    "kreativdirektor", "vertriebsleiter", "marketingleiter",
    "personalleiter", "verkaufsleiter", "pflegedienstleitung",
]

# ---------------------------------------------------------------------------
# Title matching
# ---------------------------------------------------------------------------
# A job title carries two independent facts: WHAT the discipline is, and HOW
# SENIOR the role is. Matching them separately is what lets "IT Infrastructure
# Director" match an "IT Director" target while "Creative Director" does not.
#
# Matching the target title as a contiguous phrase — the previous behaviour —
# fired on 1 job in 1,919, because real postings almost never phrase it exactly:
# "Director of IT", "Head of Information Technology" and "Chief Technology
# Officer" all missed.

SENIORITY_TOKENS = {
    "director", "head", "chief", "vp", "vice", "president", "lead", "leader",
    "principal", "manager", "officer", "leiter", "leitung", "direktor",
    "bereichsleiter", "abteilungsleiter", "geschäftsführer", "vorstand",
    "responsable", "responsabile", "cio", "cto", "cdo", "ciso",
}

#: Discipline synonyms. The key is a token that may appear in a target title;
#: the value is every token that means the same discipline in a posting.
DISCIPLINE_SYNONYMS: Dict[str, set] = {
    "it": {"it", "ict", "informatik", "information", "technology", "tech",
           "technical", "digital", "informatique", "informatica", "cio", "cto", "cdo", "ciso", "ai", "data", "cloud", "enterprise", "architecture"},
    "technology": {"technology", "tech", "it", "ict", "technical", "digital",
                   "informatik", "information"},
    "digital": {"digital", "digitalisierung", "it", "technology", "tech"},
    "data": {"data", "daten", "analytics", "analytique"},
    "security": {"security", "cyber", "cybersecurity", "sicherheit", "infosec"},
    "infrastructure": {"infrastructure", "infrastruktur", "platform", "cloud"},
    "engineering": {"engineering", "engineer", "technik"},
    "operations": {"operations", "operational", "betrieb", "ops"},
    "software": {"software", "development", "entwicklung"},
    "product": {"product", "produkt"},
    "project": {"project", "projekt", "programme", "program"},
}


def _title_tokens(text: str) -> set:
    """Lower-cased word tokens, whole words only (§5 invariant 4)."""
    return set(re.findall(r"[a-zäöüéèàç]+", (text or "").lower()))


def clean_job_title(raw: Optional[str]) -> str:
    """
    A title as text: markup removed, entities decoded, whitespace collapsed.

    job-room's search API returns titles with its search highlighting embedded
    ("<em>Head</em> Global <em>IT</em>"); 1,450 rows were stored that way, and a
    title flows straight into the CV, the cover letter and the role-name check.
    Every source passes through here at ingest.
    """
    import html as _html
    t = re.sub(r"<[^>]{0,200}>", "", raw or "")
    t = _html.unescape(t)
    return re.sub(r"\s+", " ", t).strip()


#: Words that carry no discipline. "Head of IT" made "of" a discipline token, so
#: every "Head of <anything>" — Supplier Innovation, Logistics, Compliance —
#: matched as the right field AND level and scored up to 98 against an IT target
#: (batch validation, 2026-11-30). Multilingual, like the postings.
TITLE_FUNCTION_WORDS = {
    "of", "and", "the", "for", "in", "at", "to", "with", "on", "a", "an",
    "de", "der", "die", "das", "des", "und", "für", "im", "fur",
    "et", "la", "le", "les", "du", "en", "pour", "di", "del", "della", "e",
    "track", "global", "group", "team", "function",
}


def split_target_title(target: str) -> Tuple[set, set]:
    """
    Split a target job title into (seniority tokens, discipline tokens).

    "IT Director" -> ({"director"}, {"it", "ict", "technology", ...})
    The discipline set is expanded through DISCIPLINE_SYNONYMS so a posting may
    use any equivalent word.
    """
    tokens = _title_tokens(target)
    seniority = tokens & SENIORITY_TOKENS
    disciplines: set = set()
    for tok in tokens - SENIORITY_TOKENS:
        if len(tok) < 2 or tok in TITLE_FUNCTION_WORDS:
            continue
        disciplines |= DISCIPLINE_SYNONYMS.get(tok, {tok})
    return seniority, disciplines


#: A real job title is short. Anything longer is a scraped card or a paragraph
#: of body text that a selector picked up by mistake.
MAX_TITLE_CHARS = 120

#: "2 days ago", "3 hours ago" — a listing card's timestamp, never part of a
#: title. Its presence proves the whole card was captured.
RELATIVE_DATE_IN_TITLE = re.compile(
    r"\b\d+\s+(?:day|hour|week|month|minute)s?\s+ago\b", re.I)


# What a posting title carries and a menu link does not, in the product's
# languages: a gender marker, a workload, a gendered German suffix, a Swiss
# qualification. Data — extend it, never branch on it.
POSTING_TITLE_MARKERS = re.compile(
    r"\((?:[mwfhdxa]\s*/\s*){1,3}[mwfhdxa]\)"           # (m/w/d) (w/m/d) (h/f) (f/h/x)
    r"|\((?:all|alle|a|tous|toutes|tutti|gn)\)"         # (all) (alle) (a)
    r"|\d{1,3}\s*%"                                     # 80%, 50 - 100 %
    r"|\w(?::in|\*in|/-?in|_in|\*r|:r)\b"               # Mitarbeiter:in, Koch*in, Analytiker/-in
    r"|\b(?:EFZ|EBA|HF|FH|CFC|AFP)\b",                  # Swiss qualification levels
    re.UNICODE | re.IGNORECASE)


def is_structured_source(source: Optional[str]) -> bool:
    """A result from a portal API, a platform reader or JobPosting data is a
    posting by construction; only a scraped link ("direct_*") needs the jobness
    heuristic. Measured 2026-12-02: the heuristic discarded 3,737 candidates a
    run — 1,433 jobs.ch API postings among them ("Pflegefachfrau HF 50 - 100%
    (m/w/d)": three words, none on an English noun list)."""
    return not (source or "").startswith("direct_")


GENERIC_SECTION_TITLES = {
    "vacancies", "jobs", "positions", "openings", "stellen",
    "stellenangebote", "search open", "karriere",
}


# ---------------------------------------------------------------------------
# City lookup used for location detection
# ---------------------------------------------------------------------------
CITY_MAP: Dict[str, List[str]] = {
    "Switzerland": [
        "Basel", "Zürich", "Zurich", "Geneva", "Genève", "Bern", "Luzern",
        "Lucerne", "Lugano", "Zug", "Lausanne", "Winterthur", "St. Gallen",
        "Vaud", "Valais", "Fribourg", "Neuchâtel", "Jura",
    ],
    "Germany": [
        "Berlin", "Munich", "München", "Hamburg", "Frankfurt", "Cologne",
        "Köln", "Stuttgart", "Düsseldorf", "Leipzig", "Dortmund", "Essen",
        "Bremen",
    ],
    "UK": [
        "London", "Manchester", "Birmingham", "Leeds", "Glasgow", "Edinburgh",
        "Bristol", "Liverpool", "Sheffield", "Newcastle",
    ],
    "India": [
        "Mumbai", "Bangalore", "Bengaluru", "Delhi", "Hyderabad", "Chennai",
        "Pune", "Kolkata", "Ahmedabad", "Noida", "Gurgaon",
    ],
    "Singapore": ["Singapore"],
    "Netherlands": ["Amsterdam", "Rotterdam", "The Hague", "Utrecht", "Eindhoven"],
    "France": ["Paris", "Lyon", "Marseille", "Bordeaux", "Toulouse", "Lille", "Nantes"],
    "USA": ["New York", "San Francisco", "Seattle", "Chicago", "Los Angeles",
            "Boston", "Austin", "Denver", "Atlanta"],
}


_KW_PATTERN_CACHE: Dict[str, re.Pattern] = {}


def _get_kw_pattern(k: str) -> re.Pattern:
    pat = _KW_PATTERN_CACHE.get(k)
    if pat is None:
        pat = re.compile(r"(?<!\w)" + re.escape(k) + r"(?!\w)")
        _KW_PATTERN_CACHE[k] = pat
    return pat


class JobFinderAgent:
    """Two-phase job discovery: ingest first, align later."""

    def __init__(self, db: Session):
        self.db = db
        self.llm = LLMAnalysisService()

    # =========================================================================
    # PHASE 1 — Raw ingestion (no user context)
    # =========================================================================

    async def ingest_jobs(
        self, country: str, capture_details: bool = True, task=None,
        productive_only: bool = False,
    ) -> Dict[str, Any]:
        """
        Capture what is published in *country* right now.

        Two steps, one stage:
          1a  discover listings from every validated source, apply quality
              filters (noise, junk, CJK, location sanity), and persist
              JobOpportunity rows (user_id=None).
          1b  for postings whose source gave us only a title and a link, fetch
              the posting itself to capture its body text, its real publication
              date, and whether it is still accepting applications.

        Set `capture_details=False` to run discovery alone — used by tests and
        by callers that want to stage the fetch separately. Leaving it off in
        production reproduces the original defect: a catalogue of links with no
        text to score.
        Set `productive_only=True` for high-frequency (e.g. twice-daily) fast
        refreshes to crawl only sources with `maturity_level` in
        `('qualified', 'validated', 'new')`, skipping known `unreachable` /
        `unproductive` sources so the run finishes in 2–4 minutes.
        """
        from app.services.ingestion_service import IngestionService

        # Load all active, non-invalid sources for this country
        from app.services.consolidator_resolver import source_is_consolidator
        sources_query = (
            self.db.query(JobSource)
            .filter(
                JobSource.is_active == True,
                JobSource.maturity_level != "invalid",
            )
        )
        if productive_only:
            sources_query = sources_query.filter(
                JobSource.maturity_level.in_(["qualified", "validated", "new"])
            )
        if country:
            sources_query = sources_query.filter(JobSource.country == country)
        active_sources = sources_query.all()

        # Crawl Direct Employer ATS Career Pages first, then Consolidators/Job Boards
        active_sources.sort(
            key=lambda s: (1 if source_is_consolidator(s) else 0, s.id or 0)
        )

        if not active_sources:
            logger.warning(f"No active sources found for country={country}")
            return {"status": "no_sources", "country": country,
                    "sources_searched": 0, "raw_found": 0,
                    "new_jobs": 0, "updated_jobs": 0}

        fallback_source_id = active_sources[0].id

        sources_for_ingestion = [
            {"name": s.name, "url": s.url, "source_type": s.source_type,
             "source_role": s.source_role, "id": s.id}
            for s in active_sources
        ]

        logger.info(f"Phase 1 — ingesting from {len(sources_for_ingestion)} sources for {country}")

        ingestor = IngestionService()
        ingested = await ingestor.ingest_all_sources(
            sources_for_ingestion,
            location_filter=country,
            max_concurrent=10,
        )

        logger.info(f"Phase 1 — raw results: {len(ingested)}")

        # URL deduplication
        unique_results, seen_urls = [], set()
        for r in ingested:
            if r.url and r.url not in seen_urls:
                unique_results.append(r)
                seen_urls.add(r.url)

        logger.info(f"Phase 1 — unique candidates after dedup: {len(unique_results)}")

        # Quality-filter and persist
        city_blacklist = CITY_BLACKLISTS.get(country, [])
        new_count = 0
        updated_count = 0

        # One timestamp for the whole run, not per row. The retirement sweep
        # compares last_seen_at against a run boundary, so every job seen in
        # this run must carry the same value or the comparison is ambiguous.
        now = datetime.utcnow()

        revived_count = 0

        # Postings whose source handed us no body text. These get a detail
        # fetch below — the step that used to be a separate manual
        # "enrichment" button and therefore almost never ran.
        needs_capture: List[int] = []

        for candidate in unique_results:
            job_url = candidate.url
            source_db_id = getattr(candidate, "source_db_id", None) or fallback_source_id

            # --- Title / company ---
            # `company` is now carried as its own field on SearchResult.
            # The "Title @ Company" packing is still accepted for any scraper
            # that has not been migrated, but is no longer how the employer is
            # communicated — splitting it recorded the *portal* as the employer.
            job_title = clean_job_title(candidate.title)
            company_name = (getattr(candidate, "company", None) or "").strip()

            if not company_name and "@" in job_title:
                head, _, tail = job_title.partition("@")
                job_title, company_name = head.strip(), tail.strip()

            if not company_name:
                company_name = "Unknown"

            t_lower = job_title.lower()
            u_lower = job_url.lower()

            # 1. Junk URL / title
            if junk_reason(job_title, job_url):
                continue

            # 1b. Category Landing Page Filter (e.g. "Business Applications IT Manager Jobs" or category URLs)
            t_clean = t_lower.strip()
            if t_clean.endswith(" jobs") or " jobs in " in t_clean or "saved jobs" in t_clean or "all jobs" in t_clean:
                continue
            if "nigelfrank.com/microsoft-" in u_lower or "/mypage/saved-jobs" in u_lower or "germantechjobs.de/jobs/" in u_lower:
                continue

            # 1c. Scraped job CARD rather than a title.
            #     Some boards render the whole card as one anchor, so the
            #     "title" arrives as
            #     "2 days ago Python AI Engineer American CyberSystems Concord,
            #      CA, United States Expert $156k-166k".
            #     Measured: 24 such rows from one source, all US jobs in a Swiss
            #     registry. They also poison scoring, because a card contains
            #     enough words to match almost any profile signal.
            if len(job_title) > MAX_TITLE_CHARS:
                continue
            if RELATIVE_DATE_IN_TITLE.search(job_title):
                continue

            # 2. CJK characters → non-target market leak
            if re.search(r"[一-鿿぀-ゟ゠-ヿ]", job_title):
                continue

            # 3. City blacklist — job clearly not in target country
            if any(city in t_lower for city in city_blacklist):
                continue

            # 4. Generic section header (not an individual job)
            if t_lower.strip() in GENERIC_SECTION_TITLES:
                continue

            # 5. Jobness heuristic — for SCRAPED links only, which may be menu
            #    entries. A structured source delivers postings (see
            #    is_structured_source); a posting marker is evidence in any
            #    language. One-word titles stay refused either way.
            title_words = [w for w in t_lower.split() if len(w) > 1]
            if len(title_words) < 2 and t_lower not in JOB_NOUNS:
                continue
            if not is_structured_source(getattr(candidate, "source", None))                     and not POSTING_TITLE_MARKERS.search(job_title):
                words = [w for w in t_lower.split() if len(w) > 2]
                if len(words) < 5 and not any(noun in t_lower for noun in JOB_NOUNS):
                    continue

            # --- Extract metadata from job content (no profile needed) ---
            # Prefer a real posting body over the listing teaser: attribute
            # detection reads this text, and a snippet rarely says whether a
            # role is hybrid or permanent, which is why 96% of stored jobs had
            # no work_mode.
            candidate_desc = getattr(candidate, "description", None)
            detect_text = candidate_desc or candidate.snippet or ""
            loc = self._detect_location(job_title, detect_text, country)
            metadata = self._detect_job_metadata(job_title, detect_text)

            # --- Upsert JobOpportunity (shared market record) ---
            try:
                existing = self.db.query(JobOpportunity).filter(
                    JobOpportunity.application_url == job_url
                ).first()

                candidate_posted = getattr(candidate, "posted_at", None)

                if not existing:
                    new_job = JobOpportunity(
                        user_id=None,
                        source_id=source_db_id,
                        title=job_title,
                        company=company_name,
                        location=loc,
                        job_type=metadata["job_type"],
                        work_mode=metadata["work_mode"],
                        experience_level=metadata["experience_level"],
                        application_url=job_url,
                        # A real posting body when the source gave us one, else
                        # None. The snippet is NOT stored as a description —
                        # doing that is what made 93% of the catalogue
                        # unscoreable. Postings left without one are picked up
                        # by the detail-capture pass below.
                        description=candidate_desc or None,
                        posted_at=candidate_posted,
                        date_confidence=DATE_EXACT if candidate_posted else DATE_ESTIMATED,
                        is_live=True,
                        is_verified=False,
                        first_seen_at=now,
                        last_seen_at=now,
                    )
                    self.db.add(new_job)
                    self.db.flush()
                    new_count += 1
                    if not new_job.description:
                        needs_capture.append(new_job.id)
                else:
                    # Enrich existing record with better data where available
                    curr_loc = (existing.location or "").strip().lower()
                    new_loc = loc.strip().lower()
                    if curr_loc in ("", country.lower(), "unknown") and new_loc not in ("", country.lower(), "unknown"):
                        existing.location = loc
                    # Fill in attributes only where we now have evidence and
                    # the stored record has none. Never overwrite a known
                    # value with a guess, and never guess at all (the detector
                    # returns None when the text says nothing).
                    for field in ("job_type", "work_mode", "experience_level"):
                        if metadata[field] and not getattr(existing, field):
                            setattr(existing, field, metadata[field])

                    # Still on its source in this run. This is the signal the
                    # retirement sweep reads; a job that stops appearing here
                    # is how we learn the employer took it down.
                    existing.last_seen_at = now

                    # Back on the board after we had closed it for absence —
                    # the sweep's inference was wrong, so reverse it. Also
                    # clears the strike counter for jobs that are simply still
                    # listed.
                    if revive_reappeared_job(existing):
                        revived_count += 1

                    # Only ever upgrade the description. The old rule compared
                    # against the snippet and so could overwrite a captured
                    # 8,000-character posting with a 40-character teaser.
                    if candidate_desc and len(candidate_desc) > len(existing.description or ""):
                        existing.description = candidate_desc

                    # A real publication date from the source beats an estimate.
                    if candidate_posted and (
                        existing.posted_at is None
                        or existing.date_confidence != DATE_EXACT
                    ):
                        existing.posted_at = candidate_posted
                        existing.date_confidence = DATE_EXACT
                    elif not existing.date_confidence:
                        existing.date_confidence = (
                            DATE_EXACT if existing.posted_at else DATE_ESTIMATED
                        )

                    if not (existing.description or "").strip():
                        needs_capture.append(existing.id)

                    updated_count += 1

                self.db.commit()

            except Exception as e:
                self.db.rollback()
                logger.error(f"Error saving job {job_url}: {e}")

        logger.info(
            f"Phase 1 discovery complete — new={new_count}, updated={updated_count}, "
            f"revived={revived_count}, awaiting detail capture={len(needs_capture)}"
        )

        capture_stats = {}
        if capture_details and needs_capture:
            capture_stats = await self._capture_posting_details(
                needs_capture, task=task, country=country)

        # Stage 2 — retire postings that have left their source. Runs on the
        # RAW results, not the filtered ones: a listing that our quality filters
        # dropped still proves the source responded, and gating retirement on a
        # source's crawl succeeding is the guard that stops one broken selector
        # from closing an employer's whole catalogue.
        if task:
            task.progress(0, "Checking for withdrawn postings…")
        sweep_stats = sweep_absent_jobs(
            self.db,
            ok_source_ids=successful_source_ids(ingested),
            run_started_at=now,
        )

        # Absence only nominates suspects; the posting page decides. Without this
        # confirmation step the sweep retired 714 jobs of which a sample was 25/25
        # still open — paginated portals drop postings from their listings long
        # before closing them.
        suspects = sweep_stats.get("suspects") or []
        if suspects:
            if task:
                task.progress(0, f"Confirming {len(suspects)} withdrawn postings…")
            sweep_stats["confirmation"] = await confirm_and_retire_suspects(
                self.db, suspects
            )
            sweep_stats["retired"] = sweep_stats["confirmation"].get("retired", 0)

        return {
            "status": "completed",
            "country": country,
            "sources_searched": len(sources_for_ingestion),
            "raw_found": len(ingested),
            "unique_candidates": len(unique_results),
            "new_jobs": new_count,
            "updated_jobs": updated_count,
            "revived_jobs": revived_count,
            "capture": capture_stats,
            "retirement": sweep_stats,
        }

    # -------------------------------------------------------------------------
    # PHASE 1b — Detail capture
    # -------------------------------------------------------------------------

    async def _capture_posting_details(
        self, job_ids: List[int], task=None, max_concurrent: int = 8,
        country: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        Fetch the real posting for jobs whose source gave us only a link.

        This is part of capture, not an optional enhancement. A job with no
        body text cannot be scored on skills, domain, seniority evidence or
        location — four of the seven alignment signals — so it sits at the base
        score forever and never clears the visibility floor. On a real 1,528-job
        database the split was stark: jobs with real text averaged 64.0, jobs
        without averaged 12.1. The ranking was reporting our fetch coverage.

        The same fetch also decides whether the posting is still accepting
        applications, and records its real publication date.
        """
        from app.services.job_refinement import apply_refinement, refine
        from app.services.job_structure import extract_salary
        from app.services.posting_capture import PostingCaptureService

        jobs = (
            self.db.query(JobOpportunity)
            .filter(JobOpportunity.id.in_(job_ids))
            .all()
        )
        if not jobs:
            return {"attempted": 0}

        by_url = {j.application_url: j for j in jobs if j.application_url}
        urls = list(by_url.keys())

        logger.info(f"Phase 1b — capturing detail for {len(urls)} postings")
        if task:
            # Re-base the progress denominator: step 1a counted sources, this
            # step counts postings. Without this the bar reads "1200 of 231".
            task.set_total(len(urls))
            task.progress(0, f"Capturing {len(urls)} postings")

        service = PostingCaptureService()
        liveness = JobLivenessService()

        def _progress(done: int, total: int) -> None:
            if task:
                task.progress(done, f"Captured {done}/{total} postings")

        captured = await service.capture_many(
            urls, max_concurrent=max_concurrent, on_progress=_progress
        )

        stats = {
            "attempted": len(urls),
            "described": 0,
            "dates_found": 0,
            "companies_fixed": 0,
            "locations_fixed": 0,
            "closed": 0,
            "unreachable": 0,
            "attributes_filled": 0,
            "salaries_found": 0,
            "refined": 0,
        }

        for url, result in captured.items():
            job = by_url.get(url)
            if job is None:
                continue

            if result.description and len(result.description) > len(job.description or ""):
                job.description = result.description
                stats["described"] += 1

            if result.posted_at and job.date_confidence != DATE_EXACT:
                job.posted_at = result.posted_at
                job.date_confidence = DATE_EXACT
                stats["dates_found"] += 1

            # A portal scrape cannot see the employer from a listing page, so
            # "Unknown" is common and the posting page is where it gets fixed.
            if result.company and (job.company or "").strip().lower() in ("", "unknown"):
                job.company = result.company[:255]
                stats["companies_fixed"] += 1

            # Never overwrite a known city with the crawl country fallback.
            if result.location and (job.location or "").strip().lower() in (
                "", "unknown",
            ):
                job.location = result.location[:255]
                stats["locations_fixed"] += 1

            # Re-derive the inferred attributes from the body we just fetched.
            #
            # Stage 1 could only read the listing teaser, and a teaser almost
            # never says whether a role is hybrid or permanent — which is why
            # `work_mode` was populated on 2.7% of 2,583 live jobs while 85% of
            # them held a real posting body. We had already paid for the answer
            # and never re-read it (§0.5).
            #
            # Fill-only, never overwrite: a value already set came from evidence
            # too, and a body that happens not to repeat it is not evidence
            # against it (§5 invariant 2 — unknown is not known-not-matching).
            if result.description:
                meta = self._detect_job_metadata(job.title or "", result.description)
                for field in ("job_type", "work_mode", "experience_level"):
                    if getattr(job, field) is None and meta[field] is not None:
                        setattr(job, field, meta[field])
                        stats["attributes_filled"] += 1

                if not (job.salary_range or "").strip():
                    salary = extract_salary(result.description)
                    if salary:
                        job.salary_range = salary[:100]
                        stats["salaries_found"] += 1

                # Stage 1c — what the body IMPLIES: seniority from a stated
                # years-of-experience requirement, a workload from a Swiss
                # Pensum, the city from an address line.
                #
                # No corpus statistics are passed here, so `decision_keywords`
                # falls back to frequency alone. That is deliberate: document
                # frequency is a property of the whole catalogue and cannot be
                # computed from one posting mid-crawl. `scripts/refine_jobs.py`
                # re-runs this pass with real corpus statistics, which is where
                # the keyword list gets its quality.
                refinement = refine(
                    title=job.title or "",
                    description=result.description,
                    country=country,
                    salary_range=job.salary_range,
                    existing_level=job.experience_level,
                )
                filled = apply_refinement(job, refinement)
                if filled:
                    job.refined_at = datetime.utcnow()
                    stats["refined"] += 1

            job.enriched_at = datetime.utcnow()

            # Closure is decided by the liveness module's own rules and applied
            # through its two-strike policy, so capture cannot retire a job on
            # weaker evidence than the sweep would require.
            if result.accepting == LIVENESS_UNKNOWN:
                stats["unreachable"] += 1
            else:
                retired = liveness.apply_verdict(self.db, job, result.verdict())
                if retired:
                    job.closed_reason = result.accepting_reason[:255]
                    job.closed_at = datetime.utcnow()
                    stats["closed"] += 1

        try:
            self.db.commit()
        except Exception as e:
            self.db.rollback()
            logger.error(f"Phase 1b commit failed: {e}")

        logger.info(f"Phase 1b complete — {stats}")
        return stats

    # =========================================================================
    # PHASE 2 — User alignment (scoring + JobMatch)
    # =========================================================================

    async def align_jobs_to_user(
        self, user_id: int, deep_check: bool = False
    ) -> Dict[str, Any]:
        """
        Score all recent JobOpportunity records against the user's profile.
        Creates / updates JobMatch rows.  Optionally runs LLM deep-check on
        the top candidates.
        """
        profile = self.db.query(UserProfile).filter(
            UserProfile.user_id == user_id
        ).first()
        if not profile:
            return {"status": "error", "message": "User profile not found"}

        # EVERY live job. There is deliberately no age window here.
        #
        # Alignment used to filter on `first_seen_at >= now - 90 days`, which
        # stranded 679 eligible matches: they sat outside the window holding a
        # score of 0, and the only query that could have refreshed them excluded
        # them by construction. Staleness is not alignment's job — Stage 1
        # records when a posting was published and Stage 2 retires the ones that
        # left their source, so `is_live` is the correct and sufficient bound.
        jobs = (
            self.db.query(JobOpportunity)
            .filter(JobOpportunity.is_live == True)
            .all()
        )

        logger.info(f"Phase 2 — scoring {len(jobs)} jobs for user {user_id}")

        # Governance is profile-level, not job-level — load it once rather
        # than re-deriving it inside the scorer for every one of N jobs.
        gov = self._get_governance(user_id)

        # Pre-load existing matches in one query instead of one SELECT per job.
        existing_by_job = {
            m.job_opportunity_id: m
            for m in self.db.query(JobMatch).filter(JobMatch.user_id == user_id).all()
        }

        new_matches = 0
        updated_matches = 0
        eligible_count = 0
        top_score = 0

        update_mappings = []
        for job in jobs:
            # Stage 2 — eligibility gate (is this a candidate at all?)
            eligible, reason = self._evaluate_eligibility(
                job.title, self._scoring_text(job), profile, gov
            )

            # Stage 4 — alignment (how well does it fit?). Computed for EVERY
            # job, eligible or not.
            score = self._calculate_alignment_score(
                job.title, self._scoring_text(job), profile, gov
            )

            if eligible:
                eligible_count += 1
                top_score = max(top_score, score)

            existing_match = existing_by_job.get(job.id)

            if not existing_match:
                self.db.add(JobMatch(
                    user_id=user_id,
                    job_opportunity_id=job.id,
                    alignment_score=score,
                    is_eligible=eligible,
                    eligibility_reason=reason,
                    is_verified=False,
                    match_notes=f"Alignment: {score}%" if eligible else (reason or "Not eligible"),
                ))
                new_matches += 1
            else:
                update_mappings.append({
                    "id": existing_match.id,
                    "alignment_score": score,
                    "is_eligible": eligible,
                    "eligibility_reason": reason,
                })
                updated_matches += 1

        if update_mappings:
            self.db.bulk_update_mappings(JobMatch, update_mappings)
        self.db.commit()

        # Optional LLM deep-check on top candidates
        deep_verified = 0
        if deep_check:
            deep_verified = await self._deep_check_top_candidates(user_id, profile)

        logger.info(
            f"Phase 2 complete — scored={len(jobs)}, eligible={eligible_count}, "
            f"new_matches={new_matches}, updated={updated_matches}, "
            f"top_score={top_score}, deep_verified={deep_verified}"
        )

        return {
            "status": "completed",
            "jobs_scored": len(jobs),
            "eligible_count": eligible_count,
            "new_matches": new_matches,
            "updated_matches": updated_matches,
            "top_score": top_score,
            "deep_verified": deep_verified,
        }

    async def _deep_check_top_candidates(
        self, user_id: int, profile: UserProfile, limit: int = 20,
    ) -> int:
        """
        Fetch the real posting text for top candidates, persist it, re-score,
        then run the LLM alignment check.

        The fetched page text used to be discarded after the LLM call. Most
        scraped rows carry no description at all, so the heuristic scorer was
        working from the job title alone — persisting the text here means every
        later scoring pass, and the Applying Engine downstream, sees the real
        requirements instead of an empty string.
        """
        from app.services.extraction_service import ExtractionService
        extractor = ExtractionService()

        gov = self._get_governance(user_id)

        top_matches = (
            self.db.query(JobMatch, JobOpportunity)
            .join(JobOpportunity, JobMatch.job_opportunity_id == JobOpportunity.id)
            .filter(
                JobMatch.user_id == user_id,
                JobMatch.is_verified == False,
                or_(JobMatch.is_eligible == True, JobMatch.is_eligible.is_(None)),
                JobOpportunity.is_live == True,
            )
            # NULLs last: an unscored row is not a top candidate, but it must not
            # sort as if it scored zero either.
            .order_by(JobMatch.alignment_score.desc().nullslast())
            .limit(limit)
            .all()
        )

        verified = 0
        enriched = 0

        for match, job in top_matches:
            try:
                md = await extractor.extract_markdown(job.application_url)

                # Persist the real posting text so it benefits every future
                # scoring pass, not just this one LLM call.
                if md and len(md) > len(job.description or ""):
                    job.description = md[:20000]
                    enriched += 1

                    # Re-derive attributes and re-rank now that we have text.
                    meta = self._detect_job_metadata(job.title, md)
                    for field in ("job_type", "work_mode", "experience_level"):
                        if meta[field]:
                            setattr(job, field, meta[field])

                    eligible, reason = self._evaluate_eligibility(
                        job.title, md, profile, gov
                    )
                    match.is_eligible = eligible
                    match.eligibility_reason = reason
                    # Always scored — the fourth and last of the sites that used
                    # to suppress the score for ineligible rows.
                    match.alignment_score = self._calculate_alignment_score(
                        job.title, md, profile, gov
                    )

                if not md:
                    md = f"Title: {job.title}\n{job.description or ''}"

                analysis = await self._verify_alignment_robust(md, profile)
                if isinstance(analysis, dict) and analysis.get("page_type") == "single_job":
                    match.is_verified = True
                    match.alignment_score = analysis.get("match_score", match.alignment_score)
                    match.match_notes = analysis.get("reason", "")
                    verified += 1
            except Exception as e:
                logger.debug(f"Deep-check failed for {job.application_url}: {e}")

        self.db.commit()
        logger.info(
            f"Deep-check — {enriched} descriptions enriched, {verified} LLM-verified"
        )
        return verified

    # =========================================================================
    # Target scoring (standalone — called from "Target Scoring" button)
    # =========================================================================

    async def score_jobs_for_user(
        self, user_id: int, source_country: Optional[str] = None
    ) -> Dict[str, Any]:
        """Re-score existing JobOpportunity records for a user (last 30 days)."""
        profile = self.db.query(UserProfile).filter(
            UserProfile.user_id == user_id
        ).first()
        if not profile:
            return {"status": "error", "message": "User profile not found"}

        # Live jobs only — no age window, for the reason given in
        # align_jobs_to_user(). "Target Scoring" and "Refresh Jobs" must agree
        # about which jobs exist, or the two buttons produce different answers
        # from the same data.
        query = self.db.query(JobOpportunity).filter(JobOpportunity.is_live == True)
        if source_country:
            query = (
                query
                .join(JobSource, JobOpportunity.source_id == JobSource.id)
                .filter(JobSource.country == source_country)
            )
        jobs = query.all()

        gov = self._get_governance(user_id)
        existing_by_job = {
            m.job_opportunity_id: m
            for m in self.db.query(JobMatch).filter(JobMatch.user_id == user_id).all()
        }

        count = 0
        eligible_count = 0
        update_mappings = []
        for job in jobs:
            eligible, reason = self._evaluate_eligibility(
                job.title, self._scoring_text(job), profile, gov
            )
            # Always scored — see align_jobs_to_user() for why suppressing the
            # score for ineligible rows was wrong.
            score = self._calculate_alignment_score(
                job.title, self._scoring_text(job), profile, gov
            )
            if eligible:
                eligible_count += 1

            match = existing_by_job.get(job.id)
            if match:
                update_mappings.append({
                    "id": match.id,
                    "alignment_score": score,
                    "is_eligible": eligible,
                    "eligibility_reason": reason,
                })
            else:
                self.db.add(JobMatch(
                    user_id=user_id,
                    job_opportunity_id=job.id,
                    alignment_score=score,
                    is_eligible=eligible,
                    eligibility_reason=reason,
                    is_verified=False,
                ))
            count += 1

        if update_mappings:
            self.db.bulk_update_mappings(JobMatch, update_mappings)
        self.db.commit()
        return {
            "status": "success",
            "scored_count": count,
            "eligible_count": eligible_count,
        }

    # =========================================================================
    # Private helpers
    # =========================================================================

    def _calculate_alignment_score(
        self, title: str, snippet: str, profile: UserProfile,
        gov: Optional[Dict[str, Any]] = None,
    ) -> int:
        """
        Stage 4 — ALIGNMENT ONLY. Returns 0-100 for how well this job fits
        this profile.

        Measures profile fit and nothing else. Not data quality, not freshness,
        not eligibility — `_evaluate_eligibility` owns that, and callers must
        score every job regardless of its verdict.

        Never returns a value meaning "unknown": the floor is BASE_SCORE, so 0 is
        unreachable from a real assessment. That is deliberate, and it is what
        lets a stored NULL mean "not yet scored" without ambiguity. Do not add a
        `return 0` path.

        Thin wrapper over `explain_alignment_score()`, which owns the rules. The
        two must never be separate implementations: an explanation that can drift
        from the score it explains is worse than no explanation, because it is
        trusted.
        """
        return self.explain_alignment_score(title, snippet, profile, gov)["score"]

    def explain_alignment_score(
        self, title: str, snippet: str, profile: UserProfile,
        gov: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """
        The alignment score AND the reason for it.

        Returns the final score plus every component that contributed, so a
        ranking can be audited instead of taken on trust. Before this existed a
        score was an opaque number: "Creative director scores 98" was observable,
        but WHY it scored 98 required reading the source and guessing.

        Every component is currently all-or-nothing — one keyword hit awards the
        full weight — so a job matching one skill scores exactly as well as a job
        matching fifteen. That is visible here rather than buried, which is the
        point.
        """
        try:
            from app.config import HEURISTIC_WEIGHTS
        except ImportError:
            HEURISTIC_WEIGHTS = {}

        components: Dict[str, int] = {}
        t_lower = (title or "").lower()
        s_lower = (snippet or "").lower()
        full = f"{t_lower} {s_lower}"

        gov = gov if gov is not None else self._get_governance(profile.user_id)
        tier1 = [k.lower() for k in gov.get("tier1_keywords", [])]
        tier2 = [k.lower() for k in gov.get("tier2_keywords", [])]
        from app.services.profile_governance import target_titles
        from app.services.job_refinement import title_seniority_rank
        titles = target_titles(profile.desired_job_title)
        # The titles in the target field, not the whole headline: "Swiss
        # C-Permit | ServiceNow & SAP" made "permit" and "sap" discipline words.
        target_role = " ".join(titles).lower()
        target_ranks = [r for r in (title_seniority_rank(t) for t in titles) if r is not None]
        target_rank = target_ranks[0] if target_ranks else None
        job_rank = title_seniority_rank(title)
        # The target's level or one above. "IT Team Lead" used to count as a
        # level match for an "IT Director" target because ANY seniority word
        # did — manager, lead and officer were treated as director. One level
        # below is now right-field-wrong-level (the discipline band); two below
        # is ineligible (`_evaluate_eligibility`).
        level_match = (target_rank is not None and job_rank is not None
                       and target_rank <= job_rank <= target_rank + 1)
        components["base"] = HEURISTIC_WEIGHTS.get("BASE_SCORE", 20)

        # 1. Target title match, in three tiers.
        #
        #    A title carries two independent facts — discipline and seniority —
        #    and a role match needs BOTH. Requiring the discipline is what
        #    separates "IT Infrastructure Director" from "Creative Director":
        #    the second has the seniority and none of the discipline, and used
        #    to score 98 against an "IT Director" target on the strength of the
        #    word "director" alone.
        job_tokens = _title_tokens(t_lower)
        want_seniority, want_discipline = split_target_title(target_role)
        if target_rank is not None:
            has_seniority = level_match
        else:
            # The target states no level: fall back to sharing a level word.
            has_seniority = bool(job_tokens & want_seniority)
        has_discipline = bool(job_tokens & want_discipline)

        if self._kw_hit(t_lower, tier1):
            # The target title, verbatim. Strongest possible evidence.
            components["title_exact"] = HEURISTIC_WEIGHTS.get("TITLE_MATCH", 30)
        elif has_discipline and has_seniority:
            # Same discipline, same level, different wording. This is what a
            # real posting looks like, and it fired on 1 job in 1,919 before
            # the phrase requirement was removed.
            components["title_role"] = HEURISTIC_WEIGHTS.get("TITLE_ROLE_MATCH", 24)
        elif has_discipline:
            # Right field, level unclear or different.
            components["title_discipline"] = HEURISTIC_WEIGHTS.get(
                "TITLE_PARTIAL_MATCH", 12)

        # 2. Seniority signal in the title + Action Verb Altitude calibration in the body.
        #    Skipped when a role match already accounted for it, or the same
        #    fact would be paid for twice — which is how a title carrying only
        #    the word "director" accumulated both the seniority bonus and a
        #    title bonus.
        from app.services.job_refinement import compute_action_verb_altitude, segment_job_sections
        verb_info = compute_action_verb_altitude(title or "", snippet or "")

        if "title_role" not in components and "title_exact" not in components:
            if level_match:
                components["seniority"] = HEURISTIC_WEIGHTS.get("SENIORITY_MATCH", 15)
            elif want_seniority and verb_info.get("implied_level") == "Director":
                # Title was ambiguous (e.g. "AI Transformation Lead" or "Enterprise Architect"),
                # but body action verbs show strong L3/L4 executive governance altitude
                components["seniority"] = int(HEURISTIC_WEIGHTS.get("SENIORITY_MATCH", 15) * 0.75)

        # Guard against "Title-Inflated" execution-heavy roles when targeting L3/L4 leadership:
        # If the user wants leadership (`want_seniority`) and the body has >=4 execution verbs
        # (`configure, support, test, debug`) with 0 governance verbs, apply an altitude penalty.
        if want_seniority and verb_info["execution_count"] >= 4 and verb_info["leadership_count"] == 0:
            components["altitude_mismatch_penalty"] = -8

        # 3. Location proximity.
        #    Reads `desired_location` — where the user wants to WORK — falling
        #    back to `location`, which is a home postal address. Scoring on the
        #    home address matched nothing: the first comma-separated part of
        #    "Arisdörferstrasse 7, 4414 Füllinsdorf" is a street name, so this
        #    signal never fired for the one real profile in the database.
        target_loc = ((profile.desired_location or "") or (profile.location or "")).lower()
        parts = [p.strip() for p in target_loc.split(",") if p.strip()]
        if parts:
            if self._kw_hit(full, [parts[0]]):
                components["location"] = HEURISTIC_WEIGHTS.get("LOCATION_MATCH", 10)
            elif self._kw_hit(full, [parts[-1]]):
                components["location_weak"] = 5

        # 4. Domain / tier-2 competency overlap (Section-Weighted: Mission 2.5x, Core 1.8x, Nice-to-Have 0.7x)
        sections = segment_job_sections(title or "", snippet or "")
        max_domain_pts = HEURISTIC_WEIGHTS.get("INDUSTRY_MATCH", 15)
        if self._kw_hit(sections["mission"], tier2):
            components["domain"] = max_domain_pts
        elif self._kw_hit(sections["core"], tier2):
            components["domain"] = max(12, int(max_domain_pts * 0.85))
        elif self._kw_hit(full, tier2):
            components["domain"] = max(8, int(max_domain_pts * 0.55))

        # 5. Skills overlap (graduated by matched skill count instead of binary 1-hit = max)
        user_skills = []
        if profile.user and profile.user.skills:
            for sk in profile.user.skills:
                cat = (sk.get("category", "") if isinstance(sk, dict) else getattr(sk, "category", "")) or ""
                if cat.lower() == "language":
                    continue
                name = sk.get("skill_name", "") if isinstance(sk, dict) else getattr(sk, "skill_name", "")
                if name and len(name) > 2 and name.lower() not in user_skills:
                    user_skills.append(name.lower())
        for t3 in gov.get("tier3_keywords", []):
            if t3 and len(t3) > 2 and t3.lower() not in user_skills:
                user_skills.append(t3.lower())
        matched_skills = [sk for sk in user_skills if (sk in full and _get_kw_pattern(sk).search(full))]
        if matched_skills:
            max_skill_pts = HEURISTIC_WEIGHTS.get("SKILLS_MATCH", 20)
            n_sk = len(matched_skills)
            if n_sk == 1:
                components["skills"] = max(8, int(max_skill_pts * 0.4))
            elif n_sk == 2:
                components["skills"] = max(13, int(max_skill_pts * 0.65))
            elif n_sk in (3, 4):
                components["skills"] = max(17, int(max_skill_pts * 0.85))
            else:
                components["skills"] = max_skill_pts
            # 3-Tier Ontology Roll-up: matching >=2 Level-3 child skills proves parent Level-2 Domain Capability
            if n_sk >= 2 and "domain" not in components:
                components["domain"] = HEURISTIC_WEIGHTS.get("INDUSTRY_MATCH", 15)

        # 6. Experience-description overlap (graduated by shared vocabulary density)
        overlap_count = 0
        if profile.user and profile.user.experiences:
            exp_words = getattr(profile, "_cached_exp_words", None)
            if exp_words is None:
                exp_words = set()
                for exp in profile.user.experiences:
                    desc = exp.get("description", "") if isinstance(exp, dict) else getattr(exp, "description", "")
                    if desc:
                        exp_words.update(w for w in desc.lower().split() if len(w) > 5)
                try:
                    setattr(profile, "_cached_exp_words", exp_words)
                except Exception:
                    pass
            snippet_words = {w for w in s_lower.split() if len(w) > 5}
            overlap = exp_words & snippet_words
            overlap_count = len(overlap)
            if overlap_count >= 2:
                max_desc_pts = HEURISTIC_WEIGHTS.get("DESCRIPTION_MATCH", 25)
                if overlap_count <= 3:
                    components["description"] = max(10, int(max_desc_pts * 0.45))
                elif overlap_count <= 6:
                    components["description"] = max(18, int(max_desc_pts * 0.72))
                else:
                    components["description"] = max_desc_pts

        # 7. Penalise residual page-furniture titles
        if self._kw_hit(t_lower, [
            "cookie", "privacy", "headquarters", "about us", "our story",
        ]):
            components["page_furniture_penalty"] = -60

        raw = sum(components.values())

        # A job whose TITLE shows no relevance to the target discipline cannot
        # rank alongside one that does, however much generic overlap it shows.
        #
        # Measured before this rule: "HR manager", "Junior communications
        # manager" and "Strategy consultant" all scored 98 against an "IT
        # Director" target, tying with genuine IT leadership roles. None had any
        # title relevance. The arithmetic made it inevitable — base (25) plus
        # location, skills and description (15+20+25) reaches exactly 100, so the
        # title, the single most important signal, was not NECESSARY to max out.
        #
        # The corroborating signals are SCALED rather than capped. A flat ceiling
        # was tried first and collapsed 1,150 jobs onto exactly 55, destroying
        # every distinction between them; scaling keeps their relative order
        # while bounding the group below genuine title matches.
        #
        # Arithmetic: with a title match the ceiling is 98; without one the
        # maximum is base + 0.5 x (15+15+20+25+15) = 70. The two bands cannot
        # cross, and ordering inside each is preserved.
        # Three bands, graduated by how confident the TITLE makes us that this
        # is the right role. Corroborating signals are weighted by that
        # confidence rather than counted at face value.
        #
        #   exact / role match   full weight        ceiling 98
        #   discipline only      three quarters     ceiling ~85
        #   no title relevance   half               ceiling 70
        #
        # The middle band exists because "Intern - Technology Consulting" scored
        # 97: it matched the discipline, landed in the unscaled band, and then
        # collected every corroborating point. Right field is not the same as
        # right role.
        base_points = components.get("base", 0)
        strong_title = ("title_exact" in components or "title_role" in components)
        weak_title = "title_discipline" in components
        title_matched = strong_title or weak_title

        if strong_title:
            factor = 1.0
        elif weak_title:
            factor = HEURISTIC_WEIGHTS.get("DISCIPLINE_ONLY_FACTOR", 0.75)
        else:
            factor = HEURISTIC_WEIGHTS.get("NO_DISCIPLINE_FACTOR", 0.5)

        scaled = factor < 1.0
        if scaled:
            discretionary = raw - base_points
            raw = base_points + int(discretionary * factor)

        score = max(5, min(raw, 98))

        return {
            "score": score,
            "raw": raw,
            "components": components,
            "matched_skills": matched_skills,
            "description_overlap_count": overlap_count,
            "title_matched": title_matched,
            "corroboration_scaled": scaled,
            # `raw` above 98 means the cap absorbed real differences: two jobs
            # scoring 130 and 98 both present as 98, so the ranking cannot
            # separate them.
            "capped": raw > 98,
            "floored": raw < 5,
        }

    # ── Stage 2: eligibility ───────────────────────────────────────────────

    def _get_governance(self, user_id: int) -> Dict[str, Any]:
        """Load governance rules for a user, falling back to safe defaults."""
        try:
            from app.services.profile_governance import ProfileGovernanceService
            return ProfileGovernanceService.get_user_governance(self.db, user_id)
        except Exception as e:
            logger.warning(f"Governance lookup failed for user {user_id}: {e}")
            # Degrade to the profile's own titles, never another user's career.
            from app.services.profile_governance import target_titles
            profile = self.db.query(UserProfile).filter(UserProfile.user_id == user_id).first()
            return {
                "exclusion_keywords": [],
                "tier1_keywords": target_titles(profile.desired_job_title if profile else None),
                "tier2_keywords": [],
            }

    def _evaluate_eligibility(
        self, title: str, snippet: str, profile: UserProfile,
        gov: Optional[Dict[str, Any]] = None,
    ) -> Tuple[bool, Optional[str]]:
        """
        Stage 2 — hard yes/no gate. Returns (is_eligible, reason_if_rejected).

        Rejects ONLY on positive evidence of a mismatch. Absence of evidence
        is never grounds for rejection: the previous implementation demanded
        an English IT keyword somewhere in title+description and scored 0
        otherwise, which silently eliminated German-language titles such as
        "Leiter Informatik" and every posting whose description we failed to
        capture — which is most of them.
        """
        t_lower = (title or "").lower()
        gov = gov if gov is not None else self._get_governance(profile.user_id)

        target_role = (profile.desired_job_title or "").lower()
        target_ind = (profile.industry or "").lower()

        is_it_candidate = self._kw_hit(f"{target_role} {target_ind}", [
            "it", "tech", "technology", "software", "digital", "data", "ai",
            "cloud", "information", "cyber", "sap",
        ])

        # 1. Positively identified as an unrelated professional domain
        if is_it_candidate and self._kw_hit(t_lower, UNRELATED_DOMAINS):
            return False, "Unrelated professional domain"

        # 2. Hands-on worker-class role while targeting leadership
        is_management = self._kw_hit(target_role, [
            "director", "head", "manager", "vp", "lead", "chief", "cio", "cto",
        ])
        if is_management:
            for ex in gov.get("exclusion_keywords", []):
                if self._kw_hit(t_lower, [ex]):
                    return False, f"Hands-on role excluded for leadership target: {ex}"

        # 3. Seniority two or more levels below the target, as positive evidence
        #    from both titles. EY "Tax Consultant (Graduate)" reached a
        #    Director-level candidate's queue — and was submitted — because no
        #    rule compared levels at all. A title that states no level is
        #    unknown and passes (§5 invariant 2).
        from app.services.profile_governance import target_titles
        from app.services.job_refinement import title_seniority_rank, TIER_TO_LEVEL
        target_ranks = [r for r in (title_seniority_rank(t) for t in target_titles(profile.desired_job_title))
                        if r is not None]
        job_rank = title_seniority_rank(title)
        if target_ranks and job_rank is not None and job_rank <= target_ranks[0] - 2:
            return False, (f"Seniority mismatch: L{job_rank} {TIER_TO_LEVEL[job_rank]} role "
                           f"for an L{target_ranks[0]} {TIER_TO_LEVEL[target_ranks[0]]} target")

        return True, None

    @staticmethod
    def _scoring_text(job) -> str:
        """
        The posting text that scoring and eligibility should read.

        Prefers `description_clean`, which is the posting with site furniture
        removed. 17.7% of the raw catalogue is cookie banners, navigation and
        "similar jobs" sidebars — and it is not inert: the sidebar was donating
        another job's Pensum and contract type, and the same sidebar had three
        unrelated postings sharing one salary figure. Matching on it means
        matching against the website.

        Falls back to the raw description, because cleaning needs corpus
        statistics and so cannot run on a posting captured moments ago.
        """
        return getattr(job, "description_clean", None) or job.description or ""

    @staticmethod
    def _kw_hit(text: str, keywords: List[str]) -> bool:
        """
        Whole-token keyword match.

        Substring matching (`"cto" in text`) silently matched "cto" inside
        "director" and "intern" inside "international", which corrupted the
        seniority of most rows. Lookarounds rather than \\b so terms with
        leading/trailing punctuation ("sr.", "c-level") still anchor correctly.
        """
        for kw in keywords:
            k = kw.strip().lower()
            if not k:
                continue
            if _get_kw_pattern(k).search(text):
                return True
        return False

    def _detect_job_metadata(self, title: str, snippet: str) -> Dict[str, Optional[str]]:
        """
        Infer job attributes from the posting text.

        Returns None for any attribute with no supporting evidence. This used
        to default to Permanent / Hybrid / Mid-Senior Level, which meant ~99%
        of rows carried invented values (791/800 were "Hybrid") that the UI
        then filtered on as though they were facts. "Unknown" must stay
        distinguishable from "known to be X".

        Seniority is read from the TITLE ONLY. A description routinely says
        "reports to the CTO", "master's graduate welcome" or "international
        team" — none of which describe the seniority of the role being
        advertised. Work mode and contract type are genuinely stated in the
        body, so those read title + description.
        """
        title_l = (title or "").lower()
        full_l = f"{title or ''} {snippet or ''}".lower()

        # --- Experience level (title only) ---
        # Order matters: Executive outranks Director ("Managing Director"),
        # and Associate outranks Mid-Senior ("Junior Project Lead").
        # One rule (§5 invariant 12): the same ranking calibration, scoring
        # and eligibility read. This block used to be a third, different copy.
        from app.services.job_refinement import title_seniority_level
        level: Optional[str] = title_seniority_level(title_l)
        # "Executive" alone is not a level: "Executive Assistant", "Account Executive".
        if level is None and self._kw_hit(title_l, ["c-level"]):
            level = "Executive"
        elif level is None and self._kw_hit(title_l, ["expert", "erfahren", "experienced"]):
            level = "Mid-Senior Level"

        # --- Work mode (title + description) ---
        mode: Optional[str] = None
        if self._kw_hit(full_l, [
            "remote", "100% remote", "fully remote", "home office",
            "work from home", "telework", "work from anywhere",
        ]):
            mode = "Remote"
        elif self._kw_hit(full_l, ["hybrid", "hybride", "hybrides arbeiten"]):
            mode = "Hybrid"
        elif self._kw_hit(full_l, [
            "on-site", "on site", "onsite", "in-office", "vor ort",
            "non-remote", "presence required",
        ]):
            mode = "On-site"

        # --- Job type (title + description) ---
        # Bare "contract" is deliberately absent: permanent postings routinely
        # say "employment contract" / "permanent contract", which flipped real
        # permanent roles to Contract and hid them behind the Perm filter.
        j_type: Optional[str] = None
        if self._kw_hit(full_l, [
            "freelance", "interim", "contractor", "contracting", "fixed-term",
            "fixed term", "temporary contract", "contract role",
            "contract position", "befristet", "temporär", "cdd",
        ]):
            j_type = "Contract"
        elif self._kw_hit(full_l, [
            "permanent", "unbefristet", "festanstellung", "dauerstelle", "cdi",
        ]):
            j_type = "Permanent"

        return {"experience_level": level, "work_mode": mode, "job_type": j_type}

    def _detect_location(
        self, title: str, snippet: str, country: Optional[str] = None
    ) -> str:
        text = f"{title} {snippet}".lower()

        # Clear international signals
        intl = ["hyderabad", "bangalore", "bengaluru", "mumbai", "pune",
                "shanghai", "beijing", "tokyo", "hong kong", "singapore",
                "new york", "san francisco", "los angeles", "milwaukee",
                "chicago", "boston", "seattle", "austin", "atlanta",
                "dallas", "houston", "denver", "virginia", "mclean",
                "united states", "usa", "u.s.", "us_experienced_careers"]
        if any(b in text for b in intl) and country not in ("India", "Singapore", "USA"):
            return "International"

        cities = CITY_MAP.get(country, []) if country else []
        if not cities:
            for clist in CITY_MAP.values():
                cities.extend(clist)

        for city in cities:
            if city.lower() in text:
                return city

        return country or "Unknown"

    async def _verify_alignment_robust(
        self, content_md: str, profile: UserProfile
    ) -> Dict[str, Any]:
        """LLM deep-check: is this a single job that matches the user?"""
        if len(content_md) > 4000:
            content_md = content_md[:2000] + "\n...[TRUNCATED]...\n" + content_md[-2000:]

        prompt = f"""
Role: Senior Career Specialist.

Task: Deep alignment check between the [Job Page] and the [User Profile].

Rules:
1. PAGE TYPE — is this a SINGLE job description? Hard-fail if it is a list/search page.
2. LOCATION — is the job in {profile.location or 'Global'} or same country? Hard-fail only if completely different country.
3. SENIORITY — does it match {profile.desired_job_title}?
4. MATCH SCORE — integer 0-100.

Job Page:
{content_md}

User Profile:
- Target Role: {profile.desired_job_title}
- Summary: {(profile.summary or '')[:400]}

Return JSON ONLY:
{{
    "page_type": "single_job"|"aggregate_list"|"other",
    "match_score": 0-100,
    "extracted_title": "string",
    "extracted_company": "string",
    "reason": "one-line explanation"
}}
"""
        try:
            return await self.llm._get_gemini_response(prompt)
        except Exception as e:
            logger.error(f"LLM alignment check failed: {e}")
            return {"page_type": "other", "match_score": 0, "reason": str(e)}
