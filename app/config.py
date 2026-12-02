"""
Configuration settings for Career Revolution.
"""

import logging
import os
from typing import Optional

from pydantic import field_validator
from pydantic_settings import BaseSettings

class Settings(BaseSettings):
    """Application settings."""
    
    # Database
    database_url: str = "sqlite:///./career_revolution.db"
    
    # JWT
    secret_key: str = "your-secret-key-change-in-production"
    algorithm: str = "HS256"
    access_token_expire_minutes: int = 30
    
    # Email (SMTP)
    smtp_server: str = os.getenv("SMTP_SERVER", "smtp.gmail.com")
    smtp_port: int = int(os.getenv("SMTP_PORT", "587"))
    smtp_username: str = os.getenv("SMTP_USERNAME", "")
    smtp_password: str = os.getenv("SMTP_PASSWORD", "")
    email_from: str = os.getenv("EMAIL_FROM", "noreply@career-revolution.com")
    email_from_name: str = os.getenv("EMAIL_FROM_NAME", "Career Revolution")
    
    # App
    app_name: str = "Career Revolution"
    app_url: str = os.getenv("APP_URL", "http://localhost:8000")
    frontend_url: str = os.getenv("FRONTEND_URL", "http://localhost")
    
    # ── LLM providers ────────────────────────────────────────────────────────
    # Fixed policy, deliberately NOT a runtime choice:
    #
    #   DeepSeek  all text work
    #   Gemini    vision only (screenshots, scanned documents)
    #
    # There is no `llm_provider` setting any more. It used to select Gemini or
    # Claude for everything, which meant the same task could bill to different
    # vendors on different days and nobody could answer what a feature cost.
    # Claude/Anthropic support was removed rather than left dormant: an unused
    # code path that can still spend money is a liability, not flexibility.
    #
    # Enforcement lives in app/services/llm_budget.py — an unrecognised provider
    # raises rather than falling back, and every call is capped and metered.
    deepseek_api_key: Optional[str] = os.getenv("DEEPSEEK_API_KEY")
    gemini_api_key: Optional[str] = os.getenv("GEMINI_API_KEY")
    
    # Discovery & Extraction APIs
    serper_api_key: Optional[str] = os.getenv("SERPER_API_KEY")
    tavily_api_key: Optional[str] = os.getenv("TAVILY_API_KEY")
    firecrawl_api_key: Optional[str] = os.getenv("FIRECRAWL_API_KEY")
    
    # Security
    credential_encryption_key: Optional[str] = os.getenv("CREDENTIAL_ENCRYPTION_KEY")
    
    # ── Auto-apply browser ───────────────────────────────────────────────────
    #
    # Headless by default (MT-1). It used to be `headless=False`, hardcoded:
    # the Chromium window opened on the *server's* desktop, and the error text
    # told the user to "check the browser window" they had no way to reach. On
    # a hosted instance there is no desktop to open it on at all, so this was
    # the single change that made more than one account impossible.
    #
    # When the agent gets stuck it now captures a screenshot and the page's
    # form fields before closing, and the intervention modal shows them — the
    # user sees what the agent saw, wherever the server is running.
    #
    # Set `AUTO_APPLY_HEADLESS=false` to watch a run locally while debugging a
    # portal. That is a developer affordance, not a supported mode: nothing in
    # the product may depend on a human being able to see that window.
    #
    # Parsed by `_parse_headless` below rather than by pydantic's own bool
    # coercion, which raises on anything outside its known token list. A
    # mistyped debug flag must not take the whole server down, and — more
    # importantly — must never be read as "open a window": only the explicit
    # off-switches below turn headless off, and anything else stays headless
    # with a warning (§0.2 rule 4, degrade safely).
    auto_apply_headless: bool = True

    @field_validator("auto_apply_headless", mode="before")
    @classmethod
    def _parse_headless(cls, v):
        if isinstance(v, bool) or v is None:
            return True if v is None else v
        token = str(v).strip().lower()
        if token in ("false", "0", "no", "off"):
            return False
        if token not in ("true", "1", "yes", "on", ""):
            logging.getLogger(__name__).warning(
                "AUTO_APPLY_HEADLESS=%r is not a recognised value; "
                "keeping the apply browser headless.", v,
            )
        return True

    # File upload
    upload_base_path: str = "uploads"
    max_upload_size_mb: int = 10
    allowed_file_types: list = [".pdf", ".doc", ".docx", ".txt", ".png", ".jpg", ".jpeg"]
    
    class Config:
        env_file = ".env"
        extra = "ignore"

# Create settings instance
settings = Settings()

# RETIRED — do not reintroduce.
#
# Alignment used to select candidates with
# `first_seen_at >= now - JOB_ALIGNMENT_WINDOW_DAYS`. The window was a proxy for
# freshness, and it stranded rows: 679 eligible matches sat outside it holding a
# score of 0 that no amount of re-running could ever refresh, because the query
# that would rescore them excluded them by construction.
#
# Freshness now belongs where it is actually known — Stage 1 capture records
# `posted_at` / `last_seen_at`, and Stage 2 retires postings that left their
# source. Alignment therefore scores every live job, full stop. Bounding the
# work by *age* was solving the wrong problem; `is_live` bounds it correctly.
#
# JOB_ALIGNMENT_WINDOW_DAYS = ...

# Minimum alignment score for a job to appear under "My Matches".
#
# Eligibility (Stage 3) decides whether a job is a candidate at all; this only
# controls how far down the ranking the default view reaches. A NULL score means
# "not yet scored" and is never silently treated as below the floor.
ALIGNMENT_SCORE_FLOOR = int(
    os.getenv("ALIGNMENT_SCORE_FLOOR", os.getenv("MATCH_SCORE_FLOOR", "50"))
)

# ── What counts as a job, and how long we keep it ────────────────────────────
#
# A posting without its full text cannot be matched to a profile, and a real
# employer publishes one: a stored job with only a teaser is either a fragment
# (job-room's old highlighted search returned 200-character extracts) or not a
# posting at all. Below this many characters a job is held back — captured once,
# never matched or shown — and retired if capture cannot complete it.
MIN_DESCRIPTION_CHARS = int(os.getenv("MIN_DESCRIPTION_CHARS", "300"))

#: Days a job may stay without a full description after its capture was tried.
INCOMPLETE_GRACE_DAYS = int(os.getenv("INCOMPLETE_GRACE_DAYS", "3"))

#: Age never closes a job — only evidence from its source does. Age ranks: in
#: My Matches a job published (or first seen) within this many days is listed
#: before older open jobs, which stay visible further down.
FRESH_JOB_DAYS = int(os.getenv("FRESH_JOB_DAYS", "30"))

#: Market intelligence, the ontology sync and the profile audit read every job
#: open now or closed within this window: a closed job's requirements are still
#: evidence of what the market asks for. Closing a job must not shrink them.
MARKET_CORPUS_DAYS = int(os.getenv("MARKET_CORPUS_DAYS", "365"))

#: A closed job is kept this long after closing (the market corpus window), then
#: deleted when the purge is enabled. A job the user applied to is never deleted.
CLOSED_JOB_RETENTION_DAYS = int(os.getenv("CLOSED_JOB_RETENTION_DAYS", str(MARKET_CORPUS_DAYS)))

#: Deleting is permanent, so the purge runs only when switched on.
JOB_PURGE_ENABLED = os.getenv("JOB_PURGE_ENABLED", "false").strip().lower() in ("1", "true", "yes", "on")

#: Deprecated alias, kept so an old import fails loudly at the name rather than
#: silently reading a different value. Remove once nothing references it.
MATCH_SCORE_FLOOR = ALIGNMENT_SCORE_FLOOR

# Heuristic Discovery Engine Scoring Weights
HEURISTIC_WEIGHTS = {
    "BASE_SCORE": 25,
    "TITLE_MATCH": 30,          # exact tier-1 target title
    "TITLE_ROLE_MATCH": 24,     # same discipline AND same level, different wording
    "TITLE_PARTIAL_MATCH": 12,  # right discipline, level unclear
    "SENIORITY_MATCH": 15,
    "LOCATION_MATCH": 15,
    "INDUSTRY_MATCH": 15,
    "SKILLS_MATCH": 20,
    "DESCRIPTION_MATCH": 25,
    # Applied to the corroborating signals when the TITLE shows no relevance to
    # the target discipline. Without it, base + location + skills + description
    # reaches 100 and an "HR manager" ties with a genuine IT Director role.
    # Generic overlap is corroborating evidence, not primary evidence.
    #
    # Scaling rather than a flat ceiling: a ceiling collapsed 1,150 jobs onto one
    # value and destroyed all ordering among them. This bounds the no-title band
    # at 70 while preserving order inside it.
    "NO_DISCIPLINE_FACTOR": 0.5,
    # Right field, wrong or unclear level. "Intern - Technology Consulting"
    # matched the discipline, landed in the unscaled band and scored 97.
    "DISCIPLINE_ONLY_FACTOR": 0.75,
}
# How often the job-room.ch fast lane pulls newly published vacancies and aligns
# them to every user. job-room (the official Swiss public portal) often lists
# vacancies before other portals, so this is the speed lever for responding
# first. It sees public ads only — not the RAV-restricted 5-day window.
# The sync and the alignment run off the server's event loop
# (app/services/isolated.py), so the interval is purely a business choice.
JOB_ROOM_FAST_LANE_MINUTES = int(os.getenv("JOB_ROOM_FAST_LANE_MINUTES", "60"))

# job-room capture paging: newest first, this many ads per request, at most this
# many pages per sync (bounds a first run or a long outage; a caught-up sync
# stops after the first page of already-known ads).
JOB_ROOM_PAGE_SIZE = int(os.getenv("JOB_ROOM_PAGE_SIZE", "100"))
JOB_ROOM_MAX_PAGES = int(os.getenv("JOB_ROOM_MAX_PAGES", "10"))

# jobs.ch capture: ~40,000 ads a week (measured 2026-12-02), ~3,000 between the
# twice-daily refreshes; at most this many pages of 100 per sync.
JOBS_CH_MAX_PAGES = int(os.getenv("JOBS_CH_MAX_PAGES", "40"))

# A paged portal capture (jobs.ch, job-room) stops itself after this many
# seconds and keeps what it read. The run's per-source timeout is this + 30,
# because a cancelled capture loses everything it had collected.
PAGED_SOURCE_BUDGET_S = int(os.getenv("PAGED_SOURCE_BUDGET_S", "150"))

# Career-site capture (app/services/career_sites.py): an employer's own career
# site read through its platform (Workday, SmartRecruiters, SuccessFactors) or
# its sitemap + schema.org JobPosting. Bounded per source per run; a capture
# stops on its own budget and keeps what it read (a cancelled one keeps nothing).
CAREER_SITE_BUDGET_S = int(os.getenv("CAREER_SITE_BUDGET_S", "45"))
CAREER_SITE_MAX_JOBS = int(os.getenv("CAREER_SITE_MAX_JOBS", "500"))
CAREER_SITE_MAX_PAGE_FETCHES = int(os.getenv("CAREER_SITE_MAX_PAGE_FETCHES", "600"))
# A remembered out-of-market / no-data page is re-examined after this long.
CAREER_SITE_RECHECK_DAYS = int(os.getenv("CAREER_SITE_RECHECK_DAYS", "30"))
