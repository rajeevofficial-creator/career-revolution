"""
Database models for Career Revolution.
"""

from sqlalchemy import create_engine, Column, Integer, String, DateTime, Text, Boolean, ForeignKey, JSON
from sqlalchemy.ext.declarative import declarative_base
from sqlalchemy.orm import relationship, sessionmaker
from app.utils.security import EncryptedText
from datetime import datetime
import os

Base = declarative_base()

class User(Base):
    """User account model."""
    __tablename__ = "users"
    
    id = Column(Integer, primary_key=True, index=True)
    email = Column(String(255), unique=True, index=True, nullable=False)
    password_hash = Column(String(255), nullable=False)
    full_name = Column(String(255))
    is_active = Column(Boolean, default=True)
    is_verified = Column(Boolean, default=False)
    is_admin = Column(Boolean, default=False)
    created_at = Column(DateTime, default=datetime.utcnow)
    last_login = Column(DateTime, nullable=True)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)
    
    # Relationships
    profile = relationship("UserProfile", back_populates="user", uselist=False)
    documents = relationship("UserDocument", back_populates="user")
    skills = relationship("UserSkill", back_populates="user")
    experiences = relationship("UserExperience", back_populates="user")
    educations = relationship("UserEducation", back_populates="user")
    job_opportunities = relationship("JobOpportunity", back_populates="user")

class SystemSetting(Base):
    """Global system configuration key-value pairs for Admin governance."""
    __tablename__ = "system_settings"

    key = Column(String(255), primary_key=True, index=True)
    value = Column(Text, nullable=True)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)


class PortalEvent(Base):
    """
    One step of one portal interaction: register / sign_in / reset / apply, with
    its outcome, per ATS platform and tenant. The success measure for automated
    applying is read from here: was the account created correctly the first
    time, and was the application then submitted without a human?
    """
    __tablename__ = "portal_events"

    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=False, index=True)
    application_id = Column(Integer, ForeignKey("job_applications.id"), nullable=True)
    platform = Column(String(40), nullable=False, index=True)
    tenant = Column(String(120), nullable=True)
    event = Column(String(30), nullable=False)        # register | sign_in | reset | apply
    outcome = Column(String(40), nullable=False)      # ok | needs_verification | invalid_credentials | captcha | ...
    first_attempt = Column(Boolean, default=False)
    detail = Column(String(300), nullable=True)
    created_at = Column(DateTime, default=datetime.utcnow, index=True)


class NotificationLog(Base):
    """
    One row per alert already sent, keyed by what the alert is ABOUT.

    Alerts repeated because the only memory was an in-process set: every server
    restart re-sent the last 7 days of recruiter mail, three running server
    processes each sent their own copy, and every rerun of a stuck application
    re-sent the same "action required". A table is shared by every process and
    survives restarts.
    """
    __tablename__ = "notification_log"

    dedupe_key = Column(String(300), primary_key=True)
    sent_at = Column(DateTime, default=datetime.utcnow)


class SystemIssue(Base):
    """
    An operational problem the operator needs to know about, surfaced on the
    in-app banner.

    Before this existed, the only channel for "something is wrong" was the
    server log. A capture run that failed, an LLM budget that ran out, an
    expired LinkedIn session — all of it presented to the user as a screen that
    was merely empty or a feature that quietly did nothing. §0.2 rule 7 says an
    empty state must diagnose itself; this is where the diagnosis lives.

    Keyed by a stable `code` so the same condition updates one row instead of
    accumulating duplicates: raising the same issue twice is not two problems.
    """
    __tablename__ = "system_issues"

    id = Column(Integer, primary_key=True, index=True)
    code = Column(String(64), unique=True, nullable=False, index=True)
    severity = Column(String(16), default="warning")   # critical | warning | info
    title = Column(String(255), nullable=False)
    detail = Column(Text, nullable=True)
    # How many times the condition has been re-raised while still unresolved —
    # "the LLM cap was hit 40 times today" is a different story from "once".
    occurrences = Column(Integer, default=1)
    first_seen_at = Column(DateTime, default=datetime.utcnow)
    last_seen_at = Column(DateTime, default=datetime.utcnow)
    is_active = Column(Boolean, default=True)
    resolved_at = Column(DateTime, nullable=True)
    # A dismissed issue stops showing until the condition re-raises it, so the
    # operator can clear the banner without losing the fact.
    dismissed_at = Column(DateTime, nullable=True)


class LLMUsage(Base):
    """
    Per-day, per-provider LLM call accounting.

    LLM calls are where the money goes, so the budget has to be a fact in the
    database rather than a counter in memory: a process restart must not hand
    the app a fresh 200 calls. One row per (day, provider).
    """
    __tablename__ = "llm_usage"

    id = Column(Integer, primary_key=True, index=True)
    day = Column(String(10), nullable=False, index=True)   # YYYY-MM-DD, UTC
    provider = Column(String(32), nullable=False, index=True)
    calls = Column(Integer, default=0)        # calls actually sent
    refused = Column(Integer, default=0)      # calls blocked by cap or loop guard
    tokens_in = Column(Integer, default=0)
    tokens_out = Column(Integer, default=0)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)


class JobRating(Base):
    """
    A human verdict on whether a job is a good match — the ground truth the
    alignment score is validated against (AL2).

    Without labels every weight in the scorer is a guess and every "improvement"
    is unfalsifiable: you can move a number and watch the ranking change, but
    never show that it changed for the better.
    """
    __tablename__ = "job_ratings"

    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=False, index=True)
    job_opportunity_id = Column(Integer, ForeignKey("job_opportunities.id"),
                                nullable=False, index=True)
    #: "good" | "marginal" | "bad"
    rating = Column(String(16), nullable=False)
    note = Column(String(500), nullable=True)
    #: The score at rating time, so a later scorer change can be compared
    #: against what the human actually saw.
    score_when_rated = Column(Integer, nullable=True)
    created_at = Column(DateTime, default=datetime.utcnow)


class BackgroundTask(Base):
    """
    A long-running operation executed outside the HTTP request.

    Crawls, liveness sweeps and enrichment used to run inside a single POST.
    A refresh over ~230 sources can take 10-45 minutes, which exceeds browser
    and proxy timeouts — the request appeared to hang forever while the work
    continued invisibly server-side, with no id, no progress and no way to
    tell success from a dropped connection.
    """
    __tablename__ = "background_tasks"

    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=True, index=True)

    task_type = Column(String(50), nullable=False)   # ingest_jobs | liveness_sweep | enrich_jobs | ...
    status = Column(String(20), default="pending", index=True)  # pending|running|completed|failed|cancelled

    # Progress reporting
    current = Column(Integer, default=0)
    total = Column(Integer, default=0)
    message = Column(String(500), nullable=True)

    result = Column(Text, nullable=True)   # JSON blob on success
    error = Column(Text, nullable=True)    # message on failure

    created_at = Column(DateTime, default=datetime.utcnow, index=True)
    started_at = Column(DateTime, nullable=True)
    finished_at = Column(DateTime, nullable=True)

    @property
    def percent(self) -> int:
        if not self.total:
            return 0
        return min(100, int(100 * (self.current or 0) / self.total))


class UserProfile(Base):
    """Extended user profile information."""
    __tablename__ = "user_profiles"
    
    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey("users.id"), unique=True, nullable=False)
    phone = Column(String(50))
    location = Column(String(255))
    linkedin_url = Column(String(500))
    github_url = Column(String(500))
    portfolio_url = Column(String(500))
    profile_picture_url = Column(String(1000))
    summary = Column(Text)
    current_job_title = Column(String(255))
    current_company = Column(String(255))
    desired_job_title = Column(String(255))
    desired_industry = Column(String(255))
    desired_location = Column(String(255))
    sector = Column(String(255), nullable=True)
    industry = Column(String(255), nullable=True)
    salary_expectation = Column(String(100))
    notice_period = Column(String(50))
    
    # Personal Details for CV
    dob = Column(String(50))
    nationality = Column(String(100))
    marital_status = Column(String(100))
    work_auth = Column(String(100))
    # Identity facts application forms ask for. Provided by the user, never
    # inferred from a name; every form answer reads these (portal_answers).
    gender = Column(String(50), nullable=True)
    salutation = Column(String(50), nullable=True)
    # "delete" | "keep": may an employer keep the application data for future
    # openings? Asked once here, answered on every form that requires it.
    data_retention = Column(String(20), nullable=True)
    
    # Refined Job Preferences
    job_types = Column(Text)  # JSON array: ["permanent", "contract"]
    work_modes = Column(Text) # JSON array: ["onsite", "hybrid", "remote"]
    experience_level = Column(String(100)) # e.g., "Mid-Senior Level"
    competency_matrix = Column(Text) # JSON array of executive competency pillars
    
    created_at = Column(DateTime, default=datetime.utcnow)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)
    
    # Relationships
    user = relationship("User", back_populates="profile")

class UserDocument(Base):
    """User uploaded documents (CVs, certifications, etc.)."""
    __tablename__ = "user_documents"
    
    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=False)
    document_type = Column(String(50), nullable=False)  # 'resume', 'certification', 'portfolio', 'other'
    original_filename = Column(String(500), nullable=False)
    stored_filename = Column(String(500), nullable=False)
    file_path = Column(String(1000), nullable=False)
    file_size = Column(Integer)  # in bytes
    mime_type = Column(String(100))
    is_processed = Column(Boolean, default=False)
    processing_status = Column(String(50), default='pending')  # 'pending', 'processing', 'completed', 'failed'
    processing_error = Column(Text)
    extracted_data = Column(Text)  # JSON string of extracted data
    upload_date = Column(DateTime, default=datetime.utcnow)
    processed_date = Column(DateTime, nullable=True)
    
    # Relationships
    user = relationship("User", back_populates="documents")

class UserSkill(Base):
    """User skills extracted from documents."""
    __tablename__ = "user_skills"
    
    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=False)
    skill_name = Column(String(255), nullable=False)
    category = Column(String(100))  # 'technical', 'soft', 'language', 'certification'
    proficiency = Column(String(50))  # 'beginner', 'intermediate', 'advanced', 'expert'
    years_experience = Column(Integer)
    last_used = Column(Integer)  # Year last used
    source_document_id = Column(Integer, ForeignKey("user_documents.id"), nullable=True)
    confidence_score = Column(Integer)  # 0-100 confidence in extraction
    is_verified = Column(Boolean, default=False)
    ontology_level = Column(Integer, default=3)  # 2 = Capability/Competence, 3 = Granular Skill/Tool
    parent_capability = Column(String(255), nullable=True)  # Canonical Level-2 Capability name
    external_uri = Column(String(500), nullable=True)  # ESCO / Lightcast / O*NET URI
    created_at = Column(DateTime, default=datetime.utcnow)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)
    
    # Relationships
    user = relationship("User", back_populates="skills")

class UserExperience(Base):
    """Work experience entries."""
    __tablename__ = "user_experience"
    
    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=False)
    company = Column(String(255), nullable=False)
    position = Column(String(255), nullable=False)
    location = Column(String(255))
    start_date = Column(DateTime, nullable=False)
    end_date = Column(DateTime, nullable=True)  # Null for current position
    is_current = Column(Boolean, default=False)
    description = Column(Text)
    achievements = Column(Text)
    skills_used = Column(Text)  # JSON array of skill names
    role_progression = Column(Text, nullable=True)  # JSON array of internal promotions: [{"title": "...", "dates": "...", "note": "..."}]
    client_engagements = Column(Text, nullable=True)  # JSON array of consulting engagements: [{"client": "...", "role": "...", "dates": "...", "bullets": ["..."]}]
    source_document_id = Column(Integer, ForeignKey("user_documents.id"), nullable=True)
    created_at = Column(DateTime, default=datetime.utcnow)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)
    
    # Relationships
    user = relationship("User", back_populates="experiences")

class UserEducation(Base):
    """Education history."""
    __tablename__ = "user_education"
    
    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=False)
    institution = Column(String(255), nullable=False)
    degree = Column(String(255), nullable=False)
    field_of_study = Column(String(255))
    location = Column(String(255))
    start_date = Column(DateTime)
    end_date = Column(DateTime)
    is_completed = Column(Boolean, default=True)
    grade = Column(String(50))
    achievements = Column(Text)
    source_document_id = Column(Integer, ForeignKey("user_documents.id"), nullable=True)
    created_at = Column(DateTime, default=datetime.utcnow)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)
    
    # Relationships
    user = relationship("User", back_populates="educations")

class VerificationToken(Base):
    """Email verification tokens."""
    __tablename__ = "verification_tokens"
    
    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=False)
    token = Column(String(255), unique=True, nullable=False)
    token_type = Column(String(50), default="email_verification")  # email_verification, password_reset
    expires_at = Column(DateTime, nullable=False)
    is_used = Column(Boolean, default=False)
    created_at = Column(DateTime, default=datetime.utcnow)
    
    # Relationships
    user = relationship("User")

class CareerSiteUrl(Base):
    """A job page a career-site capture has already examined.

    Sitemap capture fetches each NEW job page once to read its JobPosting data.
    A page outside the market (Roche lists ~500 jobs worldwide) or without
    structured data is remembered here, so the next run does not fetch it again
    (§0.5). In-market pages become JobOpportunity rows and are skipped by URL.
    """
    __tablename__ = "career_site_urls"

    url = Column(String(1000), primary_key=True)
    source_id = Column(Integer, index=True, nullable=True)
    verdict = Column(String(30))          # out_of_market | no_data | in_market
    country = Column(String(100), nullable=True)
    checked_at = Column(DateTime, default=datetime.utcnow)


class PortalRecipe(Base):
    """How a source is read, learned by observation (portal_reader / portal_recipes)."""
    __tablename__ = "portal_recipes"

    source_id = Column(Integer, ForeignKey("job_sources.id"), primary_key=True)
    status = Column(String(40), nullable=False)      # portal_reader.WORKING | REFUSED | …
    spec = Column(JSON, nullable=True)               # how to replay it; only when working
    evidence = Column(String(1000), nullable=True)   # what was observed
    learned_at = Column(DateTime, default=datetime.utcnow)
    last_ok_at = Column(DateTime, nullable=True)
    last_count = Column(Integer, nullable=True)
    failures = Column(Integer, default=0)            # consecutive replays that returned nothing


class JobSource(Base):
    """Job sources (portals, company pages, boutique recruiters)."""
    __tablename__ = "job_sources"
    
    id = Column(Integer, primary_key=True, index=True)
    name = Column(String(255), nullable=False)
    url = Column(String(500), nullable=False)
    source_type = Column(String(100))  # 'standard_portal', 'company_career_page', 'boutique_recruiter'
    industry_focus = Column(String(255))  # e.g., 'Pharma', 'Finance'
    location_focus = Column(String(255))  # e.g., 'Basel, Switzerland'
    country = Column(String(100), default='Switzerland')
    quality_score = Column(Integer, default=50)  # 0-100
    maturity_level = Column(String(50), default='new')  # 'new', 'qualified', 'expert', 'invalid'
    sector = Column(String(255), nullable=True)
    industry = Column(String(255), nullable=True)
    description = Column(Text, nullable=True)
    is_active = Column(Boolean, default=True)
    tags = Column(Text, nullable=True)  # JSON array of tags
    last_checked = Column(DateTime, nullable=True)
    # Visual validation fields (set by Playwright + Gemini Vision during vetting)
    visual_validated = Column(Boolean, nullable=True)  # True=confirmed shows job listings, False=failed, None=not yet checked
    validation_notes = Column(Text, nullable=True)     # LLM reasoning from visual check

    # -- Source qualification (app/services/source_qualification.py) ---------
    #
    # `maturity_level` used to be set by a vetting step that asked whether the
    # page LOOKED like a job board. It never asked whether the source had ever
    # produced a job, so 229 of 231 active sources were marked "qualified" while
    # only 31% had ever yielded anything. These columns exist so the label can
    # mean "demonstrated yield", and so a dead source can explain itself instead
    # of merely being dead.

    # Gate 1 - reachability.
    last_http_status = Column(Integer, nullable=True)
    last_validated_at = Column(DateTime, nullable=True)

    # Machine-readable verdict from the last validation ("ok", "http_404",
    # "unreachable", "no_yield"). Stable codes, never message text, so the UI can
    # group and count them.
    diagnosis = Column(String(64), nullable=True)
    diagnosis_detail = Column(String(500), nullable=True)

    # Gate 6 - yield. The ONLY basis on which a source may be called qualified.
    jobs_last_run = Column(Integer, nullable=True)
    last_productive_at = Column(DateTime, nullable=True)

    # Consecutive failed validations. A source is demoted only after several,
    # because one network blip is not evidence a source is dead - the same
    # reasoning as the retirement sweep's two-strike rule.
    validation_failures = Column(Integer, default=0)

    # -- URL rediscovery (app/services/source_rediscovery.py) ----------------
    #
    # A PROPOSED replacement for a dead URL, awaiting an operator decision.
    # Rediscovery is inference over a site's navigation, and inference must not
    # be applied silently to a shared registry: a wrong guess overwriting a
    # working URL turns a diagnosable dead source into an invisible one. So the
    # candidate lands here, with the evidence that produced it, and `url` is
    # only ever changed by an explicit accept.
    proposed_url = Column(String(1000), nullable=True)
    proposed_at = Column(DateTime, nullable=True)
    proposal_evidence = Column(String(500), nullable=True)

    # -- Source role (app/services/consolidator_resolver.classify_source_role) --
    #
    # 'employer' = the employer's own board, where its applications and logins
    # live. 'consolidator' = a board listing OTHER employers' jobs (jobs.ch,
    # job-room.ch, recruiters, LinkedIn); its postings must be resolved to the
    # employer's portal before anything is applied to. NULL = no evidence yet.
    # Set automatically on every insert/update by the listener below, so no
    # creation path can forget it; an operator override ('operator') is kept.
    source_role = Column(String(20), nullable=True)
    source_role_reason = Column(String(300), nullable=True)
    source_role_set_by = Column(String(20), nullable=True)  # 'auto' | 'operator'

    created_at = Column(DateTime, default=datetime.utcnow)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)
    
    # Relationships
    opportunities = relationship("JobOpportunity", back_populates="source")

import re as _re

#: A typed value whose field/reason mentions a password, in an apply log line.
_SECRET_LOG_RE = _re.compile(
    r"(typed: ')([^']*)('\s*\([^)]*(?:password|passwort|mot de passe|kennwort)[^)]*\))",
    _re.IGNORECASE,
)


def redact_apply_log(text):
    """Mask passwords in an auto-apply log before it is stored (and shown in the UI)."""
    if not text or not isinstance(text, str):
        return text
    return _SECRET_LOG_RE.sub(lambda m: m.group(1) + "••••••" + m.group(3), text)


def apply_source_role(source: "JobSource") -> None:
    """(Re)classify a source unless an operator has set its role by hand."""
    if source.source_role_set_by == "operator":
        return
    from app.services.consolidator_resolver import classify_source_role
    role, reason = classify_source_role(source.source_type, source.url)
    source.source_role = role
    source.source_role_reason = reason[:300]
    source.source_role_set_by = "auto"


from sqlalchemy import event as _sa_event


@_sa_event.listens_for(JobSource, "before_insert")
@_sa_event.listens_for(JobSource, "before_update")
def _classify_source_on_save(mapper, connection, target):
    # Every creation path (API, CSV import, scripts, LinkedIn feed) goes
    # through here, so the role cannot be forgotten. A classifier failure must
    # never block saving a source (§0.8): the role just stays as it was.
    try:
        apply_source_role(target)
    except Exception:
        pass
    try:
        retire_inactive_label(target)
    except Exception:
        pass


def retire_inactive_label(source: "JobSource") -> None:
    """`qualified` means demonstrated recent yield, and the validation sweep only
    reads active sources — so an inactive row can never re-earn or lose the label.
    Measured 2026-12-02: 56 deactivated sources still read `qualified`, never
    validated. Deactivation hands the row back to `new`; re-activating it puts it
    in the queue, and only yield may promote it again."""
    if source.is_active is False and source.maturity_level == "qualified":
        source.maturity_level = "new"


class JobOpportunity(Base):
    """Real job opportunities fetched and validated."""
    __tablename__ = "job_opportunities"
    
    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=True)  # Nullable if shared
    source_id = Column(Integer, ForeignKey("job_sources.id"), nullable=False)
    title = Column(String(255), nullable=False)
    company = Column(String(255), nullable=False)
    location = Column(String(255))
    description = Column(Text)
    application_url = Column(String(1000), nullable=False)
    salary_range = Column(String(100))
    skills_required = Column(Text)  # JSON array
    first_seen_at = Column(DateTime, default=datetime.utcnow)
    last_validated_at = Column(DateTime, default=datetime.utcnow)
    is_live = Column(Boolean, default=True)
    is_verified = Column(Boolean, default=False)
    validation_notes = Column(Text)
    # Real posting date from the source (schema.org datePosted), as opposed to
    # first_seen_at which is merely when we crawled it. "Posted Within" has
    # always filtered scrape time, so a three-month-old posting scraped today
    # looked brand new.
    posted_at = Column(DateTime, nullable=True)
    enriched_at = Column(DateTime, nullable=True)

    # Whether posted_at is a real source signal or a stand-in.
    #   'exact'     — the source published a date (schema.org datePosted, or a
    #                 portal/ATS publication date). posted_at is trustworthy.
    #   'estimated' — the source was silent; age falls back to first_seen_at.
    # Crawl time can make a posting look YOUNGER than it is (everything looks
    # new on a source's first crawl) but never older, so it is a safe stand-in
    # — as long as the UI never presents it as a real posting date.
    date_confidence = Column(String(16), nullable=True)

    # Last capture run in which this posting was still present on its source.
    # Retirement compares this against the run that last crawled the source
    # successfully; without it, "gone from the board" is unrepresentable.
    last_seen_at = Column(DateTime, nullable=True)

    # Why a job stopped accepting applications, and when. `is_live=False` alone
    # cannot distinguish "the page says applications are closed" from
    # "it vanished from its source" from "the URL was never a posting".
    closed_reason = Column(String(255), nullable=True)
    closed_at = Column(DateTime, nullable=True)

    # Consecutive successful crawls of this job's source in which the job was
    # NOT present. Deliberately separate from `liveness_failures`: absence from
    # a listing and a closure signal on the posting page are different kinds of
    # evidence, and combining them would let one network blip plus one broken
    # selector retire a live job.
    absence_strikes = Column(Integer, default=0)
    # When the most recent absence strike was recorded. Strikes must be separated
    # in time or they count observations rather than occasions — two capture runs
    # minutes apart otherwise burn both strikes on one observation.
    last_absence_strike_at = Column(DateTime, nullable=True)

    # Liveness re-validation (see app/services/job_liveness.py).
    # `liveness_failures` implements a two-strike rule: a single DEAD verdict
    # is recorded but does not retire the job, so one bad network moment
    # cannot mass-delete a live catalogue.
    liveness_checked_at = Column(DateTime, nullable=True)
    liveness_failures = Column(Integer, default=0)

    job_type = Column(String(50))     # 'Permanent', 'Contract'
    work_mode = Column(String(50))    # 'On-site', 'Hybrid', 'Remote'
    experience_level = Column(String(50)) # 'Entry', 'Mid-Snr', 'Executive'

    # --- Stage 1c, refinement (app/services/job_refinement.py) ---------------
    #
    # A separate axis from `job_type`, and previously conflated with it. Swiss
    # postings state a workload far more often than a contract type: a Pensum
    # ("80-100%") appears on 44% of live jobs while permanent/contract wording
    # appears on 30%. Full-time vs part-time is what a Pensum answers.
    employment_type = Column(String(32))   # 'Full-time', 'Part-time'
    workload_pct = Column(String(16))      # '80-100%', '60%'

    # The city, as distinct from `location`, which is 88% the crawl-country
    # fallback and therefore useless as a join key for anything local.
    city = Column(String(120))

    # How each inferred field came to hold its value:
    #   'observed' — the posting states it
    #   'inferred' — derived from other evidence in the posting
    #   'assumed'  — a market default, with NO evidence in this posting
    #
    # This column is what makes filling a blank safe. The detector used to
    # default to Permanent / Hybrid / Mid-Senior, and 791 of 800 rows came out
    # "Hybrid" — invented values the UI then filtered on as facts. Recording
    # HOW we know something lets a filter treat an assumption as unknown while
    # the Inspect view still shows the best guess with its status attached.
    # JSON: {"work_mode": "assumed", "experience_level": "inferred", ...}
    field_provenance = Column(Text)

    # Terms from the posting body that discriminate between roles. NOT stored
    # in `skills_required`: that column means "skills this job requires", which
    # is a semantic judgement nobody has made yet, and putting generic keywords
    # there would mislabel them as skills — one field, one owner (§0.5).
    decision_keywords = Column(Text)   # JSON array

    # The posting with site furniture removed. Kept ALONGSIDE `description`
    # rather than replacing it: cleaning is inference over text, and inference
    # applied destructively to the primary alignment signal cannot be undone if
    # the cleaner is wrong. Capture owns `description`; refinement owns this.
    # Scoring and LLM prompts should read `description_clean or description`.
    description_clean = Column(Text)
    boilerplate_pct = Column(Integer)   # how much was furniture, 0-100

    # Why the text is not the posting's own body (posting_text.text_defect), or
    # NULL when it is. Written by an ORM listener whenever the text changes.
    text_defect = Column(String(20), index=True)

    refined_at = Column(DateTime, nullable=True)
    # NOTE: there is deliberately no score on this table. A JobOpportunity is a
    # market fact shared by every user, so "how relevant is it?" has no meaning
    # here — relevance is always relative to one profile and lives on JobMatch
    # as `alignment_score`. The old `relevance_score` column was written once as
    # 0 at insert and read by nothing, while colliding in name with the real one.
    structured_intelligence = Column(Text, nullable=True)  # JSON string of structured job intelligence
    completeness_score = Column(Integer, default=0)       # 0-100 score of captured vs missing fields
    
    # Relationships
    user = relationship("User", back_populates="job_opportunities")
    source = relationship("JobSource", back_populates="opportunities")

class JobApplication(Base):
    """Stores prepared application materials and status."""
    __tablename__ = "job_applications"
    
    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=False)
    job_opportunity_id = Column(Integer, ForeignKey("job_opportunities.id"), nullable=True) # Optional for manual entries
    application_url = Column(String(1000), nullable=True) # For manual entries
    status = Column(String(50), default='draft') # 'draft', 'prepared', 'applied', 'rejected', 'interviewing', 'offered'
    tailored_cv = Column(Text) 
    cover_letter = Column(Text)
    cv_path = Column(String(1000), nullable=True) # Path to generated PDF/Docx
    cl_path = Column(String(1000), nullable=True) # Path to generated PDF/Docx
    generated_at = Column(DateTime, default=datetime.utcnow)
    applied_at = Column(DateTime, nullable=True)
    notes = Column(Text, nullable=True)
    
    # Auto-apply feedback loop columns
    intervention_message = Column(Text, nullable=True)
    auto_apply_log = Column(Text, nullable=True)  # JSON string
    auto_apply_intervention_data = Column(Text, nullable=True)

    # MT-1 — what the agent was looking at when it stopped.
    #
    # The apply browser now runs headless, so there is no window for the user
    # to look at. These two columns are the replacement: a screenshot captured
    # before the context closed, and the page's URL, title and visible form
    # fields as JSON. Both are evidence, not state — overwritten by the next
    # intervention on the same application, and never required for a run to
    # proceed (a capture failure must not turn a recoverable intervention into
    # an error).
    intervention_screenshot_path = Column(String(1000), nullable=True)
    intervention_context = Column(Text, nullable=True)  # JSON

    # Claim-grounding findings from the last preparation, as JSON.
    # Non-empty means at least one statement in the generated documents is not
    # supported by the master profile. See app/services/claim_grounding.py — the
    # LLM critic could not detect this at all until 19 Aug 2026, because the
    # prompt asked it to compare against master data it was never given.
    grounding_flags = Column(Text, nullable=True)  # JSON string for field-specific info
    
    # Relationships
    user = relationship("User")
    job_opportunity = relationship("JobOpportunity")

class JobMatch(Base):
    """User-specific matching scores for shared jobs."""
    __tablename__ = "job_matches"
    
    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=False)
    job_opportunity_id = Column(Integer, ForeignKey("job_opportunities.id"), nullable=False)
    # Stage 4 — how well this job fits THIS user's profile, 0-100.
    #
    # Named `alignment_score` because that is what it measures. As
    # `relevance_score` it was read as a general quality score, and three call
    # sites duly overloaded it: `... if eligible else 0` used it as an
    # eligibility gate, and rows outside the alignment window kept a literal 0
    # from insert. One value, three meanings.
    #
    # NULL means "not yet scored" and is the ONLY way to say that. Never write 0
    # to mean unscored — the scorer floors at BASE_SCORE, so 0 is unreachable
    # from a real assessment and must stay unreachable.
    alignment_score = Column(Integer, nullable=True)
    is_verified = Column(Boolean, default=False)
    match_notes = Column(Text, nullable=True)
    created_at = Column(DateTime, default=datetime.utcnow)

    # --- Stage 2: eligibility (distinct from Stage 3: ranking) ---
    # `is_eligible` answers "is this job a candidate for this person at all?"
    # `alignment_score` answers "how well does it fit?" — and is now computed
    # for EVERY job, eligible or not. Suppressing the score for ineligible rows
    # re-merged the two stages and made "bad fit" and "not a candidate"
    # indistinguishable, which is the defect this separation exists to prevent.
    is_eligible = Column(Boolean, default=True, index=True)
    eligibility_reason = Column(String(255), nullable=True)
    
    # Relationships
    user = relationship("User")
    opportunity = relationship("JobOpportunity")


class AutoApplyCredential(Base):
    """
    Securely stores encrypted login credentials for job portals.
    Passwords are AES-encrypted using Fernet before saving.
    """
    __tablename__ = "auto_apply_credentials"

    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey("users.id"), unique=True, nullable=False)

    # LinkedIn
    linkedin_url = Column(String(500), nullable=True)
    linkedin_username = Column(String(255), nullable=True)
    linkedin_password_enc = Column(Text, nullable=True)  # Encrypted

    # Primary email used for job applications
    email_username = Column(String(255), nullable=True)
    email_password_enc = Column(Text, nullable=True)  # Encrypted

    # Any other platform-specific credentials stored as encrypted JSON string
    # e.g. '{"workday": {"username": "x", "password_enc": "..."}}'
    other_credentials_enc = Column(Text, nullable=True)

    # AI provider preference for this user: "gemini" | "claude"
    llm_provider = Column(String(20), default="gemini", nullable=True)

    # When the user agreed that the app may show their saved passwords back to
    # them (settings and portal accounts). NULL = never shown (2026-12-01).
    password_reveal_consent_at = Column(DateTime, nullable=True)

    created_at = Column(DateTime, default=datetime.utcnow)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    # Relationships
    user = relationship("User")


class AutoApplyAccount(Base):
    """
    Tracks new accounts created by the automation during application processes.
    E.g., if a new Novartis/Workday account was registered, it's stored here
    so the user can see and access their new credentials.
    Passwords stored in plaintext here — this is the user's own visibility record.
    """
    __tablename__ = "auto_apply_accounts"

    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=False)
    application_id = Column(Integer, ForeignKey("job_applications.id"), nullable=True)

    platform_name = Column(String(255), nullable=False)   # e.g. "Novartis Careers (Workday)"
    platform_url = Column(String(500), nullable=True)
    username = Column(String(255), nullable=True)          # The account username/email used
    password = Column(EncryptedText, nullable=True)        # Fernet-encrypted at rest; reads as plaintext
    notes = Column(Text, nullable=True)                    # e.g. "Account created during Easy Apply"
    # The account's real identity: one account per ATS tenant
    # (app/services/ats_identity.py). EY and Endress+Hauser share a
    # SuccessFactors host but are different tenants with different accounts.
    ats_platform = Column(String(40), nullable=True)
    ats_tenant = Column(String(120), nullable=True)
    # none -> registered -> verified -> active; login_failed; reset
    status = Column(String(30), nullable=True)
    last_login_ok_at = Column(DateTime, nullable=True)

    created_at = Column(DateTime, default=datetime.utcnow)

    # Relationships
    user = relationship("User")
    application = relationship("JobApplication")

# ─────────────────────────────────────────────────────────────────────────────
# Social Visibility
# ─────────────────────────────────────────────────────────────────────────────

class SocialTopicIdea(Base):
    """AI-suggested or user-provided topic ideas for social content."""
    __tablename__ = "social_topic_ideas"

    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=False)
    title = Column(String(500), nullable=False)
    summary = Column(Text, nullable=True)
    # ai_suggested | user_provided
    source = Column(String(50), default="ai_suggested")
    # thought_leadership | how_to | case_study | career_story | industry_insight
    category = Column(String(100), nullable=True)
    relevance_score = Column(Integer, default=7)   # 1-10
    used = Column(Boolean, default=False)
    created_at = Column(DateTime, default=datetime.utcnow)

    user = relationship("User")


class SocialContentPiece(Base):
    """
    A single piece of AI-generated social content (article, post, etc.).
    Covers the full lifecycle: draft → approved → scheduled → published.
    """
    __tablename__ = "social_content_pieces"

    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=False)
    topic_idea_id = Column(Integer, ForeignKey("social_topic_ideas.id"), nullable=True)

    title = Column(String(500), nullable=False)
    # article | post | thread | headline_variant | about_section | comment_template
    content_type = Column(String(50), nullable=False)
    # linkedin | github | twitter | medium | portfolio
    platform = Column(String(50), default="linkedin")
    # draft | approved | scheduled | published
    status = Column(String(50), default="draft")

    body = Column(Text, nullable=True)             # Main content (markdown)
    hook_a = Column(Text, nullable=True)           # Opening hook variant A
    hook_b = Column(Text, nullable=True)           # Opening hook variant B
    hashtags = Column(Text, nullable=True)         # JSON list
    tags = Column(Text, nullable=True)             # JSON list (internal)
    word_count = Column(Integer, nullable=True)
    estimated_read_minutes = Column(Integer, nullable=True)
    ai_score = Column(Integer, nullable=True)      # 1-10 quality score from audit
    ai_feedback = Column(Text, nullable=True)      # Critic notes

    # Tone used for generation
    tone = Column(String(50), default="thought_leader")
    # The prompt context used (for regeneration traceability)
    generation_context = Column(Text, nullable=True)  # JSON

    scheduled_at = Column(DateTime, nullable=True)
    published_at = Column(DateTime, nullable=True)
    published_url = Column(String(1000), nullable=True)
    engagement_notes = Column(Text, nullable=True)   # User's manual notes post-publish

    created_at = Column(DateTime, default=datetime.utcnow)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    user = relationship("User")
    topic_idea = relationship("SocialTopicIdea")


class UserSocialPlatformConfig(Base):
    """Which social platforms the user has enabled + automation status."""
    __tablename__ = "user_social_platform_configs"

    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=False)
    platform = Column(String(50), nullable=False)       # linkedin | twitter | medium | github | portfolio | instagram | youtube | facebook
    enabled = Column(Boolean, default=False)
    automation_type = Column(String(50), default="none")  # none | browser | api
    platform_handle = Column(String(255), nullable=True)  # @username or profile handle
    platform_url = Column(String(500), nullable=True)
    notes = Column(Text, nullable=True)
    created_at = Column(DateTime, default=datetime.utcnow)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    user = relationship("User")


# ─────────────────────────────────────────────────────────────────────────────
# LinkedIn Session & Jobs
# ─────────────────────────────────────────────────────────────────────────────

class LinkedInSession(Base):
    """
    Stores the user's LinkedIn browser session (encrypted cookies).
    One active row per user — reused across job fetches to avoid repeated login.
    """
    __tablename__ = "linkedin_sessions"

    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey("users.id"), unique=True, nullable=False)

    # Encrypted Fernet blobs
    cookies_enc = Column(Text, nullable=True)        # JSON array of Playwright cookies
    linkedin_email_enc = Column(Text, nullable=True) # LinkedIn login email
    linkedin_pw_enc = Column(Text, nullable=True)    # LinkedIn login password

    is_valid = Column(Boolean, default=False)        # False until first successful login

    # Observed state of the session the LAST time we actually used it.
    # `is_valid` alone was set at login and never re-checked, and freshness was
    # judged by cookie AGE — so a session LinkedIn had already revoked still
    # read as connected, and fetches silently fell back to the logged-out
    # public listing (generic jobs, no Easy Apply, no network overlap).
    #   "authenticated" | "public" | "wall" | "login_failed" | None
    session_state = Column(String(32), nullable=True)
    session_message = Column(String(500), nullable=True)
    session_checked_at = Column(DateTime, nullable=True)
    # The last fetch's capture health (app/services/linkedin_capture.py), JSON.
    capture_health = Column(Text, nullable=True)

    last_login_at = Column(DateTime, nullable=True)
    last_fetch_at = Column(DateTime, nullable=True)
    profile_name = Column(String(255), nullable=True)  # Confirmed name shown after login
    profile_url = Column(String(500), nullable=True)

    created_at = Column(DateTime, default=datetime.utcnow)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    user = relationship("User")


class LinkedInJob(Base):
    """
    Jobs fetched from LinkedIn using the user's authenticated session.
    Kept separate from the generic JobOpportunity pool so LinkedIn
    personalisation (Easy Apply, network overlap) is preserved.
    """
    __tablename__ = "linkedin_jobs"

    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=False)

    linkedin_job_id = Column(String(100), nullable=True, index=True)  # LinkedIn's own ID
    title = Column(String(500), nullable=False)
    company = Column(String(255), nullable=False)
    location = Column(String(255), nullable=True)
    job_url = Column(String(1000), nullable=False)
    description_snippet = Column(Text, nullable=True)

    # LinkedIn-specific signals
    easy_apply = Column(Boolean, default=False)
    network_overlap = Column(String(100), nullable=True)  # e.g. "3 connections work here"
    posted_at_text = Column(String(100), nullable=True)   # e.g. "2 days ago"

    # Scoring — populated by LinkedInBrowserService.align_jobs(), which runs
    # automatically after every fetch. This column carried the comment "set
    # during align phase" for a long time while no such phase existed, so every
    # LinkedIn job sat at 0 and the tab listed results in arrival order.
    alignment_score = Column(Integer, nullable=True)
    is_eligible = Column(Boolean, default=True, index=True)
    eligibility_reason = Column(String(255), nullable=True)
    # Which capture tier supplied each field: {"company": "structure", ...}
    capture_provenance = Column(Text, nullable=True)

    # Source: "jobs_for_you" | "search" | "saved"
    fetch_source = Column(String(50), default="jobs_for_you")

    first_seen_at = Column(DateTime, default=datetime.utcnow)
    is_live = Column(Boolean, default=True)

    user = relationship("User")


# ─────────────────────────────────────────────────────────────────────────────
# LinkedIn Profile Audit  (standalone feature — placement TBD)
# ─────────────────────────────────────────────────────────────────────────────

class LinkedInProfileAudit(Base):
    """
    Stores a point-in-time audit of the user's LinkedIn profile.
    Each run creates a new row; the latest row is the current state.
    """
    __tablename__ = "linkedin_profile_audits"

    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=False)
    audited_at = Column(DateTime, default=datetime.utcnow)

    profile_url = Column(String(500), nullable=True)
    raw_scraped_text = Column(Text, nullable=True)   # What was fetched from the profile page

    # Scores (0-100)
    completeness_score = Column(Integer, nullable=True)
    visibility_score = Column(Integer, nullable=True)
    keyword_score = Column(Integer, nullable=True)
    overall_score = Column(Integer, nullable=True)

    # Headline
    headline_current = Column(Text, nullable=True)
    headline_suggested = Column(Text, nullable=True)  # JSON list of 5 variants

    # About / Summary
    about_current = Column(Text, nullable=True)
    about_suggested = Column(Text, nullable=True)

    # Gaps and action items — JSON arrays
    gaps = Column(Text, nullable=True)              # [{section, issue, impact: high|medium|low}]
    action_items = Column(Text, nullable=True)      # [{action, impact, effort}]
    keywords_missing = Column(Text, nullable=True)  # JSON list
    keywords_present = Column(Text, nullable=True)  # JSON list

    # Full structured analysis from AI
    full_analysis = Column(Text, nullable=True)     # JSON

    user = relationship("User")


class MarketIntelligenceReport(Base):
    """
    Stores a cohort market intelligence analysis and profile alignment proposals.

    Created when the user queries a role family x theme cohort (e.g. "All
    Management & Executive roles mentioning AI") so the findings, demand
    statistics, and 1-click profile alignment suggestions persist across reloads.
    """
    __tablename__ = "market_intelligence_reports"

    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=False, index=True)

    role_family = Column(String(100), nullable=False)        # e.g. "management_exec"
    theme_query = Column(String(255), nullable=False)        # e.g. "AI & GenAI"
    title_keywords = Column(String(500), nullable=True)      # optional extra title filter
    body_keywords = Column(String(500), nullable=True)       # optional extra body filter

    cohort_size = Column(Integer, default=0)                 # matching live postings
    total_live_scanned = Column(Integer, default=0)          # total live postings in DB
    avg_alignment_before = Column(Integer, nullable=True)    # average alignment % on cohort

    # JSON payloads
    cohort_stats = Column(Text, nullable=True)               # deterministic prevalence stats, top companies, sample jobs
    ai_synthesis = Column(Text, nullable=True)               # executive brief, mandates, gap matrix, profile suggestions
    applied_actions = Column(Text, nullable=True)            # JSON list of suggestion IDs applied by the user

    created_at = Column(DateTime, default=datetime.utcnow, index=True)

    user = relationship("User")


class OntologyNode(Base):
    """
    Canonical 3-Tier Ontology Node (aligned with ESCO, Lightcast, and O*NET standards).
      - Level 1: Competence / Capability Area (Pillar)
      - Level 2: Capability / Skill Group / Knowledge Node (Systemic & Outcome-Oriented)
      - Level 3: Granular Skill / Tool / Framework / Certification (Atomic & Executable)
    """
    __tablename__ = "ontology_nodes"

    id = Column(Integer, primary_key=True, index=True)
    code = Column(String(120), unique=True, nullable=False, index=True)
    name = Column(String(255), nullable=False, index=True)
    level = Column(Integer, nullable=False, index=True)  # 1, 2, or 3
    parent_code = Column(String(120), nullable=True, index=True)  # Links L3 -> L2 -> L1
    category = Column(String(120), nullable=True)  # Legacy / UI grouping label

    # Standards provenance (ESCO / Lightcast / O*NET / Live Market Corpus)
    standard_source = Column(String(64), default="ESCO")  # ESCO | LIGHTCAST | ONET | MARKET_CORPUS
    external_uri = Column(String(500), nullable=True)  # e.g. http://data.europa.eu/esco/skill/...
    isco_code = Column(String(32), nullable=True)  # e.g. 1330 (ICT Service Managers), 1120, 2511
    version_tag = Column(String(64), default="ESCO-v1.2.0")

    # Multilingual labels & synonyms JSON: {"en": [...], "de": [...], "fr": [...], "it": [...], "aliases": [...]}
    labels_json = Column(Text, nullable=True)
    regex_pattern = Column(Text, nullable=True)

    # Live market telemetry (updated monthly from JobOpportunity corpus)
    market_frequency_pct = Column(Integer, default=0)
    is_active = Column(Boolean, default=True)
    last_synced_at = Column(DateTime, default=datetime.utcnow)
    created_at = Column(DateTime, default=datetime.utcnow)


class OntologySyncLog(Base):
    """Audit trail of monthly and manual ontology synchronization runs."""
    __tablename__ = "ontology_sync_logs"

    id = Column(Integer, primary_key=True, index=True)
    started_at = Column(DateTime, default=datetime.utcnow, index=True)
    completed_at = Column(DateTime, nullable=True)
    status = Column(String(32), default="running")  # running | completed | partial | failed
    trigger_type = Column(String(32), default="monthly_auto")  # monthly_auto | manual | startup_seed
    esco_version = Column(String(64), nullable=True)
    nodes_added = Column(Integer, default=0)
    nodes_updated = Column(Integer, default=0)
    market_terms_discovered = Column(Integer, default=0)
    details_json = Column(Text, nullable=True)



# Database engine and session
DATABASE_URL = os.getenv("DATABASE_URL", "sqlite:///./career_revolution.db")
# SQLite is now accessed by TWO processes: the FastAPI server and the scheduled
# weekly capture CLI (scripts/weekly_capture.py). Two settings make that safe;
# without them a capture run writing ~1,000 rows while the server reads raises
# "database is locked" and the run dies half-finished.
#
#   timeout  — wait for a held lock instead of failing immediately. Python's
#              default is 5s, which a bulk commit can exceed.
#   WAL      — readers no longer block the writer and vice versa. This is the
#              mode SQLite is designed to be shared in.
_sqlite = DATABASE_URL.startswith("sqlite")
engine = create_engine(
    DATABASE_URL,
    connect_args={"check_same_thread": False, "timeout": 30} if _sqlite else {},
)

if _sqlite:
    from sqlalchemy import event as _sa_event

    @_sa_event.listens_for(engine, "connect")
    def _set_sqlite_pragmas(dbapi_conn, _record):
        """
        Applied per connection, because PRAGMA journal_mode is durable on the
        file but busy_timeout and synchronous are per-connection settings.
        """
        cur = dbapi_conn.cursor()
        try:
            cur.execute("PRAGMA journal_mode=WAL")
            cur.execute("PRAGMA busy_timeout=30000")
            # NORMAL is the standard companion to WAL: still crash-safe, without
            # an fsync on every commit — which matters when a capture run commits
            # per posting.
            cur.execute("PRAGMA synchronous=NORMAL")
        except Exception:
            pass   # a locked file at connect time must not prevent connecting
        finally:
            cur.close()

SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)

def init_db():
    """Initialize database, create all tables."""
    Base.metadata.create_all(bind=engine)

# Auto-migration for missing columns (Self-healing - Runs on import)
if DATABASE_URL.startswith("sqlite") and not os.getenv("SKIP_AUTO_MIGRATE"):
    try:
        import sqlite3
        import os
        # Extract filename and ensure absolute path
        db_path = DATABASE_URL.replace("sqlite:///", "").replace("./", "")
        if not os.path.isabs(db_path):
            # Resolve relative to project root: database.py lives at app/models/database.py
            # so project root is three dirname() calls up
            project_root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
            db_path = os.path.join(project_root, db_path)
            
        print(f"INFO: Database Auto-migration checking: {db_path}")
        conn = sqlite3.connect(db_path, timeout=2.0)
        cursor = conn.cursor()
        for col, col_type in [
            ("job_type", "VARCHAR(50)"),
            ("work_mode", "VARCHAR(50)"),
            ("experience_level", "VARCHAR(50)")
        ]:
            try:
                cursor.execute(f"ALTER TABLE job_opportunities ADD COLUMN {col} {col_type}")
                print(f"INFO: Added missing database column: {col}")
            except sqlite3.OperationalError:
                pass  # Column already exists

        # LLM provider preference on auto_apply_credentials
        for col, col_type in [
            ("llm_provider", "VARCHAR(20)"),
            ("password_reveal_consent_at", "DATETIME"),
        ]:
            try:
                cursor.execute(f"ALTER TABLE auto_apply_credentials ADD COLUMN {col} {col_type}")
                print(f"INFO: Added missing database column: auto_apply_credentials.{col}")
            except sqlite3.OperationalError:
                pass

        # Auto-apply feedback loop columns for job_applications
        for col, col_type in [
            ("intervention_message", "TEXT"),
            ("auto_apply_log", "TEXT"),
            ("auto_apply_intervention_data", "TEXT"),
            ("grounding_flags", "TEXT"),
            # MT-1: what the agent was looking at when it got stuck.
            ("intervention_screenshot_path", "TEXT"),
            ("intervention_context", "TEXT"),
        ]:
            try:
                cursor.execute(f"ALTER TABLE job_applications ADD COLUMN {col} {col_type}")
                print(f"INFO: Added missing database column: job_applications.{col}")
            except sqlite3.OperationalError:
                pass  # Column already exists
        # Visual validation + qualification columns for job_sources
        for col, col_type in [
            ("visual_validated", "BOOLEAN"),
            ("validation_notes", "TEXT"),
            ("last_http_status", "INTEGER"),
            ("last_validated_at", "DATETIME"),
            ("diagnosis", "VARCHAR(64)"),
            ("diagnosis_detail", "VARCHAR(500)"),
            ("jobs_last_run", "INTEGER"),
            ("last_productive_at", "DATETIME"),
            ("validation_failures", "INTEGER DEFAULT 0"),
            ("proposed_url", "VARCHAR(1000)"),
            ("proposed_at", "DATETIME"),
            ("proposal_evidence", "VARCHAR(500)"),
            ("source_role", "VARCHAR(20)"),
            ("source_role_reason", "VARCHAR(300)"),
            ("source_role_set_by", "VARCHAR(20)"),
        ]:
            try:
                cursor.execute(f"ALTER TABLE job_sources ADD COLUMN {col} {col_type}")
                print(f"INFO: Added missing database column: job_sources.{col}")
            except sqlite3.OperationalError:
                pass  # Column already exists

        # Eligibility columns for job_matches (Stage 2 of the finder pipeline)
        for col, col_type in [
            ("is_eligible", "BOOLEAN DEFAULT 1"),
            ("eligibility_reason", "VARCHAR(255)"),
        ]:
            try:
                cursor.execute(f"ALTER TABLE job_matches ADD COLUMN {col} {col_type}")
                print(f"INFO: Added missing database column: job_matches.{col}")
            except sqlite3.OperationalError:
                pass  # Column already exists

        # Observed-session-state columns for linkedin_sessions
        for col, col_type in [
            ("session_state", "VARCHAR(32)"),
            ("session_message", "VARCHAR(500)"),
            ("session_checked_at", "DATETIME"),
            ("capture_health", "TEXT"),
        ]:
            try:
                cursor.execute(f"ALTER TABLE linkedin_sessions ADD COLUMN {col} {col_type}")
                print(f"INFO: Added missing database column: linkedin_sessions.{col}")
            except sqlite3.OperationalError:
                pass  # Column already exists

        # Liveness + enrichment + structured intelligence columns for job_opportunities
        for col, col_type in [
            ("liveness_checked_at", "DATETIME"),
            ("liveness_failures", "INTEGER DEFAULT 0"),
            ("posted_at", "DATETIME"),
            ("enriched_at", "DATETIME"),
            ("structured_intelligence", "TEXT"),
            ("completeness_score", "INTEGER DEFAULT 0"),
            # Posting capture (see app/services/posting_capture.py)
            ("date_confidence", "VARCHAR(16)"),
            ("last_seen_at", "DATETIME"),
            ("closed_reason", "VARCHAR(255)"),
            ("closed_at", "DATETIME"),
            ("absence_strikes", "INTEGER DEFAULT 0"),
            ("last_absence_strike_at", "DATETIME"),
            # Refinement (see app/services/job_refinement.py). Stage 1c derives
            # what the posting body implies but never states outright.
            ("employment_type", "VARCHAR(32)"),
            ("workload_pct", "VARCHAR(16)"),
            ("city", "VARCHAR(120)"),
            ("field_provenance", "TEXT"),
            ("decision_keywords", "TEXT"),
            ("description_clean", "TEXT"),
            ("boilerplate_pct", "INTEGER"),
            ("refined_at", "DATETIME"),
            ("text_defect", "VARCHAR(20)"),
        ]:
            try:
                cursor.execute(f"ALTER TABLE job_opportunities ADD COLUMN {col} {col_type}")
                print(f"INFO: Added missing database column: job_opportunities.{col}")
                if col == "text_defect":
                    # Until scripts/judge_posting_text.py judges every row, keep
                    # the rule this column replaces (under 300 characters = held).
                    cursor.execute("UPDATE job_opportunities SET text_defect = 'short_no_role' "
                                   "WHERE length(coalesce(description, '')) < 300")
            except sqlite3.OperationalError:
                pass  # Column already exists

        # Backfills for the capture columns. Both are idempotent (`WHERE ... IS
        # NULL`) and so run on every start rather than only when the ALTER
        # succeeds — a process that added the column and then died before
        # backfilling would otherwise leave the table in the state these guard
        # against.
        try:
            # A NULL last_seen_at reads as "never seen in any run", which would
            # make the retirement sweep consider the whole pre-existing
            # catalogue absent from its sources.
            cursor.execute(
                "UPDATE job_opportunities SET last_seen_at = first_seen_at "
                "WHERE last_seen_at IS NULL"
            )
            # Existing rows carry a posted_at only where enrichment recovered
            # one; every other age is an estimate derived from crawl time.
            cursor.execute(
                "UPDATE job_opportunities SET date_confidence = "
                "CASE WHEN posted_at IS NOT NULL THEN 'exact' ELSE 'estimated' END "
                "WHERE date_confidence IS NULL"
            )
        except sqlite3.OperationalError as e:
            print(f"WARNING: capture column backfill skipped: {e}")

        # Eligibility columns for linkedin_jobs (same pipeline, LinkedIn source)
        for col, col_type in [
            ("is_eligible", "BOOLEAN DEFAULT 1"),
            ("eligibility_reason", "VARCHAR(255)"),
            ("capture_provenance", "TEXT"),
        ]:
            try:
                cursor.execute(f"ALTER TABLE linkedin_jobs ADD COLUMN {col} {col_type}")
                print(f"INFO: Added missing database column: linkedin_jobs.{col}")
            except sqlite3.OperationalError:
                pass  # Column already exists

        # is_admin column for users table
        try:
            cursor.execute("ALTER TABLE users ADD COLUMN is_admin BOOLEAN DEFAULT 0")
            print("INFO: Added missing database column: users.is_admin")
        except sqlite3.OperationalError:
            pass

        for col, col_type in (("ats_platform", "VARCHAR(40)"), ("ats_tenant", "VARCHAR(120)"),
                              ("status", "VARCHAR(30)"), ("last_login_ok_at", "DATETIME")):
            try:
                cursor.execute(f"ALTER TABLE auto_apply_accounts ADD COLUMN {col} {col_type}")
                print(f"INFO: Added missing database column: auto_apply_accounts.{col}")
            except sqlite3.OperationalError:
                pass

        for col in ("gender", "salutation", "data_retention"):
            try:
                cursor.execute(f"ALTER TABLE user_profiles ADD COLUMN {col} VARCHAR(50)")
                print(f"INFO: Added missing database column: user_profiles.{col}")
            except sqlite3.OperationalError:
                pass

        # competency_matrix column for user_profiles table
        try:
            cursor.execute("ALTER TABLE user_profiles ADD COLUMN competency_matrix TEXT")
            print("INFO: Added missing database column: user_profiles.competency_matrix")
        except sqlite3.OperationalError:
            pass

        # 3-Tier Ontology columns for user_skills table
        for col, col_type in [
            ("ontology_level", "INTEGER DEFAULT 3"),
            ("parent_capability", "VARCHAR(255)"),
            ("external_uri", "VARCHAR(500)"),
        ]:
            try:
                cursor.execute(f"ALTER TABLE user_skills ADD COLUMN {col} {col_type}")
                print(f"INFO: Added missing database column: user_skills.{col}")
            except sqlite3.OperationalError:
                pass

        # Internal promotions & consulting client engagements on user_experience
        for col, col_type in [
            ("role_progression", "TEXT"),
            ("client_engagements", "TEXT"),
        ]:
            try:
                cursor.execute(f"ALTER TABLE user_experience ADD COLUMN {col} {col_type}")
                print(f"INFO: Added missing database column: user_experience.{col}")
            except sqlite3.OperationalError:
                pass

        # ── Step 3 rename: relevance_score -> alignment_score ────────────────
        #
        # The column measures fit against ONE user's profile, so "relevance"
        # (relevant to whom?) invited the overloading it duly received. Renaming
        # in the database as well as the code is the point: leaving the column
        # named `relevance_score` would keep the ambiguity alive for anyone
        # reading the schema or writing SQL against it.
        #
        # Each step is guarded independently so a partially-migrated database
        # converges on a full run rather than failing.
        for table in ("job_matches", "linkedin_jobs"):
            cols = [r[1] for r in cursor.execute(f"PRAGMA table_info({table})")]
            if "alignment_score" not in cols and "relevance_score" in cols:
                try:
                    cursor.execute(
                        f"ALTER TABLE {table} "
                        f"RENAME COLUMN relevance_score TO alignment_score"
                    )
                    print(f"INFO: Renamed {table}.relevance_score -> alignment_score")
                except sqlite3.OperationalError as e:
                    print(f"WARNING: rename on {table} failed: {e}")

        # A stored 0 never meant "scored zero" — the scorer floors at
        # BASE_SCORE, so 0 was unreachable from a real assessment. It meant
        # "never scored", either because the row predates the current scorer or
        # because `... if eligible else 0` suppressed it. Now that the column is
        # nullable, NULL says that properly and 0 can go back to being a score.
        try:
            cursor.execute(
                "UPDATE job_matches SET alignment_score = NULL WHERE alignment_score = 0"
            )
            if cursor.rowcount:
                print(f"INFO: {cursor.rowcount} unscored job_matches rows set to NULL")
            cursor.execute(
                "UPDATE linkedin_jobs SET alignment_score = NULL WHERE alignment_score = 0"
            )
            if cursor.rowcount:
                print(f"INFO: {cursor.rowcount} unscored linkedin_jobs rows set to NULL")
        except sqlite3.OperationalError as e:
            print(f"WARNING: unscored-sentinel backfill skipped: {e}")

        # Drop the vestigial score on job_opportunities. A market fact shared by
        # every user cannot carry a per-user relevance; this column was written
        # once as 0 at insert and read by nothing, while colliding in name with
        # the real score on job_matches.
        try:
            opp_cols = [r[1] for r in cursor.execute("PRAGMA table_info(job_opportunities)")]
            if "relevance_score" in opp_cols:
                cursor.execute("ALTER TABLE job_opportunities DROP COLUMN relevance_score")
                print("INFO: Dropped vestigial job_opportunities.relevance_score")
        except sqlite3.OperationalError as e:
            # DROP COLUMN needs SQLite >= 3.35. Leaving the column in place is
            # harmless — nothing reads it — so this is a warning, not a failure.
            print(f"WARNING: could not drop job_opportunities.relevance_score: {e}")

        # Commit and close raw sqlite3 migration connection BEFORE SQLAlchemy engine creates missing tables
        missing_tables = []
        # Every table a model declares — not a hand-kept list, which silently
        # skipped any new model (notification_log was the one that exposed it).
        for tbl in sorted(Base.metadata.tables.keys()):
            cursor.execute(f"SELECT name FROM sqlite_master WHERE type='table' AND name='{tbl}'")
            if not cursor.fetchone():
                missing_tables.append(tbl)

        conn.commit()
        cursor.close()
        conn.close()

        if missing_tables:
            Base.metadata.create_all(bind=engine)
            for tbl in missing_tables:
                print(f"INFO: Created missing table: {tbl}")
    except Exception as e:
        print(f"WARNING: Database Auto-migration error: {e}")

def get_db():
    """Get database session."""
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


@_sa_event.listens_for(JobOpportunity, "before_insert")
def _judge_new_text(mapper, connection, target):
    from app.services.posting_text import text_defect
    target.text_defect = text_defect(target.description, target.title)


@_sa_event.listens_for(JobOpportunity, "before_update")
def _on_text_change(mapper, connection, target):
    """Re-judge changed text, and drop the copy derived from the old one.

    New posting text invalidates the cleaned copy derived from the old one.

    Scoring prefers `description_clean`. A row whose fragment was replaced by the
    full posting would otherwise keep being scored on the fragment.
    """
    from sqlalchemy import inspect as _inspect
    st = _inspect(target)
    if st.attrs.description.history.has_changes() or st.attrs.title.history.has_changes():
        from app.services.posting_text import text_defect
        target.text_defect = text_defect(target.description, target.title)
    if (st.attrs.description.history.has_changes()
            and not st.attrs.description_clean.history.has_changes()):
        target.description_clean = None
        target.boilerplate_pct = None


# active_history: an expired row must compare with its stored text, or rewriting
# the same text would count as a change.
_sa_event.listen(JobOpportunity.description, "set", lambda *a: None, active_history=True)


@_sa_event.listens_for(JobApplication.auto_apply_log, "set", retval=True)
def _redact_apply_log_on_set(target, value, oldvalue, initiator):
    # Four code paths write this column; the mask lives here so none can skip it.
    try:
        return redact_apply_log(value)
    except Exception:
        return value
