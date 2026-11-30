"""
Tests for Applying Engine: Structured Job Intelligence, Company Intel, and Multi-Faceted Tailoring.

These tests used to call a real LLM. That made them slow, billable (they were
part of a measured 86 real DeepSeek calls in one suite run), and unsound: three
of them asserted things about a live model's prose, such as that it would not
emit the phrase "proven track record". A model is not a deterministic function,
so that is a coin toss dressed up as an assertion.

They now run against `_stub_llm`, which returns realistic canned payloads. What
is under test is the PLUMBING — that structured intelligence is parsed and
persisted, that status transitions happen, that the completeness score is
computed, and that the post-processing which strips executive fluff actually
runs. The stub deliberately INCLUDES fluff phrases so the sanitiser has
something to remove; asserting it is gone then tests our code rather than the
model's mood.
"""

import pytest
import json
from datetime import datetime, timedelta
from unittest.mock import patch

from app.models.database import JobOpportunity, JobSource, JobApplication, User, UserProfile, UserExperience, UserSkill
from app.services.job_parser_service import JobParserService
from app.services.company_intelligence_service import CompanyIntelligenceService
from agents.job_preparation_agent import JobPreparationAgent


def _fake_generate_json(prompt: str):
    """
    Stand in for LLMAnalysisService.generate_json.

    Routes on the prompt's requested keys, because that is what the caller
    actually depends on — each call site documents its expected shape in the
    prompt itself.
    """
    p = (prompt or "").lower()

    # Tailoring call: CV + cover letter fields.
    if "cover_letter" in p and "tailored_experiences" in p:
        return {
            "tagline": "IT Director | Enterprise Platforms & Cloud Operations",
            # Contains fluff on purpose: the sanitiser must strip it.
            "expertise_summary": (
                "A passionate professional and visionary leader with a proven "
                "track record delivering SAP S/4HANA and AWS platform "
                "modernisation across regulated industries."
            ),
            "tailored_experiences": [
                {
                    "company": "MegaCorp AG",
                    "role": "Head of IT",
                    "start_date": "2019-03",
                    "end_date": "2024-11",
                    "bullets": [
                        "Led a 40-engineer organisation across Basel and Zurich.",
                        "Delivered SAP S/4HANA migration for 12 countries.",
                    ],
                }
            ],
            # Deliberately free of credentials the test fixture's profile does not
            # hold: the claim-grounding gate blocks an unsupported certification,
            # and these tests are about structured intelligence and tone, not
            # grounding (see tests/test_claim_grounding.py for that).
            "tailored_strengths": ["SAP S/4HANA", "AWS", "Agile delivery"],
            "cover_letter": (
                "Dear Hiring Manager,\n\nAs a results-oriented team player with a "
                "proven track record, I am writing regarding the advertised role. "
                "My work has centred on enterprise platform operations and cloud "
                "migration at scale.\n\nSincerely,\nRajeev Sharma"
            ),
        }

    # CV-context parse call.
    if "cv_context" in p or "extract the candidate" in p:
        return {"skills": ["SAP", "AWS"], "years_experience": 18}

    # Structured job intelligence: every CORE_SCHEMA_FIELD populated, so the
    # completeness score is high rather than borderline.
    company = "Novartis"
    if "nestl" in p:
        company = "Nestle"
    elif "roche" in p:
        company = "Roche"

    title = "Senior IT Solution Architect"
    if "head of it operations" in p:
        title = "Head of IT Operations"

    return {
        "job_title": title,
        "company_name": company,
        "location_work_mode": "Basel, Switzerland (Hybrid)",
        "company_profile": f"{company} is a global enterprise headquartered in Switzerland.",
        "must_have_skills": ["SAP S/4HANA", "AWS", "TOGAF"],
        "tech_stack_tools": ["SAP", "AWS", "Kubernetes"],
        "key_responsibilities": [
            "Lead SAP S/4HANA migration and cloud architecture.",
            "Manage a team of 10 solution architects.",
        ],
        "reporting_manager": "Chief Information Officer",
        "compensation_range": "CHF 180,000 - 210,000",
        "company_challenges_and_strategic_focus": [
            "Consolidating fragmented regional ERP estates.",
            "Reducing time-to-market for digital products.",
        ],
    }


@pytest.fixture(autouse=True)
def _stub_llm():
    """
    Every test in this module runs against canned LLM output.

    Autouse rather than opt-in: a test here that reached a real provider would
    reintroduce exactly the cost and flakiness this fixture exists to remove.
    """
    async def _gen(self, prompt):
        return _fake_generate_json(prompt)

    with patch("app.services.llm_analysis.LLMAnalysisService.generate_json", _gen):
        yield


# ═══════════════════════════════════════════════════════════════════════════
# Unit Tests: JobParserService & Completeness Score
# ═══════════════════════════════════════════════════════════════════════════

class TestJobParserService:

    @pytest.mark.asyncio
    async def test_parse_job_description_calculates_completeness(self):
        parser = JobParserService()
        sample_text = """
        Novartis is seeking a Senior IT Solution Architect in Basel, Switzerland (Hybrid).
        Reports to Chief Information Officer.
        Responsibilities:
        - Lead SAP S/4HANA migration and cloud architecture.
        - Manage team of 10 solution architects.
        Requirements:
        - Must have 8+ years experience in SAP, AWS, TOGAF.
        - Fluent English and C1 German.
        Salary range: CHF 180,000 - 210,000.
        """

        intel = await parser.parse_job_description(sample_text, fallback_title="Senior IT Solution Architect", fallback_company="Novartis")

        assert intel["job_title"] in ("Senior IT Solution Architect", "Senior IT Solution Architect in Basel") or "Architect" in intel["job_title"]
        assert intel["company_name"] == "Novartis"
        # All ten CORE_SCHEMA_FIELDS are present in the stub, so this is a
        # test of the scoring arithmetic, not of how chatty a model was.
        assert intel["completeness_score"] == 100
        assert isinstance(intel["tech_stack_tools"], list)
        assert isinstance(intel["company_challenges_and_strategic_focus"], list)

    def test_completeness_score_calculation(self):
        parser = JobParserService()
        empty_schema = {}
        assert parser.calculate_completeness_score(empty_schema) == 0

        partial_schema = {
            "job_title": "IT Director",
            "company_name": "UBS",
            "location_work_mode": "Zurich",
            "must_have_skills": ["Leadership", "Cloud"],
            "tech_stack_tools": ["AWS", "Azure"]
        }
        score = parser.calculate_completeness_score(partial_schema)
        assert score >= 40 and score <= 60


# ═══════════════════════════════════════════════════════════════════════════
# Unit Tests: CompanyIntelligenceService
# ═══════════════════════════════════════════════════════════════════════════

class TestCompanyIntelligenceService:

    @pytest.mark.asyncio
    async def test_get_company_intelligence(self):
        service = CompanyIntelligenceService()
        intel = await service.get_company_intelligence("Logitech", "Head of Digital Transformation", "Consumer Electronics")

        assert intel["company_name"] == "Logitech"
        assert len(intel["company_challenges_and_strategic_focus"]) >= 1
        assert isinstance(intel["company_culture_values"], list)


# ═══════════════════════════════════════════════════════════════════════════
# Integration Tests: JobPreparationAgent & Executive Tone
# ═══════════════════════════════════════════════════════════════════════════

class TestJobPreparationAgentIntegration:

    @pytest.mark.asyncio
    async def test_prepare_application_stores_structured_intelligence(self, db, test_user):
        # Create JobSource & JobOpportunity
        source = JobSource(name="Test Source", url="https://example.com", country="Switzerland", is_active=True)
        db.add(source)
        db.flush()

        opp = JobOpportunity(
            source_id=source.id,
            title="Digital Transformation Lead",
            company="Nestle",
            location="Vevey, Switzerland",
            application_url="https://example.com/job/101",
            description="""
            Nestle is looking for a Digital Transformation Lead in Vevey.
            Reports to Chief Technology Officer.
            Requirements: 8+ years leading SAP S/4HANA, Cloud Infrastructure, and IT Service Management.
            Must have PMP or TOGAF certification. English fluent.
            """,
            is_live=True
        )
        db.add(opp)
        db.flush()

        app = JobApplication(
            user_id=test_user.id,
            job_opportunity_id=opp.id,
            application_url=opp.application_url,
            status="draft"
        )
        db.add(app)
        db.commit()

        agent = JobPreparationAgent(db)
        res = await agent.prepare_application(test_user.id, app.id)

        assert res["status"] == "success"
        assert app.status == "prepared"
        assert app.tailored_cv is not None
        assert app.cover_letter is not None

        # Check structured intelligence was saved to JobOpportunity
        db.refresh(opp)
        assert opp.structured_intelligence is not None
        intel = json.loads(opp.structured_intelligence)
        assert opp.completeness_score > 0
        assert intel["company_name"] in ("Nestle", "Nestlé") or "Nestle" in intel["company_name"]

    @pytest.mark.asyncio
    async def test_executive_tone_negative_constraints(self, db, test_user):
        """Verify tailored CV and Cover Letter maintain an executive, non-flowery tone."""
        source = JobSource(name="Test Source 2", url="https://example.com/2", country="Switzerland", is_active=True)
        db.add(source)
        db.flush()

        opp = JobOpportunity(
            source_id=source.id,
            title="Head of IT Operations",
            company="Roche",
            location="Basel",
            application_url="https://example.com/job/102",
            description="""
            Roche is seeking a Head of IT Operations in Basel, Switzerland.
            Responsible for managing enterprise ITIL services, AWS cloud infrastructure, global service delivery, and leading a team of 15 direct reports across IT engineering and operations.
            Requirements: 10+ years IT operations leadership, AWS, ITIL v4 certification, Agile delivery.
            """,
            is_live=True
        )
        db.add(opp)
        db.flush()

        app = JobApplication(
            user_id=test_user.id,
            job_opportunity_id=opp.id,
            application_url=opp.application_url,
            status="draft"
        )
        db.add(app)
        db.commit()

        agent = JobPreparationAgent(db)
        res = await agent.prepare_application(test_user.id, app.id)
        assert res["status"] == "success"

        cl_lower = app.cover_letter.lower()
        cv_lower = app.tailored_cv.lower()

        # Check negative constraints against fluffy buzzwords
        fluff_terms = ["passionate professional", "visionary leader", "proven track record", "results-oriented team player"]
        for term in fluff_terms:
            assert term not in cl_lower, f"Fluffy term '{term}' found in cover letter"
            assert term not in cv_lower, f"Fluffy term '{term}' found in tailored CV"
