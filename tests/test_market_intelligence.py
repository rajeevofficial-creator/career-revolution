"""
Unit tests for MarketIntelligenceService:
- Role Family x Strategic Theme cohort filtering (e.g., all management roles mentioning AI)
- Competency prevalence and 3-bucket profile gap classification (matched / reframing / missing)
- Grounded profile upgrade application + job re-scoring
"""

from datetime import datetime
from unittest.mock import patch

from app.models.database import (
    JobMatch,
    JobOpportunity,
    MarketIntelligenceReport,
    UserExperience,
    UserProfile,
    UserSkill,
)
from app.services.market_intelligence import MarketIntelligenceService


def _run_sync(coro):
    """Step a coroutine that performs no real async network I/O synchronously."""
    try:
        coro.send(None)
    except StopIteration as stop:
        return stop.value
    raise RuntimeError("Coroutine yielded unexpectedly")


#: A real posting is at least MIN_DESCRIPTION_CHARS long; the market corpus
#: ignores fragments. Neutral filler: no AI and no management terms.
FULL_TEXT_FILLER = (" The position is based in our office with regular collaboration across "
                    "teams. You bring several years of relevant experience, a structured way "
                    "of working and good communication in German and English. We look "
                    "forward to receiving your complete application documents.")


def test_build_cohort_finds_all_management_roles_mentioning_ai(db, test_user, job_source):
    # Create 3 live jobs:
    # 1. Management title + AI in description -> should match
    j1 = JobOpportunity(
        source_id=job_source.id,
        title="Head of IT Operations & Transformation",
        company="Roche",
        location="Basel",
        description="Lead global IT operations and drive Generative AI and Copilot adoption across enterprise workflows. IT Strategy and vendor management." + FULL_TEXT_FILLER,
        application_url="https://example.com/job/1",
        experience_level="Director",
        is_live=True,
    )
    # 2. Management title + NO AI in description -> should NOT match ai_in_business
    j2 = JobOpportunity(
        source_id=job_source.id,
        title="Director of Accounting",
        company="Novartis",
        location="Basel",
        description="Manage statutory financial reporting and tax compliance across EMEA." + FULL_TEXT_FILLER,
        application_url="https://example.com/job/2",
        experience_level="Director",
        is_live=True,
    )
    # 3. Junior IC role mentioning AI -> should NOT match management_exec
    j3 = JobOpportunity(
        source_id=job_source.id,
        title="Junior Intern Machine Learning",
        company="ETH Spin-off",
        location="Zurich",
        description="Internship working on LLM prompts and Python scripts." + FULL_TEXT_FILLER,
        application_url="https://example.com/job/3",
        experience_level="Entry",
        is_live=True,
    )
    db.add_all([j1, j2, j3])
    db.commit()

    svc = MarketIntelligenceService(db)
    res = svc.build_cohort(
        user_id=test_user.id,
        role_family="management_exec",
        theme_key="ai_in_business",
    )

    matched_ids = [job.id for job, _, _ in res["cohort_items"]]
    assert j1.id in matched_ids
    assert j2.id not in matched_ids
    assert j3.id not in matched_ids


def test_competency_gap_classification_and_apply_upgrades(db, test_user, job_source):
    # Set up user profile:
    # - Has "IT Strategy" in skills (should be classified as 'matched')
    # - Has "ServiceNow" only in work history description (should be classified as 'reframing')
    # - Has nothing about "AI Governance" (should be classified as 'missing')
    prof = db.query(UserProfile).filter(UserProfile.user_id == test_user.id).first()
    if not prof:
        prof = UserProfile(user_id=test_user.id)
        db.add(prof)
    prof.desired_job_title = "IT Director"
    prof.summary = "Experienced technology executive leading global IT strategy."
    db.add(UserSkill(user_id=test_user.id, skill_name="IT STRATEGY", category="leadership", proficiency="expert"))
    exp = UserExperience(
        user_id=test_user.id,
        company="Global Retail Group",
        position="Head of Enterprise IT",
        start_date=datetime(2020, 1, 1),
        is_current=True,
        description="Rolled out global ServiceNow ITSM and led cloud migration.",
        achievements="• Reduced ticket backlog by 40%",
    )
    db.add(exp)

    job = JobOpportunity(
        source_id=job_source.id,
        title="VP IT & AI Transformation",
        company="Swiss Re",
        location="Zurich",
        description=(
            "Define the enterprise IT Strategy and Target Operating Model. "
            "Lead ServiceNow platform consolidation and establish AI Governance and EU AI Act controls "
            "for Generative AI and LLM deployments."
        ),
        application_url="https://example.com/job/vp-ai",
        experience_level="Executive",
        is_live=True,
    )
    db.add(job)
    db.commit()

    svc = MarketIntelligenceService(db)
    report = _run_sync(
        svc.analyze_and_save(
            user_id=test_user.id,
            role_family="management_exec",
            theme_key="ai_in_business",
            run_llm=False,
        )
    )

    assert report["cohort_size"] >= 1
    comps_by_name = {c["name"]: c for c in report["stats"]["competencies"]}

    assert comps_by_name["IT Strategy & Target Operating Model (TOM)"]["profile_status"] == "matched"
    assert comps_by_name["ServiceNow & IT Service Management (ITIL / ITSM)"]["profile_status"] == "reframing"
    assert comps_by_name["AI Governance, Ethics & EU AI Act"]["profile_status"] == "missing"

    # Now apply selected upgrades and verify profile + skills + experience are updated
    apply_res = _run_sync(
        svc.apply_profile_upgrades(
            user_id=test_user.id,
            payload={
                "report_id": report["id"],
                "desired_job_title": "CIO | VP IT & AI Transformation",
                "summary": "Executive technology leader specializing in IT Strategy, ServiceNow, and Generative AI governance.",
                "skills": [{"skill_name": "Generative AI", "category": "technical"}],
                "experience_bullets": [
                    {
                        "experience_id": exp.id,
                        "bullet": "Governed enterprise ServiceNow and Generative AI automation initiatives across global operations.",
                    }
                ],
            },
        )
    )

    assert apply_res["status"] == "success"
    db.refresh(prof)
    db.refresh(exp)
    assert "AI Transformation" in prof.desired_job_title
    assert "Generative AI" in prof.summary
    assert "Generative AI automation" in exp.achievements
    skill_names = {
        s.skill_name.upper()
        for s in db.query(UserSkill).filter(UserSkill.user_id == test_user.id).all()
    }
    assert "GENERATIVE AI" in skill_names
