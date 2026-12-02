import asyncio
import sys
import logging

# Windows-specific fix for Playwright/Subprocess: Use ProactorEventLoop
if sys.platform == 'win32':
    try:
        from asyncio import WindowsProactorEventLoopPolicy
        asyncio.set_event_loop_policy(WindowsProactorEventLoopPolicy())
        # Disable future overrides to prevent uvicorn child process from resetting to Selector
        asyncio.set_event_loop_policy = lambda policy: None
    except Exception:
        pass

# Load .env FIRST before anything reads os.getenv()
from dotenv import load_dotenv
load_dotenv(override=True)

"""
Career Revolution - Main FastAPI application.
"""

from fastapi import FastAPI, Depends, HTTPException, status, UploadFile, File, Form, Response, Query
from fastapi.responses import JSONResponse, HTMLResponse, FileResponse
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from fastapi.security import OAuth2PasswordBearer, OAuth2PasswordRequestForm
from sqlalchemy.orm import Session
from datetime import timedelta, datetime
from typing import Optional, Dict, Any, List
import os
import json

from app.models.database import get_db, init_db, User, UserDocument, UserProfile, JobOpportunity, JobSource, JobApplication, JobMatch
from sqlalchemy import or_, and_, func, not_, case
from app.models.schemas import (
    UserCreate, UserResponse, Token, UserLogin, 
    ProfileResponse, DocumentCreate, DocumentResponse, DocumentType,
    UserDashboard, LinkedInExtractionResult, LinkedInAnalysisOptions,
    LinkedInAnalysisResult, LinkedInStatus, LinkedInURLUpdate,
    ExperienceCreate, ExperienceUpdate, EducationCreate, EducationUpdate, ExperienceResponse, EducationResponse,
    JobSourceBase, JobSourceCreate, JobSourceResponse,
    JobApplicationBase, JobApplicationCreate, JobApplicationResponse
)
from pydantic import BaseModel, ConfigDict, EmailStr, Field, field_validator
from app.services.auth import (
    authenticate_user, create_access_token, create_user,
    get_user_by_id, update_user_last_login, verify_token,
    ACCESS_TOKEN_EXPIRE_MINUTES
)
from app.services.documents import DocumentService
from app.services import upload_validation
from app.services.profile import ProfileService
from app.services.password_reset import PasswordResetService
from app.services.job_refinement import ASSUMED as REFINE_ASSUMED
from app.config import ALIGNMENT_SCORE_FLOOR, MIN_DESCRIPTION_CHARS, FRESH_JOB_DAYS
from app.services.country_resolver import (
    SUPPORTED_COUNTRIES,
    ISO_CODES,
    normalize_country,
    resolve_country,
)

# Import Agents
try:
    from agents.job_search_agent.job_finder_agent import JobFinderAgent
except ImportError as e:
    print(f"Warning: Could not import JobFinderAgent: {e}")
    JobFinderAgent = None

try:
    from agents.job_search_agent.job_sourcing_agent import JobSourcingAgent
except ImportError as e:
    print(f"Warning: Could not import JobSourcingAgent: {e}")
    JobSourcingAgent = None

try:
    from agents.job_preparation_agent import JobPreparationAgent
except ImportError as e:
    print(f"Warning: Could not import JobPreparationAgent: {e}")
    JobPreparationAgent = None

try:
    from agents.auto_apply_agent import AutoApplyAgent
except ImportError as e:
    print(f"Warning: Could not import AutoApplyAgent: {e}")
    AutoApplyAgent = None

try:
    from agents.application_tracking_agent.application_tracking_agent import ApplicationTrackingAgent
except ImportError as e:
    print(f"Warning: Could not import ApplicationTrackingAgent: {e}")
    ApplicationTrackingAgent = None

# Initialize Logger
logger = logging.getLogger(__name__)
logging.basicConfig(level=logging.INFO)

# Initialize FastAPI app
app = FastAPI(
    title="Career Revolution API",
    description="AI-powered career portal for job seekers",
    version="1.0.0"
)

# PERMISSIVE CORS for local development (supports file:/// access)
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Global Exception Handler with CORS support
@app.exception_handler(Exception)
async def global_exception_handler(request, exc):
    logger.error(f"GLOBAL EXCEPTION: {str(exc)}", exc_info=True)
    return JSONResponse(
        status_code=500,
        content={"detail": f"Internal Server Error: {str(exc)}"},
        headers={
            "Access-Control-Allow-Origin": "*",
            "Access-Control-Allow-Methods": "*",
            "Access-Control-Allow-Headers": "*"
        }
    )

@app.exception_handler(HTTPException)
async def http_exception_handler(request, exc):
    return JSONResponse(
        status_code=exc.status_code,
        content={"detail": exc.detail},
        headers={
            "Access-Control-Allow-Origin": "*",
            "Access-Control-Allow-Methods": "*",
            "Access-Control-Allow-Headers": "*"
        }
    )

# Create uploads directory if it doesn't exist
os.makedirs("uploads", exist_ok=True)

# OAuth2 scheme
oauth2_scheme = OAuth2PasswordBearer(tokenUrl="auth/login")

# Dependency to get current user from token
async def get_current_user(
    token: str = Depends(oauth2_scheme),
    db: Session = Depends(get_db)
):
    """Get current authenticated user from JWT token."""
    credentials_exception = HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Could not validate credentials",
        headers={"WWW-Authenticate": "Bearer"},
    )
    
    token_data = verify_token(token)
    if token_data is None:
        raise credentials_exception
    
    user = get_user_by_id(db, token_data.user_id)
    if user is None:
        raise credentials_exception
    
    return user

# Initialize services
document_service = DocumentService()
profile_service = ProfileService()

# Initialize database on startup
@app.on_event("startup")
def startup_event():
    """Initialize database on application startup."""
    init_db()
    print("Career Revolution API started")
    print(f"Upload directory: {os.path.abspath(document_service.upload_base_path)}")

    # Tasks left "running" by a restart can never finish — the UI would poll a
    # spinner that never resolves, which is the exact failure the background
    # mechanism exists to remove.
    try:
        from app.services.task_runner import reap_orphans
        reaped = reap_orphans()
        if reaped:
            print(f"Marked {reaped} interrupted background task(s) as failed")
    except Exception as e:
        logger.warning(f"Could not reap orphaned tasks: {e}")
    
    # Check for Gemini API Key
    from app.config import settings
    if not settings.gemini_api_key:
        print("\n" + "="*60)
        print("WARNING: GEMINI_API_KEY not found in environment.")
        print("Enhanced document extraction (OCR/AI) will be disabled.")
        print("Set GEMINI_API_KEY in .env to enable high-fidelity parsing.")
        print("="*60 + "\n")

    # Launch monthly 3-Tier Standards Ontology auto-sync scheduler
    try:
        loop = asyncio.get_running_loop()
        loop.create_task(_monthly_ontology_sync_loop())
        loop.create_task(_social_scheduled_publishing_loop())
        loop.create_task(_job_room_fast_lane_sync_loop())
        loop.create_task(_twice_daily_productive_sources_sync_loop())
        loop.create_task(_linkedin_daily_fetch_loop())
        loop.create_task(_inbox_email_monitor_loop())
    except Exception as e:
        logger.debug(f"Could not schedule background loops: {e}")


async def _inbox_email_monitor_loop():
    """
    Continuous 10-Minute IMAP Inbox Monitor (`rajeev.sharma@mail.ch`).
    Automatically scans recent recruiter & ATS emails for every active user with
    configured IMAP credentials, matches confirmation / interview / rejection /
    action-required emails back to tracked `JobApplication` and `AutoApplyAccount`
    rows, updates application statuses (`applied`, `interviewing`, `rejected`),
    refreshes the UI Inbox Action Banner cache, and sends Telegram/WhatsApp alerts.
    """
    from app.models.database import SessionLocal, User, AutoApplyCredential
    from app.services.inbox_watcher import scan_user_inbox_sync

    await asyncio.sleep(35)
    while True:
        db = SessionLocal()
        try:
            cred_rows = (
                db.query(AutoApplyCredential)
                .filter(
                    AutoApplyCredential.email_username.isnot(None),
                    AutoApplyCredential.email_password_enc.isnot(None),
                )
                .all()
            )
            for c in cred_rows:
                try:
                    res = await asyncio.to_thread(scan_user_inbox_sync, db, c.user_id, 7, True)
                    logger.info(
                        f"[InboxMonitor 10m] Scanned inbox for user {c.user_id}: "
                        f"{len(res.get('alerts') or [])} tracked alert(s)"
                    )
                except Exception as ue:
                    logger.debug(f"[InboxMonitor 10m] User {c.user_id} scan skipped: {ue}")
        except Exception as e:
            logger.debug(f"[InboxMonitor 10m] Loop error: {e}")
        finally:
            db.close()
        await asyncio.sleep(600)  # Re-scan every 10 minutes


async def _linkedin_daily_fetch_loop():
    """
    Daily LinkedIn fetch for every user with a stored session or credentials.
    LinkedIn used to run only on a button click and produced nothing for 18
    days with no warning (2026-12-01). Fetching applies the same Stage 3/4
    alignment as the Job Finder (§5 invariant 14). A failed sign-in waits 24 h
    before the next attempt; a fetch older than LINKEDIN_STALE_AFTER_DAYS raises
    `linkedin_stale` on the banner, and a successful one resolves it.
    """
    from app.models.database import SessionLocal, LinkedInSession
    from app.services.linkedin_browser import scheduled_fetch_verdict, LINKEDIN_STALE_AFTER_DAYS
    from app.services.system_issues import raise_issue, resolve_issue

    await asyncio.sleep(180)
    while True:
        db = SessionLocal()
        try:
            for row in db.query(LinkedInSession).all():
                due, stale = scheduled_fetch_verdict(row, datetime.utcnow())
                if due:
                    try:
                        uid = row.user_id
                        ok, msg, n = await run_linkedin_isolated(lambda s: _li_browser.fetch_jobs(s, uid))
                        logger.info(f"[LinkedIn daily] user {row.user_id}: ok={ok} new={n} — {msg[:120]}")
                    except Exception as e:
                        logger.warning(f"[LinkedIn daily] user {row.user_id} failed: {e}")
                    db.refresh(row)
                    due, stale = scheduled_fetch_verdict(row, datetime.utcnow())
                if stale:
                    last = row.last_fetch_at.strftime("%Y-%m-%d") if row.last_fetch_at else "never"
                    raise_issue(db, "linkedin_stale", "No new LinkedIn jobs",
                                f"The last successful LinkedIn fetch was {last} (more than "
                                f"{LINKEDIN_STALE_AFTER_DAYS} days ago). {row.session_message or ''}"[:480])
                else:
                    resolve_issue(db, "linkedin_stale")
                db.commit()
        except Exception as e:
            logger.debug(f"[LinkedIn daily] check failed: {e}")
        finally:
            db.close()
        await asyncio.sleep(3600)


async def _twice_daily_productive_sources_sync_loop():
    """
    Twice-Daily (every 12 hours) Fast Refresh for the ~76 productive corporate & job-board sources
    (`maturity_level IN ('qualified', 'validated', 'new')`).
    - 100% deterministic & free (zero LLM calls).
    - Respects the global `weekly_capture` / `ingest_jobs` overlap guard in `scripts/weekly_capture.py`.
    - Checks every 30 minutes whether `last_job_refresh_at` is older than 12 hours (or missing);
      if so, launches `weekly_capture.run(productive_only=True)` in the background.
    """
    from datetime import timedelta
    from app.models.database import SessionLocal, SystemSetting, BackgroundTask
    import scripts.weekly_capture as wc

    await asyncio.sleep(60)  # Let server & initial fast-lane settle first
    while True:
        should_run = False
        db = SessionLocal()
        try:
            # Check if a capture/ingest task is already running
            active = (
                db.query(BackgroundTask)
                .filter(
                    BackgroundTask.task_type.in_(["weekly_capture", "ingest_jobs"]),
                    BackgroundTask.status.in_(["pending", "running"]),
                )
                .first()
            )
            if not active:
                setting = (
                    db.query(SystemSetting)
                    .filter(SystemSetting.key == "last_job_refresh_at")
                    .first()
                )
                last_dt = None
                if setting and setting.value:
                    try:
                        last_dt = datetime.strptime(setting.value.strip()[:19], "%Y-%m-%d %H:%M:%S")
                    except Exception:
                        last_dt = setting.updated_at
                # Also check most recent completed weekly_capture or ingest_jobs task
                latest_task = (
                    db.query(BackgroundTask)
                    .filter(
                        BackgroundTask.task_type.in_(["weekly_capture", "ingest_jobs"]),
                        BackgroundTask.status == "completed",
                    )
                    .order_by(BackgroundTask.finished_at.desc())
                    .first()
                )
                if latest_task and latest_task.finished_at:
                    if last_dt is None or latest_task.finished_at > last_dt:
                        last_dt = latest_task.finished_at

                if last_dt is None or (datetime.utcnow() - last_dt) >= timedelta(hours=12):
                    should_run = True
        except Exception as e:
            logger.debug(f"[Twice-Daily Refresh] Status check error: {e}")
        finally:
            db.close()

        if should_run:
            try:
                logger.info("[Twice-Daily Refresh] 12h interval elapsed — starting productive sources capture (free, 0 LLM calls)...")
                code = await run_isolated(lambda _db: wc.run(productive_only=True))
                logger.info(f"[Twice-Daily Refresh] Finished with exit code {code}")
            except Exception as e:
                logger.warning(f"[Twice-Daily Refresh] Run encountered an error: {e}")

        await asyncio.sleep(1800)  # Re-check every 30 minutes


def _is_job_room_host(url: str) -> bool:
    """job-room.ch / work.swiss, by host — never by a substring of the URL."""
    from urllib.parse import urlparse
    u = (url or "").strip()
    if u and "://" not in u:
        u = "https://" + u
    host = (urlparse(u).hostname or "").lower()
    return any(host == d or host.endswith("." + d) for d in ("job-room.ch", "work.swiss"))


async def _job_room_fast_lane_once(db) -> None:
    """One fast-lane pass. Runs in its own thread, loop and session.

    Only the frequency is special. Storage, refinement and detail capture are
    the full crawl's own (job_store.store_postings): this lane used to keep its
    own insert loop with no storage filters, no refinement and no capture.
    """
    from app.services.ingestion_service import IngestionService
    from app.services.job_store import store_postings
    from agents.job_search_agent.job_finder_agent import JobFinderAgent
    # The productive job-room row, deterministically: "the first active row"
    # split job-room's jobs across two registry rows (82 and 399).
    rows = [s for s in db.query(JobSource).filter(JobSource.is_active == True).all()
            if _is_job_room_host(s.url)]
    if not rows:
        return
    rows.sort(key=lambda s: (s.maturity_level != "qualified", s.id))
    jr_source = rows[0]
    raw_results = await IngestionService()._ingest_job_room(location="Switzerland", keyword="")
    if not raw_results:
        return
    now = datetime.utcnow()
    finder = JobFinderAgent(db)
    stored = store_postings(db, raw_results, country=jr_source.country,
                            default_source_id=jr_source.id, now=now)
    if stored.needs_capture:
        await finder._capture_posting_details(stored.needs_capture, country=jr_source.country)
    jr_source.jobs_last_run = len(raw_results)
    jr_source.last_productive_at = now
    db.commit()
    for u in db.query(User).filter(User.is_active == True).all():
        await finder.align_jobs_to_user(u.id)
    logger.info(f"[Job-Room fast lane] {len(raw_results)} postings — {stored.as_dict()}")


async def _job_room_fast_lane_sync_loop():
    """
    Fast-lane sync of the official Swiss public job portal job-room.ch (SECO/RAV),
    every JOB_ROOM_FAST_LANE_MINUTES (app/config.py, default 60). It reads PUBLIC
    ads through the public API — no login. RAV-restricted ads (the 5-working-day
    Stellenmeldepflicht window) are invisible without a RAV-linked account.
    Downloads newly posted Swiss Job-Room vacancies every 30 minutes, persists them into
    `JobOpportunity` via the same Stage-1/Stage-2/Stage-4 `JobFinderAgent` pipeline,
    and aligns them against active users; they carry the "job-room" badge.
    """
    from app.models.database import SessionLocal, JobSource, JobOpportunity, User
    from agents.job_search_agent.job_finder_agent import JobFinderAgent
    from app.services.ingestion_service import IngestionService
    from app.services.posting_capture import DATE_EXACT, DATE_ESTIMATED

    from app.config import JOB_ROOM_FAST_LANE_MINUTES
    await asyncio.sleep(25)
    while True:
        try:
            # Off the server loop (app/services/isolated.py): re-aligning every
            # user here froze the whole app for the duration (2026-12-01).
            await run_isolated(_job_room_fast_lane_once)
        except Exception as e:
            logger.debug(f"[Job-Room 30m Fast-Lane] Check skipped: {e}")
        await asyncio.sleep(max(5, JOB_ROOM_FAST_LANE_MINUTES) * 60)  # app/config.py; default hourly


async def _social_scheduled_publishing_loop():
    """
    Background loop that checks every 5 minutes for due `scheduled` SocialContentPieces
    (`scheduled_at <= utcnow()`) and automatically publishes them via `LinkedInBrowserService`
    when the user has LinkedIn browser automation enabled.
    """
    from app.models.database import SessionLocal, SocialContentPiece, UserSocialPlatformConfig
    from app.services.linkedin_browser import LinkedInBrowserService
    await asyncio.sleep(10)
    li_service = LinkedInBrowserService()
    while True:
        db = SessionLocal()
        try:
            now = datetime.utcnow()
            due_pieces = (
                db.query(SocialContentPiece)
                .filter(
                    SocialContentPiece.status == "scheduled",
                    SocialContentPiece.scheduled_at != None,
                    SocialContentPiece.scheduled_at <= now,
                    SocialContentPiece.platform == "linkedin",
                )
                .order_by(SocialContentPiece.scheduled_at.asc())
                .limit(5)
                .all()
            )
            for piece in due_pieces:
                try:
                    hashtags = json.loads(piece.hashtags) if piece.hashtags else []
                except Exception:
                    hashtags = []
                logger.info(f"[Social Scheduler] Auto-publishing due piece #{piece.id} ('{piece.title}') for user {piece.user_id}")
                ok, msg, pub_url = await li_service.publish_post(
                    db=db,
                    user_id=piece.user_id,
                    text=piece.body or "",
                    title=piece.title or "",
                    hashtags=hashtags,
                )
                if ok:
                    piece.status = "published"
                    piece.published_at = datetime.utcnow()
                    piece.published_url = pub_url
                    piece.engagement_notes = "Auto-published on schedule via LinkedIn Browser Automation"
                    db.commit()
                else:
                    piece.engagement_notes = f"Scheduled auto-post deferred: {msg}"
                    db.commit()
        except Exception as e:
            logger.warning(f"Social scheduled publishing loop encountered an issue: {e}")
        finally:
            db.close()
        await asyncio.sleep(300)  # Re-check every 5 minutes


async def _monthly_ontology_sync_loop():
    """
    Background loop that checks every 24h whether the 30-day ontology sync is due
    (or has never run) and automatically refreshes ESCO/Lightcast/Market nodes.
    """
    from app.models.database import SessionLocal
    from app.services.ontology import OntologyService
    await asyncio.sleep(2)
    while True:
        db = SessionLocal()
        try:
            OntologyService.ensure_seeded(db)
            due, _ = OntologyService.is_sync_due(db)
            if due:
                logger.info("30-day Ontology Standards sync is due — running automatic monthly sync...")
                await OntologyService.sync_ontology(db, trigger_type="monthly_auto")
        except Exception as e:
            logger.warning(f"Monthly ontology auto-sync check encountered an issue: {e}")
        finally:
            db.close()
        await asyncio.sleep(86400)  # Re-check once every 24 hours

# Health check endpoint (moved off / so StaticFiles can serve index.html at root)
@app.get("/health")
async def root():
    """Health check endpoint."""
    return {
        "message": "Career Revolution API",
        "version": "1.0.0",
        "status": "running"
    }


# ── System issues (admin banner) ──────────────────────────────────────────────
#
# The banner is the app's only channel for "something is wrong". Every failure in
# this codebase's history reached the user as a blank screen with a 200 OK or a
# feature that quietly did nothing; this is where the explanation goes.

#: A capture run is expected weekly, so data older than this means the schedule
#: is not running. Slightly over two cycles, to avoid crying wolf when one run
#: is merely late.
DATA_STALE_AFTER_DAYS = int(os.getenv("DATA_STALE_AFTER_DAYS", "10"))


def _request_realign(db: Session, user_id: int, reason: str) -> None:
    """
    Ask for a background re-align after a profile change (PF1).

    Never raises. The user asked to change their profile, not to re-rank jobs —
    a scheduling failure must not turn a successful edit into a 500. The stale
    marker inside `request_realign` is written first, so even a failed launch
    leaves the banner telling the user to click Target Scoring.
    """
    try:
        from app.services.profile_change import request_realign
        outcome = request_realign(db, user_id, reason)
        logger.debug(f"Re-align after '{reason}' for user {user_id}: {outcome}")
    except Exception as e:
        logger.warning(f"Could not request re-align for user {user_id}: {e}")


def _fresh_cutoff() -> datetime:
    """Jobs published (or first seen) after this rank first in My Matches."""
    return datetime.utcnow() - timedelta(days=FRESH_JOB_DAYS)


def _effective_posted_at():
    """
    The best-known publication date for a posting, as a SQL expression.

    `posted_at` when the source actually told us, else `first_seen_at`. Both the
    recency filter and the default ordering use this, so "newest first" and
    "posted within N days" cannot disagree about a job's age.

    Not stored as a column on purpose: a denormalised copy would need
    maintaining on every write and could silently drift from its inputs. At the
    current scale COALESCE costs nothing measurable; if the catalogue grows to
    the point where this needs an index, make it a generated column so it cannot
    drift.
    """
    return func.coalesce(JobOpportunity.posted_at, JobOpportunity.first_seen_at)


def _diagnose_empty_job_result(db: Session, user_id: int, filter_type: str,
                               days_old: int,
                               source_country: Optional[str],
                               location_filter: Optional[str] = None,
                               has_attribute_filters: bool = False,
                               q: Optional[str] = None) -> Optional[str]:
    """
    Explain why a job search returned nothing.

    "An empty state must diagnose" (§0.2 rule 7). Every major defect in this
    codebase's history presented as a blank screen with a 200 OK, and the user
    could not tell an empty market from a broken filter. Ordered from the most
    likely cause to the least, so the first true statement is also the most
    useful one.
    """
    live_total = db.query(func.count(JobOpportunity.id)).filter(
        JobOpportunity.is_live == True
    ).scalar() or 0

    if live_total == 0:
        return ("No jobs are indexed yet. Run Refresh Jobs on the Job Finder tab "
                "to capture what is currently published.")

    # Is the catalogue simply older than the requested window?
    newest = db.query(func.max(
        func.coalesce(JobOpportunity.posted_at, JobOpportunity.first_seen_at)
    )).filter(JobOpportunity.is_live == True).scalar()

    if days_old > 0 and newest is not None:
        age = (datetime.utcnow() - newest).days
        if age >= days_old:
            return (
                f"No jobs posted in the last {days_old} days. The newest posting "
                f"we have is {age} days old, so this filter cannot match anything "
                f"until a new capture run completes. Run Refresh Jobs, or widen "
                f"the Posted Within filter."
            )

    # A narrowing filter the user set is a likelier explanation than anything
    # about the catalogue, and it is the one they can act on immediately. Check
    # these BEFORE blaming the score threshold: reporting "nothing cleared the
    # threshold" when the real cause is an unmatched region name sends the user
    # to fix the wrong thing.
    if q:
        return (f'No jobs match the search term "{q}". Clear the keyword box to '
                f'see everything, or try a shorter term.')

    if location_filter:
        return (
            f'No jobs found for region "{location_filter}". Most postings record '
            f'only the country rather than a city, so a narrow region hides them. '
            f'Clear the Region filter to see the full list.'
        )

    if has_attribute_filters:
        return ("No jobs match the selected job type, work mode or experience "
                "level. These are inferred from posting text and are often "
                "unknown — clearing them usually reveals a lot more.")

    if filter_type == "recommended":
        # Count scores on *live* jobs only. My Matches shows live jobs, so a
        # score on a retired posting cannot explain an empty list — counting it
        # would tell a user whose live jobs are all unscored that scoring has
        # already happened. The live DB carries 304 such rows from April.
        scored = db.query(func.count(JobMatch.id)).join(
            JobOpportunity, JobOpportunity.id == JobMatch.job_opportunity_id
        ).filter(
            JobMatch.user_id == user_id,
            JobMatch.alignment_score.isnot(None),
            JobOpportunity.is_live == True,
        ).scalar() or 0
        if scored == 0:
            return ("No jobs have been scored against your profile yet. Click "
                    "Target Scoring to rank the catalogue against your "
                    "preferences.")
        return (
            f"{live_total} jobs are indexed, but none scored at or above the "
            f"match threshold of {ALIGNMENT_SCORE_FLOOR}. Try Market Discovery to "
            f"browse everything, or review your Job Preferences on the Dashboard "
            f"— a very specific target title narrows this sharply."
        )

    if source_country:
        return (f"No live jobs from sources in {source_country}. Check the Job "
                f"Sources tab — the country may have no active sources.")

    return ("No jobs matched these filters. Clearing the Region and Posted Within "
            "filters is usually enough to see the full catalogue.")


def _check_data_freshness(db: Session) -> None:
    """
    Raise or clear the staleness issue based on the newest captured job.

    This is the condition behind the audit's worst symptom: "Posted within 7
    days" returned zero results with a 200 OK because the newest crawl was 16
    days old, and nothing anywhere said so. Evaluated on read so it is always
    current, rather than only at the end of a run that may never have happened.
    """
    from app.services import system_issues as si
    from app.models.database import SystemIssue

    newest = db.query(func.max(JobOpportunity.last_seen_at)).scalar()
    if newest is None:
        newest = db.query(func.max(JobOpportunity.first_seen_at)).scalar()
    if newest is None:
        return   # empty catalogue is a first-run state, not a fault

    age_days = (datetime.utcnow() - newest).days
    if age_days >= DATA_STALE_AFTER_DAYS:
        existing = db.query(SystemIssue).filter(
            SystemIssue.code == si.CAPTURE_DATA_STALE
        ).first()
        title = f"Job data is {age_days} days old"
        detail = (
            f"The most recent job was captured {age_days} days ago. Recency "
            f"filters such as \"Posted within 7 days\" will return nothing "
            f"until a new capture run completes. Run Refresh Jobs, or check "
            f"that the weekly schedule is active."
        )
        if existing is None or not existing.is_active:
            si.raise_issue(
                db,
                code=si.CAPTURE_DATA_STALE,
                title=title,
                detail=detail,
                severity=si.WARNING,
            )
        else:
            # Keep wording fresh without bumping occurrences or undoing user dismissal
            existing.title = title
            existing.detail = detail
            try:
                db.commit()
            except Exception:
                db.rollback()
    else:
        si.resolve_issue(db, si.CAPTURE_DATA_STALE)


@app.get("/system/issues")
async def get_system_issues(
    include_dismissed: bool = False,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """
    Active operational issues, most severe first, plus today's LLM spend.

    Returned to any authenticated user rather than admins only: on a
    single-operator instance the person who needs to see a broken crawl is
    whoever is logged in. `is_admin` is passed through so the frontend can
    decide how much detail to show.
    """
    from app.services import llm_budget, system_issues as si

    _check_data_freshness(db)

    issues = si.active_issues(db, include_dismissed=include_dismissed)
    return {
        "issues": issues,
        "count": len(issues),
        "highest_severity": issues[0]["severity"] if issues else None,
        "llm_usage": llm_budget.usage_today(db),
        "is_admin": bool(getattr(current_user, "is_admin", False)),
    }


@app.post("/system/issues/{code}/dismiss")
async def dismiss_system_issue(
    code: str,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """
    Hide one issue from the banner without asserting it is fixed.

    Dismissal is deliberately not resolution: if the condition raises the issue
    again it reappears, so a problem the app still has cannot be permanently
    hidden.
    """
    from app.services import system_issues as si

    if not si.dismiss_issue(db, code):
        raise HTTPException(status_code=404, detail=f"No such issue: {code}")
    return {"status": "dismissed", "code": code}

# Authentication endpoints
@app.post("/auth/register", response_model=UserResponse, status_code=status.HTTP_201_CREATED)
async def register(
    user_data: UserCreate,
    db: Session = Depends(get_db)
):
    """Register a new user."""
    # Check if user already exists
    existing_user = db.query(User).filter(User.email == user_data.email).first()
    if existing_user:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Email already registered"
        )
    
    # Create user
    user = create_user(db, user_data)
    return user

@app.post("/auth/login", response_model=Token)
async def login(
    form_data: OAuth2PasswordRequestForm = Depends(),
    db: Session = Depends(get_db)
):
    """Login user and return access token."""
    user = authenticate_user(db, form_data.username, form_data.password)
    if not user:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Incorrect email or password",
            headers={"WWW-Authenticate": "Bearer"},
        )
    
    # Update last login
    update_user_last_login(db, user.id)
    
    # Create access token
    access_token_expires = timedelta(minutes=ACCESS_TOKEN_EXPIRE_MINUTES)
    access_token = create_access_token(
        data={"sub": user.email, "user_id": user.id},
        expires_delta=access_token_expires
    )
    
    return {"access_token": access_token, "token_type": "bearer"}

# User profile endpoints
@app.get("/profile", response_model=ProfileResponse)
async def get_profile(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """Get current user's profile."""
    profile = profile_service.get_user_profile(db, current_user.id)
    if not profile:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Profile not found"
        )
    return profile

@app.put("/profile", response_model=ProfileResponse)
async def update_profile(
    profile_data: dict,  # Will accept any profile fields
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """
    Update user profile.

    Requests a re-align: a profile change that does not reach My Matches is
    invisible to the user, who then browses jobs ranked against the previous
    version of their profile with no indication anything is stale (PF1).
    """
    if not isinstance(profile_data, dict):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Profile update must be a JSON object of field names to values.",
        )
    # `profile_picture_url` is derived from an actual upload, not asserted by
    # the client — letting it be set here would point a profile at any path on
    # disk, which `_get_image_data_uri` then reads when rendering a CV.
    if "profile_picture_url" in profile_data:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="The profile picture is set by uploading one, not by this endpoint.",
        )
    try:
        profile = profile_service.update_user_profile(db, current_user.id, profile_data)
    except ValueError as exc:
        # SEC-3: identity and audit columns are rejected by the service rather
        # than written. Surface it as a 400 instead of a 500 (§0.2 rule 3).
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))
    _request_realign(db, current_user.id, "preferences updated")
    return profile

@app.post("/profile/skills", status_code=status.HTTP_201_CREATED)
async def add_skill(
    skill_data: dict, # {"name": "Python", "category": "technical", "proficiency": "expert"}
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """Add a skill to profile."""
    if 'name' not in skill_data:
        raise HTTPException(status_code=400, detail="Skill name required")
    
    profile_service.add_skill(
        db, 
        current_user.id, 
        skill_data['name'], 
        category=skill_data.get('category'),
        proficiency=skill_data.get('proficiency')
    )
    _request_realign(db, current_user.id, "skill added")
    return {"message": "Skill added"}

@app.delete("/profile/skills/{skill_name}")
async def delete_skill(
    skill_name: str,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """Remove a skill from profile."""
    if profile_service.delete_skill(db, current_user.id, skill_name):
        _request_realign(db, current_user.id, "skill removed")
        return {"message": "Skill removed"}
    raise HTTPException(status_code=404, detail="Skill not found")

@app.post("/profile/experience", response_model=ExperienceResponse, status_code=status.HTTP_201_CREATED)
async def create_experience(
    exp_data: ExperienceCreate,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """Add a new experience entry."""
    entry = profile_service.add_experiences(
        db, current_user.id, [exp_data.dict(exclude_unset=True)]
    )
    if entry:
        _request_realign(db, current_user.id, "experience added")
        return entry[0]
    raise HTTPException(status_code=400, detail="Could not create experience")

@app.put("/profile/experience/{exp_id}", response_model=ExperienceResponse)
async def update_experience(
    exp_id: int,
    exp_data: ExperienceUpdate,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """Update a specific experience entry."""
    exp = profile_service.update_experience(db, current_user.id, exp_id, exp_data.dict(exclude_unset=True))
    if not exp:
        raise HTTPException(status_code=404, detail="Experience not found")
    return exp

@app.delete("/profile/experience/{exp_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_experience(
    exp_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """Delete a specific experience entry."""
    if not profile_service.delete_experience(db, current_user.id, exp_id):
        raise HTTPException(status_code=404, detail="Experience not found")
    return None

@app.post("/profile/education", response_model=EducationResponse, status_code=status.HTTP_201_CREATED)
async def create_education(
    edu_data: EducationCreate,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """Add a new education entry."""
    entry = profile_service.add_educations(
        db, current_user.id, [edu_data.dict(exclude_unset=True)]
    )
    if entry:
        _request_realign(db, current_user.id, "education added")
        return entry[0]
    raise HTTPException(status_code=400, detail="Could not create education")

@app.put("/profile/education/{edu_id}", response_model=EducationResponse)
async def update_education(
    edu_id: int,
    edu_data: EducationUpdate,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """Update a specific education entry."""
    edu = profile_service.update_education(db, current_user.id, edu_id, edu_data.dict(exclude_unset=True))
    if not edu:
        raise HTTPException(status_code=404, detail="Education not found")
    return edu

@app.delete("/profile/education/{edu_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_education(
    edu_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """Delete a specific education entry."""
    if not profile_service.delete_education(db, current_user.id, edu_id):
        raise HTTPException(status_code=404, detail="Education not found")
    return None

@app.post("/profile/reset")
async def reset_profile(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """Reset all profile data and delete all documents."""
    profile_service.clear_profile_data(db, current_user.id)
    return {"message": "Profile reset successfully"}

@app.get("/profile/export/html", response_class=HTMLResponse)
async def export_master_cv_html(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """Export complete Master Career Profile / CV as a standalone, printable executive HTML document."""
    from app.services.cv_export import generate_master_cv_html
    profile = db.query(UserProfile).filter(UserProfile.user_id == current_user.id).first()
    experiences = (
        db.query(UserExperience)
        .filter(UserExperience.user_id == current_user.id)
        .order_by(UserExperience.start_date.desc())
        .all()
    )
    skills = db.query(UserSkill).filter(UserSkill.user_id == current_user.id).all()
    educations = db.query(UserEducation).filter(UserEducation.user_id == current_user.id).all()

    html_content = generate_master_cv_html(
        user=current_user,
        profile=profile,
        experiences=experiences,
        skills=skills,
        educations=educations,
    )
    safe_name = (current_user.full_name or "Candidate").replace(" ", "_")
    return HTMLResponse(
        content=html_content,
        headers={
            "Content-Disposition": f'inline; filename="{safe_name}_Master_CV.html"',
            "Cache-Control": "no-cache",
        }
    )


# ── 3-Tier Standards Ontology Endpoints (ESCO / Lightcast / Live Market) ────

@app.get("/ontology/status")
async def get_ontology_status(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Get 3-tier ontology counts, monthly sync cadence, and user Level 3 -> Level 2 roll-up."""
    from app.services.ontology import OntologyService
    return OntologyService.get_ontology_status(db, user_id=current_user.id)


@app.post("/ontology/sync")
async def trigger_ontology_sync(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Trigger an immediate sync against ESCO REST API + Live Job Corpus discovery."""
    from app.services.ontology import OntologyService
    return await OntologyService.sync_ontology(db, trigger_type="manual", user_id=current_user.id)


@app.post("/ontology/rollup-matrix")
async def rollup_ontology_to_matrix(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Classify user skills (Level 2 vs Level 3) and auto-promote proven Level-2 capabilities to the Executive Matrix."""
    from app.services.ontology import OntologyService
    res = OntologyService.classify_and_link_user_skills(db, current_user.id, auto_promote_rollup=True)
    profile = db.query(UserProfile).filter(UserProfile.user_id == current_user.id).first()
    matrix = []
    if profile and profile.competency_matrix:
        try:
            matrix = json.loads(profile.competency_matrix)
        except Exception:
            matrix = []
    res["competency_matrix"] = matrix
    return res


# Document endpoints
@app.post("/documents/upload", response_model=DocumentResponse, status_code=status.HTTP_201_CREATED)
async def upload_document(
    document_type: str = Form(...),
    file: UploadFile = File(...),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """Upload a document (CV, certification, etc.)."""
    # Validate document type
    try:
        from app.models.schemas import DocumentType
        doc_type = DocumentType(document_type.lower())
    except ValueError:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Invalid document type. Must be one of: {[t.value for t in DocumentType]}"
        )
    
    # Read file content
    file_content = await file.read()

    # SEC-2: the type, the size and the name are all claims by the caller until
    # checked. Reject loudly at the boundary (§0.2 rule 3) rather than storing
    # something we will later have to serve.
    try:
        checked = upload_validation.validate_upload(
            filename=file.filename,
            content=file_content,
            document_type=doc_type.value,
        )
    except upload_validation.UploadRejected as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)
        )

    # Create document data
    document_data = DocumentCreate(
        document_type=doc_type,
        original_filename=checked.display_filename
    )

    # Save document
    document = document_service.save_document(
        db=db,
        user_id=current_user.id,
        document_data=document_data,
        file_content=file_content,
        original_filename=checked.display_filename,
        mime_type=checked.content_type
    )
    
    # If it's a profile picture, automatically update the user profile
    if doc_type == DocumentType.PROFILE_PICTURE:
        # This URL shape is load-bearing twice over: it is fetched by the
        # frontend (now via the authenticated `/uploads/...` route below) and it
        # is also read as a *filesystem path* by
        # `JobPreparationAgent._get_image_data_uri`, which strips the leading
        # slash to reach `uploads/<id>/...` on disk. Changing it to
        # `/documents/{id}/file` would silently drop the photo from every
        # generated CV, so it stays as it is.
        profile_picture_url = f"/uploads/{current_user.id}/profile_picture/{document.stored_filename}"
        profile_service.update_user_profile(db, current_user.id, {"profile_picture_url": profile_picture_url})
    
    return document

@app.post("/documents/upload-multiple", response_model=dict, status_code=status.HTTP_201_CREATED)
async def upload_multiple_documents(
    files: list[UploadFile] = File(...),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """Upload multiple documents at once."""
    from app.models.schemas import DocumentType
    
    uploaded_documents = []
    failed_uploads = []
    
    for file in files:
        try:
            # Determine document type from filename
            filename_lower = file.filename.lower()
            if any(ext in filename_lower for ext in ['.pdf', '.doc', '.docx', '.txt']):
                if 'cv' in filename_lower or 'resume' in filename_lower:
                    doc_type = DocumentType.RESUME
                elif 'certif' in filename_lower or 'license' in filename_lower:
                    doc_type = DocumentType.CERTIFICATION
                elif 'transcript' in filename_lower:
                    doc_type = DocumentType.OTHER  # No transcript type, use OTHER
                elif 'cover' in filename_lower:
                    doc_type = DocumentType.OTHER  # No cover letter type, use OTHER
                else:
                    doc_type = DocumentType.OTHER
            elif any(ext in filename_lower for ext in ['.png', '.jpg', '.jpeg']):
                doc_type = DocumentType.OTHER  # No image type, use OTHER
            else:
                doc_type = DocumentType.OTHER
            
            # Read file content
            file_content = await file.read()

            # Same boundary as the single-file endpoint (SEC-2). A batch upload
            # must not be a way around validation — a rejected file is reported
            # in `failed_uploads` and the rest of the batch still proceeds.
            checked = upload_validation.validate_upload(
                filename=file.filename,
                content=file_content,
                document_type=doc_type.value,
            )

            # Create document data
            document_data = DocumentCreate(
                document_type=doc_type,
                original_filename=checked.display_filename
            )

            # Save document
            document = document_service.save_document(
                db=db,
                user_id=current_user.id,
                document_data=document_data,
                file_content=file_content,
                original_filename=checked.display_filename,
                mime_type=checked.content_type
            )

            uploaded_documents.append({
                "id": document.id,
                "filename": checked.display_filename,
                "type": doc_type.value,
                "status": "success"
            })

        except upload_validation.UploadRejected as e:
            failed_uploads.append({
                "filename": upload_validation.safe_display_filename(file.filename),
                "error": str(e)
            })
        except Exception as e:
            failed_uploads.append({
                "filename": upload_validation.safe_display_filename(file.filename),
                "error": str(e)
            })
    
    return {
        "uploaded_count": len(uploaded_documents),
        "failed_count": len(failed_uploads),
        "uploaded_documents": uploaded_documents,
        "failed_uploads": failed_uploads
    }

@app.get("/documents", response_model=list[DocumentResponse])
async def get_documents(
    document_type: Optional[str] = None,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """Get all documents for current user."""
    documents = document_service.get_user_documents(db, current_user.id, document_type)
    return documents

@app.get("/documents/{document_id}", response_model=DocumentResponse)
async def get_document(
    document_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """Get a specific document."""
    document = document_service.get_document_by_id(db, document_id, current_user.id)
    if not document:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Document not found"
        )
    return document


def _serve_stored_document(document: UserDocument, download: bool) -> FileResponse:
    """Return a stored upload's bytes with headers that cannot be turned on us.

    Three things are deliberate here:

    * **The content type comes from `upload_validation`, not from the database.**
      `UserDocument.mime_type` was supplied by the uploading browser. Echoing it
      back is how a `.png` gets served as `text/html`.
    * **`X-Content-Type-Options: nosniff`** so a browser cannot decide for
      itself that our `text/plain` is really markup.
    * **Anything not provably inert is `attachment`.** Only PDF and raster
      images render in place; everything else downloads.
    """
    path = os.path.abspath(document.file_path)
    base = os.path.abspath(document_service.upload_base_path)
    if os.path.commonpath([path, base]) != base:
        # Cannot happen with UUID names, but a stored path that escapes the
        # upload root would be an arbitrary-file-read, so refuse rather than
        # trust the column.
        logger.error(f"Document {document.id} path escapes upload root: {path}")
        raise HTTPException(status_code=500, detail="Stored file path is invalid")
    if not os.path.exists(path):
        raise HTTPException(
            status_code=status.HTTP_410_GONE,
            detail="The stored file is missing from disk. Please re-upload it.",
        )

    name = upload_validation.safe_display_filename(
        document.original_filename or document.stored_filename
    )
    inline = (not download) and upload_validation.is_inline_safe(document.stored_filename)
    disposition = "inline" if inline else "attachment"
    return FileResponse(
        path,
        media_type=upload_validation.content_type_for(document.stored_filename),
        headers={
            "Content-Disposition": f'{disposition}; filename="{name}"',
            "X-Content-Type-Options": "nosniff",
            "Cache-Control": "private, max-age=0, no-store",
            # Belt and braces: even if a type slipped through, nothing in a
            # served upload may load or execute anything.
            "Content-Security-Policy": "default-src 'none'; sandbox",
        },
    )


@app.get("/documents/{document_id}/file")
async def download_document_file(
    document_id: int,
    download: bool = False,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Serve one of the current user's own uploaded files.

    This replaces the `/uploads` static mount (SEC-1). Ownership is enforced in
    the query, so another user's `document_id` is a 404 rather than a download.
    """
    document = document_service.get_document_by_id(db, document_id, current_user.id)
    if not document:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Document not found"
        )
    return _serve_stored_document(document, download=download)


@app.get("/uploads/{user_id}/{document_type}/{filename}")
async def download_legacy_upload_path(
    user_id: int,
    document_type: str,
    filename: str,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Authenticated stand-in for the old static `/uploads/...` URLs.

    `UserProfile.profile_picture_url` holds URLs in this shape for every profile
    picture already uploaded, so removing the mount without this route would
    break existing rows. It resolves through the database by stored filename and
    owner — no path is ever built from the URL, so there is nothing to traverse.
    """
    if user_id != current_user.id and not getattr(current_user, "is_admin", False):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Document not found"
        )
    document = (
        db.query(UserDocument)
        .filter(
            UserDocument.user_id == user_id,
            UserDocument.stored_filename == filename,
        )
        .first()
    )
    if not document:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Document not found"
        )
    return _serve_stored_document(document, download=False)


@app.get("/applications/{application_id}/materials/{which}")
async def download_application_material(
    application_id: int,
    which: str,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Serve a generated CV or cover letter for one of the user's applications.

    These were the *other* half of SEC-1, and the larger half by count: 319
    generated PDFs sat under `uploads/<user>/applications/<id>/` with
    predictable, date-stamped filenames — `Cover_Letter_20260813_111809.pdf` —
    and the old static mount served every one of them to anybody. A tailored CV
    is more sensitive than the original, not less: it names the employer the
    user is applying to.

    `which` selects a *column*, never a path. The filename comes from the
    database row the ownership check already passed, so there is nothing in the
    URL for a caller to traverse with.
    """
    column = {"cv": "cv_path", "cover_letter": "cl_path", "cl": "cl_path"}.get(which)
    if column is None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Material must be 'cv' or 'cover_letter'.",
        )

    application = (
        db.query(JobApplication)
        .filter(
            JobApplication.id == application_id,
            JobApplication.user_id == current_user.id,
        )
        .first()
    )
    if not application:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Application not found"
        )

    stored = getattr(application, column, None)
    if not stored:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=(
                "This application has no generated "
                f"{'CV' if column == 'cv_path' else 'cover letter'} yet. "
                "Use Prepare Materials first."
            ),
        )

    path = os.path.abspath(str(stored).replace("\\", "/").lstrip("/"))
    base = os.path.abspath(document_service.upload_base_path)
    if os.path.commonpath([path, base]) != base:
        logger.error(f"Application {application_id} {column} escapes upload root: {path}")
        raise HTTPException(status_code=500, detail="Stored file path is invalid")
    if not os.path.exists(path):
        raise HTTPException(
            status_code=status.HTTP_410_GONE,
            detail="The generated file is missing from disk. Re-run Prepare Materials.",
        )

    return FileResponse(
        path,
        media_type=upload_validation.content_type_for(path),
        headers={
            "Content-Disposition": f'attachment; filename="{os.path.basename(path)}"',
            "X-Content-Type-Options": "nosniff",
            "Cache-Control": "private, max-age=0, no-store",
            "Content-Security-Policy": "default-src 'none'; sandbox",
        },
    )


@app.delete("/documents/{document_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_document(
    document_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """Delete a document."""
    success = document_service.delete_document(db, document_id, current_user.id)
    if not success:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Document not found"
        )

# Advanced document analysis endpoints
from app.services.document_analysis import DocumentAnalysisService
document_analysis_service = DocumentAnalysisService()

class FolderAnalysisRequest(BaseModel):
    """Request model for folder analysis."""
    folder_path: Optional[str] = None  # For server-side folder analysis
    analysis_options: Optional[Dict[str, Any]] = None

class DocumentAnalysisResult(BaseModel):
    """Response model for document analysis."""
    filename: str
    document_type: str
    analysis_complete: bool
    skills: List[str] = []
    linkedin_urls: List[str] = []
    error: Optional[str] = None

class FolderAnalysisResult(BaseModel):
    """Response model for folder analysis."""
    total_files: int
    successful_analyses: int
    failed_analyses: int
    document_types: Dict[str, int]
    all_skills: List[str]
    all_linkedin_urls: List[str]
    personal_info_consolidated: Dict[str, List[str]]
    summary: Dict[str, Any]
    individual_results: List[DocumentAnalysisResult]
    profile_update_suggestions: Dict[str, Any]

@app.post("/documents/analyze-folder", response_model=FolderAnalysisResult)
async def analyze_folder(
    analysis_request: FolderAnalysisRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """
    Analyze a folder of documents (server-side).
    Note: In production, this would handle uploaded folder contents.
    For now, it analyzes a folder path on the server.
    """
    if not analysis_request.folder_path:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Folder path is required"
        )
    
    # Check if folder exists
    if not os.path.exists(analysis_request.folder_path):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Folder not found: {analysis_request.folder_path}"
        )
    
    # Analyze folder
    analysis_results = document_analysis_service.analyze_folder(analysis_request.folder_path)
    
    if not analysis_results.get('analysis_complete', False):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=analysis_results.get('error', 'Folder analysis failed')
        )
    
    # Save analysis results to user profile
    save_result = document_analysis_service.save_analysis_to_profile(
        db, current_user.id, analysis_results
    )
    
    # Update user's LinkedIn URL if found
    if analysis_results.get('all_linkedin_urls'):
        personal_urls = [url for url in analysis_results['all_linkedin_urls'] if '/in/' in url]
        if personal_urls:
            # Update user profile with LinkedIn URL
            from app.services.profile import ProfileService
            profile_service = ProfileService()
            profile_service.update_user_profile(db, current_user.id, {
                'linkedin_url': personal_urls[0]
            })
    
    return analysis_results

from fastapi import BackgroundTasks
from app.models.database import SessionLocal

def _process_single_document(document_id: int, user_id: int):
    """Worker function to process a single document in a separate thread."""
    db = SessionLocal()
    try:
        from app.services.auth import get_user_by_id
        document = document_service.get_document_by_id(db, document_id, user_id)
        if not document or document.is_processed:
            return
            
        # Update status to processing
        document_service.update_document_processing_status(db, document.id, "processing")
        
        file_path = document.file_path
        if file_path and os.path.exists(file_path):
            import asyncio
            result = asyncio.run(document_analysis_service.analyze_document(file_path, document.original_filename))
            
            if result.get('analysis_complete', False):
                # Save extracted data
                import json
                from app.services.ontology import OntologyService, LEVEL1_PILLARS

                # Run 3-Step Hybrid NER + Semantic Cosine Linker over the extracted corpus
                corpus_parts = [
                    str((result.get('personal_info') or {}).get('summary') or ''),
                    " ".join(str(s) for s in (result.get('skills') or [])),
                ]
                normalized_experiences = []
                for exp in (result.get('experience') or []):
                    if not isinstance(exp, dict):
                        continue
                    exp_copy = dict(exp)
                    ach = exp_copy.get('achievements')
                    if isinstance(ach, list):
                        exp_copy['achievements'] = "\n".join(
                            f"• {str(b).lstrip('•-* ').strip()}" for b in ach if str(b).strip()
                        )
                    end_raw = str(exp_copy.get('end_date') or '').strip().lower()
                    if end_raw in ('present', 'current', 'now', ''):
                        if exp_copy.get('is_current') is None and end_raw in ('present', 'current', 'now'):
                            exp_copy['is_current'] = True
                    corpus_parts.append(str(exp_copy.get('description') or ''))
                    corpus_parts.append(str(exp_copy.get('achievements') or ''))
                    normalized_experiences.append(exp_copy)

                ontology_linked = OntologyService.extract_and_link_spans("\n".join(corpus_parts))
                result['ontology_mapping'] = ontology_linked

                extracted_json = json.dumps(result, default=str)
                document_service.update_document_processing_status(db, document.id, "completed", extracted_data=extracted_json)

                # 1. Save Level-3 Skills & Ontology-linked tools with proper category & parent capability
                raw_skills = [str(s) for s in (result.get('skills') or []) if s]
                for l3 in ontology_linked.get('level3_skills', []):
                    if l3.get('name') and l3['name'] not in raw_skills:
                        raw_skills.append(l3['name'])
                profile_service.add_skills(
                    db, user_id, raw_skills,
                    source_doc_id=document.id,
                    category='technical'
                )

                # 2. Save Certifications into UserSkill with category='certification' (do NOT pollute UserEducation)
                certification_entries = result.get('certifications', [])
                for cert in certification_entries:
                    c_name = (cert.get('name') if isinstance(cert, dict) else str(cert or '')).strip()
                    if c_name:
                        profile_service.add_skill(db, user_id, c_name, category='certification', proficiency='expert')

                # 3. Save structured Experiences (with role scope + bulleted achievements + is_current)
                profile_service.add_experiences(db, user_id, normalized_experiences, source_doc_id=document.id)

                # 4. Save Academic Education ONLY
                education_entries = result.get('education', [])
                profile_service.add_educations(db, user_id, education_entries, source_doc_id=document.id)

                # 5. Update UserProfile (including 3-Pillar Executive Competency Matrix from Level-1 & Level-2 Ontology)
                personal_info = result.get('personal_info', {})
                profile_updates = {}

                if personal_info.get('summary'):
                    profile_updates['summary'] = personal_info['summary']
                if personal_info.get('desired_job_title'):
                    profile_updates['desired_job_title'] = personal_info['desired_job_title']
                if personal_info.get('phone'):
                    profile_updates['phone'] = personal_info['phone']
                if personal_info.get('location'):
                    profile_updates['location'] = personal_info['location']
                if personal_info.get('sector'):
                    profile_updates['sector'] = personal_info['sector']
                if personal_info.get('industry'):
                    profile_updates['industry'] = personal_info['industry']

                # Merge extracted + ontology-linked Level-2 capabilities into UserProfile.competency_matrix
                existing_prof = profile_service.get_user_profile(db, user_id)
                cur_matrix = []
                if existing_prof and existing_prof.competency_matrix:
                    try:
                        cur_matrix = json.loads(existing_prof.competency_matrix) if isinstance(existing_prof.competency_matrix, str) else existing_prof.competency_matrix
                    except Exception:
                        cur_matrix = []
                if not isinstance(cur_matrix, list) or not cur_matrix:
                    cur_matrix = [{"pillar": p["name"], "items": []} for p in LEVEL1_PILLARS]

                pillar_by_low = {p.get("pillar", "").lower(): p for p in cur_matrix if isinstance(p, dict)}
                seen_matrix_items = {
                    str(it).strip().lower()
                    for p in cur_matrix if isinstance(p, dict)
                    for it in (p.get("items") or [])
                }

                # Merge LLM-extracted competency_matrix
                for pm in (result.get('competency_matrix') or []):
                    if isinstance(pm, dict) and pm.get('pillar'):
                        p_obj = pillar_by_low.get(pm['pillar'].lower()) or cur_matrix[0]
                        for it in (pm.get('items') or []):
                            it_c = profile_service.sanitize_skill_name(str(it))
                            if it_c and it_c.lower() not in seen_matrix_items and len(p_obj.get('items', [])) < 7:
                                p_obj.setdefault('items', []).append(it_c)
                                seen_matrix_items.add(it_c.lower())

                # Merge Ontology Linker Level-2 matrix recommendations
                for p_name, rec_items in (ontology_linked.get('matrix_recommendations') or {}).items():
                    p_obj = pillar_by_low.get(p_name.lower())
                    if not p_obj:
                        p_obj = {"pillar": p_name, "items": []}
                        cur_matrix.append(p_obj)
                        pillar_by_low[p_name.lower()] = p_obj
                    for it in rec_items:
                        if it.lower() not in seen_matrix_items and len(p_obj.get('items', [])) < 7:
                            p_obj.setdefault('items', []).append(it)
                            seen_matrix_items.add(it.lower())

                if any(p.get('items') for p in cur_matrix if isinstance(p, dict)):
                    profile_updates['competency_matrix'] = cur_matrix

                # Update LinkedIn if found (check both LLM field and heuristic list)
                linkedin_url = personal_info.get('linkedin_url')
                if not linkedin_url:
                    heuristic_urls = result.get('linkedin_urls', [])
                    personal_urls = [url for url in heuristic_urls if '/in/' in url]
                    if personal_urls:
                        linkedin_url = personal_urls[0]

                if linkedin_url:
                    profile_updates['linkedin_url'] = linkedin_url

                if profile_updates:
                    profile_service.update_user_profile(db, user_id, profile_updates)

                # Classify and link all UserSkill rows for this user
                OntologyService.classify_and_link_user_skills(db, user_id, auto_promote_rollup=True)
                
                # Update User table for name
                if personal_info.get('name'):
                    from app.models.database import User
                    db.query(User).filter(User.id == user_id).update({'full_name': personal_info['name']})
                    db.commit()
            else:
                document_service.update_document_processing_status(db, document.id, "failed", result.get('error', 'Analysis failed'))
        else:
            document_service.update_document_processing_status(db, document.id, "failed", "File not found")
            
    except Exception as e:
        print(f"Error processing document {document_id}: {e}")
        try:
            document_service.update_document_processing_status(db, document_id, "failed", str(e))
        except:
            pass
    finally:
        db.close()

def _run_analysis_background(user_id: int):
    """Run document analysis in the background using parallel workers."""
    import concurrent.futures
    db = SessionLocal()
    try:
        documents = document_service.get_user_documents(db, user_id)
        pending_docs = [doc.id for doc in documents if not doc.is_processed]
        
        if not pending_docs:
            return
            
        # Process in parallel (limit to 4 concurrent tasks to avoid resource exhaustion)
        with concurrent.futures.ThreadPoolExecutor(max_workers=4) as executor:
            futures = [executor.submit(_process_single_document, doc_id, user_id) for doc_id in pending_docs]
            concurrent.futures.wait(futures)
            
    except Exception as e:
        print(f"Background analysis manager error: {e}")
    finally:
        db.close()


@app.post("/documents/analyze-uploaded")
async def analyze_uploaded_documents(
    background_tasks: BackgroundTasks,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """
    Queue analysis of all uploaded documents for the current user.
    """
    documents = document_service.get_user_documents(db, current_user.id)
    if not documents:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="No documents found for analysis"
        )
    
    # Run in background to prevent timeout
    background_tasks.add_task(_run_analysis_background, current_user.id)
    
    return {"message": "Background analysis started", "documents_queued": len(documents)}

# Dashboard endpoint
@app.get("/dashboard", response_model=UserDashboard)
async def get_dashboard(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """Get user dashboard with all data."""
    # Get user data
    profile = profile_service.get_user_profile(db, current_user.id)
    
    # Get documents
    documents = document_service.get_user_documents(db, current_user.id)
    
    # Fetch real data for dashboard
    from app.models.database import UserSkill, UserExperience, UserEducation
    skills = db.query(UserSkill).filter(UserSkill.user_id == current_user.id).all()
    experiences = db.query(UserExperience).filter(UserExperience.user_id == current_user.id).all()
    educations = db.query(UserEducation).filter(UserEducation.user_id == current_user.id).all()
    
    # Calculate stats
    doc_stats = document_service.get_document_stats(db, current_user.id)
    profile_completion = profile_service.calculate_profile_completion(db, current_user.id)
    
    # Get job matches count (simulated matching based on skills for now)
    # In a full implementation, this calls JobSearchAgent.search_jobs()
    job_match_count = len(skills) * 3 if skills else 0
    if job_match_count > 50: job_match_count = 42 # Cap for realism in mock
    
    stats = {
        "total_documents": doc_stats["total_documents"],
        "processed_documents": doc_stats["processed_documents"],
        "total_skills": len(skills),
        "total_experience": len(experiences),
        "job_matches": job_match_count,
        "profile_completion": profile_completion
    }
    
    return UserDashboard(
        user=current_user,
        profile=profile,
        documents=documents,
        skills=skills,
        experiences=experiences,
        educations=educations,
        stats=stats
    )

# LinkedIn endpoints
from app.services.linkedin_service import LinkedInService

linkedin_service = LinkedInService()

@app.post("/linkedin/extract/{document_id}", response_model=LinkedInExtractionResult)
async def extract_linkedin_from_document(
    document_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """Extract LinkedIn URLs from a specific document."""
    # First check if document belongs to user
    document = db.query(UserDocument).filter(
        UserDocument.id == document_id,
        UserDocument.user_id == current_user.id
    ).first()
    
    if not document:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Document not found or access denied"
        )
    
    result = linkedin_service.process_document_for_linkedin(db, document_id)
    
    if "error" in result:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=result["error"]
        )
    
    return result

@app.post("/linkedin/extract-all", response_model=dict)
async def extract_linkedin_from_all_documents(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """Extract LinkedIn URLs from all unprocessed documents for the current user."""
    result = linkedin_service.process_all_user_documents(db, current_user.id)
    return result

@app.get("/linkedin/profile/status", response_model=LinkedInStatus)
async def get_linkedin_profile_status(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """Get LinkedIn profile URL status for the current user."""
    status_data = linkedin_service.get_user_linkedin_status(db, current_user.id)
    return status_data

@app.put("/linkedin/update-url", response_model=dict)
async def update_linkedin_url(
    linkedin_data: LinkedInURLUpdate,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """Manually update LinkedIn URL for the current user."""
    result = linkedin_service.update_linkedin_url(db, current_user.id, linkedin_data.linkedin_url)
    
    if "error" in result:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=result["error"]
        )
    
    return result

@app.post("/linkedin/analyze", response_model=LinkedInAnalysisResult)
async def analyze_linkedin_profile(
    analysis_options: LinkedInAnalysisOptions = LinkedInAnalysisOptions(),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """Analyze LinkedIn profile and generate recommendations."""
    # Get user's LinkedIn URL
    profile = db.query(UserProfile).filter(UserProfile.user_id == current_user.id).first()
    
    if not profile or not profile.linkedin_url:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="No LinkedIn URL found. Please upload documents or add your LinkedIn URL manually."
        )
    
    # For now, return a placeholder response
    # In Phase 2B, this will integrate with the existing LinkedIn analysis tools
    return {
        "success": True,
        "linkedin_url": profile.linkedin_url,
        "analysis_type": analysis_options.analysis_type,
        "score": 75,
        "strengths": [
            "Strong industry experience",
            "Good network connections",
            "Complete profile sections"
        ],
        "weaknesses": [
            "Limited content activity",
            "Could use more keywords",
            "Profile photo could be more professional"
        ],
        "recommendations": [
            "Add more industry-specific keywords to your headline",
            "Share relevant articles weekly",
            "Connect with 5 industry leaders this week"
        ],
        "optimization_plan": "90-day optimization plan available",
        "generated_templates": [],
        "report_path": None,
        "error": None
    }

# Email verification endpoints
@app.post("/auth/send-verification-email")
async def send_verification_email(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """Send verification email to current user."""
    from app.services.real_email_service import create_verification_token, EmailService
    
    if current_user.is_verified:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Email already verified"
        )
    
    verification_token = create_verification_token(db, current_user.id)
    
    # Try to send real email
    email_service = EmailService()
    email_sent = email_service.send_verification_email(
        current_user.email, 
        current_user.full_name or current_user.email, 
        verification_token.token
    )
    
    if email_sent:
        return {"message": "Verification email sent", "email_sent": True}
    else:
        # Fallback to simulated email
        from app.services.email_service import send_verification_email as send_simulated_email
        send_simulated_email(current_user.email, current_user.full_name or current_user.email, verification_token.token)
        return {"message": "Verification email sent (simulated - check console)", "email_sent": False}

@app.get("/auth/verify-email")
async def verify_email(
    token: str,
    db: Session = Depends(get_db)
):
    """Verify email using token."""
    from app.services.real_email_service import verify_token, EmailService
    
    verification_token = verify_token(db, token)
    if not verification_token:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid or expired verification token"
        )
    
    # Mark user as verified
    user = db.query(User).filter(User.id == verification_token.user_id).first()
    if not user:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="User not found"
        )
    
    user.is_verified = True
    db.commit()
    
    # Send welcome email
    email_service = EmailService()
    email_sent = email_service.send_welcome_email(user.email, user.full_name or user.email)
    
    if not email_sent:
        # Fallback to simulated email
        from app.services.email_service import send_welcome_email as send_simulated_welcome
        send_simulated_welcome(user.email, user.full_name or user.email)
    
    return {"message": "Email verified successfully", "email_sent": email_sent}

@app.get("/auth/check-verification")
async def check_verification(
    current_user: User = Depends(get_current_user)
):
    """Check if current user's email is verified."""
    return {"is_verified": current_user.is_verified}

# Password reset endpoints
password_reset_service = PasswordResetService()
print("Password reset service initialized")

class PasswordResetRequest(BaseModel):
    email: EmailStr

class PasswordResetConfirm(BaseModel):
    token: str
    new_password: str = Field(..., min_length=8, max_length=100)

class ChangePasswordRequest(BaseModel):
    current_password: str
    new_password: str = Field(..., min_length=8, max_length=100)

@app.post("/auth/request-password-reset")
async def request_password_reset(
    reset_request: PasswordResetRequest,
    db: Session = Depends(get_db)
):
    """Request a password reset link."""
    success, message = password_reset_service.request_password_reset(db, reset_request.email)
    
    if not success:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=message
        )
    
    return {"message": message}

@app.post("/auth/reset-password")
async def reset_password(
    reset_data: PasswordResetConfirm,
    db: Session = Depends(get_db)
):
    """Reset password using a valid token."""
    success, message = password_reset_service.reset_password(db, reset_data.token, reset_data.new_password)
    
    if not success:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=message
        )
    
    return {"message": message}

@app.post("/auth/change-password")
async def change_password(
    password_data: ChangePasswordRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """Change password for authenticated user."""
    success, message = password_reset_service.change_password(
        db, current_user.id, password_data.current_password, password_data.new_password
    )
    
    if not success:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=message
        )
    
    return {"message": message}

@app.get("/auth/validate-reset-token/{token}")
async def validate_reset_token(
    token: str,
    db: Session = Depends(get_db)
):
    """Validate a password reset token."""
    valid, user, message = password_reset_service.validate_reset_token(db, token)
    
    if not valid:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=message
        )
    
    return {
        "valid": True,
        "email": user.email,
        "message": "Token is valid"
    }

# ═══════════════════════════════════════════════════════════════════════════
# ADMIN GOVERNANCE & CONTROL PANEL ENDPOINTS
# ═══════════════════════════════════════════════════════════════════════════

async def get_current_admin_user(
    current_user: User = Depends(get_current_user)
) -> User:
    """Ensure current authenticated user is an Admin."""
    if not current_user.is_admin:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Admin privileges required for this action."
        )
    return current_user


@app.get("/admin/users", response_model=List[UserResponse])
async def admin_get_users(
    admin_user: User = Depends(get_current_admin_user),
    db: Session = Depends(get_db)
):
    """List all registered users (Admin only)."""
    users = db.query(User).order_by(User.id.asc()).all()
    return users


@app.patch("/admin/users/{user_id}", response_model=UserResponse)
async def admin_update_user(
    user_id: int,
    payload: dict,
    admin_user: User = Depends(get_current_admin_user),
    db: Session = Depends(get_db)
):
    """Update user status, role (is_admin), or verification status (Admin only)."""
    target_user = db.query(User).filter(User.id == user_id).first()
    if not target_user:
        raise HTTPException(status_code=404, detail="User not found")
    
    if "is_admin" in payload:
        target_user.is_admin = bool(payload["is_admin"])
    if "is_active" in payload:
        target_user.is_active = bool(payload["is_active"])
    if "is_verified" in payload:
        target_user.is_verified = bool(payload["is_verified"])
    if "full_name" in payload and payload["full_name"]:
        target_user.full_name = str(payload["full_name"])
        
    db.commit()
    db.refresh(target_user)
    return target_user


@app.post("/admin/verify-email/{user_id}")
async def admin_verify_email(
    user_id: int,
    admin_user: User = Depends(get_current_admin_user),
    db: Session = Depends(get_db)
):
    """Admin endpoint to verify a user's email."""
    user = db.query(User).filter(User.id == user_id).first()
    if not user:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="User not found"
        )
    user.is_verified = True
    db.commit()
    return {"message": f"Email verified for user: {user.email}", "user_id": user.id, "email": user.email}


@app.post("/admin/reset-password/{user_id}")
async def admin_reset_password(
    user_id: int,
    new_password: str = Form(...),
    admin_user: User = Depends(get_current_admin_user),
    db: Session = Depends(get_db)
):
    """Admin endpoint to reset a user's password."""
    from app.services.auth import get_password_hash
    user = db.query(User).filter(User.id == user_id).first()
    if not user:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="User not found"
        )
    user.password_hash = get_password_hash(new_password)
    db.commit()
    return {"message": f"Password reset for user: {user.email}", "user_id": user.id, "email": user.email}


from app.models.database import SystemSetting

@app.get("/admin/settings")
async def admin_get_settings(
    admin_user: User = Depends(get_current_admin_user),
    db: Session = Depends(get_db)
):
    """Get global system configuration settings (Admin only)."""
    from app.services import llm_budget

    settings_rows = db.query(SystemSetting).all()
    settings_dict = {row.key: row.value for row in settings_rows}
    
    sync_freq = settings_dict.get("job_sources_sync_frequency", "monthly")
    last_sync = settings_dict.get("last_job_sources_sync_at", None)
    last_refresh = settings_dict.get("last_job_refresh_at", None)

    gemini_key = settings_dict.get("gemini_api_key", os.getenv("GEMINI_API_KEY", ""))
    deepseek_key = settings_dict.get("deepseek_api_key", os.getenv("DEEPSEEK_API_KEY", ""))

    def mask(k):
        if not k: return ""
        return k[:4] + "..." + k[-4:] if len(k) > 8 else "***"

    # No `default_llm_provider` and no Claude key: routing is fixed (DeepSeek
    # text, Gemini vision) so there is nothing here to choose, and surfacing a
    # key for a provider the app cannot call invites someone to configure it and
    # wonder why nothing happens.
    return {
        "llm_routing": {"text": "deepseek", "vision": "gemini"},
        "job_sources_sync_frequency": sync_freq,
        "last_job_sources_sync_at": last_sync,
        "last_job_refresh_at": last_refresh,
        "gemini_api_key_masked": mask(gemini_key),
        "deepseek_api_key_masked": mask(deepseek_key),
        "has_gemini_key": bool(gemini_key),
        "has_deepseek_key": bool(deepseek_key),
        "llm_usage": llm_budget.usage_today(db),
    }


@app.put("/admin/settings")
async def admin_update_settings(
    payload: dict,
    admin_user: User = Depends(get_current_admin_user),
    db: Session = Depends(get_db)
):
    """Update global system configuration settings (Admin only)."""
    # `default_llm_provider` and `claude_api_key` are deliberately absent:
    # routing is fixed, and a settable key for an uncallable provider is a trap.
    allowed_keys = [
        "job_sources_sync_frequency",
        "gemini_api_key", "deepseek_api_key",
        "last_job_sources_sync_at", "last_job_refresh_at"
    ]
    for key, val in payload.items():
        if key in allowed_keys and val is not None:
            setting = db.query(SystemSetting).filter(SystemSetting.key == key).first()
            if not setting:
                setting = SystemSetting(key=key, value=str(val))
                db.add(setting)
            else:
                setting.value = str(val)
                setting.updated_at = datetime.utcnow()
    db.commit()
    return {"status": "success", "message": "Global admin settings updated."}


@app.post("/admin/test-llm")
async def admin_test_llm(
    payload: dict,
    admin_user: User = Depends(get_current_admin_user),
):
    """
    Live connectivity test for one of the two supported providers (Admin only).

    Goes through `LLMBridge`, so the test call is metered and capped like any
    other. It previously built its own `genai.GenerativeModel('gemini-1.5-flash')`
    and called `generate_content("Ping")` directly — real, unmetered spend on a
    deprecated model, from a button an admin could hold down. It also offered a
    "claude" branch that only checked whether a key was present.
    """
    from agents.core.llm_bridge import LLMTier, build_bridge_from_settings
    from app.services.llm_budget import ALLOWED_PROVIDERS

    provider = (payload.get("provider") or "deepseek").strip().lower()
    if provider not in ALLOWED_PROVIDERS:
        return {
            "success": False,
            "error": (
                f"Unsupported provider {provider!r}. This app is configured for "
                f"exactly {list(ALLOWED_PROVIDERS)}: DeepSeek for text, Gemini "
                f"for vision."
            ),
        }

    bridge = build_bridge_from_settings()

    try:
        if provider == "deepseek":
            if not bridge.is_available():
                return {"success": False,
                        "error": "DEEPSEEK_API_KEY is not set in .env."}
            result = await bridge.text(
                'Reply with exactly this JSON and nothing else: {"ok": true}',
                LLMTier.MICRO,
            )
        else:
            if not bridge.vision_available():
                return {"success": False,
                        "error": "GEMINI_API_KEY is not set, or the SDK is missing."}
            # A 1x1 PNG is enough to prove the multimodal path end to end: key,
            # model, image transport and response parsing.
            import base64
            png = base64.b64decode(
                "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8"
                "z8DwHwAFAAH/q842iQAAAABJRU5ErkJggg=="
            )
            result = await bridge.multimodal(
                'Reply with exactly this JSON and nothing else: {"ok": true}',
                png, "image/png",
            )

        if result.get("llm_refused"):
            return {
                "success": False,
                "error": result.get("error", "Refused by the budget guard."),
                "refused_by_budget": True,
                "calls_today": result.get("calls_today"),
                "cap": result.get("cap"),
            }
        if result.get("error"):
            return {"success": False, "error": result["error"]}

        role = "text" if provider == "deepseek" else "vision"
        return {
            "success": True,
            "message": f"{provider} reachable and answering ({role}).",
            "response": str(result)[:200],
        }
    except Exception as e:
        return {"success": False, "error": f"{type(e).__name__}: {e}"}


@app.post("/admin/sources/sync-schedule")
async def admin_sync_sources_schedule(
    payload: dict,
    admin_user: User = Depends(get_current_admin_user),
    db: Session = Depends(get_db)
):
    """
    Record a *preferred* source-sync frequency (Admin only).

    IMPORTANT: this endpoint does not schedule anything, and never did. It writes
    a string into `system_settings` that no code reads — it looked like a feature
    and was a stub, which is why the app appeared to have a scheduler while job
    data quietly aged for 16 days.

    The real schedule is a Windows Scheduled Task running
    `scripts/weekly_capture.py`; install or inspect it with
    `scripts/register_weekly_capture.ps1`. The response says so explicitly rather
    than letting the caller assume otherwise.
    """
    frequency = payload.get("frequency", "monthly")
    trigger_now = payload.get("trigger_now", False)
    
    freq_setting = db.query(SystemSetting).filter(SystemSetting.key == "job_sources_sync_frequency").first()
    if not freq_setting:
        freq_setting = SystemSetting(key="job_sources_sync_frequency", value=frequency)
        db.add(freq_setting)
    else:
        freq_setting.value = frequency
    
    if trigger_now:
        now_str = datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S")
        sync_setting = db.query(SystemSetting).filter(SystemSetting.key == "last_job_sources_sync_at").first()
        if not sync_setting:
            sync_setting = SystemSetting(key="last_job_sources_sync_at", value=now_str)
            db.add(sync_setting)
        else:
            sync_setting.value = now_str
            
    db.commit()
    
    return {
        "status": "success",
        "frequency": frequency,
        "triggered_now": trigger_now,
        # Stated plainly: recording a preference is not scheduling a run. The
        # old message claimed a "background sync initiated" that never happened.
        "schedules_anything": False,
        "actual_scheduler": (
            "Windows Scheduled Task 'CareerRevolution-WeeklyCapture' running "
            "scripts/weekly_capture.py — manage with "
            "scripts/register_weekly_capture.ps1"
        ),
        "message": (
            f"Recorded a preferred frequency of {frequency}. NOTE: this is a "
            f"preference only and does not schedule a run. The weekly capture is "
            f"driven by a Windows Scheduled Task — see "
            f"scripts/register_weekly_capture.ps1."
        ),
    }


# ── LinkedIn Browser Endpoints ────────────────────────────────────────────────

from app.services.linkedin_browser import LinkedInBrowserService as _LIBrowser
_li_browser = _LIBrowser()
from app.services.isolated import run_isolated  # heavy work never on the server loop
from app.services.linkedin_browser import run_linkedin_isolated  # browser work never on the server loop

class LinkedInConnectRequest(BaseModel):
    email: Optional[str] = None
    password: Optional[str] = None

class LinkedInCookieImportRequest(BaseModel):
    li_at: str
    email: Optional[str] = None

class LinkedInSearchRequest(BaseModel):
    keyword: str = ""
    max_jobs: int = 50
    time_window: str = "r604800"  # "r86400" (Past 24h Fast-Lane) | "r604800" (Past 7 Days)

@app.post("/linkedin/verify-login", status_code=202)
async def linkedin_verify_login(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """
    Check the stored LinkedIn credentials now, in the background. Returns at once;
    the page polls GET /linkedin/status until `session_state` is no longer
    "checking" and shows the verdict inline — nobody watches a banner for minutes.
    """
    from app.models.database import LinkedInSession
    row = db.query(LinkedInSession).filter(LinkedInSession.user_id == current_user.id).first()
    if not row or not (row.linkedin_email_enc and row.linkedin_pw_enc):
        raise HTTPException(status_code=400, detail="Save your LinkedIn e-mail and password first.")
    # A check left "checking" by a restart is abandoned after 3 minutes, so it
    # can never block the next one.
    if row.session_state == "checking" and row.session_checked_at and             datetime.utcnow() - row.session_checked_at < timedelta(minutes=3):
        return {"checking": True, "already_running": True}
    _li_browser._record_session_state(db, current_user.id, "checking", "Checking the LinkedIn sign-in…")
    asyncio.get_event_loop().create_task(_fetch_linkedin_after_credentials_change(current_user.id))
    return {"checking": True}


@app.get("/linkedin/status")
async def linkedin_status(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Return current LinkedIn session status for this user."""
    return _li_browser.session_status(db, current_user.id)

@app.post("/linkedin/connect")
async def linkedin_connect(
    req: LinkedInConnectRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Save credentials (if provided) and immediately attempt login."""
    if req.email and req.password:
        _li_browser.save_credentials(db, current_user.id, req.email, req.password)
    else:
        from app.models.database import LinkedInSession
        session = db.query(LinkedInSession).filter(LinkedInSession.user_id == current_user.id).first()
        if not session or not session.linkedin_email_enc or not session.linkedin_pw_enc:
            raise HTTPException(status_code=400, detail="No credentials provided or stored. Please enter your LinkedIn email and password.")

    db.commit()
    uid = current_user.id
    success, message = await run_linkedin_isolated(lambda s: _li_browser.verify_login(s, uid))
    if not success:
        raise HTTPException(status_code=400, detail=message)
    return {"status": "connected", "message": message}

@app.post("/linkedin/import-cookie")
async def linkedin_import_cookie(
    req: LinkedInCookieImportRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Import a valid li_at cookie directly to connect LinkedIn session bypassing 2FA / CAPTCHA."""
    success, message = _li_browser.import_cookie_session(db, current_user.id, req.li_at, req.email or "")
    if not success:
        raise HTTPException(status_code=400, detail=message)
    return {"status": "connected", "message": message}

@app.post("/linkedin/disconnect")
async def linkedin_disconnect(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Clear the LinkedIn session."""
    _li_browser.disconnect(db, current_user.id)
    return {"status": "disconnected"}

@app.post("/linkedin/fetch-jobs")
async def linkedin_fetch_jobs(
    time_window: str = Query("r604800"),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Fetch 'Jobs for You' from LinkedIn using the stored session."""
    uid = current_user.id
    success, message, new_count = await run_linkedin_isolated(
        lambda s: _li_browser.fetch_jobs(s, uid, fetch_source="jobs_for_you", time_window=time_window))
    if not success:
        raise HTTPException(status_code=400, detail=message)
    return {"status": "ok", "message": message, "new_jobs": new_count}


@app.post("/linkedin/validate-liveness")
async def linkedin_validate_liveness(
    limit: int = Query(100, ge=1, le=500),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Sweep stored live LinkedIn jobs against LinkedIn Guest Job API and retire closed postings."""
    loop = asyncio.get_event_loop()
    res = await loop.run_in_executor(None, _li_browser.validate_linkedin_liveness, db, current_user.id, limit)
    return {"status": "ok", **res}


@app.post("/linkedin/search-jobs")
async def linkedin_search_jobs(
    req: LinkedInSearchRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Search LinkedIn jobs by keyword (or run liveness/fast-lane action) for Switzerland."""
    if req.keyword == "__validate_liveness__":
        loop = asyncio.get_event_loop()
        res = await loop.run_in_executor(None, _li_browser.validate_linkedin_liveness, db, current_user.id, req.max_jobs or 100)
        return {"status": "ok", **res}
    if req.keyword == "__fast_lane_24h__":
        uid = current_user.id
        success, message, new_count = await run_linkedin_isolated(
            lambda s: _li_browser.fetch_jobs(s, uid, fetch_source="jobs_for_you", time_window="r86400"))
        if not success:
            raise HTTPException(status_code=400, detail=message)
        return {"status": "ok", "message": message, "new_jobs": new_count}

    uid = current_user.id
    success, message, new_count = await run_linkedin_isolated(
        lambda s: _li_browser.fetch_jobs(s, uid, keyword=req.keyword, max_jobs=req.max_jobs,
                                         fetch_source="search", time_window=req.time_window or "r604800"))
    if not success:
        raise HTTPException(status_code=400, detail=message)
    return {"status": "ok", "message": message, "new_jobs": new_count}

@app.get("/linkedin/jobs")
async def linkedin_get_jobs(
    page: int = 1,
    size: int = 20,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Return paginated LinkedIn jobs for this user."""
    return _li_browser.get_jobs(db, current_user.id, page=page, size=size)

# --- NEW AGENT ENDPOINTS ---
def _derive_country(profile) -> str:
    """
    Resolve the operating country for a user profile.

    Delegates to the country resolver so that ingestion, scoring and search
    filtering all agree on the same canonical country string. This can only
    ever return a value from SUPPORTED_COUNTRIES — previously it fell back to
    the last comma-separated segment of the postal address, which wrote
    values like "4414 Füllinsdorf" into JobSource.country and silently
    excluded the entire source registry from every country-scoped query.
    """
    return resolve_country(profile)


def _resolve_request_country(explicit: Optional[str], profile) -> str:
    """
    Canonicalise a caller-supplied country, falling back to the profile.

    An unrecognised explicit value is never passed through to a query filter —
    it would match nothing and return a silently empty result set.
    """
    if explicit:
        canonical = normalize_country(explicit)
        if canonical:
            return canonical
        logger.warning(
            "Unrecognised country filter %r — falling back to profile-derived country",
            explicit,
        )
    return _derive_country(profile)


@app.post("/jobs/refresh")
async def refresh_jobs(
    country: Optional[str] = None,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Phase 1 — download all jobs from validated sources for a country."""
    if JobFinderAgent is None:
        raise HTTPException(status_code=503, detail="Job Finder Agent not available")

    profile = db.query(UserProfile).filter(UserProfile.user_id == current_user.id).first()
    country = _resolve_request_country(country, profile)

    agent = JobFinderAgent(db)
    res = await agent.ingest_jobs(country)
    
    # Store last refresh timestamp
    now_str = datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S")
    setting = db.query(SystemSetting).filter(SystemSetting.key == "last_job_refresh_at").first()
    if not setting:
        setting = SystemSetting(key="last_job_refresh_at", value=now_str)
        db.add(setting)
    else:
        setting.value = now_str
        setting.updated_at = datetime.utcnow()
    db.commit()
    
    if isinstance(res, dict):
        res["last_job_refresh_at"] = now_str
    return res


# ── Phase 2: User alignment ───────────────────────────────────────────────────
@app.post("/jobs/align")
async def align_jobs(
    deep_check: bool = False,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Phase 2 — score recent jobs against user profile, create JobMatch records, and align LinkedIn jobs."""
    if JobFinderAgent is None:
        raise HTTPException(status_code=503, detail="Job Finder Agent not available")

    agent = JobFinderAgent(db)
    res = await agent.align_jobs_to_user(current_user.id, deep_check=deep_check)
    try:
        _li_browser.align_jobs(db, current_user.id)
    except Exception as e:
        logger.debug(f"LinkedIn align_jobs hook in /jobs/align skipped: {e}")
    return res


@app.post("/jobs/score")
async def score_jobs(
    source_country: Optional[str] = None,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Target Scoring — re-score existing jobs (including LinkedIn tab jobs) against the user profile."""
    if JobFinderAgent is None:
        raise HTTPException(status_code=503, detail="Job Finder Agent not available")

    profile = db.query(UserProfile).filter(UserProfile.user_id == current_user.id).first()
    source_country = _resolve_request_country(source_country, profile)

    agent = JobFinderAgent(db)
    result = await agent.score_jobs_for_user(current_user.id, source_country=source_country)
    try:
        li_res = _li_browser.align_jobs(db, current_user.id)
        if isinstance(result, dict):
            result["linkedin_aligned"] = li_res
    except Exception as e:
        logger.debug(f"LinkedIn align_jobs hook in /jobs/score skipped: {e}")
    return result


@app.get("/tasks/{task_id}")
async def get_task(
    task_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Poll a background task's progress. Drives the UI progress bar."""
    from app.models.database import BackgroundTask
    from app.services.task_runner import serialize

    row = db.query(BackgroundTask).filter(BackgroundTask.id == task_id).first()
    if not row:
        raise HTTPException(status_code=404, detail="Task not found")
    if row.user_id and row.user_id != current_user.id and not current_user.is_admin:
        raise HTTPException(status_code=403, detail="Not your task")
    return serialize(row)


@app.get("/tasks")
async def list_tasks(
    limit: int = Query(10, ge=1, le=50),
    active_only: bool = False,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Recent background tasks for this user — lets the UI resume polling."""
    from app.models.database import BackgroundTask
    from app.services.task_runner import serialize

    q = db.query(BackgroundTask).filter(
        or_(BackgroundTask.user_id == current_user.id, BackgroundTask.user_id.is_(None))
    )
    if active_only:
        q = q.filter(BackgroundTask.status.in_(["pending", "running"]))
    rows = q.order_by(BackgroundTask.created_at.desc()).limit(limit).all()
    return {"tasks": [serialize(r) for r in rows]}


@app.post("/jobs/refresh-async")
async def refresh_jobs_async(
    country: Optional[str] = None,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """
    Start a crawl in the background and return a task id immediately.

    The synchronous /jobs/refresh remains for scripts, but a crawl over ~230
    sources routinely outlives browser and proxy timeouts — this is the path
    the UI should use.
    """
    if JobFinderAgent is None:
        raise HTTPException(status_code=503, detail="Job Finder Agent not available")

    from app.services.task_runner import create_task, find_active, launch
    from app.services.job_tasks import ingest_jobs_worker

    # Shared tables: one run at a time across all users.
    existing = find_active(db, None, "ingest_jobs")
    if existing:
        # Two concurrent crawls would double-write the shared job pool.
        return {"task_id": existing.id, "status": existing.status,
                "message": "A crawl is already running.", "already_running": True}

    profile = db.query(UserProfile).filter(UserProfile.user_id == current_user.id).first()
    resolved = _resolve_request_country(country, profile)

    task = create_task(db, current_user.id, "ingest_jobs",
                       f"Queued crawl for {resolved}")
    uid = current_user.id
    launch(task.id, lambda h, s: ingest_jobs_worker(h, s, resolved, uid))
    return {"task_id": task.id, "status": "pending", "country": resolved}


@app.post("/jobs/enrich")
async def enrich_jobs(
    limit: int = Query(150, ge=1, le=500),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """
    Fetch real posting text for jobs that have none, then re-score from it.

    Most scraped rows store only a title, which starves the ranking signals —
    this is what turns alignment percentages into something meaningful.
    """
    from app.services.task_runner import create_task, find_active, launch
    from app.services.job_tasks import enrich_jobs_worker

    # Shared tables: one run at a time across all users.
    existing = find_active(db, None, "enrich_jobs")
    if existing:
        return {"task_id": existing.id, "status": existing.status,
                "message": "Enrichment already running.", "already_running": True}

    task = create_task(db, current_user.id, "enrich_jobs", "Queued enrichment")
    uid = current_user.id
    launch(task.id, lambda h, s: enrich_jobs_worker(h, s, uid, limit))
    return {"task_id": task.id, "status": "pending"}


@app.post("/jobs/validate-liveness-async")
async def validate_liveness_async(
    scope: str = "matched",
    limit: int = Query(500, ge=1, le=2000),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Background liveness sweep — see /jobs/validate-liveness for the sync form."""
    from app.services.task_runner import create_task, find_active, launch
    from app.services.job_tasks import liveness_sweep_worker

    # Shared tables: one run at a time across all users.
    existing = find_active(db, None, "liveness_sweep")
    if existing:
        return {"task_id": existing.id, "status": existing.status,
                "message": "A sweep is already running.", "already_running": True}

    task = create_task(db, current_user.id, "liveness_sweep", "Queued sweep")
    uid = current_user.id
    launch(task.id, lambda h, s: liveness_sweep_worker(h, s, uid, scope, limit))
    return {"task_id": task.id, "status": "pending"}


@app.post("/jobs/validate-liveness")
async def validate_job_liveness(
    scope: str = "matched",
    limit: int = Query(200, ge=1, le=2000),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """
    Re-validate that stored jobs are still accepting applications.

    scope="matched" (default) — only this user's eligible matches, best-scoring
    first. This is the cost-efficient sweep: it validates the handful of jobs
    the user might actually act on rather than the whole catalogue.
    scope="all" — every live job, oldest check first.
    """
    from app.services.job_liveness import JobLivenessService, ALIVE, UNKNOWN

    q = db.query(JobOpportunity).filter(JobOpportunity.is_live == True)

    if scope == "matched":
        q = (
            q.join(JobMatch, JobMatch.job_opportunity_id == JobOpportunity.id)
             .filter(
                 JobMatch.user_id == current_user.id,
                 or_(JobMatch.is_eligible == True, JobMatch.is_eligible.is_(None)),
             )
             .order_by(JobMatch.alignment_score.desc())
        )
    else:
        q = q.order_by(JobOpportunity.liveness_checked_at.asc().nullsfirst())

    jobs = q.limit(limit).all()
    if not jobs:
        return {"status": "completed", "checked": 0, "retired": 0, "scope": scope}

    svc = JobLivenessService()
    verdicts = await svc.check_many([j.application_url for j in jobs], max_concurrent=10)

    retired = 0
    counts = {"alive": 0, "dead": 0, "unknown": 0, "not_a_posting": 0}
    for job, verdict in zip(jobs, verdicts):
        counts[verdict.status] = counts.get(verdict.status, 0) + 1
        if svc.apply_verdict(db, job, verdict):
            retired += 1

    # Also vet stored LinkedIn jobs so both tabs stay synchronized
    li_res = {"checked": 0, "retired": 0}
    try:
        loop = asyncio.get_event_loop()
        li_res = await loop.run_in_executor(None, _li_browser.validate_linkedin_liveness, db, current_user.id, 100)
        retired += li_res.get("retired", 0)
    except Exception as e:
        logger.debug(f"LinkedIn liveness hook in /jobs/validate-liveness skipped: {e}")

    logger.info(
        f"Liveness sweep (scope={scope}) — checked={len(jobs)} "
        f"retired={retired} breakdown={counts} linkedin={li_res}"
    )
    return {
        "status": "completed",
        "scope": scope,
        "checked": len(jobs) + li_res.get("checked", 0),
        "retired": retired,
        "breakdown": counts,
        "linkedin": li_res,
    }


@app.get("/jobs/{job_id}/detail")
async def get_job_detail(
    job_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """
    Everything we hold about one job, and everything we failed to extract.

    An inspection surface, not a product view. Capture quality was previously
    only observable by querying the database: the catalogue could look healthy
    at 95% description coverage while `job_type`, `work_mode`, `salary_range`
    and `skills_required` were almost entirely empty, because nothing surfaced
    the difference between "captured" and "understood".

    Deliberately shows the MISSING fields as prominently as the present ones,
    with the reason where we know it.
    """
    from app.services import source_qualification as sq

    job = db.query(JobOpportunity).filter(JobOpportunity.id == job_id).first()
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")

    source = db.query(JobSource).filter(JobSource.id == job.source_id).first()
    match = (db.query(JobMatch)
               .filter(JobMatch.job_opportunity_id == job_id,
                       JobMatch.user_id == current_user.id)
               .first())

    desc = job.description or ""

    # Score breakdown, so the number is inspectable next to the data it came
    # from rather than in a separate place.
    breakdown = None
    if JobFinderAgent is not None:
        try:
            profile = db.query(UserProfile).filter(
                UserProfile.user_id == current_user.id).first()
            if profile:
                agent = JobFinderAgent(db)
                breakdown = agent.explain_alignment_score(
                    job.title, desc, profile)
        except Exception as e:
            logger.debug(f"Score breakdown unavailable for job {job_id}: {e}")

    def _age(dt):
        return (datetime.utcnow() - dt).days if dt else None

    captured = {
        "title": job.title,
        "company": job.company,
        "location": job.location,
        "application_url": job.application_url,
        "description_chars": len(desc),
        "description_html": "<" in desc and ">" in desc,
        "description": desc,
    }

    # How each refined field came to hold its value. A value we assumed must
    # never be presented like one the employer stated — that difference is the
    # whole reason Stage 1c is allowed to fill blanks at all.
    try:
        provenance = json.loads(job.field_provenance) if job.field_provenance else {}
    except (ValueError, TypeError):
        provenance = {}

    # What we tried to derive from the description and did not get. Each carries
    # WHY, so an empty field is diagnosable rather than merely blank (§0.2).
    derived = {
        "job_type": {
            "value": job.job_type,
            "how": provenance.get("job_type"),
            "why_missing": None if job.job_type else
                "No explicit permanent/contract wording found in the posting.",
        },
        "employment_type": {
            "value": job.employment_type,
            "how": provenance.get("employment_type"),
            "why_missing": None if job.employment_type else
                "No workload (Pensum) or full/part-time wording in the posting.",
        },
        "workload_pct": {
            "value": job.workload_pct,
            "how": provenance.get("workload_pct"),
            "why_missing": None if job.workload_pct else
                "No percentage workload stated. Common outside Switzerland.",
        },
        "city": {
            "value": job.city,
            "how": provenance.get("city"),
            "why_missing": None if job.city else
                "No known city named in the posting. `location` above is the "
                "crawl country, which is a fallback and not an observation.",
        },
        "work_mode": {
            "value": job.work_mode,
            "how": provenance.get("work_mode"),
            "why_missing": None if job.work_mode else
                "No remote/hybrid/on-site wording found in the posting.",
        },
        "experience_level": {
            "value": job.experience_level,
            "how": provenance.get("experience_level"),
            "why_missing": None if job.experience_level else
                "Not stated in the title, and the body gives no years-of-"
                "experience requirement or salary band to infer it from. "
                "63% of postings carry no seniority evidence at all.",
        },
        "decision_keywords": {
            "value": ", ".join(json.loads(job.decision_keywords)[:12])
                     if job.decision_keywords else None,
            "how": provenance.get("keywords"),
            "why_missing": None if job.decision_keywords else
                "Too little body text to find terms that distinguish this "
                "posting from the rest of the catalogue.",
        },
        "salary_range": {
            "value": job.salary_range,
            "why_missing": None if job.salary_range else
                "This posting states no pay. Most Swiss postings do not — a "
                "figure is recorded only with an explicit currency and a "
                "salary word beside it, because a wrong salary hides jobs.",
        },
        "skills_required": {
            "value": job.skills_required,
            "why_missing": None if job.skills_required else
                "Deliberately not extracted yet: deciding which skills a "
                "description evidences is a semantic judgement, and a "
                "hand-written keyword list would be wrong in the same way "
                "the current matching is. Scoring reads the raw description.",
        },
        "structured_intelligence": {
            "value": job.structured_intelligence,
            "why_missing": None if job.structured_intelligence else
                "Only produced when an application is prepared for this job.",
        },
    }

    freshness = {
        "posted_at": job.posted_at.isoformat() if job.posted_at else None,
        "date_confidence": job.date_confidence,
        "date_note": ("The employer published this date."
                      if job.date_confidence == "exact" else
                      "The source did not publish a date; age is estimated from "
                      "when we first saw it, which can look younger than reality."),
        "first_seen_at": job.first_seen_at.isoformat() if job.first_seen_at else None,
        "last_seen_at": job.last_seen_at.isoformat() if job.last_seen_at else None,
        "age_days": _age(job.posted_at or job.first_seen_at),
        "captured_at": job.enriched_at.isoformat() if job.enriched_at else None,
    }

    liveness = {
        "is_live": job.is_live,
        "closed_reason": job.closed_reason,
        "closed_at": job.closed_at.isoformat() if job.closed_at else None,
        "liveness_checked_at": job.liveness_checked_at.isoformat()
                               if job.liveness_checked_at else None,
        "liveness_failures": job.liveness_failures,
        "absence_strikes": job.absence_strikes,
        "validation_notes": job.validation_notes,
    }

    matching = None
    if match:
        matching = {
            "alignment_score": match.alignment_score,
            "is_eligible": match.is_eligible,
            "eligibility_reason": match.eligibility_reason,
            "above_floor": (match.alignment_score is not None
                            and match.alignment_score >= ALIGNMENT_SCORE_FLOOR),
            "floor": ALIGNMENT_SCORE_FLOOR,
            "breakdown": breakdown,
        }

    # An assumption is not a filled field. Counting it as one would report a
    # catalogue as well-extracted precisely where it is guessing, which is the
    # opposite of what this view exists to show.
    filled = sum(1 for v in derived.values()
                 if v["value"] and v.get("how") != REFINE_ASSUMED)
    assumed = sum(1 for v in derived.values() if v.get("how") == REFINE_ASSUMED)
    return {
        "id": job.id,
        "captured": captured,
        "derived": derived,
        "derived_filled": filled,
        "derived_assumed": assumed,
        "derived_total": len(derived),
        "freshness": freshness,
        "liveness": liveness,
        "matching": matching,
        "source": {
            "id": source.id if source else None,
            "name": source.name if source else None,
            "url": source.url if source else None,
            "country": source.country if source else None,
            "maturity_level": source.maturity_level if source else None,
            "diagnosis": source.diagnosis if source else None,
        } if source else None,
    }


@app.get("/profile/mapped")
async def get_mapped_profile(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """
    How the user's documents and edits became the profile that drives matching.

    Two views of the same person, deliberately side by side:

      `master`     what the document writer may draw on
      `governance` the keywords matching actually uses

    They are derived from the same rows but by different code, and the second is
    much narrower — `tier3` takes only the first 10 skills of 44. Showing them
    together is the point: a field the user filled in that does not appear in
    `governance` is a field that has no effect on which jobs they see.
    """
    from app.services.profile_context import build_master_context, profile_coverage

    master = build_master_context(db, current_user.id)
    coverage = profile_coverage(db, current_user.id)

    governance = {}
    if JobFinderAgent is not None:
        try:
            governance = JobFinderAgent(db)._get_governance(current_user.id)
        except Exception as e:
            logger.debug(f"Governance unavailable for user {current_user.id}: {e}")

    profile = db.query(UserProfile).filter(
        UserProfile.user_id == current_user.id).first()
    docs = db.query(UserDocument).filter(
        UserDocument.user_id == current_user.id).all()

    # Where each part of the profile came from, so the user can tell what the
    # app inferred from a CV apart from what they typed.
    from app.models.database import UserSkill
    skills = db.query(UserSkill).filter(UserSkill.user_id == current_user.id).all()
    from_docs = sum(1 for s in skills if s.source_document_id)

    gaps = []
    if not (profile and profile.desired_job_title):
        gaps.append("No target job title — title matching cannot work without it.")
    if not (profile and profile.desired_location):
        gaps.append("No target location — location scoring falls back to your "
                    "home address, which matches nothing.")
    if not master["strengths"]:
        gaps.append("No soft skills recorded, so generated documents are told "
                    "you have none.")
    if not master["education"]:
        gaps.append("No education recorded — degrees cannot be cited.")
    if coverage["skills_in_db"] and coverage["skills"] < 5:
        gaps.append("Very few technical skills — skill matching will be weak.")

    return {
        "master": master,
        "coverage": coverage,
        "governance": {
            "tier1_titles": governance.get("tier1_keywords", []),
            "tier2_domains": governance.get("tier2_keywords", []),
            "tier3_skills": governance.get("tier3_keywords", []),
            "exclusions": governance.get("exclusion_keywords", []),
            "note": ("These are the terms matching uses across Tier 1 (titles), "
                     "Tier 2 (domains), and Tier 3 (all non-language skills in your profile)."),

        },
        "preferences": {
            "desired_job_title": profile.desired_job_title if profile else None,
            "desired_location": profile.desired_location if profile else None,
            "desired_industry": profile.desired_industry if profile else None,
            "experience_level": profile.experience_level if profile else None,
            "job_types": profile.job_types if profile else None,
            "work_modes": profile.work_modes if profile else None,
            "home_location": profile.location if profile else None,
        },
        "provenance": {
            "documents_uploaded": len(docs),
            "documents_processed": sum(1 for d in docs
                                       if d.processing_status == "completed"),
            "skills_from_documents": from_docs,
            "skills_entered_manually": len(skills) - from_docs,
        },
        "gaps": gaps,
    }


@app.get("/jobs/sources/countries")
async def get_supported_countries(
    current_user: User = Depends(get_current_user)
):
    """
    Return the list of countries supported for job source sync.
    The frontend uses this to populate the country dropdown shown to admins
    before triggering Sync & Refine Sources.
    """
    # Derived from the country resolver so the dropdown can never offer a
    # country that ingestion and search filtering do not recognise.
    name_to_code = {}
    for code, name in ISO_CODES.items():
        name_to_code.setdefault(name, code)

    countries = [
        {"code": name_to_code.get(name, ""), "name": name}
        for name in SUPPORTED_COUNTRIES
    ]
    return {"countries": countries}


@app.get("/jobs/sources/proposals")
async def list_source_proposals(
    country: Optional[str] = None,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """
    URL repairs awaiting a decision.

    Rediscovery proposes, an operator disposes. Nothing here has been applied:
    each row still has its original `current_url`, and `proposed_url` is a
    candidate found by walking the site's navigation.

    Sorted by confidence so the obvious repairs can be accepted quickly and
    attention goes to the doubtful ones — a real sweep produced 13 high, 5
    medium and 6 low, and one low-confidence proposal was plainly wrong.
    """
    from app.services import source_rediscovery as sr

    profile = db.query(UserProfile).filter(UserProfile.user_id == current_user.id).first()
    resolved = _resolve_request_country(country, profile) if country else None
    proposals = sr.pending_proposals(db, resolved)

    order = {"high": 0, "medium": 1, "low": 2, "unknown": 3}
    proposals.sort(key=lambda p: order.get(p.get("confidence", "unknown"), 9))

    return {
        "proposals": proposals,
        "count": len(proposals),
        "by_confidence": {
            tier: sum(1 for p in proposals if p.get("confidence") == tier)
            for tier in ("high", "medium", "low")
        },
        "note": ("Nothing has been changed. Accepting applies the URL and resets "
                 "the source to 'new' — only a later validation run, on evidence "
                 "of actual yield, can mark it qualified again."),
    }


class SourceRoleUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    # 'employer' | 'consolidator' sets an operator override; 'auto' hands the
    # source back to the classifier.
    role: str


@app.put("/jobs/sources/{source_id}/role")
async def set_source_role(
    source_id: int,
    body: SourceRoleUpdate,
    db: Session = Depends(get_db),
    admin_user: User = Depends(get_current_admin_user),
):
    """Override a source's employer/consolidator role (Admin only — the
    registry is shared by every user). The classifier will not overwrite an
    operator decision; `role="auto"` returns the source to it."""
    from app.services.consolidator_resolver import SOURCE_ROLES
    from app.models.database import apply_source_role
    source = db.query(JobSource).filter(JobSource.id == source_id).first()
    if not source:
        raise HTTPException(status_code=404, detail="Source not found")
    if body.role == "auto":
        source.source_role_set_by = "auto"
        apply_source_role(source)
    elif body.role in SOURCE_ROLES:
        source.source_role = body.role
        source.source_role_set_by = "operator"
        source.source_role_reason = f"set by operator {admin_user.email}"[:300]
    else:
        raise HTTPException(
            status_code=400,
            detail=f"Unknown role {body.role!r}; use one of {list(SOURCE_ROLES) + ['auto']}.",
        )
    db.commit()
    return {"id": source.id, "source_role": source.source_role,
            "source_role_reason": source.source_role_reason,
            "source_role_set_by": source.source_role_set_by}


@app.post("/jobs/sources/{source_id}/proposal/accept")
async def accept_source_proposal(
    source_id: int,
    db: Session = Depends(get_db),
    admin_user: User = Depends(get_current_admin_user),
):
    """
    Apply a proposed URL repair (Admin only).

    Admin-guarded because `JobSource` has no `user_id` — it is shared by every
    user of the instance, so one person's edit changes everyone's crawl (§0.4).
    """
    from app.services import source_rediscovery as sr

    source = db.query(JobSource).filter(JobSource.id == source_id).first()
    if not source:
        raise HTTPException(status_code=404, detail="Source not found")

    out = sr.accept_proposal(db, source)
    if not out["ok"]:
        raise HTTPException(status_code=400, detail=out.get("reason", "Cannot accept"))
    db.commit()
    return out


@app.post("/jobs/sources/{source_id}/proposal/reject")
async def reject_source_proposal(
    source_id: int,
    db: Session = Depends(get_db),
    admin_user: User = Depends(get_current_admin_user),
):
    """Discard a proposed URL without touching the source (Admin only)."""
    from app.services import source_rediscovery as sr

    source = db.query(JobSource).filter(JobSource.id == source_id).first()
    if not source:
        raise HTTPException(status_code=404, detail="Source not found")

    out = sr.reject_proposal(db, source)
    db.commit()
    return out


@app.post("/jobs/sources/rediscover")
async def rediscover_sources(
    country: Optional[str] = None,
    limit: int = 60,
    db: Session = Depends(get_db),
    admin_user: User = Depends(get_current_admin_user),
):
    """
    Walk dead sources looking for where their listings moved (Admin only).

    Scoped to `http_404` and `http_error` diagnoses — the failures a URL repair
    can plausibly fix. A `blocked` source needs different headers, not a new
    address, and proposing one would be noise.

    Runs in the background: 40+ sources at up to 10 probes each exceeds any
    sensible request timeout.
    """
    from app.services.task_runner import create_task, find_active, launch
    from app.services import source_rediscovery as sr

    if find_active(db, None, "rediscover_sources"):
        raise HTTPException(status_code=409,
                            detail="A rediscovery run is already in progress")

    profile = db.query(UserProfile).filter(UserProfile.user_id == admin_user.id).first()
    resolved = _resolve_request_country(country, profile) if country else None

    task = create_task(db, admin_user.id, "rediscover_sources",
                       message="Looking for relocated job listings…")
    launch(task.id, lambda handle, session: sr.rediscover_dead_sources(
        session, country=resolved, limit=limit, task=handle))
    return {"task_id": task.id, "status": "started", "country": resolved}


@app.get("/jobs/sources/health")
async def get_source_registry_health(
    country: Optional[str] = None,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """
    Honest registry health: how many sources actually produce jobs, and why the
    rest do not.

    This number previously required writing SQL to discover. `maturity_level`
    said 229 of 231 sources were "qualified" while 29% had produced anything,
    because the label was set by whether a page LOOKED like a job board.

    `country` is matched against the registry, never a hardcoded list, so the
    same endpoint serves any market.
    """
    from app.services import source_qualification as sq

    profile = db.query(UserProfile).filter(UserProfile.user_id == current_user.id).first()
    resolved = _resolve_request_country(country, profile) if country else None
    health = sq.registry_health(db, resolved)

    # What to do about each failure mode, so the tab is actionable rather than
    # merely accurate.
    health["remedies"] = {
        sq.DIAG_NOT_FOUND: "The URL no longer exists — the site is usually fine. Needs a corrected URL.",
        sq.DIAG_BLOCKED: "The site refused us. Needs different request headers or a browser fetch.",
        sq.DIAG_UNREACHABLE: "Could not connect. Often transient — confirmed only after repeated failures.",
        sq.DIAG_HTTP_ERROR: "The site returned an error. Usually transient; retry next cycle.",
        sq.DIAG_NO_YIELD: "Reachable but produced no jobs. Either genuinely empty, or we cannot read its listings.",
        sq.DIAG_NEVER_CRAWLED: "Registered recently; not yet given a fair chance.",
        sq.DIAG_DUPLICATE: "A second row for a site another row already reads; its postings are credited there. Deactivate it unless it lists something distinct.",
        sq.DIAG_OK: "Producing jobs.",
    }
    return health


@app.get("/jobs/sources/sync-status")
async def get_job_sources_sync_status(
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """Return the last job sources sync timestamp for the UI badge."""
    setting = db.query(SystemSetting).filter(SystemSetting.key == "last_job_sources_sync_at").first()
    last_sync = setting.value if setting and setting.value else None
    
    if not last_sync:
        newest = db.query(JobSource.last_checked).order_by(JobSource.last_checked.desc()).first()
        if newest and newest[0]:
            last_sync = newest[0].isoformat()
            
    return {
        "last_job_sources_sync_at": last_sync or datetime.utcnow().isoformat()
    }


@app.post("/jobs/sources/run")
async def refresh_sources(
    country: str,
    force: bool = False,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_admin_user)
):
    """
    Trigger the Job Sourcing Agent to discover and vet job sources for the given country.

    `country` is required — select from /jobs/sources/countries before calling this.
    The country must be the full country name (e.g. 'Switzerland'), not a code.
    """
    if not country or not country.strip():
        raise HTTPException(status_code=400, detail="country is required. Fetch /jobs/sources/countries for the list.")
    if JobSourcingAgent is None:
        raise HTTPException(status_code=503, detail="Job Sourcing Agent not available")

    # Write-side guard: JobSource.country is the join key for every
    # country-scoped query, so only canonical values may ever be persisted.
    canonical = normalize_country(country)
    if not canonical:
        raise HTTPException(
            status_code=400,
            detail=(
                f"Unsupported country {country!r}. "
                f"Fetch /jobs/sources/countries for the supported list."
            ),
        )

    agent = JobSourcingAgent(db)
    result = await agent.run_sourcing_pipeline(current_user.id, country=canonical, force_update=force)
    
    # Record sync timestamp
    now_iso = datetime.utcnow().isoformat()
    setting = db.query(SystemSetting).filter(SystemSetting.key == "last_job_sources_sync_at").first()
    if setting:
        setting.value = now_iso
    else:
        db.add(SystemSetting(key="last_job_sources_sync_at", value=now_iso))
    db.commit()

    return result

@app.post("/jobs/sources/vet")
async def vet_job_sources(
    current_user: User = Depends(get_current_admin_user),
    db: Session = Depends(get_db)
):
    """
    Refine existing job sources to find exact career pages.
    """
    if JobSourcingAgent is None:
        raise HTTPException(status_code=503, detail="Job Sourcing Agent not available")
    
    agent = JobSourcingAgent(db)
    result = await agent.vet_all_sources()
    return result

@app.get("/jobs/sources", response_model=List[JobSourceResponse])
async def get_job_sources(
    country: Optional[str] = None,
    role: Optional[str] = None,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """List job sources, optionally filtered by country and source role
    (`employer`, `consolidator`, or `unclassified`)."""
    try:
        query = db.query(JobSource)
        if country:
            query = query.filter(JobSource.country == country)
        if role:
            from app.services.consolidator_resolver import SOURCE_ROLES
            if role == "unclassified":
                query = query.filter(JobSource.source_role.is_(None))
            elif role in SOURCE_ROLES:
                query = query.filter(JobSource.source_role == role)
            else:
                raise HTTPException(
                    status_code=400,
                    detail=f"Unknown role {role!r}; use one of {list(SOURCE_ROLES) + ['unclassified']}.",
                )
        sources = query.order_by(JobSource.quality_score.desc()).all()
        logger.info(f"Returning {len(sources)} sources (country={country}) for user {current_user.id}")
        return sources
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error in get_job_sources: {e}")
        raise HTTPException(status_code=500, detail=str(e))

@app.post("/jobs/sources", response_model=JobSourceResponse)
async def create_job_source(
    source_data: JobSourceCreate,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """Create a new job source."""
    # Check if URL already exists
    existing = db.query(JobSource).filter(JobSource.url == source_data.url).first()
    if existing:
        # Update existing
        existing.name = source_data.name
        existing.source_type = source_data.source_type
        existing.description = source_data.description
        existing.is_active = source_data.is_active
        if source_data.tags:
            existing.tags = json.dumps(source_data.tags)
    else:
        # Create new
        new_source = JobSource(
            name=source_data.name,
            url=source_data.url,
            source_type=source_data.source_type,
            description=source_data.description,
            is_active=source_data.is_active,
            tags=json.dumps(source_data.tags) if source_data.tags else None
        )
        db.add(new_source)
        existing = new_source
    
    db.commit()
    db.refresh(existing)
    return existing

@app.delete("/jobs/sources/{source_id}")
async def delete_job_source(
    source_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_admin_user)
):
    """Delete a job source."""
    source = db.query(JobSource).filter(JobSource.id == source_id).first()
    if not source:
        raise HTTPException(status_code=404, detail="Source not found")
    
    db.delete(source)
    db.commit()
    return {"message": "Source deleted successfully"}

@app.patch("/jobs/sources/{source_id}/toggle")
async def toggle_job_source(
    source_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_admin_user)
):
    """Toggle the is_active status of a job source."""
    source = db.query(JobSource).filter(JobSource.id == source_id).first()
    if not source:
        raise HTTPException(status_code=404, detail="Source not found")
    
    source.is_active = not source.is_active
    db.commit()
    db.refresh(source)
    return source

@app.get("/jobs/search")
async def search_jobs(
    page: int = Query(1, ge=1),
    size: int = Query(20, ge=1, le=100),
    filter_type: str = "all",
    location_filter: Optional[str] = None,
    q: Optional[str] = None,
    job_types: Optional[List[str]] = Query(None),
    work_modes: Optional[List[str]] = Query(None),
    experience_level: Optional[str] = None,
    days_old: int = 0,
    source_country: Optional[str] = Query(None),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """
    Query persisted jobs — pure read, no ingestion.
    Use POST /jobs/refresh then POST /jobs/align to populate data.
    """
    # Canonicalise the country filter — an unrecognised value would join
    # against nothing and render an empty page with no explanation.
    profile = db.query(UserProfile).filter(UserProfile.user_id == current_user.id).first()
    source_country = _resolve_request_country(source_country, profile)

    # Base query: Join with JobMatch to get user-specific scores
    if filter_type == "recommended":
        # "My Matches" = Stage 2 eligible AND above the Stage 3 relevance
        # floor, ordered by rank. Eligibility and alignment are separate
        # dimensions: a job we could not classify is eligible with a modest
        # score, not excluded outright.
        #
        # is_eligible IS NULL covers rows written before the column existed.
        #
        # `alignment_score IS NOT NULL` is stated explicitly rather than relying
        # on `NULL >= floor` evaluating to NULL. The behaviour is the same, but a
        # reader should not have to know SQL's three-valued logic to see that
        # unscored rows are excluded on purpose — and if the floor ever becomes
        # 0, the incidental version would start admitting them.
        query = db.query(JobOpportunity, JobMatch.alignment_score.label('match_score'), JobMatch.is_verified.label('match_verified')).join(
            JobMatch,
            JobMatch.job_opportunity_id == JobOpportunity.id
        ).filter(
            JobOpportunity.is_live == True,
            func.length(JobOpportunity.description) >= MIN_DESCRIPTION_CHARS,
            JobMatch.user_id == current_user.id,
            or_(JobMatch.is_eligible == True, JobMatch.is_eligible.is_(None)),
            JobMatch.alignment_score.isnot(None),
            JobMatch.alignment_score >= ALIGNMENT_SCORE_FLOOR,
        ).order_by(JobMatch.alignment_score.desc())
    else:
        query = db.query(JobOpportunity, JobMatch.alignment_score.label('match_score'), JobMatch.is_verified.label('match_verified')).outerjoin(
            JobMatch,
            and_(JobMatch.job_opportunity_id == JobOpportunity.id, JobMatch.user_id == current_user.id)
        ).filter(
            JobOpportunity.is_live == True,
            # A job without its full text is held back until capture completes
            # it (job_store); it is not a job the user can judge or apply to.
            func.length(JobOpportunity.description) >= MIN_DESCRIPTION_CHARS,
        )
        
    # Apply Source-Level Country Filter (Scalability Fix)
    if source_country:
        query = query.join(JobSource, JobOpportunity.source_id == JobSource.id).filter(JobSource.country == source_country)
        
    if filter_type == "recommended":
        # Fresh first, then fit. Age never closes a job (job_retention) — it
        # ranks one: jobs published (or first seen) within FRESH_JOB_DAYS come
        # before older open jobs, which stay listed further down. Within each
        # band the best fit leads.
        fresh = case((_effective_posted_at() >= _fresh_cutoff(), 1), else_=0)
        query = query.order_by(None).order_by(
            fresh.desc(), JobMatch.alignment_score.desc(), _effective_posted_at().desc())
    else:
        # Newest first by best-known publication date, so Market Discovery and
        # the recency filter agree about what "new" means.
        query = query.order_by(_effective_posted_at().desc())
    
    # Exclude obvious junk titles from existing database records
    junk_titles = ['%zum Main Content%', '%Skip to content%', '%Skip to main content%', '%JavaScript is required%']
    for junk in junk_titles:
        query = query.filter(not_(JobOpportunity.title.ilike(junk)))

    # Apply Recommendations Filter (Use match score only)
    if filter_type == "recommended":
        # Ensure we only count unique jobs even if the join creates duplicates
        query = query.group_by(JobOpportunity.id)

    # Apply Text Search (Title, Company, Description)
    if q:
        query = query.filter(or_(
            JobOpportunity.title.ilike(f"%{q}%"),
            JobOpportunity.company.ilike(f"%{q}%"),
            JobOpportunity.description.ilike(f"%{q}%")
        ))

    # Apply location filter with fuzzy normalization
    if location_filter:
        loc = location_filter.strip()
        # `rstrip(' Area')` strips any of the characters " Aera" from the end,
        # so "Geneva" became "Genev" and "Remote" became "Remot". Remove the
        # suffix as a suffix.
        if loc.lower().endswith(" area"):
            loc = loc[:-5].strip()

        # "Remote" is a work mode, not a place — the location column never
        # contains it, so this filter previously always returned nothing.
        if loc.lower() == "remote":
            query = query.filter(JobOpportunity.work_mode == "Remote")
            loc = None

    if location_filter and loc:
        filters = [JobOpportunity.location.ilike(f"%{loc}%")]

        # Add common variants
        if "geneva" in loc.lower() or "romandie" in loc.lower():
            # Broad search for French-speaking Switzerland (Romandie)
            filters.append(JobOpportunity.location.ilike("%Geneva%"))
            filters.append(JobOpportunity.location.ilike("%Genève%"))
            filters.append(JobOpportunity.location.ilike("%Lausanne%"))
            filters.append(JobOpportunity.location.ilike("%Vaud%"))
            filters.append(JobOpportunity.location.ilike("%Valais%"))
            filters.append(JobOpportunity.location.ilike("%Fribourg%"))
            filters.append(JobOpportunity.location.ilike("%Neuchâtel%"))
            filters.append(JobOpportunity.location.ilike("%Jura%"))
        elif loc.lower() in ['zurich', 'zürich']:
            filters.append(JobOpportunity.location.ilike("%Zürich%"))
            filters.append(JobOpportunity.location.ilike("%Zurich%"))
        if loc.lower() in ['geneva', 'genève']:
            filters.append(JobOpportunity.location.ilike("%Geneva%"))
            filters.append(JobOpportunity.location.ilike("%Genève%"))
            
        query = query.filter(or_(*filters))
    
    # Attribute filters below are NULL-tolerant AND assumption-tolerant.
    #
    # job_type / work_mode / experience_level are inferred from posting text
    # and are frequently unknown. Excluding unknowns turns a "show me
    # permanent roles" preference into "hide every job we couldn't classify",
    # which silently buried the highest-scoring matches. A row is dropped only
    # when we positively know it does not match.
    #
    # Since Stage 1c refinement, "we know" needs a second condition. Refinement
    # fills a silent field with a market default — 1,805 of 2,583 jobs now read
    # "Permanent" on no evidence at all — so that a job can display a best guess
    # instead of a blank. Those values are recorded as `assumed` in
    # `field_provenance`, and a filter must treat them exactly like NULL.
    #
    # Without this the refinement pass would have recreated the defect it was
    # written to avoid, at greater scale: the detector once defaulted to
    # Permanent / Hybrid / Mid-Senior and 791 of 800 rows came out "Hybrid",
    # which the UI then filtered on as fact.

    def _not_asserted(column, field_name):
        """True when the column is NULL or holds a value we merely assumed."""
        return or_(
            column.is_(None),
            func.json_extract(
                JobOpportunity.field_provenance, f"$.{field_name}"
            ) == REFINE_ASSUMED,
        )

    if job_types:
        query = query.filter(or_(
            JobOpportunity.job_type.in_(job_types),
            _not_asserted(JobOpportunity.job_type, "job_type"),
        ))

    if work_modes:
        query = query.filter(or_(
            JobOpportunity.work_mode.in_(work_modes),
            _not_asserted(JobOpportunity.work_mode, "work_mode"),
        ))

    if experience_level:
        # Seniority is a GUIDE, not an exact match: include one level below the
        # stated preference and everything above it. Relevance ranking, not a
        # hard cut, decides what surfaces first.
        #
        # Rationale: exact equality hid 17 of 21 Director-level matches from a
        # user whose target title was "IT Director", and the frontend re-applies
        # this filter on every page load so it could not be cleared by hand. A
        # strict floor fixes that but is still over-selective — good roles sit
        # one rung below a stated preference all the time (a "Senior Manager"
        # posting for a Director target). Widening down one level and letting
        # the alignment score sort it is the realistic behaviour.
        ladder = ["Associate", "Mid-Senior Level", "Director", "Executive"]
        if experience_level in ladder:
            floor = max(0, ladder.index(experience_level) - 1)
            acceptable = ladder[floor:]
            query = query.filter(or_(
                JobOpportunity.experience_level.in_(acceptable),
                _not_asserted(JobOpportunity.experience_level, "experience_level"),
            ))
        else:
            query = query.filter(or_(
                JobOpportunity.experience_level == experience_level,
                _not_asserted(JobOpportunity.experience_level, "experience_level"),
            ))


    # Apply Days Old filter
    if days_old > 0:
        from datetime import timedelta
        cutoff = datetime.utcnow() - timedelta(days=days_old)
        # Filter on the best date we have: the employer's publication date when
        # the source gave us one, else the time we first saw it.
        #
        # This filtered `first_seen_at` alone, and `posted_at` was NULL on 96% of
        # rows, so "Posted within 7 days" was really "crawled within 7 days" —
        # which returned ZERO results whenever the newest crawl was older than
        # the window, with a 200 OK and no explanation. Crawl time is a
        # conservative stand-in: it can make a posting look younger than it is,
        # never older, so a job is never wrongly hidden by this filter.
        query = query.filter(_effective_posted_at() >= cutoff)

    # Get total count
    total = query.count()
    logger.debug(f"/jobs/search matched {total} jobs (country={source_country})")

    # Fetch paginated jobs
    jobs = query.offset((page - 1) * size)\
                .limit(size)\
                .all()
    
    # Format and serialize for the frontend
    serialized_jobs = []

    # Portal/recruiter scrapes cannot determine the employer, so `company` is
    # "Unknown" rather than a fabricated value (see §5 invariant 6). Surface the
    # discovering source instead — "via jobs.ch" is useful, "Unknown" is not.
    # One query for the whole page, never one per row (§0.4).
    source_names: dict = {}
    _sids = {
        sid for sid in (
            getattr(item[0] if isinstance(item, (tuple, list)) or hasattr(item, "_mapping") else item,
                    "source_id", None)
            for item in jobs
        ) if sid
    }
    if _sids:
        source_names = {
            s.id: s.name
            for s in db.query(JobSource).filter(JobSource.id.in_(_sids)).all()
        }


    # Lookup existing user applications for this page of jobs so the UI can show
    # "✓ Applied" / "📋 Prepared" badges and prevent re-applying to the same job
    app_by_opp_id: dict = {}
    app_by_url: dict = {}
    page_opp_ids = {
        getattr(item[0] if isinstance(item, (tuple, list)) or hasattr(item, "_mapping") else item, "id", None)
        for item in jobs
    } - {None}
    if page_opp_ids:
        user_apps = db.query(JobApplication).filter(
            JobApplication.user_id == current_user.id
        ).all()
        for ua in user_apps:
            info = {"id": ua.id, "status": ua.status}
            if ua.job_opportunity_id:
                app_by_opp_id[ua.job_opportunity_id] = info
            if ua.application_url:
                app_by_url[ua.application_url] = info

    from app.services.job_refinement import calibrate_seniority_tier
    for item in jobs:
        # Determine the "job" object and metadata using the most reliable method available
        if hasattr(item, '_mapping'):
            row = item._mapping
            job = row.get('JobOpportunity', item[0])
            score = row.get('match_score', 0)
            is_verified_match = row.get('match_verified', False)
        elif isinstance(item, (tuple, list)) or hasattr(item, '__iter__'):
            job = item[0]
            score = item[1] if len(item) > 1 else 0
            is_verified_match = item[2] if len(item) > 2 else False
        else:
            # A bare JobOpportunity, with no JobMatch joined. Opportunities carry
            # no score — alignment is per-user and lives on JobMatch — so there
            # is nothing to report rather than a fabricated 0.
            job = item
            score = None
            is_verified_match = getattr(job, 'is_verified', False)

        # Defensive field extraction helper for model instances or rows
        def get_f(field, default=None):
            # Try from the job object (Model instance)
            val = getattr(job, field, None)
            if val is not None: return val
            # Try from the row mapping if available
            if hasattr(item, '_mapping'):
                val = item._mapping.get(f"job_opportunities_{field}") or item._mapping.get(field)
                if val is not None: return val
            return default

        # Defensive skills extraction
        skills_raw = get_f('skills_required')
        skills_matched = []
        if skills_raw:
            try:
                if isinstance(skills_raw, str):
                    skills_matched = json.loads(skills_raw)
                elif isinstance(skills_raw, list):
                    skills_matched = skills_raw
            except Exception:
                skills_matched = []

        # Robust URL construction: if direct link is missing, provide a search fallback
        target_url = get_f('application_url')
        if not target_url or target_url == '#':
            from urllib.parse import quote_plus
            target_url = f"https://www.jobs.ch/en/vacancies/?term={quote_plus(get_f('title', ''))}"

        # Fall back to "via <source>" when the employer is genuinely unknown.
        src_name = source_names.get(get_f('source_id')) or ""
        company_name = get_f('company')
        if not company_name or str(company_name).strip().lower() in ("unknown", "unknown company", ""):
            company_name = f"via {src_name}" if src_name else "Employer not listed"

        sen = calibrate_seniority_tier(
            get_f('title', '') or '',
            get_f('description', '') or '',
            get_f('experience_level', None),
        )
        posted_dt = get_f('posted_at', None) or get_f('first_seen_at', None)
        age_hours = None
        if posted_dt and hasattr(posted_dt, 'isoformat'):
            try:
                age_hours = round((datetime.utcnow() - posted_dt).total_seconds() / 3600.0, 1)
            except Exception:
                age_hours = None
        # job-room / work.swiss is the official Swiss public portal (SECO/RAV), by
        # HOST (§5 invariant 18: '"rav" in source_name' matched "Travel"). It is
        # NOT early access: restricted RAV-only ads (Stellenmeldepflicht) need a
        # RAV-linked login, which the app does not use — it sees public ads only.
        is_official_portal = _is_job_room_host(target_url)

        job_id_val = get_f('id')
        app_info = app_by_opp_id.get(job_id_val) or app_by_url.get(target_url)

        serialized_jobs.append({
            "id": job_id_val,
            "title": get_f('title', 'Unknown Title'),
            "company": company_name,
            "source_name": src_name,
            "is_official_portal": is_official_portal,
            "age_hours": age_hours,
            "posted_at": posted_dt.isoformat() if hasattr(posted_dt, 'isoformat') else None,
            "location": get_f('location', 'Unknown Location'),
            # Unknown is unknown (§5 invariant 2): never displayed as "Permanent".
            "job_type": get_f('job_type', None),
            "work_mode": get_f('work_mode', 'Hybrid'),
            "experience_level": get_f('experience_level', 'Mid-Senior Level'),
            "seniority_code": sen.get("seniority_tier") or sen.get("seniority_code"),
            "seniority_label": sen.get("seniority_label"),
            "url": target_url,
            "application_id": app_info["id"] if app_info else None,
            "application_status": app_info["status"] if app_info else None,
            # null when the job has not been scored against this profile. Coercing
            # that to 0 would render as "Alignment: 0%", which reads as "terrible
            # fit" rather than "not assessed" — the exact conflation Step 3 removed
            # from the database.
            "score": (score / 100.0) if score is not None else None,
            "is_verified": is_verified_match if is_verified_match is not None else get_f('is_verified', False),
            "verification_notes": get_f('validation_notes', ''),
            "skills_matched": skills_matched,
            "first_seen": get_f('first_seen_at', None).isoformat() if hasattr(get_f('first_seen_at'), 'isoformat') else None
        })
    
    logger.debug(
        f"/jobs/search returning {len(serialized_jobs)} of {total} "
        f"(location_filter={location_filter})"
    )
    # An empty result must say why. A bare zero cannot distinguish "the market
    # is quiet" from "your filter excludes everything" from "the crawl never
    # ran", and the user has no way to find out which (§0.2 rule 7).
    empty_reason = None
    if total == 0:
        empty_reason = _diagnose_empty_job_result(
            db, current_user.id, filter_type, days_old, source_country,
            location_filter=location_filter,
            has_attribute_filters=bool(job_types or work_modes or experience_level),
            q=q,
        )

    return {
        "jobs": serialized_jobs,
        "total": total,
        "page": page,
        "size": size,
        "pages": (total + size - 1) // size,
        "empty_reason": empty_reason,
        # Live jobs held back until detail capture brings their full text — so
        # a short list is explained, not a mystery (§0.2 rule 7).
        "awaiting_full_text": db.query(func.count(JobOpportunity.id)).filter(
            JobOpportunity.is_live == True,
            or_(JobOpportunity.description.is_(None),
                func.length(JobOpportunity.description) < MIN_DESCRIPTION_CHARS)).scalar() or 0,
    }

# NOTE: a second POST /jobs/score handler (`trigger_job_scoring`) previously
# lived here. FastAPI keeps the first registration, so it was unreachable dead
# code — and it called JobFinderAgent.personalize_market_jobs(), a method that
# does not exist. The live handler is `score_jobs`, defined above.

# --- APPLICATION ENGINE ENDPOINTS ---

def _check_job_liveness_jit(db: Session, application) -> Optional[dict]:
    """
    Just-in-time liveness check for an application's target posting.

    Runs at the two moments correctness matters — preparing materials and
    submitting — rather than relying on a periodic sweep. One HTTP GET.

    Returns a warning dict when the posting looks closed, else None. Never
    raises: a liveness check must not be able to break the apply flow.
    """
    try:
        from app.services.job_liveness import JobLivenessService

        url = application.application_url
        job = None
        if application.job_opportunity_id:
            job = db.query(JobOpportunity).filter(
                JobOpportunity.id == application.job_opportunity_id
            ).first()
            if job and job.application_url:
                url = job.application_url

        if not url:
            return None

        svc = JobLivenessService()
        verdict = svc.check(url)

        if job is not None:
            svc.apply_verdict(db, job, verdict)

        if verdict.is_definitive_dead:
            logger.info(
                f"JIT liveness: application {application.id} target appears "
                f"closed — {verdict.tier}: {verdict.reason}"
            )
            return {
                "status": verdict.status,
                "reason": verdict.reason,
                "tier": verdict.tier,
                "url": url,
            }
        return None
    except Exception as e:
        logger.warning(f"JIT liveness check failed for application {application.id}: {e}")
        return None



@app.get("/applications", response_model=List[JobApplicationResponse])
async def list_applications(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """List all job applications for the current user."""
    apps = db.query(JobApplication).filter(JobApplication.user_id == current_user.id).all()
    
    # Manually populate virtual metadata fields for the response
    for app in apps:
        if app.job_opportunity:
            app.job_title = app.job_opportunity.title
            app.company_name = app.job_opportunity.company
            app.city = app.job_opportunity.location
            app.structured_intelligence = app.job_opportunity.structured_intelligence
            app.completeness_score = app.job_opportunity.completeness_score or 0
            if not app.application_url:
                app.application_url = app.job_opportunity.application_url
    return apps

@app.get("/applications/{id}", response_model=JobApplicationResponse)
async def get_application(
    id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """Get a single job application by ID."""
    application = db.query(JobApplication).filter(
        JobApplication.id == id,
        JobApplication.user_id == current_user.id
    ).first()
    if not application:
        raise HTTPException(status_code=404, detail="Application not found")
    if application.job_opportunity:
        application.job_title = application.job_opportunity.title
        application.company_name = application.job_opportunity.company
        application.city = application.job_opportunity.location
        application.job_description = application.job_opportunity.description or ""
        application.structured_intelligence = application.job_opportunity.structured_intelligence
        application.completeness_score = application.job_opportunity.completeness_score or 0
        if not application.application_url:
            application.application_url = application.job_opportunity.application_url
    return application

@app.post("/applications", response_model=JobApplicationResponse)
async def create_application(
    app_data: JobApplicationCreate,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """Create a new job application (from Job Finder, LinkedIn tab, or manual URL)."""
    # Resolve job_opportunity_id
    job_opp_id = app_data.job_opportunity_id

    if job_opp_id:
        if not db.query(JobOpportunity).filter(JobOpportunity.id == job_opp_id).first():
            raise HTTPException(status_code=404, detail="Job opportunity not found")

    # If an application URL is supplied without a job_opportunity_id,
    # create or link a proper JobOpportunity so tracker displays company and title.
    elif app_data.application_url:
        existing_opp = db.query(JobOpportunity).filter(
            JobOpportunity.application_url == app_data.application_url
        ).first()
        if existing_opp:
            job_opp_id = existing_opp.id
        else:
            # Find or create a shared "Manual / Direct Link" source row
            manual_source = db.query(JobSource).filter(JobSource.name == "Manual Applications").first()
            if not manual_source:
                # A bucket for user-added jobs, not a crawlable source: created
                # inactive so capture never crawls its placeholder URL (it was
                # active, and every run fetched linkedin.com/jobs under this name).
                # Country comes from the owner's profile (§0.1), not a literal.
                from app.services.country_resolver import resolve_country
                _owner = db.query(UserProfile).filter(UserProfile.user_id == current_user.id).first()
                manual_source = JobSource(
                    name="Manual Applications",
                    url="https://www.linkedin.com/jobs/",
                    source_type="standard_portal",
                    country=resolve_country(_owner),
                    is_active=False,
                )
                db.add(manual_source)
                db.flush()

            # Through the one storage path (job_store), like every captured
            # posting: refined when it has text, queued for detail capture when
            # not. A user-added job is admitted on the user's word — the
            # posting-shape gate is for scraped noise. No placeholder employer
            # ("LinkedIn Opportunity") and no literal country (§0.1, invariant 6).
            from app.services.discovery_engine import SearchResult
            from app.services.job_store import store_postings
            stored = store_postings(db, [SearchResult(
                title=app_data.job_title or "Position", url=app_data.application_url,
                snippet="", source="manual", source_db_id=manual_source.id,
                company=app_data.company_name or None)],
                country=manual_source.country, default_source_id=manual_source.id,
                admit_all=True)
            job_opp_id = stored.new_ids[0] if stored.new_ids else db.query(JobOpportunity.id).filter(
                JobOpportunity.application_url == app_data.application_url).scalar()

    # Check for existing application to avoid duplicates
    existing = db.query(JobApplication).filter(
        JobApplication.user_id == current_user.id,
        (JobApplication.job_opportunity_id == job_opp_id) if job_opp_id
        else (JobApplication.application_url == app_data.application_url)
    ).first()
    if existing:
        if existing.job_opportunity:
            existing.job_title = existing.job_opportunity.title
            existing.company_name = existing.job_opportunity.company
            existing.city = existing.job_opportunity.location
            existing.structured_intelligence = existing.job_opportunity.structured_intelligence
            existing.completeness_score = existing.job_opportunity.completeness_score or 0
        return existing

    application_url = app_data.application_url
    opp = db.query(JobOpportunity).filter(JobOpportunity.id == job_opp_id).first() if job_opp_id else None
    if not application_url and opp:
        application_url = opp.application_url

    # The same role at the same employer, listed elsewhere under another name
    # ("EY (Ernst & Young AG)" vs "EY Switzerland Jobs"), is not a new application.
    if opp is not None:
        from app.services.application_status import find_duplicate_application
        dup = find_duplicate_application(db, current_user.id, opp.company, opp.title)
        if dup is not None:
            raise HTTPException(
                status_code=409,
                detail=f"You already have an application for this role at this employer: #{dup.id} ({dup.status}).",
            )

    new_app = JobApplication(
        user_id=current_user.id,
        job_opportunity_id=job_opp_id,
        application_url=application_url,
        status=app_data.status or "draft",
        notes=app_data.notes,
    )
    db.add(new_app)
    db.commit()
    db.refresh(new_app)

    if new_app.job_opportunity:
        if application_url and (not new_app.job_opportunity.description or len(new_app.job_opportunity.description.strip()) < 150):
            try:
                fetched_jd = await _li_browser.fetch_job_description(db, current_user.id, application_url)
                if fetched_jd:
                    new_app.job_opportunity.description = fetched_jd
                    db.commit()
            except Exception as e:
                logger.warning(f"Could not auto-fetch description for {application_url}: {e}")

        new_app.job_title = new_app.job_opportunity.title
        new_app.company_name = new_app.job_opportunity.company
        new_app.city = new_app.job_opportunity.location
        new_app.job_description = new_app.job_opportunity.description or ""
        new_app.structured_intelligence = new_app.job_opportunity.structured_intelligence
        new_app.completeness_score = new_app.job_opportunity.completeness_score or 0
    return new_app

class PrepareRequest(BaseModel):
    job_description: Optional[str] = None  # Optional: user-pasted job description override

@app.post("/applications/{id}/prepare")
async def prepare_application_materials(
    id: int,
    body: Optional[PrepareRequest] = None,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """Trigger AI to tailor CV and Cover Letter for this application."""
    if JobPreparationAgent is None:
        raise HTTPException(status_code=503, detail="Job Preparation Agent not available")

    application = db.query(JobApplication).filter(JobApplication.id == id, JobApplication.user_id == current_user.id).first()
    if not application:
        raise HTTPException(status_code=404, detail="Application not found")

    # If the user pasted a job description, store it on the linked job opportunity
    pasted_desc = (body.job_description or "").strip() if body else ""
    if pasted_desc and application.job_opportunity_id:
        job = db.query(JobOpportunity).filter(JobOpportunity.id == application.job_opportunity_id).first()
        if job:
            job.description = pasted_desc
            db.commit()

    # Just-in-time liveness check — the moment correctness actually matters.
    # Cheap (one HTTP GET, tiers 0-4) and it stops the user spending an LLM
    # call and their own time tailoring a CV for a closed posting.
    liveness_warning = _check_job_liveness_jit(db, application)
    # A posting that is definitively closed gets no tailoring: preparing it
    # spent model calls and a browser probe on a dead job (EY #23 / #33,
    # 2026-11-30). A pasted description is the user's explicit override.
    if liveness_warning and not pasted_desc:
        from app.services.application_status import mark_job_closed
        mark_job_closed(application, f"Posting closed before preparing: {liveness_warning.get('reason')}. Nothing was generated or submitted.")
        db.commit()
        raise HTTPException(
            status_code=409,
            detail=f"This job is no longer open ({liveness_warning.get('reason')}). Nothing was generated; it is marked Job closed.",
        )

    # Where would this application be submitted? Resolve it BEFORE spending
    # model calls on a CV and letter: a listing that leads to no employer portal
    # (jobscout24, jobwinner) cost ~7 calls each and then stopped as
    # [consolidator_unresolved] (2026-11-30, three of five in one batch).
    # Resolution is HTTP only; it sets the status itself when it stops.
    manual_channel = None
    if AutoApplyAgent is not None and not pasted_desc:
        target_url = (application.application_url or "").strip()
        if not target_url and application.job_opportunity_id:
            job = db.query(JobOpportunity).filter(JobOpportunity.id == application.job_opportunity_id).first()
            target_url = (job.application_url or "") if job else ""
        if target_url:
            try:
                resolved = await asyncio.to_thread(AutoApplyAgent(db)._resolve_target, application, target_url)
            except Exception as e:
                resolved = {"stop": None}
                logger.warning(f"Target resolution before prepare skipped for app {application.id}: {e}")
            if resolved.get("stop"):
                db.commit()
                db.refresh(application)
                msg = (application.intervention_message or "")
                # Dead ends get no documents: an unresolvable listing or a closed job.
                # A manual channel (apply by e-mail, phone, jobs.ch's own portal)
                # still needs the CV and letter — that is how the user applies.
                if application.status == "closed" or "[consolidator_unresolved]" in msg:
                    raise HTTPException(
                        status_code=409,
                        detail=(f"Nothing was generated: {resolved['stop'].get('message', 'this listing cannot be applied to automatically')} "
                                f"(status: {application.status})."),
                    )
                manual_channel = (application.status, application.intervention_message)

    agent = JobPreparationAgent(db)
    result = await agent.prepare_application(
        current_user.id, application.id,
        job_description_override=pasted_desc or None
    )
    if manual_channel and result.get("status") != "error":
        # Documents are ready; the application is still one the user sends by hand.
        db.refresh(application)
        if application.status != "needs_review":
            application.status, application.intervention_message = manual_channel
            db.commit()
        result["manual_channel"] = manual_channel[1]
        return result

    if result["status"] == "error":
        # "description_required" is a user-actionable error (not a server fault) — use 422
        if result.get("error_code") == "description_required":
            raise HTTPException(
                status_code=422,
                detail={
                    "error_code": "description_required",
                    "scrape_status": result.get("scrape_status", "unknown"),
                    "message": result["message"],
                    "url": result.get("url"),
                },
            )
        raise HTTPException(status_code=500, detail=result["message"])

    if liveness_warning:
        result["liveness_warning"] = liveness_warning

    # Live Portal Probe & Account Creation/Verification:
    # Always verify live (never blindly trust stale DB records), create portal account if needed,
    # and truthfully classify Run Auto ('prepared') vs Open Portal ('requires_intervention').
    db.refresh(application)
    if AutoApplyAgent is not None and application.status != "needs_review":
        try:
            probe_agent = AutoApplyAgent(db)
            probe_result = await probe_agent.probe_and_prepare_portal(application.id)
            result["portal_probe"] = probe_result
            db.refresh(application)
            result["application_status"] = application.status
        except Exception as e:
            logger.warning(f"Portal probe failed for app {application.id}: {e}")
            result["portal_probe"] = {"status": "error", "message": str(e)}

    return result


class FixPortalLoginRequest(BaseModel):
    username: str
    password: str
    portal_url: Optional[str] = None


@app.post("/applications/{id}/fix-login")
async def fix_application_portal_login(
    id: int,
    body: FixPortalLoginRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Save user-provided portal credentials for a blocked company portal and immediately re-verify live."""
    from urllib.parse import urlparse

    application = db.query(JobApplication).filter(
        JobApplication.id == id, JobApplication.user_id == current_user.id
    ).first()
    if not application:
        raise HTTPException(status_code=404, detail="Application not found")

    url = (body.portal_url or application.application_url or "").strip()
    if not url and application.job_opportunity_id:
        job = db.query(JobOpportunity).filter(JobOpportunity.id == application.job_opportunity_id).first()
        if job:
            url = job.application_url or ""

    dom = urlparse(url).netloc.lower() if url else "portal"
    company_name = application.company_name or dom
    if application.job_opportunity_id and not application.company_name:
        job = db.query(JobOpportunity).filter(JobOpportunity.id == application.job_opportunity_id).first()
        if job and job.company:
            company_name = job.company

    # Upsert encrypted portal credentials in AutoApplyAccount
    enc_password = encrypt_text(body.password.strip())
    existing_acct = (
        db.query(AutoApplyAccount)
        .filter(
            AutoApplyAccount.user_id == current_user.id,
            AutoApplyAccount.platform_url.like(f"%{dom}%"),
        )
        .first()
    )
    if existing_acct:
        existing_acct.username = body.username.strip()
        existing_acct.password = enc_password
        existing_acct.notes = "Credentials updated manually via Fix Login — re-verifying..."
    else:
        db.add(AutoApplyAccount(
            user_id=current_user.id,
            application_id=application.id,
            platform_name=f"{company_name} ({dom})",
            platform_url=f"https://{dom}" if dom and not dom.startswith("http") else (url or dom),
            username=body.username.strip(),
            password=enc_password,
            notes="Credentials saved manually via Fix Login — re-verifying...",
        ))
    db.commit()

    # Immediately re-verify live using probe_and_prepare_portal
    probe_result = None
    if AutoApplyAgent is not None:
        try:
            probe_agent = AutoApplyAgent(db)
            probe_result = await probe_agent.probe_and_prepare_portal(application.id)
            db.refresh(application)
        except Exception as e:
            logger.warning(f"Re-verify after Fix Login failed for app {application.id}: {e}")
            probe_result = {"status": "error", "reason": str(e)}

    return {
        "status": "ok",
        "application_status": application.status,
        "intervention_message": application.intervention_message,
        "portal_probe": probe_result,
    }


@app.post("/applications/{id}/apply", status_code=status.HTTP_202_ACCEPTED)
async def apply_to_job_automated(
    id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """Trigger the Auto-Apply Agent."""
    if AutoApplyAgent is None:
        raise HTTPException(status_code=503, detail="Auto Apply Agent not available")
        
    application = db.query(JobApplication).filter(JobApplication.id == id, JobApplication.user_id == current_user.id).first()
    if not application:
        raise HTTPException(status_code=404, detail="Application not found")

    from app.services.task_runner import find_active
    from app.services.job_tasks import APPLY_BROWSER_TASK_TYPES

    # Guard: one apply browser per user. All of a user's runs share one
    # persistent Chromium profile, so two at once corrupt it (MT-3) — this was
    # previously guarded per *application*, which let two applications collide.
    active = find_active(db, current_user.id, APPLY_BROWSER_TASK_TYPES)
    if active:
        raise HTTPException(
            status_code=409,
            detail={
                "error_code": "apply_already_running",
                "message": "Another auto-apply is already running for your account. "
                           "It will finish on its own — try again when it does.",
                "task_id": active.id,
            },
        )

    # An application left `applying` with no task behind it was orphaned by a
    # crash or a server restart. Refusing it forever ("already running — check
    # the browser window") is how an application got permanently stuck; with
    # no live task, the status is a stale record, not a running browser.
    if application.status == "applying":
        logger.warning(
            f"Application {id} was 'applying' with no active task — treating it "
            f"as orphaned by a restart and allowing a new run."
        )

    # Guard: prevent duplicate applications to the same job once already applied
    if application.status in ("applied", "interviewing", "offered", "rejected"):
        raise HTTPException(
            status_code=409,
            detail=f"You have already applied to this role (current status: {application.status.upper()}). Duplicate auto-apply blocked."
        )
    if application.status == "closed":
        raise HTTPException(
            status_code=409,
            detail="This job closed before an application was submitted; there is nothing to apply to.",
        )

    # Validation: Ensure materials are prepared
    if not application.tailored_cv or not application.cover_letter:
        raise HTTPException(status_code=400, detail="Materials must be prepared before auto-apply. Please click 'Prep' first.")

    # Safety Gate (CLAUDE.md §0.9 / AA-GATE-1): never auto-submit an application
    # flagged with ungrounded claims until the user has reviewed and approved it.
    if application.status == "needs_review":
        raise HTTPException(
            status_code=409,
            detail={
                "error_code": "grounding_review_required",
                "message": (
                    "This application has unverified claims flagged by the grounding check. "
                    "Please click 'Prep' to review and save/approve the CV & Cover Letter before running Auto-Apply."
                ),
                "grounding_flags": application.grounding_flags,
            },
        )

    # Validation: Ensure there is a URL to apply to
    url = application.application_url
    if not url and application.job_opportunity_id:
        from app.models.database import JobOpportunity as _JO
        job = db.query(_JO).filter(_JO.id == application.job_opportunity_id).first()
        if job:
            url = job.application_url
    if not url:
        raise HTTPException(status_code=400, detail="No application URL found for this job. Please add a job link before running Auto-Apply.")

    # Just-in-time liveness check. Driving a multi-minute browser automation
    # against a closed posting wastes the run and ends in an opaque failure —
    # fail fast with the actual reason instead.
    liveness = _check_job_liveness_jit(db, application)
    if liveness:
        raise HTTPException(
            status_code=409,
            detail={
                "error_code": "job_no_longer_available",
                "message": (
                    f"This posting is no longer accepting applications — "
                    f"{liveness['reason']}. It has been removed from your matches."
                ),
                "reason": liveness["reason"],
                "url": liveness["url"],
            },
        )

    return _launch_auto_apply(db, current_user.id, application)


def _launch_auto_apply(db: Session, user_id: int, application: JobApplication) -> dict:
    """Queue one auto-apply as a background task and return immediately (APP-1).

    The run takes minutes. It used to happen inside the HTTP request, which
    browsers and proxies abandon long before it finishes — the user saw an
    error while the automation carried on unseen, with no id to check on.

    The application is marked `applying` here, synchronously, so the UI
    reflects the run the moment the request returns and a second click is
    refused by the task guard rather than racing it.
    """
    from app.services.task_runner import create_task, launch
    from app.services.job_tasks import auto_apply_worker

    application.status = "applying"
    application.intervention_message = "Queued — the apply browser is starting."
    db.commit()

    task = create_task(
        db, user_id, "auto_apply",
        f"Auto-apply for application {application.id}",
    )
    app_id = application.id
    launch(task.id, lambda h, s: auto_apply_worker(h, s, user_id, app_id))
    return {
        "status": "started",
        "task_id": task.id,
        "application_id": app_id,
        "message": "Auto-apply started. You can keep using the app; progress "
                   "appears on the application.",
    }

#: The statuses a *user* may set by hand. `needs_review` is deliberately
#: absent as an inbound value: it is a verdict the grounding gate reaches
#: (§0.9), not a state the client assigns to itself.
USER_SETTABLE_APPLICATION_STATUSES = (
    "draft", "prepared", "applied", "interviewing", "offered", "rejected",
    "withdrawn", "needs_review",
)


class ApplicationUpdate(BaseModel):
    """The only fields a client may change on its own application (SEC-3).

    This replaced `updates: Dict[str, Any]` fed into
    `for key, value in updates.items(): if hasattr(...): setattr(...)`, which
    made **every** column writable from an unvalidated dict. Two concrete
    exploits, both reproduced:

    * `{"user_id": 2}` handed the application — and its tailored CV, naming the
      employer — to another account.
    * `{"status": "prepared", "grounding_flags": null}` cleared the §0.9
      hallucination gate and marked an unreviewed document ready to send. That
      gate exists because a fabricated claim reaches a real employer, so a
      client-side off-switch for it is the most expensive bug in this file.

    `extra="forbid"` rather than "ignore": a field this endpoint does not accept
    is a 422 naming it, not a silent no-op. A caller that thinks it saved
    something and did not is the failure mode §0.2 exists to prevent.
    """

    model_config = ConfigDict(extra="forbid")

    status: Optional[str] = None
    notes: Optional[str] = None
    tailored_cv: Optional[str] = None
    cover_letter: Optional[str] = None
    application_url: Optional[str] = None

    @field_validator("status")
    @classmethod
    def _known_status(cls, v: Optional[str]) -> Optional[str]:
        if v is not None and v not in USER_SETTABLE_APPLICATION_STATUSES:
            raise ValueError(
                "Unknown status "
                f"'{v}'. Allowed: {', '.join(USER_SETTABLE_APPLICATION_STATUSES)}."
            )
        return v


@app.patch("/applications/{id}", response_model=JobApplicationResponse)
async def update_application(
    id: int,
    payload: ApplicationUpdate,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """Update application status, notes, or content."""
    application = db.query(JobApplication).filter(JobApplication.id == id, JobApplication.user_id == current_user.id).first()
    if not application:
        raise HTTPException(status_code=404, detail="Application not found")

    # `exclude_unset` so "not mentioned" and "explicitly set to null" stay
    # distinguishable — clearing a note must be possible, and must not be the
    # accidental consequence of a partial payload.
    updates = payload.model_dump(exclude_unset=True)

    # Check if content-related fields are being updated to trigger PDF regeneration
    content_changed = "tailored_cv" in updates or "cover_letter" in updates
    was_needs_review = application.status == "needs_review"

    for key, value in updates.items():
        setattr(application, key, value)

    # When the user reviews and saves a `needs_review` application without
    # explicitly keeping it as `needs_review`, promote it to `prepared`.
    if was_needs_review and content_changed and updates.get("status") in (None, "needs_review", "prepared"):
        application.status = "prepared"
        application.grounding_flags = None
            
    db.commit()
    
    # If content changed, regenerate high-fidelity PDFs in background (or sync if we want immediate update)
    if content_changed and JobPreparationAgent:
        try:
            agent = JobPreparationAgent(db)
            # We use the potentially updated values from the database or the updates dict
            cv_text = updates.get("tailored_cv", application.tailored_cv)
            cl_text = updates.get("cover_letter", application.cover_letter)
            
            # This is relatively fast (LLM + Playwright), but for best UX we do it here
            # so the user gets the new paths in the response if they want to download immediately
            await agent.regenerate_pdfs_from_text(current_user.id, id, cv_text, cl_text)
        except Exception as e:
            logger.error(f"Error regenerating PDFs during update: {e}")
            
    db.refresh(application)
    
    # Manually populate virtual fields for response
    if application.job_opportunity:
        application.job_title = application.job_opportunity.title
        application.company_name = application.job_opportunity.company
        application.city = application.job_opportunity.location
        if not application.application_url:
            application.application_url = application.job_opportunity.application_url
            
    return application

@app.delete("/applications/{id}")
async def delete_application(
    id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """Delete an application entry."""
    application = db.query(JobApplication).filter(JobApplication.id == id, JobApplication.user_id == current_user.id).first()
    if not application:
        raise HTTPException(status_code=404, detail="Application not found")
        
    db.delete(application)
    db.commit()
    return {"status": "success", "message": "Application deleted"}


@app.post("/applications/batch-prepare")
async def batch_prepare_applications(
    min_score: int = Query(75, ge=50, le=98),
    limit: int = Query(25, ge=1, le=200),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """
    Launch a background task to prepare tailored CVs & Cover Letters for the
    top N eligible job matches scoring >= `min_score` that are not yet prepared.
    """
    if JobPreparationAgent is None:
        raise HTTPException(status_code=503, detail="Job Preparation Agent not available")

    from app.services.task_runner import create_task, find_active, launch
    from app.services.job_tasks import batch_prepare_worker

    existing = find_active(db, current_user.id, "batch_prepare")
    if existing:
        return {
            "task_id": existing.id,
            "status": existing.status,
            "message": "A batch preparation task is already running.",
            "already_running": True,
        }

    task = create_task(
        db,
        current_user.id,
        "batch_prepare",
        f"Queued batch preparation (top {limit} matches >= {min_score}%)",
    )
    uid = current_user.id
    launch(task.id, lambda h, s: batch_prepare_worker(h, s, uid, min_score=min_score, limit=limit))
    return {"task_id": task.id, "status": "pending", "min_score": min_score, "limit": limit}


@app.post("/applications/batch-apply")
async def batch_apply_applications(
    limit: int = Query(25, ge=1, le=200),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """
    Launch a background task to sequentially run Auto-Apply on `prepared`
    applications (explicitly skipping `needs_review` applications).
    """
    if AutoApplyAgent is None:
        raise HTTPException(status_code=503, detail="Auto Apply Agent not available")

    from app.services.task_runner import create_task, find_active, launch
    from app.services.job_tasks import batch_apply_worker

    from app.services.job_tasks import APPLY_BROWSER_TASK_TYPES
    # Shares the single-run apply browser profile, so it is blocked by either.
    existing = find_active(db, current_user.id, APPLY_BROWSER_TASK_TYPES)
    if existing:
        return {
            "task_id": existing.id,
            "status": existing.status,
            "message": "A batch auto-apply task is already running.",
            "already_running": True,
        }

    task = create_task(
        db,
        current_user.id,
        "batch_apply",
        f"Queued batch auto-apply (up to {limit} prepared applications)",
    )
    uid = current_user.id
    launch(task.id, lambda h, s: batch_apply_worker(h, s, uid, limit=limit))
    return {"task_id": task.id, "status": "pending", "limit": limit}


@app.get("/notifications/inbox-alerts")
async def get_inbox_alerts(
    refresh: bool = Query(False),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """
    Return recent ATS & recruiter email alerts (submission confirmations, incomplete reminders,
    account activations, interview invites) for the top Action Banner.
    Pass `refresh=true` to trigger a live IMAP inbox scan.
    """
    from app.services.inbox_watcher import get_cached_inbox_alerts, scan_user_inbox_sync
    from app.services.whatsapp_notifier import WhatsAppNotificationService

    if refresh:
        res = await asyncio.to_thread(scan_user_inbox_sync, db, current_user.id, 5, True)
    else:
        res = get_cached_inbox_alerts(current_user.id)
        if not res.get("checked_at"):
            res = await asyncio.to_thread(scan_user_inbox_sync, db, current_user.id, 5, False)

    wa = WhatsAppNotificationService()
    res["whatsapp_configured"] = wa.is_configured()
    res["whatsapp_phone"] = wa.phone

    # Prepend any active Portal Login / Account Lock issues from JobApplication so they appear right in the Top Action Banner!
    portal_alerts = []
    blocked_apps = (
        db.query(JobApplication)
        .filter(
            JobApplication.user_id == current_user.id,
            JobApplication.status == "requires_intervention",
        )
        .all()
    )
    for b_app in blocked_apps:
        msg = (b_app.intervention_message or "").strip()
        if not msg:
            continue
        co = getattr(b_app, "company_name", None) or ""
        title = getattr(b_app, "job_title", None) or "Application"
        url = b_app.application_url or ""
        if b_app.job_opportunity_id:
            job = db.query(JobOpportunity).filter(JobOpportunity.id == b_app.job_opportunity_id).first()
            if job:
                co = co or job.company or ""
                title = getattr(b_app, "job_title", None) or job.title or title
                url = url or job.application_url or ""
        is_login_issue = any(
            k in msg.lower()
            for k in ("account_locked", "email_already_exists", "login_failed", "portal_auth_required", "locked", "wrong email", "password")
        )
        clean_msg = re.sub(r"^\[[a-z0-9_]+\]\s*", "", msg, flags=re.I)
        portal_alerts.append({
            "category": "portal_login_blocked" if is_login_issue else "action_required",
            "app_id": b_app.id,
            "company": co or "Company Portal",
            "from": f"{co or 'Portal'} — {title}",
            "subject": clean_msg,
            "raw_message": msg,
            "portal_url": url,
        })

    res["alerts"] = portal_alerts + (res.get("alerts") or [])
    return res


@app.post("/notifications/whatsapp/test")
async def test_whatsapp_notification(
    current_user: User = Depends(get_current_user),
):
    """Send a test WhatsApp message to verify CallMeBot / Twilio configuration."""
    from app.services.whatsapp_notifier import WhatsAppNotificationService
    wa = WhatsAppNotificationService()
    return wa.send_message(
        "✅ Career Revolution WhatsApp alerts are active! You will be notified when an application is submitted or needs your action."
    )

@app.get("/social/analysis")
async def get_social_analysis(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """Legacy stub — kept for backwards compatibility."""
    return {"status": "ok", "message": "Use /social/topics and /social/content endpoints"}


# ═══════════════════════════════════════════════════════════════════════════
# SOCIAL VISIBILITY — Topics
# ═══════════════════════════════════════════════════════════════════════════

try:
    from agents.social_content_agent import SocialContentAgent
except ImportError:
    SocialContentAgent = None  # type: ignore


class SocialTopicCreate(BaseModel):
    title: str
    summary: Optional[str] = ""


class SocialContentGenerateRequest(BaseModel):
    topic_id: Optional[int] = None
    custom_topic: Optional[str] = None
    content_type: str = "article"    # article | post | thread
    platform: str = "linkedin"       # linkedin | twitter | medium | github
    tone: str = "thought_leader"     # thought_leader | conversational | professional | storytelling
    altitude: Optional[str] = None   # L1 | L2 | L3 | L4


class SocialAutopilotCampaignRequest(BaseModel):
    altitude: Optional[str] = None
    focus_theme: Optional[str] = None
    auto_schedule: bool = True


class SocialContentUpdate(BaseModel):
    title: Optional[str] = None
    body: Optional[str] = None
    hook_a: Optional[str] = None
    hook_b: Optional[str] = None
    hashtags: Optional[list] = None
    status: Optional[str] = None
    scheduled_at: Optional[str] = None
    published_at: Optional[str] = None
    published_url: Optional[str] = None
    engagement_notes: Optional[str] = None


@app.get("/social/dashboard")
async def get_social_dashboard(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Visibility score, posting stats, and content breakdown."""
    if SocialContentAgent is None:
        raise HTTPException(status_code=503, detail="SocialContentAgent not available")
    agent = SocialContentAgent(db)
    return agent.get_dashboard(current_user.id)


@app.get("/social/topics")
async def list_social_topics(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """List all topic ideas (AI-suggested + user-provided)."""
    if SocialContentAgent is None:
        raise HTTPException(status_code=503, detail="SocialContentAgent not available")
    agent = SocialContentAgent(db)
    return {"topics": agent.list_topics(current_user.id)}


@app.post("/social/topics/suggest")
async def suggest_social_topics(
    altitude: Optional[str] = Query(None, description="Optional seniority altitude override (L1, L2, L3, L4)"),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Ask the AI to generate topic ideas grounded in 3-Tier Ontology & Market Demand."""
    if SocialContentAgent is None:
        raise HTTPException(status_code=503, detail="SocialContentAgent not available")
    agent = SocialContentAgent(db)
    topics = await agent.suggest_topics(current_user.id, count=9, altitude=altitude)
    return {"topics": topics}


@app.post("/social/topics")
async def create_social_topic(
    body: SocialTopicCreate,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Save a user-provided topic."""
    if SocialContentAgent is None:
        raise HTTPException(status_code=503, detail="SocialContentAgent not available")
    agent = SocialContentAgent(db)
    topic = await agent.save_user_topic(current_user.id, body.title, body.summary)
    return topic


@app.delete("/social/topics/{topic_id}")
async def delete_social_topic(
    topic_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    if SocialContentAgent is None:
        raise HTTPException(status_code=503, detail="SocialContentAgent not available")
    agent = SocialContentAgent(db)
    if not agent.delete_topic(current_user.id, topic_id):
        raise HTTPException(status_code=404, detail="Topic not found")
    return {"status": "deleted"}


# ═══════════════════════════════════════════════════════════════════════════
# SOCIAL VISIBILITY — Content pieces
# ═══════════════════════════════════════════════════════════════════════════

@app.post("/social/content/generate")
async def generate_social_content(
    body: SocialContentGenerateRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Generate a new article, post, or thread via AI."""
    if SocialContentAgent is None:
        raise HTTPException(status_code=503, detail="SocialContentAgent not available")
    if not body.topic_id and not body.custom_topic:
        raise HTTPException(status_code=400, detail="Provide either topic_id or custom_topic")
    agent = SocialContentAgent(db)
    result = await agent.generate_content(
        user_id=current_user.id,
        topic_id=body.topic_id,
        custom_topic=body.custom_topic,
        content_type=body.content_type,
        platform=body.platform,
        tone=body.tone,
        altitude=body.altitude,
    )
    if "error" in result:
        raise HTTPException(status_code=500, detail=result["error"])
    return result


@app.post("/social/content/{piece_id}/repurpose")
async def repurpose_social_content(
    piece_id: int,
    auto_schedule: bool = Query(True),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """
    Content Multiplier: Repurpose a flagship article into 3 LinkedIn posts
    (Contrarian Hook, Tactical Playbook, Executive Debate) and optionally schedule them.
    """
    if SocialContentAgent is None:
        raise HTTPException(status_code=503, detail="SocialContentAgent not available")
    agent = SocialContentAgent(db)
    result = await agent.repurpose_article_to_posts(
        user_id=current_user.id,
        piece_id=piece_id,
        auto_schedule=auto_schedule,
    )
    if "error" in result:
        raise HTTPException(status_code=400, detail=result["error"])
    return result


@app.post("/social/campaign/autopilot")
async def run_social_autopilot_campaign(
    body: SocialAutopilotCampaignRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """
    1-Click Weekly Executive PR Autopilot Campaign:
    Generates 1 Flagship Long-Form Article + 3 LinkedIn Posts grounded in the user's
    3-Tier Competency Matrix & Market Demand Gaps, and schedules them onto Tue/Wed/Thu slots.
    """
    if SocialContentAgent is None:
        raise HTTPException(status_code=503, detail="SocialContentAgent not available")
    agent = SocialContentAgent(db)
    result = await agent.generate_weekly_autopilot_campaign(
        user_id=current_user.id,
        altitude=body.altitude,
        focus_theme=body.focus_theme,
        auto_schedule=body.auto_schedule,
    )
    if "error" in result:
        raise HTTPException(status_code=500, detail=result["error"])
    return result


@app.post("/social/content/{piece_id}/publish")
async def publish_social_content_now(
    piece_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """
    Publish a content piece directly to LinkedIn via Playwright Browser Automation
    using the user's authenticated `LinkedInSession`.
    """
    from app.models.database import SocialContentPiece
    from app.services.linkedin_browser import LinkedInBrowserService

    piece = (
        db.query(SocialContentPiece)
        .filter(SocialContentPiece.id == piece_id, SocialContentPiece.user_id == current_user.id)
        .first()
    )
    if not piece:
        raise HTTPException(status_code=404, detail="Content piece not found")

    try:
        hashtags = json.loads(piece.hashtags) if piece.hashtags else []
    except Exception:
        hashtags = []

    li_service = LinkedInBrowserService()
    ok, msg, pub_url = await li_service.publish_post(
        db=db,
        user_id=current_user.id,
        text=piece.body or "",
        title=piece.title or "",
        hashtags=hashtags,
    )
    if not ok:
        raise HTTPException(status_code=400, detail=msg)

    piece.status = "published"
    piece.published_at = datetime.utcnow()
    piece.published_url = pub_url
    piece.engagement_notes = "Published via LinkedIn Browser Automation"
    piece.updated_at = datetime.utcnow()
    db.commit()
    db.refresh(piece)

    if SocialContentAgent is not None:
        return {
            "status": "published",
            "message": msg,
            "published_url": pub_url,
            "piece": SocialContentAgent(db).get_content(current_user.id, piece.id),
        }
    return {"status": "published", "message": msg, "published_url": pub_url}


@app.get("/social/content")
async def list_social_content(
    status: Optional[str] = None,
    platform: Optional[str] = None,
    content_type: Optional[str] = None,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """List all content pieces, optionally filtered."""
    if SocialContentAgent is None:
        raise HTTPException(status_code=503, detail="SocialContentAgent not available")
    agent = SocialContentAgent(db)
    return {"content": agent.list_content(current_user.id, status, platform, content_type)}


@app.get("/social/content/{piece_id}")
async def get_social_content(
    piece_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    if SocialContentAgent is None:
        raise HTTPException(status_code=503, detail="SocialContentAgent not available")
    agent = SocialContentAgent(db)
    piece = agent.get_content(current_user.id, piece_id)
    if not piece:
        raise HTTPException(status_code=404, detail="Content piece not found")
    return piece


@app.put("/social/content/{piece_id}")
async def update_social_content(
    piece_id: int,
    body: SocialContentUpdate,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    if SocialContentAgent is None:
        raise HTTPException(status_code=503, detail="SocialContentAgent not available")
    agent = SocialContentAgent(db)
    updates = {k: v for k, v in body.model_dump().items() if v is not None}
    piece = agent.update_content(current_user.id, piece_id, updates)
    if not piece:
        raise HTTPException(status_code=404, detail="Content piece not found")
    return piece


@app.delete("/social/content/{piece_id}")
async def delete_social_content(
    piece_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    if SocialContentAgent is None:
        raise HTTPException(status_code=503, detail="SocialContentAgent not available")
    agent = SocialContentAgent(db)
    if not agent.delete_content(current_user.id, piece_id):
        raise HTTPException(status_code=404, detail="Content piece not found")
    return {"status": "deleted"}


# ═══════════════════════════════════════════════════════════════════════════
# LINKEDIN PROFILE AUDIT  (standalone — placement TBD)
# ═══════════════════════════════════════════════════════════════════════════

@app.post("/social/linkedin/audit")
async def run_linkedin_audit(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """
    3-Tier Standard LinkedIn Profile Audit (ESCO + Lightcast + Live Market Demand).
    Evaluates the user's headline, summary, and 3-pillar capabilities against top
    executive demand in the active job market and persists a LinkedInProfileAudit record.
    """
    from app.models.database import LinkedInProfileAudit, LinkedInSession, UserProfile, JobOpportunity
    from app.services.ontology import OntologyService, CANONICAL_L2_CAPABILITIES
    from app.services.profile_context import build_master_context

    profile = db.query(UserProfile).filter(UserProfile.user_id == current_user.id).first()
    li_session = db.query(LinkedInSession).filter(LinkedInSession.user_id == current_user.id).first()
    master_ctx = build_master_context(db, current_user.id) or {}

    current_headline = (
        (profile.desired_job_title if profile and profile.desired_job_title else "")
        or master_ctx.get("target_title")
        or ""
    )
    summary_text = (profile.summary if profile and profile.summary else "") or master_ctx.get("summary") or ""
    competency_matrix = master_ctx.get("competency_matrix") or []
    skills_list = master_ctx.get("skills") or []
    experiences = master_ctx.get("experiences") or []

    # 1. Completeness Score (0-100)
    completeness_pts = 0
    if current_headline and len(current_headline) >= 12:
        completeness_pts += 20
    if len(summary_text) >= 250:
        completeness_pts += 25
    elif len(summary_text) >= 100:
        completeness_pts += 15
    if len(competency_matrix) >= 3:
        completeness_pts += 25
    elif len(competency_matrix) >= 1:
        completeness_pts += 12
    if len(experiences) >= 3:
        completeness_pts += 15
    elif len(experiences) >= 1:
        completeness_pts += 8
    if (profile and profile.linkedin_url) or (li_session and li_session.profile_url):
        completeness_pts += 15
    else:
        completeness_pts += 8

    # 2. Check 3-Tier Canonical Capability Coverage against Market Demand
    combined_profile_text = " ".join([
        current_headline,
        summary_text,
        " ".join(str(s) for s in skills_list),
        " ".join(
            " ".join([str(p.get("pillar", ""))] + [str(i) for i in (p.get("items") or [])])
            for p in competency_matrix if isinstance(p, dict)
        ),
        " ".join(
            f"{e.get('position', '')} {e.get('description', '')} {e.get('achievements', '')}"
            for e in experiences if isinstance(e, dict)
        ),
    ])
    user_caps = OntologyService.extract_weighted_capabilities_from_text(combined_profile_text, default_section="responsibility")
    user_cap_codes = set(user_caps.keys())

    # Sample recent active jobs to rank top L2 capabilities in the Swiss market
    from app.services.job_retention import market_corpus
    active_jobs = market_corpus(db).order_by(JobOpportunity.first_seen_at.desc()).limit(150).all()

    market_cap_counts: Dict[str, int] = {}
    for j in active_jobs:
        j_caps = OntologyService.extract_weighted_capabilities_from_text(
            f"{j.title or ''}\n{j.description or ''}"
        )
        for code in j_caps.keys():
            market_cap_counts[code] = market_cap_counts.get(code, 0) + 1

    # Sort canonical L2 capabilities by market demand
    ranked_market_caps = sorted(
        CANONICAL_L2_CAPABILITIES,
        key=lambda c: market_cap_counts.get(c["code"], 0),
        reverse=True,
    )
    top_market_caps = ranked_market_caps[:10]
    covered_top = [c for c in top_market_caps if c["code"] in user_cap_codes]
    missing_top = [c for c in top_market_caps if c["code"] not in user_cap_codes]

    visibility_score = min(100, int(round(35 + (len(covered_top) / max(1, len(top_market_caps))) * 65)))
    overall_score = int(round(0.45 * completeness_pts + 0.55 * visibility_score))

    # Build Suggested 3-Tier Headline (Executive Title + Top 3 Canonical Pillars/Capabilities)
    top_l2_labels = [c["label"].split("(")[0].strip() for c in (covered_top[:3] or top_market_caps[:3])]
    # From this user's own target title and covered capabilities only; the
    # fallback and the fixed tail were one user's positioning.
    base_role = current_headline.split("|")[0].split("•")[0].strip()
    suggested_headline = " | ".join(x for x in (base_role, " • ".join(top_l2_labels)) if x)

    # Build Gaps & Actionable Recommendations
    gaps = []
    for c in missing_top[:4]:
        demand_cnt = market_cap_counts.get(c["code"], 0)
        pct = int(round(100 * demand_cnt / max(1, len(active_jobs)))) if active_jobs else 25
        gaps.append({
            "capability_code": c["code"],
            "capability": c["label"],
            "pillar": c["pillar"],
            "market_demand_pct": max(pct, 12),
            "sample_keywords": (c.get("keywords") or [])[:4],
        })

    action_items = [
        f"Update your LinkedIn Headline to include high-demand canonical terms: '{suggested_headline}'",
        f"Your profile covers {len(covered_top)}/{len(top_market_caps)} of the top 10 Swiss Executive IT capabilities ({visibility_score}% Search Visibility).",
    ]
    if gaps:
        top_gap_names = ", ".join(g["capability"] for g in gaps[:2])
        action_items.append(f"Add explicit proof points in your LinkedIn About & Experience sections for: {top_gap_names}.")
    if len(summary_text) < 250:
        action_items.append("Expand your Executive Summary to 250+ characters with quantified business outcomes (CHF/EUR budget, team scale, global scope).")
    action_items.append("Pin your 3-Pillar Executive Competency Matrix capabilities in your LinkedIn 'About' section for recruiter Boolean search matching.")

    audit = LinkedInProfileAudit(
        user_id=current_user.id,
        overall_score=overall_score,
        completeness_score=completeness_pts,
        visibility_score=visibility_score,
        keyword_score=visibility_score,
        headline_current=current_headline,
        headline_suggested=suggested_headline,
        about_current=summary_text[:1000] if summary_text else "",
        about_suggested="",
        keywords_present=json.dumps([str(s) for s in skills_list[:25]]),
        keywords_missing=json.dumps([g["capability"] for g in gaps]),
        gaps=json.dumps(gaps),
        action_items=json.dumps(action_items),
    )
    db.add(audit)
    db.commit()
    db.refresh(audit)

    return {
        "audit": {
            "id": audit.id,
            "audited_at": audit.audited_at.isoformat(),
            "overall_score": audit.overall_score,
            "completeness_score": audit.completeness_score,
            "visibility_score": audit.visibility_score,
            "headline_current": audit.headline_current,
            "headline_suggested": audit.headline_suggested,
            "gaps": gaps,
            "action_items": action_items,
        }
    }


@app.get("/social/linkedin/audit/latest")
async def get_latest_linkedin_audit(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Return the most recent audit for this user, if any."""
    from app.models.database import LinkedInProfileAudit
    audit = db.query(LinkedInProfileAudit).filter(
        LinkedInProfileAudit.user_id == current_user.id
    ).order_by(LinkedInProfileAudit.audited_at.desc()).first()
    if not audit:
        return {"audit": None}
    raw_gaps = audit.gaps
    if isinstance(raw_gaps, str):
        try:
            raw_gaps = json.loads(raw_gaps)
        except Exception:
            raw_gaps = []
    raw_actions = audit.action_items
    if isinstance(raw_actions, str):
        try:
            raw_actions = json.loads(raw_actions)
        except Exception:
            raw_actions = []
    return {"audit": {
        "id": audit.id,
        "audited_at": audit.audited_at.isoformat(),
        "overall_score": audit.overall_score,
        "completeness_score": audit.completeness_score,
        "visibility_score": audit.visibility_score,
        "headline_current": audit.headline_current,
        "headline_suggested": audit.headline_suggested,
        "gaps": raw_gaps or [],
        "action_items": raw_actions or [],
    }}

@app.get("/social/platforms")
async def get_social_platforms(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Return the user's social platform configurations."""
    from app.models.database import UserSocialPlatformConfig
    configs = db.query(UserSocialPlatformConfig).filter(
        UserSocialPlatformConfig.user_id == current_user.id
    ).all()
    return {"platforms": [
        {
            "platform": c.platform,
            "enabled": c.enabled,
            "automation_type": c.automation_type,
            "platform_handle": c.platform_handle,
            "platform_url": c.platform_url,
        } for c in configs
    ]}


@app.post("/social/platforms")
async def save_social_platforms(
    payload: dict,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Upsert social platform configurations for the user."""
    from app.models.database import UserSocialPlatformConfig
    platforms = payload.get("platforms", [])
    for entry in platforms:
        p = entry.get("platform")
        if not p:
            continue
        existing = db.query(UserSocialPlatformConfig).filter(
            UserSocialPlatformConfig.user_id == current_user.id,
            UserSocialPlatformConfig.platform == p,
        ).first()
        if existing:
            existing.enabled = entry.get("enabled", existing.enabled)
            existing.automation_type = entry.get("automation_type", existing.automation_type)
            existing.platform_handle = entry.get("platform_handle", existing.platform_handle)
            existing.platform_url = entry.get("platform_url", existing.platform_url)
        else:
            db.add(UserSocialPlatformConfig(
                user_id=current_user.id,
                platform=p,
                enabled=entry.get("enabled", False),
                automation_type=entry.get("automation_type", "none"),
                platform_handle=entry.get("platform_handle"),
                platform_url=entry.get("platform_url"),
            ))
    db.commit()
    return {"status": "saved"}

# --- END SOCIAL VISIBILITY ENDPOINTS ---

# ═══════════════════════════════════════════════════════════════════════════
# AUTO-APPLY SETTINGS & ACCOUNT MANAGEMENT
# ═══════════════════════════════════════════════════════════════════════════

from app.models.database import AutoApplyCredential, AutoApplyAccount
from app.models.schemas import (
    AutoApplySettingsRequest, AutoApplySettingsResponse,
    AutoApplyAccountCreate, AutoApplyAccountResponse,
    InterventionRequest,
)
from app.utils.security import encrypt_value, decrypt_value, mask_password, is_encrypted_at_rest


from app.services.portal_defaults import DEFAULT_PORTAL_QUESTIONNAIRE, PROFILE_OWNED_KEYS  # one table (§0.5)


def _parse_portal_defaults(creds: Optional[AutoApplyCredential]) -> Dict[str, Any]:
    out = dict(DEFAULT_PORTAL_QUESTIONNAIRE)
    if creds and creds.other_credentials_enc:
        try:
            raw = creds.other_credentials_enc
            try:
                # Plain JSON is not a token: decrypting it logged a false "Decryption failed".
                raw = (decrypt_value(raw) or raw) if is_encrypted_at_rest(raw) else raw
            except Exception:
                pass
            parsed = json.loads(raw)
            if isinstance(parsed, dict):
                pd = parsed.get("portal_defaults", parsed)
                if isinstance(pd, dict):
                    for k, v in pd.items():
                        if v is not None and str(v).strip() != "":
                            out[k] = v
        except Exception:
            pass
    return out


def _with_profile_facts(db: Session, user_id: int, portal_defs: Dict[str, Any]) -> Dict[str, Any]:
    """Portal defaults as shown in the form, with gender and salutation read from
    the profile — their only owner (§0.5)."""
    out = {k: v for k, v in (portal_defs or {}).items() if k not in PROFILE_OWNED_KEYS}
    prof = db.query(UserProfile).filter(UserProfile.user_id == user_id).first()
    for k in PROFILE_OWNED_KEYS:
        out[k] = (getattr(prof, k, None) or "") if prof else ""
    return out


async def _fetch_linkedin_after_credentials_change(user_id: int) -> None:
    """Verify the sign-in first (seconds — the page polls /linkedin/status for
    the verdict), then fetch jobs in the same background task."""
    try:
        ok, msg = await run_linkedin_isolated(lambda s: _li_browser.verify_login(s, user_id))
        logger.info(f"[LinkedIn] sign-in check, user {user_id}: ok={ok} — {msg[:120]}")
        if ok:
            ok2, msg2, n = await run_linkedin_isolated(lambda s: _li_browser.fetch_jobs(s, user_id))
            logger.info(f"[LinkedIn] fetch after sign-in, user {user_id}: ok={ok2} new={n} — {msg2[:120]}")
    except Exception as e:
        logger.warning(f"[LinkedIn] sign-in check failed: {e}")


@app.get("/auto-apply/settings", response_model=AutoApplySettingsResponse)
async def get_auto_apply_settings(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Fetch auto-apply credential configuration (passwords masked), with LinkedInSession fallback."""
    from app.models.database import LinkedInSession
    creds = db.query(AutoApplyCredential).filter(
        AutoApplyCredential.user_id == current_user.id
    ).first()
    li_sess = db.query(LinkedInSession).filter(
        LinkedInSession.user_id == current_user.id
    ).first()

    li_user = (creds.linkedin_username if creds and creds.linkedin_username else "") or (
        decrypt_value(li_sess.linkedin_email_enc) if (li_sess and li_sess.linkedin_email_enc) else ""
    )
    li_pw_plain = (
        decrypt_value(creds.linkedin_password_enc) if (creds and creds.linkedin_password_enc) else ""
    ) or (
        decrypt_value(li_sess.linkedin_pw_enc) if (li_sess and li_sess.linkedin_pw_enc) else ""
    )
    em_pw_plain = decrypt_value(creds.email_password_enc) if (creds and creds.email_password_enc) else ""
    li_pw_set = bool(li_pw_plain or (creds and creds.linkedin_password_enc) or (li_sess and li_sess.linkedin_pw_enc))
    portal_defs = _parse_portal_defaults(creds)

    if not creds and not li_sess:
        return AutoApplySettingsResponse(configured=False,
                                         portal_defaults=_with_profile_facts(db, current_user.id, portal_defs))

    return AutoApplySettingsResponse(
        configured=True,
        linkedin_url=(creds.linkedin_url if creds else None) or (li_sess.profile_url if li_sess else None),
        linkedin_username=li_user or None,
        linkedin_password_set=li_pw_set,
        email_username=(creds.email_username if creds else None) or current_user.email,
        email_password_set=bool(em_pw_plain or (creds and creds.email_password_enc)),
        llm_provider=(creds.llm_provider or "gemini") if creds else "gemini",
        portal_defaults=_with_profile_facts(db, current_user.id, portal_defs),
        password_reveal_consent=bool(creds and creds.password_reveal_consent_at),
    )


def _password_reveal_consented(db: Session, user_id: int) -> bool:
    creds = db.query(AutoApplyCredential).filter(AutoApplyCredential.user_id == user_id).first()
    return bool(creds and creds.password_reveal_consent_at)


@app.post("/auto-apply/settings/password-reveal-consent")
async def set_password_reveal_consent(
    payload: dict,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """
    Record (or withdraw) the user's consent to see their saved passwords in the
    app. The owner keeps their passwords here and asked to see them; showing a
    secret back is a deliberate choice, so it is asked once, timestamped, and can
    be withdrawn. Passwords stay Fernet-encrypted at rest either way.
    """
    allow = bool((payload or {}).get("consent"))
    creds = db.query(AutoApplyCredential).filter(AutoApplyCredential.user_id == current_user.id).first()
    if not creds:
        creds = AutoApplyCredential(user_id=current_user.id)
        db.add(creds)
    creds.password_reveal_consent_at = datetime.utcnow() if allow else None
    db.commit()
    return {"consent": allow, "consented_at": creds.password_reveal_consent_at.isoformat() if allow else None}


@app.get("/auto-apply/settings/password/{which}")
async def reveal_saved_password(
    which: str,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """
    The saved LinkedIn or e-mail password, for its owner, on an explicit click.

    The owner asked to be able to see their saved passwords (the app is where
    they keep them). It is served only here: authenticated, owner-scoped, one
    secret per request, never cached — not on every page load inside the
    settings payload, which is where it used to travel (§0.11).
    """
    from fastapi.responses import JSONResponse
    from app.models.database import LinkedInSession
    if which not in ("linkedin", "email"):
        raise HTTPException(status_code=404, detail="Unknown password")
    if not _password_reveal_consented(db, current_user.id):
        raise HTTPException(status_code=403, detail="consent_required")
    creds = db.query(AutoApplyCredential).filter(AutoApplyCredential.user_id == current_user.id).first()
    pw = ""
    if which == "linkedin":
        li = db.query(LinkedInSession).filter(LinkedInSession.user_id == current_user.id).first()
        enc = (li.linkedin_pw_enc if li and li.linkedin_pw_enc else None) or (creds.linkedin_password_enc if creds else None)
    else:
        enc = creds.email_password_enc if creds else None
    if enc:
        try:
            pw = decrypt_value(enc) or ""
        except Exception:
            pw = ""
    if not pw:
        raise HTTPException(status_code=404, detail="No password is saved.")
    return JSONResponse({"password": pw}, headers={"Cache-Control": "no-store", "Pragma": "no-cache"})


@app.post("/auto-apply/test-email")
async def test_auto_apply_email(
    payload: Optional[dict] = None,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Test IMAP email verification login using either provided form fields or stored encrypted credentials."""
    from app.services.email_verification import EmailVerificationService
    creds = db.query(AutoApplyCredential).filter(
        AutoApplyCredential.user_id == current_user.id
    ).first()

    body = payload or {}
    email_user = (body.get("email_username") or "").strip() or (creds.email_username if creds else "") or current_user.email
    email_pass = body.get("email_password") or (decrypt_value(creds.email_password_enc) if (creds and creds.email_password_enc) else "")

    if not email_user or not email_pass:
        raise HTTPException(status_code=400, detail="Please enter or save your Application Email address and password first.")

    svc = EmailVerificationService(email_user, email_pass)
    loop = asyncio.get_event_loop()
    result = await loop.run_in_executor(None, svc.test_connection)
    return result


@app.post("/auto-apply/clear-credentials")
async def clear_auto_apply_credentials(
    payload: Optional[dict] = None,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Clear/reset stored Auto-Apply & LinkedIn credentials so the user can enter fresh passwords cleanly."""
    from app.models.database import LinkedInSession
    target = (payload or {}).get("target", "all")  # "all" | "linkedin" | "email"

    creds = db.query(AutoApplyCredential).filter(AutoApplyCredential.user_id == current_user.id).first()
    li_sess = db.query(LinkedInSession).filter(LinkedInSession.user_id == current_user.id).first()

    if target in ("all", "linkedin"):
        if creds:
            creds.linkedin_password_enc = ""
        if li_sess:
            li_sess.linkedin_pw_enc = None
            li_sess.cookies_enc = None
            li_sess.is_valid = False
    if target in ("all", "email"):
        if creds:
            creds.email_password_enc = ""

    db.commit()
    return {"status": "cleared", "target": target}


@app.post("/auto-apply/settings")
async def save_auto_apply_settings(
    payload: AutoApplySettingsRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Save/update auto-apply credentials, or handle action='test_email' / 'clear_*' even if server wasn't restarted for new routes."""
    creds = db.query(AutoApplyCredential).filter(
        AutoApplyCredential.user_id == current_user.id
    ).first()

    # Support inline actions (test_email / clear_*) on the existing /auto-apply/settings POST route
    if payload.action == "test_email":
        from app.services.email_verification import EmailVerificationService
        email_user = (payload.email_username or "").strip() or (creds.email_username if creds else "") or current_user.email
        email_pass = payload.email_password or (decrypt_value(creds.email_password_enc) if (creds and creds.email_password_enc) else "")
        if not email_user or not email_pass:
            return {"ok": False, "server": None, "message": "Please enter or save your Application Email address and password first."}
        svc = EmailVerificationService(email_user, email_pass)
        loop = asyncio.get_event_loop()
        return await loop.run_in_executor(None, svc.test_connection)

    if payload.action and payload.action.startswith("clear"):
        from app.models.database import LinkedInSession
        target = payload.action.replace("clear_", "") or "all"
        li_sess = db.query(LinkedInSession).filter(LinkedInSession.user_id == current_user.id).first()
        if target in ("all", "linkedin"):
            if creds:
                creds.linkedin_password_enc = ""
            if li_sess:
                li_sess.linkedin_pw_enc = None
                li_sess.cookies_enc = None
                li_sess.is_valid = False
        if target in ("all", "email"):
            if creds:
                creds.email_password_enc = ""
        db.commit()
        return {"status": "cleared", "target": target}

    if not creds:
        creds = AutoApplyCredential(user_id=current_user.id)
        db.add(creds)

    if payload.linkedin_url is not None:
        creds.linkedin_url = payload.linkedin_url
    if payload.linkedin_username is not None:
        creds.linkedin_username = payload.linkedin_username
    if payload.linkedin_password is not None:
        creds.linkedin_password_enc = encrypt_value(payload.linkedin_password) if payload.linkedin_password else ""
    if payload.email_username is not None:
        creds.email_username = payload.email_username
    if payload.email_password is not None:
        creds.email_password_enc = encrypt_value(payload.email_password) if payload.email_password else ""
    if payload.llm_provider is not None and payload.llm_provider in ("gemini", "claude"):
        creds.llm_provider = payload.llm_provider
    if payload.portal_defaults is not None and isinstance(payload.portal_defaults, dict):
        incoming = dict(payload.portal_defaults)
        # Gender and salutation belong to the profile, their only owner (§0.5).
        # The questionnaire kept a second copy, so a choice made here never
        # reached the profile the agent reads, and the form showed "choose".
        profile_facts = {k: incoming.pop(k) for k in PROFILE_OWNED_KEYS if k in incoming}
        if profile_facts:
            prof = db.query(UserProfile).filter(UserProfile.user_id == current_user.id).first()
            if prof is not None:
                for k, v in profile_facts.items():
                    setattr(prof, k, (v or "").strip() or None)
        merged_defs = _parse_portal_defaults(creds)
        merged_defs.update({k: v for k, v in incoming.items() if v is not None})
        for k in PROFILE_OWNED_KEYS:
            merged_defs.pop(k, None)
        creds.other_credentials_enc = json.dumps({"portal_defaults": merged_defs})

    # LinkedIn credentials go through the LinkedIn service, the one place that
    # decides whether they changed (and so whether the session must sign in
    # again). Writing the session row directly left a "password rejected" state
    # in place, so a corrected password was never tried (2026-12-01).
    li_changed = False
    li_status = None
    if payload.linkedin_username or payload.linkedin_password:
        from app.models.database import LinkedInSession
        li_sess = db.query(LinkedInSession).filter(LinkedInSession.user_id == current_user.id).first()
        li_email = (payload.linkedin_username or "").strip() or (
            decrypt_value(li_sess.linkedin_email_enc) if (li_sess and li_sess.linkedin_email_enc) else "") or (
            creds.linkedin_username or "")
        li_pw = payload.linkedin_password or (
            decrypt_value(li_sess.linkedin_pw_enc) if (li_sess and li_sess.linkedin_pw_enc) else "") or (
            decrypt_value(creds.linkedin_password_enc) if creds.linkedin_password_enc else "")
        if li_email and li_pw:
            before = li_sess.session_state if li_sess else None
            db.flush()   # save_credentials looks this row up; never insert a second one
            _li_browser.save_credentials(db, current_user.id, li_email, li_pw)
            li_sess = db.query(LinkedInSession).filter(LinkedInSession.user_id == current_user.id).first()
            li_changed = bool(li_sess and li_sess.session_state == "credentials_changed" and before != "credentials_changed")
            from app.services.linkedin_browser import credentials_rejected
            li_status = "changed" if li_changed else (
                "unchanged_rejected" if (li_sess and credentials_rejected(li_sess.session_message or "")) else "unchanged")

    creds.updated_at = datetime.utcnow()
    db.commit()
    db.refresh(creds)

    # A new e-mail password is verified the moment it is stored: the inbox
    # watcher and every portal verification step depend on it, and finding out
    # at the next application is too late (2026-12-01).
    email_status = None
    if payload.email_password:
        from app.services.email_verification import EmailVerificationService
        from app.services.system_issues import raise_issue, resolve_issue
        em_user = (creds.email_username or "").strip() or current_user.email
        try:
            res = await asyncio.get_event_loop().run_in_executor(
                None, EmailVerificationService(em_user, payload.email_password).test_connection)
        except Exception as e:
            res = {"ok": False, "message": f"Could not test the mailbox: {e}"}
        email_status = {"ok": bool(res.get("ok")), "message": (res.get("message") or "")[:300]}
        try:
            if email_status["ok"]:
                resolve_issue(db, "email_login")
            else:
                raise_issue(db, "email_login", "Application mailbox cannot be read",
                            f"{email_status['message']} Update the application e-mail password in "
                            "Auto-Application Settings.")
            db.commit()
        except Exception:
            pass

    if li_changed:
        # Check the new credentials now; the page polls /linkedin/status and
        # shows the verdict inline within about half a minute.
        _li_browser._record_session_state(db, current_user.id, "checking", "Checking the LinkedIn sign-in…")
        asyncio.get_event_loop().create_task(_fetch_linkedin_after_credentials_change(current_user.id))

    return AutoApplySettingsResponse(
        configured=True,
        linkedin_url=creds.linkedin_url,
        linkedin_username=creds.linkedin_username,
        linkedin_password_set=bool(creds.linkedin_password_enc),
        email_username=creds.email_username,
        email_password_set=bool(creds.email_password_enc),
        llm_provider=creds.llm_provider or "gemini",
        portal_defaults=_with_profile_facts(db, current_user.id, _parse_portal_defaults(creds)),
        linkedin_status=li_status if payload.linkedin_password else None,
        email_status=email_status,
        password_reveal_consent=bool(creds.password_reveal_consent_at),
    )


@app.get("/auto-apply/portal-metrics")
async def get_portal_metrics(
    days: int = Query(30, ge=1, le=365),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """
    How well automated applying works, per ATS platform (portal_events).

    The success measure: was the account created correctly the FIRST time, and
    was the application then submitted without a human? A platform that needs
    work shows up here as a low rate with its most common failure.
    """
    from collections import Counter, defaultdict
    from app.models.database import PortalEvent
    since = datetime.utcnow() - timedelta(days=days)
    rows = (db.query(PortalEvent)
            .filter(PortalEvent.user_id == current_user.id, PortalEvent.created_at >= since).all())
    by = defaultdict(lambda: {"register": Counter(), "sign_in": Counter(), "reset": Counter(), "apply": Counter()})
    for r in rows:
        if r.event in ("register", "sign_in", "reset", "apply"):
            by[r.platform][r.event][r.outcome] += 1

    def rate(ok, total):
        return round(100 * ok / total) if total else None

    out = []
    for platform, ev in sorted(by.items()):
        reg_total = sum(ev["register"].values())
        reg_ok = ev["register"]["ok"] + ev["register"]["needs_verification"]
        si_total = sum(ev["sign_in"].values())
        ap_total = sum(ev["apply"].values())
        failures = Counter()
        for k in ("register", "sign_in", "reset", "apply"):
            for outcome, n in ev[k].items():
                if outcome not in ("ok", "needs_verification", "applied"):
                    failures[f"{k}:{outcome}"] += n
        out.append({
            "platform": platform,
            "accounts_created_first_time_pct": rate(reg_ok, reg_total),
            "registrations": reg_total,
            "sign_in_success_pct": rate(ev["sign_in"]["ok"], si_total),
            "sign_ins": si_total,
            "automatic_resets": dict(ev["reset"]),
            "applications_submitted_pct": rate(ev["apply"]["applied"], ap_total),
            "applications": ap_total,
            "top_failures": failures.most_common(3),
        })
    return {"days": days, "platforms": out}


@app.get("/auto-apply/accounts", response_model=List[AutoApplyAccountResponse])
async def get_auto_apply_accounts(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """List all portal accounts created during automation for this user."""
    accounts = db.query(AutoApplyAccount).filter(
        AutoApplyAccount.user_id == current_user.id
    ).order_by(AutoApplyAccount.created_at.desc()).all()
    from app.services.portal_account_mode import modes_for_user
    try:
        modes = modes_for_user(db, current_user.id, accounts)
    except Exception as e:  # a diagnostic must not break the list (§0.8)
        logger.warning(f"Account modes not derived: {e}")
        modes = {}
    out = []
    consented = _password_reveal_consented(db, current_user.id)
    for a in accounts:
        r = AutoApplyAccountResponse.model_validate(a).model_dump()
        m = modes.get(a.id) or {}
        r.update(mode=m.get("mode"), mode_label=m.get("label"), mode_evidence=m.get("evidence"))
        # Shown to its owner only after they agreed to see saved passwords.
        r["password_set"] = bool(a.password)
        if not consented:
            r["password"] = None
        out.append(r)
    return out


@app.post("/auto-apply/accounts", response_model=AutoApplyAccountResponse)
async def add_auto_apply_account(
    payload: AutoApplyAccountCreate,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Manually log a portal account."""
    account = AutoApplyAccount(
        user_id=current_user.id,
        application_id=payload.application_id,
        platform_name=payload.platform_name,
        platform_url=payload.platform_url,
        username=payload.username,
        password=payload.password,
        notes=payload.notes,
    )
    db.add(account)
    db.commit()
    db.refresh(account)
    return account


@app.get("/applications/{id}/status")
async def get_application_status(
    id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """
    Lightweight polling endpoint: returns current status, intervention_message,
    and last 20 log lines for a live auto-apply progress display.
    """
    application = db.query(JobApplication).filter(
        JobApplication.id == id,
        JobApplication.user_id == current_user.id,
    ).first()
    if not application:
        raise HTTPException(status_code=404, detail="Application not found")

    log_lines = []
    try:
        import json as _json
        log_lines = _json.loads(application.auto_apply_log or "[]")[-20:]
    except Exception:
        pass

    # MT-1: the apply browser runs headless, so the page the agent stopped on
    # has to come back to the user as data. `has_screenshot` rather than a path,
    # because the bytes are served by the authenticated route below and the
    # client never needs to know where they sit on disk.
    context = {}
    try:
        import json as _json
        context = _json.loads(application.intervention_context or "{}")
    except Exception:
        pass

    return {
        "id": id,
        "status": application.status,
        "intervention_message": application.intervention_message,
        "log": log_lines,
        "has_screenshot": bool(application.intervention_screenshot_path),
        "page_url": context.get("url"),
        "page_title": context.get("title"),
        "page_fields": context.get("fields") or [],
    }


@app.get("/applications/{id}/intervention/screenshot")
async def get_intervention_screenshot(
    id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """The page the auto-apply agent was looking at when it stopped (MT-1).

    Authenticated and owner-scoped like every other file route (§0.11). This is
    a screenshot of a page the user was signing into, so it may contain their
    own data — it is emphatically not public.
    """
    application = db.query(JobApplication).filter(
        JobApplication.id == id,
        JobApplication.user_id == current_user.id,
    ).first()
    if not application:
        raise HTTPException(status_code=404, detail="Application not found")
    if not application.intervention_screenshot_path:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="No screenshot was captured for this application.",
        )

    path = os.path.abspath(
        str(application.intervention_screenshot_path).replace("\\", "/").lstrip("/")
    )
    base = os.path.abspath(document_service.upload_base_path)
    if os.path.commonpath([path, base]) != base:
        logger.error(f"Application {id} screenshot path escapes upload root: {path}")
        raise HTTPException(status_code=500, detail="Stored file path is invalid")
    if not os.path.exists(path):
        raise HTTPException(
            status_code=status.HTTP_410_GONE,
            detail="The screenshot is no longer on disk.",
        )

    return FileResponse(
        path,
        media_type="image/png",
        headers={
            "Content-Disposition": 'inline; filename="intervention.png"',
            "X-Content-Type-Options": "nosniff",
            "Cache-Control": "private, max-age=0, no-store",
            "Content-Security-Policy": "default-src 'none'; sandbox",
        },
    )


@app.post("/applications/{id}/intervention")
async def handle_intervention(
    id: int,
    payload: InterventionRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """
    Receives user response to an automation blocker.
    Stores the response data so the agent can read it and resume.
    """
    application = db.query(JobApplication).filter(
        JobApplication.id == id,
        JobApplication.user_id == current_user.id,
    ).first()
    if not application:
        raise HTTPException(status_code=404, detail="Application not found")

    import json as _json
    existing = _json.loads(application.auto_apply_log or "[]")
    # The answer is not echoed into the log: it may be a one-time code, and the
    # log is shown back in the UI and kept.
    existing.append(
        f"User action: {payload.action}"
        + (" (with a response)" if payload.intervention_data else "")
    )
    application.auto_apply_log = _json.dumps(existing[-50:])

    if payload.action == "abort":
        application.status = "draft"
        application.intervention_message = "Automation aborted by user."
        db.commit()
        return {
            "status": "ok",
            "application_status": application.status,
            "message": "Intervention processed: abort",
        }

    # ── resume ────────────────────────────────────────────────────────────
    # AA-RESUME-1. This used to store the answer, set status to `applying`,
    # and stop — nothing read the answer and nothing restarted the run. The
    # browser context had closed long before, so the application then sat in
    # `applying` until the next click was refused as "already running".
    #
    # A resume is now a new run with the user's answer attached. A fresh
    # browser cannot reuse a CAPTCHA answer, but it *can* use a verification
    # code or activation link: the orchestrator's email-verification step reads
    # it before falling back to the inbox, and the agent clears it after one
    # run so a stale code is never re-typed.
    from app.services.task_runner import find_active
    from app.services.job_tasks import APPLY_BROWSER_TASK_TYPES

    # Resume relaunches a run, so it must not become a side door around the
    # gates `POST /apply` enforces — above all the §0.9 grounding gate. Only
    # an application that is actually paused may resume.
    if application.status not in ("requires_intervention", "applying"):
        db.commit()
        raise HTTPException(
            status_code=409,
            detail={
                "error_code": "not_paused",
                "message": f"This application is '{application.status}', not waiting "
                           f"for your input, so there is nothing to resume. Use "
                           f"Auto-Apply instead.",
            },
        )

    active = find_active(db, current_user.id, APPLY_BROWSER_TASK_TYPES)
    if active:
        db.commit()
        raise HTTPException(
            status_code=409,
            detail={
                "error_code": "apply_already_running",
                "message": "Another auto-apply is already running for your account.",
                "task_id": active.id,
            },
        )
    application.auto_apply_intervention_data = (payload.intervention_data or "").strip() or None
    started = _launch_auto_apply(db, current_user.id, application)
    return {
        "status": "ok",
        "application_status": application.status,
        "task_id": started["task_id"],
        "message": "Resumed — auto-apply is running again"
                   + (" with your response." if payload.intervention_data else "."),
    }


# ═══════════════════════════════════════════════════════════════════════════

# Mount uploads directory to serve files
# ── Market Intelligence & Profile Aligner Endpoints ──────────────────────────

class MarketIntelAnalyzeRequest(BaseModel):
    role_family: str = "management_exec"
    theme_key: str = "ai_in_business"
    title_keywords: Optional[str] = None
    body_keywords: Optional[str] = None
    run_llm: bool = True


class MarketIntelApplyRequest(BaseModel):
    report_id: Optional[int] = None
    desired_job_title: Optional[str] = None
    summary: Optional[str] = None
    skills: Optional[List[Any]] = None
    experience_bullets: Optional[List[Dict[str, Any]]] = None


@app.get("/market-intelligence/presets")
async def get_market_intelligence_presets(
    current_user: User = Depends(get_current_user),
):
    """Return available Role Family and Theme presets for the Market Radar."""
    from app.services.market_intelligence import ROLE_FAMILIES, THEME_PRESETS
    return {
        "role_families": [
            {"key": k, "label": v["label"]}
            for k, v in ROLE_FAMILIES.items()
        ],
        "theme_presets": [
            {"key": k, "label": v["label"], "description": v.get("description", "")}
            for k, v in THEME_PRESETS.items()
        ],
    }


@app.post("/market-intelligence/analyze")
async def analyze_market_intelligence(
    payload: MarketIntelAnalyzeRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """
    Scan the live job catalogue for a Role Family x Theme cohort, compute
    competency prevalence and profile gaps, and generate grounded profile
    alignment proposals.
    """
    from app.services.market_intelligence import MarketIntelligenceService
    svc = MarketIntelligenceService(db)
    return await svc.analyze_and_save(
        user_id=current_user.id,
        role_family=payload.role_family,
        theme_key=payload.theme_key,
        title_keywords=payload.title_keywords,
        body_keywords=payload.body_keywords,
        run_llm=payload.run_llm,
    )


@app.get("/market-intelligence/reports")
async def list_market_intelligence_reports(
    limit: int = 10,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Return recent saved Market Intelligence reports for the current user."""
    from app.models.database import MarketIntelligenceReport
    from app.services.market_intelligence import MarketIntelligenceService

    rows = (
        db.query(MarketIntelligenceReport)
        .filter(MarketIntelligenceReport.user_id == current_user.id)
        .order_by(MarketIntelligenceReport.created_at.desc())
        .limit(limit)
        .all()
    )
    return [MarketIntelligenceService.format_report(r, db=db) for r in rows]


@app.post("/market-intelligence/apply-upgrades")
async def apply_market_intelligence_upgrades(
    payload: MarketIntelApplyRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """
    Apply user-approved profile upgrades (Target Role, Executive Summary,
    Skills, and Experience Bullets) to the Master Profile and re-align all
    live jobs so alignment scores immediately reflect the evolved profile.
    """
    from app.services.market_intelligence import MarketIntelligenceService
    svc = MarketIntelligenceService(db)
    res = await svc.apply_profile_upgrades(
        user_id=current_user.id,
        payload=payload.dict(exclude_unset=True),
    )
    try:
        _li_browser.align_jobs(db, current_user.id)
    except Exception as e:
        logger.debug(f"LinkedIn align_jobs hook in apply_profile_upgrades skipped: {e}")
    return res


# NOTE: `uploads/` is deliberately **not** mounted as StaticFiles.
#
# It used to be (`app.mount("/uploads", StaticFiles(directory="uploads"))`), and
# that single line meant every user's CV, certificate and photo was downloadable
# by anyone who could reach the port — no token, no session. The stored filename
# is a UUID, but the app published it (`profile_picture_url`, and the Documents
# tab built the URL client-side), so it was not a secret either.
#
# Private files are served by `GET /documents/{id}/file` below, which
# authenticates and checks ownership. See §0.2: the invalid state — an
# unauthenticated path to private bytes — is now unrepresentable rather than
# merely discouraged.

# ── Frontend, with automatic cache-busting ───────────────────────────────────
#
# index.html referenced `app.js?v=12` with the version hardcoded. Nobody
# remembered to bump it, so every browser that had ever loaded the app kept
# serving a cached `app.js?v=12` and simply did not see new features — the code
# was correct, deployed, and invisible. A version that has to be maintained by
# hand is a version that will be wrong.
#
# The token is now derived from the modification times of the frontend assets,
# so it changes exactly when they do and never otherwise.

frontend_dir = os.path.join(os.getcwd(), 'simple_frontend')


def _asset_version() -> str:
    """Short token that changes whenever a frontend asset changes."""
    import hashlib

    parts = []
    for name in ("app.js", "style.css", "social_visibility.js", "index.html"):
        path = os.path.join(frontend_dir, name)
        try:
            parts.append(f"{name}:{os.path.getmtime(path)}")
        except OSError:
            continue
    return hashlib.md5("|".join(parts).encode()).hexdigest()[:10]


if os.path.exists(frontend_dir):

    @app.get("/", include_in_schema=False)
    async def serve_index():
        """
        index.html with `?v=` rewritten to the current asset version.

        Read and rewritten per request rather than cached in memory: this file
        is edited constantly during development, and an in-process cache would
        reintroduce exactly the staleness this exists to remove. It is one small
        file and the substitution is a regex.
        """
        import re as _re

        from fastapi.responses import HTMLResponse

        index_path = os.path.join(frontend_dir, "index.html")
        try:
            with open(index_path, encoding="utf-8") as fh:
                html = fh.read()
        except OSError as e:
            raise HTTPException(status_code=500, detail=f"Frontend missing: {e}")

        version = _asset_version()
        html = _re.sub(r'(\.(?:js|css))\?v=[^"\']*', rf'\1?v={version}', html)

        # No-store on the HTML itself: it is the document that carries the
        # version token, so caching it would pin the app to an old token and
        # defeat the whole mechanism. The assets it points at stay cacheable.
        return HTMLResponse(html, headers={"Cache-Control": "no-store"})

    app.mount('/', StaticFiles(directory=frontend_dir, html=True), name='frontend')


if __name__ == '__main__':
    import uvicorn
    if sys.platform == 'win32':
        import asyncio
        asyncio.set_event_loop_policy(asyncio.WindowsProactorEventLoopPolicy())
    uvicorn.run("app.main:app", host="0.0.0.0", port=8005, reload=True)
