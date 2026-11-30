"""
Tests for Alignment Density, ATS CV Skill Prioritization, Dynamic Persona Weighting,
and Batch Auto-Prepare / Batch Auto-Apply + needs_review Safety Gate.
"""

import asyncio
import json
import pytest
from datetime import datetime
from unittest.mock import AsyncMock, MagicMock, patch

from app.models.database import (
    JobApplication,
    JobMatch,
    JobOpportunity,
    JobSource,
    UserExperience,
    UserProfile,
    UserSkill,
)
from app.services.profile_governance import ProfileGovernanceService
from agents.job_search_agent.job_finder_agent import JobFinderAgent
from agents.job_preparation_agent import JobPreparationAgent
from agents.auto_apply_agent import AutoApplyAgent


class TestGovernanceFullSkillCoverage:
    """AL-GAME-1: tier3_keywords must include all non-language skills (no limit(10) cap)."""

    def test_governance_includes_all_technical_skills_beyond_ten(self, db, test_user):
        # Add 18 distinct technical skills and 1 language skill
        for i in range(18):
            db.add(UserSkill(
                user_id=test_user.id,
                skill_name=f"EnterpriseSkill{i}",
                category="technical",
            ))
        db.add(UserSkill(
            user_id=test_user.id,
            skill_name="German",
            category="language",
        ))
        db.commit()

        gov = ProfileGovernanceService.get_user_governance(db, test_user.id)
        t3 = gov["tier3_keywords"]

        assert len(t3) >= 18, f"Expected all 18+ technical skills in tier3_keywords, got {len(t3)}"
        assert "EnterpriseSkill17" in t3
        assert "German" not in t3, "Language skills must not pollute tier3 technical keywords"


class TestAlignmentDensityScoring:
    """AL-GAME-2: Graduated skill & description overlap density scoring."""

    def test_five_matched_skills_outranks_single_matched_skill(self, db, test_user):
        p = db.query(UserProfile).filter(UserProfile.user_id == test_user.id).first()
        p.desired_job_title = "IT Director"
        p.desired_location = "Switzerland"
        for sk_name in ("SAP", "Kubernetes", "Terraform", "ServiceNow", "Azure"):
            db.add(UserSkill(user_id=test_user.id, skill_name=sk_name, category="technical"))
        db.commit()
        db.refresh(p)

        agent = JobFinderAgent(db)
        one_hit = agent.explain_alignment_score(
            "Head of IT",
            "Lead our SAP landscape in Zurich.",
            p,
        )
        five_hits = agent.explain_alignment_score(
            "Head of IT",
            "Lead our SAP, Kubernetes, Terraform, ServiceNow and Azure landscape in Zurich.",
            p,
        )

        assert five_hits["components"]["skills"] > one_hit["components"]["skills"]
        assert five_hits["score"] > one_hit["score"]
        assert len(five_hits["matched_skills"]) >= 5
        assert len(one_hit["matched_skills"]) == 1

    def test_deep_experience_vocabulary_overlap_outranks_two_word_overlap(self, db, test_user):
        p = db.query(UserProfile).filter(UserProfile.user_id == test_user.id).first()
        p.desired_job_title = "IT Director"
        db.add(UserExperience(
            user_id=test_user.id,
            company="GlobalCorp",
            position="IT Director",
            start_date=datetime(2020, 1, 1),
            description=(
                "spearheaded architecture transformation modernization consolidation "
                "cybersecurity outsourcing post-merger integration"
            ),
        ))
        db.commit()
        db.refresh(p)

        agent = JobFinderAgent(db)
        shallow = agent.explain_alignment_score(
            "Head of IT",
            "Responsible for architecture transformation.",
            p,
        )
        deep = agent.explain_alignment_score(
            "Head of IT",
            "Responsible for spearheaded architecture transformation modernization "
            "consolidation cybersecurity outsourcing integration.",
            p,
        )

        assert deep["components"]["description"] > shallow["components"]["description"]
        assert deep["score"] > shallow["score"]


class TestATSTailoringUpgrades:
    """PD-TAILOR-1 & PD-TAILOR-2: Dynamic skill prioritization and persona weighting."""

    def test_prioritize_skills_front_loads_job_matches_without_dropping_any(self):
        user_skills = [
            "COBOL Legacy",
            "IT Strategy",
            "ServiceNow",
            "SAP S/4HANA",
            "LangGraph",
            "Vendor Management",
        ]
        battle_plan = {
            "top_skills": ["SAP S/4HANA", "LangGraph"],
            "keywords": ["ServiceNow"],
        }
        structured_intel = {
            "tech_stack_tools": ["SAP S/4HANA", "ServiceNow"],
        }
        jd = "We need a leader experienced in SAP S/4HANA, ServiceNow, and LangGraph."

        ordered = JobPreparationAgent._prioritize_skills_for_job(
            user_skills, jd, battle_plan, structured_intel
        )

        # Must preserve the exact set of grounded skills
        assert set(ordered) == set(user_skills)
        assert len(ordered) == len(user_skills)
        # Job-matched skills must appear before unmatched skills
        assert set(ordered[:3]) == {"SAP S/4HANA", "LangGraph", "ServiceNow"}
        assert ordered[-1] in ("COBOL Legacy", "IT Strategy", "Vendor Management")

    def test_persona_directive_adapts_to_role_archetype(self):
        pharma = JobPreparationAgent._select_persona_directive(
            "Head of IT Operations",
            "Novartis Pharma AG",
            "Lead GxP regulated ERP SAP S/4HANA and global ITIL service delivery in Basel.",
            {"company_profile": "Global pharmaceutical and life sciences leader"},
        )
        assert "REGULATED ENTERPRISE" in pharma

        advisory = JobPreparationAgent._select_persona_directive(
            "Partner Technology Advisory",
            "Deloitte Consulting",
            "Drive commercial client origination, P&L growth, M&A carve-out synergies and vendor outsourcing.",
            {"company_profile": "Management consulting practice"},
        )
        assert "COMMERCIAL, ADVISORY & DEALMAKER" in advisory

        ai_role = JobPreparationAgent._select_persona_directive(
            "VP GenAI & Data Platforms",
            "AI Tech Lab",
            "Build agentic RAG, LLM, machine learning and cloud native data analytics platforms.",
            {"company_profile": "AI innovation leader"},
        )
        assert "AI, DATA & DIGITAL TRANSFORMATION" in ai_role


def _run_sync(coro):
    """Step through an async coroutine that makes no real I/O awaits."""
    try:
        while True:
            coro.send(None)
    except StopIteration as stop:
        return stop.value


class TestNeedsReviewSafetyGateAndBatchWorkers:
    """AA-GATE-1, AA-BATCH-1, AA-BATCH-2."""

    def test_auto_apply_agent_refuses_needs_review_status(self, db, test_user, job_source):
        opp = JobOpportunity(
            source_id=job_source.id,
            title="IT Director",
            company="SafeCo",
            application_url="https://example.com/job/safe-2",
            is_live=True,
        )
        db.add(opp)
        db.flush()

        app_row = JobApplication(
            user_id=test_user.id,
            job_opportunity_id=opp.id,
            application_url=opp.application_url,
            status="needs_review",
            tailored_cv="# CV\nContent",
            cover_letter="Dear Hiring Manager,\n- Bullet",
            grounding_flags=json.dumps([{"term": "GDPR", "severity": "hard"}]),
        )
        db.add(app_row)
        db.commit()

        res = _run_sync(AutoApplyAgent(db).run_automation(app_row.id))
        assert res["status"] == "intervention"
        assert res.get("error_code") == "grounding_review_required"
        db.refresh(app_row)
        assert app_row.status == "needs_review"

        # Also verify the FastAPI route guard in app/main.py contains the 409 check
        with open("app/main.py", "r", encoding="utf-8") as f:
            main_src = f.read()
        assert 'application.status == "needs_review"' in main_src
        assert '"grounding_review_required"' in main_src

    def test_batch_prepare_and_batch_apply_workers(self, db, test_user, job_source):
        from app.services.job_tasks import batch_prepare_worker, batch_apply_worker
        from app.services.job_liveness import JobLivenessService, LivenessVerdict, ALIVE

        opp1 = JobOpportunity(
            source_id=job_source.id,
            title="IT Director",
            company="Alpha AG",
            application_url="https://example.com/job/alpha",
            description="Lead IT strategy and SAP S/4HANA transformation across Switzerland. " * 5,
            is_live=True,
        )
        opp2 = JobOpportunity(
            source_id=job_source.id,
            title="Head of IT",
            company="Beta AG",
            application_url="https://example.com/job/beta",
            description="Lead cloud infrastructure and ServiceNow operations in Basel. " * 5,
            is_live=True,
        )
        db.add_all([opp1, opp2])
        db.flush()

        db.add_all([
            JobMatch(user_id=test_user.id, job_opportunity_id=opp1.id, alignment_score=90, is_eligible=True),
            JobMatch(user_id=test_user.id, job_opportunity_id=opp2.id, alignment_score=82, is_eligible=True),
        ])
        db.commit()

        async def _fake_prepare(self, uid, app_id, job_description_override=None):
            row = db.query(JobApplication).filter(JobApplication.id == app_id).first()
            row.tailored_cv = "# Tailored CV"
            row.cover_letter = "Dear Hiring Manager,\n- Achievement"
            # Mark first as prepared, second as needs_review
            row.status = "prepared" if row.job_opportunity_id == opp1.id else "needs_review"
            db.commit()
            return {"status": "success"}

        handle = MagicMock()
        alive_verdict = LivenessVerdict(status=ALIVE, tier="http_200", reason="ok")

        with patch.object(JobLivenessService, "check", return_value=alive_verdict), \
             patch.object(JobPreparationAgent, "prepare_application", _fake_prepare):
            prep_res = _run_sync(batch_prepare_worker(handle, db, test_user.id, min_score=75, limit=5))

        assert prep_res["attempted"] == 2
        assert prep_res["prepared"] == 1
        assert prep_res["needs_review"] == 1

        async def _fake_run_auto(self, app_id):
            row = db.query(JobApplication).filter(JobApplication.id == app_id).first()
            row.status = "applied"
            db.commit()
            return {"status": "applied", "message": "Submitted"}

        with patch.object(JobLivenessService, "check", return_value=alive_verdict), \
             patch.object(AutoApplyAgent, "run_automation", _fake_run_auto):
            apply_res = _run_sync(batch_apply_worker(handle, db, test_user.id, limit=5))

        # Only the 1 'prepared' app may be auto-applied; the 'needs_review' one must be skipped
        assert apply_res["attempted"] == 1
        assert apply_res["applied"] == 1
        assert apply_res["skipped_needs_review"] == 1


class TestBatchStopsOnLlmRefusal:
    """A loop-guard refusal used to be invisible to the batch: it only stopped on
    a message containing 'daily'+'limit'+'reached', so a 'refused as a retry
    loop' refusal let every remaining application launch a browser and get
    refused in turn. The batch now keys on the structured `llm_refused` flag."""

    def _make_prepared(self, db, user, source, n):
        ids = []
        for k in range(n):
            opp = JobOpportunity(source_id=source.id, title=f"Role {k}", company=f"Co {k}",
                                 application_url=f"https://example.com/job/{k}", is_live=True)
            db.add(opp); db.flush()
            app = JobApplication(user_id=user.id, job_opportunity_id=opp.id,
                                 application_url=opp.application_url, status="prepared",
                                 tailored_cv="cv", cover_letter="cl", generated_at=datetime.utcnow())
            db.add(app); db.flush(); ids.append(app.id)
        db.commit()
        return ids

    def test_loop_guard_refusal_stops_batch_and_restores_prepared(self, db, test_user, job_source):
        from app.services.job_tasks import batch_apply_worker
        from app.services.job_liveness import JobLivenessService, LivenessVerdict, ALIVE

        self._make_prepared(db, test_user, job_source, 3)
        calls = []

        async def _refused(self, app_id):
            calls.append(app_id)
            row = db.query(JobApplication).filter(JobApplication.id == app_id).first()
            row.status = "requires_intervention"
            db.commit()
            return {"status": "intervention", "llm_refused": True,
                    "message": "Paused by LLM budget guard: Identical deepseek prompt sent 5 times in 10 minutes — refused as a retry loop."}

        alive = LivenessVerdict(status=ALIVE, tier="http_200", reason="ok")
        with patch.object(JobLivenessService, "check", return_value=alive), \
             patch.object(AutoApplyAgent, "run_automation", _refused):
            res = _run_sync(batch_apply_worker(MagicMock(), db, test_user.id, limit=5))

        assert len(calls) == 1, "batch must not launch further applications after a refusal"
        assert res["stopped_by_llm_guard"]
        row = db.query(JobApplication).filter(JobApplication.id == calls[0]).first()
        assert row.status == "prepared"
        assert db.query(JobApplication).filter(JobApplication.status == "prepared").count() == 3

    def test_orchestrator_result_carries_refusal_flag(self):
        from agents.apply_engine.orchestrator import ApplyResult
        assert ApplyResult(False, True, "x", []).to_dict()["llm_refused"] is False
        assert ApplyResult(False, True, "x", [], llm_refused=True).to_dict()["llm_refused"] is True
