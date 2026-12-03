"""
Shared fixtures for Career Revolution test suite.

Provides:
  - in-memory SQLite session (no real DB touched)
  - pre-built User + UserProfile + skills + experiences
  - auth token for that user
  - FastAPI TestClient with DB and current-user overrides
  - mock factories for LLM, PDF, LinkedIn browser, ExtractionService
"""

import json
import os
import sys
from datetime import datetime, timedelta
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

# ── Path setup so tests run from repo root ───────────────────────────────────
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

# Load .env so CREDENTIAL_ENCRYPTION_KEY and other secrets are available to all tests
from dotenv import load_dotenv
load_dotenv(os.path.join(os.path.dirname(__file__), "..", ".env"))
os.environ["SKIP_AUTO_MIGRATE"] = "1"

# Patch the Windows event-loop policy override before importing main.py
# (the override freezes the policy; that breaks pytest-asyncio's own loop management)
import asyncio
asyncio.set_event_loop_policy = lambda p: None  # neutralise the freeze

from app.models.database import (
    Base, User, UserProfile, UserSkill, UserExperience, UserEducation,
    JobSource, JobOpportunity, JobApplication, LinkedInSession, LinkedInJob,
)
from app.services.auth import get_password_hash, create_access_token, ACCESS_TOKEN_EXPIRE_MINUTES

# ── In-memory DB ─────────────────────────────────────────────────────────────

TEST_DB_URL = "sqlite:///:memory:"


@pytest.fixture(autouse=True)
def _no_production_side_effects(request):
    """
    The test suite must not reach into the real database via app startup.

    `TestClient(app)` fires FastAPI's startup event, which calls
    `reap_orphans()` — and that uses the real `SessionLocal`, not the in-memory
    test session. It was caught marking a LIVE `weekly_capture` run "Interrupted
    by a server restart" while the run was still working: the test suite killed
    the bookkeeping of a production job.

    Same class of leak as the LLM one: a helper that legitimately owns its own
    session for background use is wrong when called from a test. Any new startup
    side effect that touches `SessionLocal` belongs here too.

    A test of reaping itself opts out with @pytest.mark.real_reap_orphans.
    """
    if "real_reap_orphans" in request.keywords:
        yield
        return

    import app.services.task_runner as task_runner

    with patch.object(task_runner, "reap_orphans", lambda: 0):
        yield


@pytest.fixture(autouse=True)
def _no_billable_llm_calls(request):
    """
    No test may reach a real model, and no test may write to the real database.

    This guard exists because both happened. ~20 tests construct
    `JobPreparationAgent(db)` without mocking its LLM, which builds a bridge
    from settings — and once DEEPSEEK_API_KEY was configured, a single suite run
    made **86 billable DeepSeek calls consuming 47,792 input tokens**. The same
    runs wrote `llm_usage` rows and `system_issues` into the production
    `career_revolution.db`, because the budget and issue helpers fall back to
    `SessionLocal()` when handed no session (correct for background workers,
    wrong for tests).

    Sealed at the provider boundary rather than at the network layer, so the
    public `text()`/`vision()` logic still runs and stays under test:

      _deepseek_text / _gemini_vision  -> canned error, never a socket
      check_and_reserve (bridge's ref) -> allow, without touching any DB
      record_tokens                    -> no-op
      _report_unconfigured             -> error dict, no DB write

    Only the bridge module's imported references are patched, so
    `llm_budget.check_and_reserve` itself remains fully exercised by
    tests/test_llm_governance.py with its own in-memory session.

    A test that genuinely wants to spend money opts in with
    @pytest.mark.real_llm.
    """
    if "real_llm" in request.keywords:
        yield
        return

    import agents.core.llm_bridge as bridge_mod
    from app.services.llm_budget import BudgetDecision

    async def _blocked_text(self, prompt, tier):
        return {"error": "LLM disabled in tests", "llm_blocked_by_test": True}

    async def _blocked_vision(self, prompt, image_bytes):
        return {"error": "LLM disabled in tests", "llm_blocked_by_test": True}

    def _allow(provider, prompt="", db=None):
        return BudgetDecision(True, "", provider, 0)

    with patch.object(bridge_mod.LLMBridge, "_deepseek_text", _blocked_text), \
         patch.object(bridge_mod.LLMBridge, "_gemini_vision", _blocked_vision), \
         patch.object(bridge_mod, "check_and_reserve", _allow), \
         patch.object(bridge_mod, "record_tokens", lambda *a, **k: None), \
         patch.object(bridge_mod, "_report_unconfigured",
                      lambda provider, detail: {"error": f"{provider} not configured: {detail}"}):
        yield


@pytest.fixture(autouse=True)
def _stub_jit_liveness(request, monkeypatch):
    """
    Tests must never make outbound HTTP calls implicitly.

    /applications/{id}/prepare and /apply run a just-in-time liveness check
    against the real posting URL. Left unstubbed it reaches the internet from
    the test suite, and the fixtures' placeholder URLs genuinely 404 — which
    turned three passing apply tests into 409s.

    Stubbed to "alive" by default. A test that wants the real behaviour opts in
    with @pytest.mark.liveness_live.
    """
    if "liveness_live" in request.keywords:
        yield
        return
    # Only patch app.main if the test actually uses the `client` fixture or
    # has already imported `app.main` (avoids heavy top-level import when not needed).
    if "app.main" in sys.modules or "client" in request.fixturenames:
        import app.main as main_module
        # monkeypatch, not patch.object: a test that overrides the same name with
        # monkeypatch then undoes in strict LIFO order. Mixing the two let the
        # stub "restore" over the real function and leak into later tests
        # (test_apply_is_blocked_when_posting_is_closed saw the stub, 2026-12-02).
        monkeypatch.setattr(main_module, "_check_job_liveness_jit", lambda db, application: None)
    yield


@pytest.fixture(scope="function")
def db():
    """Fresh in-memory SQLite session per test."""
    engine = create_engine(
        TEST_DB_URL,
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    Session = sessionmaker(autocommit=False, autoflush=False, bind=engine)
    session = Session()
    try:
        yield session
    finally:
        session.close()
        Base.metadata.drop_all(engine)


# ── Seeded user with full profile ────────────────────────────────────────────

@pytest.fixture
def test_user(db):
    """User + UserProfile + skills + experience already in DB."""
    user = User(
        email="testuser@example.com",
        password_hash=get_password_hash("password123"),
        full_name="Alex Mueller",
        is_active=True,
        is_verified=True,
    )
    db.add(user)
    db.flush()

    profile = UserProfile(
        user_id=user.id,
        phone="+41 79 123 45 67",
        location="Zurich, Switzerland",
        summary="Senior IT Director with 15 years in digital transformation.",
        dob="1980-06-01",
        nationality="Swiss",
        marital_status="Married",
        work_auth="EU/Swiss Citizen",
        linkedin_url="https://linkedin.com/in/alexmueller",
        updated_at=datetime.utcnow() - timedelta(days=5),
    )
    db.add(profile)

    # Technical skills
    for skill in ["Python", "Cloud Architecture", "Agile", "SAP"]:
        db.add(UserSkill(user_id=user.id, skill_name=skill, category="technical"))

    # Soft skills
    for skill in ["Leadership", "Communication", "Strategic Thinking"]:
        db.add(UserSkill(user_id=user.id, skill_name=skill, category="soft"))

    # Language
    db.add(UserSkill(user_id=user.id, skill_name="German", category="language", proficiency="native"))
    db.add(UserSkill(user_id=user.id, skill_name="English", category="language", proficiency="fluent"))

    # Experience
    db.add(UserExperience(
        user_id=user.id,
        position="IT Director",
        company="Acme AG",
        start_date=datetime(2018, 1, 1),
        end_date=None,
        description="Led digital transformation.\nReduced costs by 30%.\nManaged 40-person team.",
    ))
    db.add(UserExperience(
        user_id=user.id,
        position="Senior IT Manager",
        company="Beta GmbH",
        start_date=datetime(2014, 3, 1),
        end_date=datetime(2017, 12, 31),
        description="Cloud migration for 5 subsidiaries.\nAgile adoption.",
    ))

    # Education
    db.add(UserEducation(
        user_id=user.id,
        institution="ETH Zurich",
        degree="MSc Computer Science",
        end_date=datetime(2006, 6, 1),
    ))

    db.commit()
    db.refresh(user)
    return user


@pytest.fixture
def auth_token(test_user):
    """Valid JWT for test_user."""
    return create_access_token(
        data={"sub": str(test_user.id)},
        expires_delta=timedelta(minutes=ACCESS_TOKEN_EXPIRE_MINUTES),
    )


@pytest.fixture
def auth_headers(auth_token):
    return {"Authorization": f"Bearer {auth_token}"}


# ── LinkedIn session helpers ─────────────────────────────────────────────────

@pytest.fixture
def linkedin_session(db, test_user):
    """A fresh, valid LinkedIn session for test_user."""
    from app.utils.security import encrypt_value
    row = LinkedInSession(
        user_id=test_user.id,
        linkedin_email_enc=encrypt_value("li@example.com"),
        linkedin_pw_enc=encrypt_value("lipassword"),
        cookies_enc=encrypt_value(json.dumps([{"name": "li_at", "value": "TOKEN", "domain": ".linkedin.com"}])),
        is_valid=True,
        last_login_at=datetime.utcnow() - timedelta(hours=1),
        last_fetch_at=None,
        profile_name="Alex Mueller",
    )
    db.add(row)
    db.commit()
    return row


@pytest.fixture
def stale_linkedin_session(db, test_user):
    """A LinkedIn session that has expired (> 25 days old)."""
    from app.utils.security import encrypt_value
    row = LinkedInSession(
        user_id=test_user.id,
        linkedin_email_enc=encrypt_value("li@example.com"),
        linkedin_pw_enc=encrypt_value("lipassword"),
        cookies_enc=encrypt_value(json.dumps([{"name": "li_at", "value": "OLD_TOKEN", "domain": ".linkedin.com"}])),
        is_valid=True,
        last_login_at=datetime.utcnow() - timedelta(days=30),
        last_fetch_at=None,
        profile_name="Alex Mueller",
    )
    db.add(row)
    db.commit()
    return row


# ── Job / Application helpers ────────────────────────────────────────────────

@pytest.fixture
def job_source(db):
    src = JobSource(
        name="LinkedIn",
        url="https://www.linkedin.com/jobs/",
        source_type="standard_portal",
        country="Switzerland",
        is_active=True,
    )
    db.add(src)
    db.commit()
    return src


@pytest.fixture
def job_opportunity(db, job_source):
    """A JobOpportunity with a full description (no scraping needed)."""
    opp = JobOpportunity(
        source_id=job_source.id,
        title="Head of IT",
        company="MegaCorp AG",
        location="Zurich",
        application_url="https://www.linkedin.com/jobs/view/99999/",
        description=(
            "We are looking for a Head of IT to lead our digital transformation. "
            "Requirements: 10+ years IT leadership, cloud architecture, agile methodologies, "
            "SAP S/4HANA, stakeholder management. Budget responsibility: CHF 10M. "
            "Team of 50 engineers. Reports to CTO. Must have Swiss work authorisation."
        ),
        is_live=True,
    )
    db.add(opp)
    db.commit()
    return opp


@pytest.fixture
def job_opportunity_no_desc(db, job_source):
    """A JobOpportunity with NO description — requires scraping."""
    opp = JobOpportunity(
        source_id=job_source.id,
        title="CTO",
        company="StartupXYZ",
        location="Basel",
        application_url="https://www.linkedin.com/jobs/view/11111/",
        description=None,
        is_live=True,
    )
    db.add(opp)
    db.commit()
    return opp


@pytest.fixture
def draft_application(db, test_user, job_opportunity):
    """A JobApplication in draft state linked to a job with description."""
    app = JobApplication(
        user_id=test_user.id,
        job_opportunity_id=job_opportunity.id,
        application_url=job_opportunity.application_url,
        status="draft",
    )
    db.add(app)
    db.commit()
    return app


@pytest.fixture
def draft_application_no_desc(db, test_user, job_opportunity_no_desc):
    """A JobApplication linked to a job with no description."""
    app = JobApplication(
        user_id=test_user.id,
        job_opportunity_id=job_opportunity_no_desc.id,
        application_url=job_opportunity_no_desc.application_url,
        status="draft",
    )
    db.add(app)
    db.commit()
    return app


@pytest.fixture
def prepared_application(db, test_user, job_opportunity):
    """An application that already has tailored CV and cover letter."""
    app = JobApplication(
        user_id=test_user.id,
        job_opportunity_id=job_opportunity.id,
        application_url=job_opportunity.application_url,
        status="prepared",
        tailored_cv="# Alex Mueller\nIT Director\n\n## EXPERTISE\nLeading IT transformations...",
        cover_letter="Dear Hiring Manager,\n\nI am a perfect fit.\n\n- Reduced costs by 30%\n\nBest,\nAlex",
        cv_path="uploads/1/applications/1/CV.pdf",
        cl_path="uploads/1/applications/1/CL.pdf",
        generated_at=datetime.utcnow() - timedelta(hours=2),
    )
    db.add(app)
    db.commit()
    return app


# ── LLM mock factory ─────────────────────────────────────────────────────────

MOCK_BATTLE_PLAN = {
    "top_skills": ["Cloud Architecture", "IT Leadership", "SAP", "Agile", "Stakeholder Management"],
    "company_voice": "Blue Chip Corporate",
    "keywords": ["digital transformation", "cloud", "SAP S/4HANA", "agile", "IT strategy"],
    "highlight_achievements": ["cost reduction", "team leadership", "cloud migration"],
}

MOCK_TAILORED_CONTENT = {
    "tagline": "IT Director | Digital Transformation Leader",
    "expertise_summary": "Strategic IT Director with 15 years driving digital transformation and cloud migrations.",
    "tailored_experiences": [
        {
            "role": "IT Director",
            "company": "Acme AG",
            "dates": "2018 - Present",
            "bullets": [
                "Led digital transformation programme reducing operational costs by 30%.",
                "Managed cloud migration for 5 business units using agile methodology.",
            ],
        }
    ],
    "tailored_strengths": ["Leadership", "Cloud Architecture", "Strategic Thinking",
                           "Agile", "SAP S/4HANA", "Stakeholder Management",
                           "Budget Management", "Team Building", "Communication",
                           "Problem Solving"],
    "cover_letter": (
        "Dear Hiring Manager,\n\n"
        "I am an experienced IT Director with 15 years leading digital transformation.\n\n"
        "- Reduced costs by 30% through cloud migration at Acme AG\n"
        "- Led 40-person engineering teams across 5 subsidiaries\n"
        "- Delivered SAP S/4HANA rollout on time and under budget\n\n"
        "I am excited by MegaCorp AG's transformation agenda and would welcome an interview.\n\n"
        "Best regards,\nAlex Mueller"
    ),
}

MOCK_AUDIT_APPROVED = {
    "score": 9,
    "feedback": "Excellent alignment with job requirements.",
    "is_approved": True,
    "hallucination_check": [],
    "keyword_saturation": "85%",
}

MOCK_AUDIT_REJECTED = {
    "score": 6,
    "feedback": "Cover letter needs stronger bullet points demonstrating quantifiable achievements.",
    "is_approved": False,
    "hallucination_check": [],
    "keyword_saturation": "60%",
}

MOCK_AUDIT_HALLUCINATION = {
    "score": 7,
    "feedback": "Claims about AWS certification not found in user data.",
    "is_approved": False,
    "hallucination_check": ["AWS Certified Solutions Architect (not in user data)"],
    "keyword_saturation": "70%",
}


def make_mock_llm(battle_plan=None, content=None, audit=None):
    """Return an LLMAnalysisService mock with configurable responses."""
    mock = AsyncMock()
    responses = [
        battle_plan or MOCK_BATTLE_PLAN,
        content or MOCK_TAILORED_CONTENT,
        audit or MOCK_AUDIT_APPROVED,
    ]
    mock.generate_json = AsyncMock(side_effect=responses + [MOCK_TAILORED_CONTENT] * 10)
    return mock


# ── PDF service mock ─────────────────────────────────────────────────────────

def make_mock_pdf():
    mock = AsyncMock()
    mock.create_cv_pdf = AsyncMock(return_value=True)
    mock.create_cl_pdf = AsyncMock(return_value=True)
    return mock


# ── FastAPI TestClient fixture ────────────────────────────────────────────────

@pytest.fixture
def client(db, test_user, auth_token):
    """
    TestClient with:
      - DB overridden to in-memory session
      - current_user overridden to test_user
      - LLM + PDF services mocked so no real API calls are made
    """
    # Import app after path is set up
    import app.main as main_module

    def override_get_db():
        try:
            yield db
        finally:
            pass

    async def override_get_current_user():
        return test_user

    main_module.app.dependency_overrides[main_module.get_db] = override_get_db
    main_module.app.dependency_overrides[main_module.get_current_user] = override_get_current_user

    with TestClient(main_module.app, raise_server_exceptions=False) as c:
        c.headers.update({"Authorization": f"Bearer {auth_token}"})
        yield c

    main_module.app.dependency_overrides.clear()


@pytest.fixture(autouse=True)
def _no_real_portal_fetch():
    """
    ATS identification and consolidator resolution fetch the target page. In
    tests that reached the real jobs.ch (job-room test, 2026-11-30). Sealed to
    "page unavailable"; tests that need a page pass `html=` explicitly.
    Not built on `monkeypatch` (see _no_real_linkedin_guest_api).
    """
    import app.services.ats_identity as ai
    with patch.object(ai, "fetch_page", lambda url, timeout=15: (url, None)):
        yield


@pytest.fixture(autouse=True)
def _no_real_notifications():
    """
    No test may send a real Telegram / WhatsApp message.

    The notifier reads its tokens from the environment, which `.env` populates
    with the owner's real bot. Tests that reached an intervention path called
    notify_action_required for real: observed 2026-11-29 as alerts on the
    owner's phone during test runs, and as test keys ("stub", "still stuck")
    in the production notification_log. Blanking the variables makes the
    notifier report not_configured before it claims a key or opens a socket.
    Not built on `monkeypatch` (see _no_real_linkedin_guest_api).
    """
    import os
    # Import first, blank second: app.main runs load_dotenv(override=True), so its
    # first import put the real token back after this fixture had blanked it — the
    # first test of every run was unsealed (measured 2026-12-02).
    import app.main  # noqa: F401
    blank = {k: "" for k in ("TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID", "CALLMEBOT_API_KEY",
                             "TWILIO_ACCOUNT_SID", "TWILIO_AUTH_TOKEN", "WHATSAPP_PHONE")}
    with patch.dict(os.environ, blank):
        yield


@pytest.fixture(autouse=True)
def _no_real_linkedin_guest_api():
    """
    No test may call LinkedIn's guest API.

    `LinkedInBrowserService._save_jobs` checks each fetched job against the live
    guest API. TC-FETCH-03 therefore depended on what linkedin.com said about
    the fake job ids 1001/1002 that day: on 2026-11-29 it answered "closed", the
    jobs were filtered out, and the test failed with no code change. Tests that
    exercise this method patch it themselves, which overrides this seal.

    Deliberately NOT built on `monkeypatch`: requesting it here instantiates
    monkeypatch before `_stub_jit_liveness`, which reverses teardown order —
    a test that monkeypatches `_check_job_liveness_jit` then "restores" the
    MagicMock stub, and it leaks into every later test (observed: the closed-
    posting 409 test began returning 202).
    """
    from app.services.linkedin_browser import LinkedInBrowserService
    with patch.object(
        LinkedInBrowserService, "_inspect_guest_posting_fast",
        lambda self, jid, *a, **k: {"is_live": True},
    ):
        yield


@pytest.fixture(autouse=True)
def _no_real_background_launch(request):
    """
    No test may start a real background task.

    `task_runner.launch()` opens its **own** `SessionLocal()` — the production
    database — and runs the worker there. A test that reached it handed a task
    id from the in-memory DB to a worker reading the real one. Observed
    2026-11-26: the test task's id was 1, production task #1 (an August
    `enrich_jobs` run) had its timestamps and result overwritten, and the
    worker ran `run_automation(1)` against the user's **real application #1**.
    The grounding gate refused it only because that application happened to be
    `needs_review`; with a `prepared` one it would have launched a real browser
    against a real employer. The error column also held a `MagicMock` error from
    an earlier run, so the leak predates the change that exposed it.

    Launches are recorded on `request.node.launched` instead. A test that
    genuinely needs the runner opts out with @pytest.mark.real_task_launch.
    """
    if "real_task_launch" in request.keywords:
        yield
        return
    import app.services.task_runner as task_runner

    launched = []
    request.node.launched = launched
    with patch.object(task_runner, "launch",
                      lambda task_id, worker: launched.append((task_id, worker))):
        yield


@pytest.fixture(autouse=True)
def _no_real_apply_browser(request):
    """
    No test may drive the real auto-apply browser.

    Found by MT-1's own evidence capture: screenshots of LinkedIn's real sign-in
    page appeared in the user's `uploads/1/applications/1/` during suite runs.
    Some test reached `_run_playwright_in_thread` for real — a live Chromium
    session against linkedin.com from the test suite. Before MT-1 that browser
    was headed, so it would have opened visible windows mid-run.

    The stub raises, so the culprit fails loudly rather than being silently
    faked. Tests that need the session monkeypatch it themselves, which takes
    precedence over this fixture.
    """
    import agents.auto_apply_agent as agent_mod

    def _sealed(*a, **k):
        raise AssertionError(
            f"{request.node.nodeid} reached the real auto-apply browser session. "
            "Monkeypatch agents.auto_apply_agent._run_playwright_in_thread."
        )

    with patch.object(agent_mod, "_run_playwright_in_thread", _sealed):
        yield


@pytest.fixture(autouse=True)
def _uploads_go_to_a_temp_dir(tmp_path, monkeypatch):
    """
    No test may write into the real `uploads/` tree.

    Test user #1 and the instance owner share an id, so every relative write
    under `uploads/1/...` landed in the owner's real folder: tailored-CV and
    cover-letter PDFs from the prepare tests, fake uploads from the security
    tests. Found 2026-11-26 by diffing the folder across a suite run (6 files).

    Works because every writer now reads the one root,
    `settings.upload_base_path`, instead of its own hardcoded "uploads".
    """
    from app.config import settings

    root = str(tmp_path / "uploads")
    monkeypatch.setattr(settings, "upload_base_path", root)
    try:
        import app.main as main_module
        monkeypatch.setattr(main_module.document_service, "upload_base_path", root)
    except Exception:
        pass
    yield


@pytest.fixture(autouse=True)
def _no_real_linkedin_offsite_browser(monkeypatch):
    """resolve_offsite_apply_url_sync drives a real browser against LinkedIn.
    Sealed by default ("Easy Apply" keeps older tests' LinkedIn flow); tests
    that exercise it override this with their own monkeypatch."""
    import app.services.linkedin_browser as lb
    monkeypatch.setattr(lb, "resolve_offsite_apply_url_sync",
                        lambda uid, url, timeout_s=120: {"url": None, "method": None, "easy_apply": True, "note": "sealed"})


@pytest.fixture(autouse=True)
def _no_real_career_site_capture(monkeypatch, request):
    """career_sites.capture_career_site fetches real employer sites (Workday,
    SmartRecruiters, sitemaps). Sealed to an empty report, so ingestion tests
    keep their generic-scraper behaviour; tests marked `real_career_sites`
    exercise the function themselves with faked HTTP."""
    if request.node.get_closest_marker("real_career_sites"):
        return
    import app.services.career_sites as cs
    monkeypatch.setattr(cs, "capture_career_site", lambda *a, **k: cs.CaptureReport(stop_reason="sealed"))


@pytest.fixture(autouse=True)
def _no_real_portal_reader(monkeypatch, request):
    """portal_reader opens browsers and calls jobs.ch, and portal_recipes opens its
    own SessionLocal (the real DB). Sealed; tests marked `real_portal_reader`
    drive them against local pages and the test session."""
    if request.node.get_closest_marker("real_portal_reader"):
        return
    import app.services.portal_reader as pr
    import app.services.portal_recipes as rec

    def _no_browser():
        raise RuntimeError("portal_reader.browser is sealed in tests")
    monkeypatch.setattr(pr, "browser", _no_browser)
    monkeypatch.setattr(pr, "consolidator_fallback", lambda *a, **k: [])
    monkeypatch.setattr(rec, "load", lambda source_id: None)
    monkeypatch.setattr(rec, "learn_due_now", lambda *a, **k: {"sealed": True})
