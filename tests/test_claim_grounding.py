"""
Claim grounding and profile context — the integrity of generated applications.

Every test here pins a defect that shipped. The headline one: the pipeline had a
hallucination check that could not possibly work, because `_audit_content()`
asked the critic to "list any claims/metrics not in the Master Data" and never
passed the Master Data. A real generated letter asserted GDPR experience,
cybersecurity frameworks, "Guest Experience Technology" and compliance with
"EFTA Swiss Regulations" — which is not a real regulatory framework — and the
audit approved it.

The second headline: the generator was shown a filtered view of the profile that
excluded most of it, so a grounding check built against that view would have
flagged *true* statements as fabrications.
"""

import inspect

import pytest

from app.models.database import UserEducation, UserSkill
from app.services.claim_grounding import (
    KNOWN_CREDENTIAL_TERMS,
    check_claims,
    check_generated_documents,
    employer_terms_from_job,
)
from app.services.profile_context import (
    build_grounding_terms,
    build_master_context,
    profile_coverage,
)


async def _true():
    """Stand-in for the PDF service's async return value."""
    return True


# ── What the writer is given ──────────────────────────────────────────────────

class TestProfileContextIncludesTheWholeProfile:
    def test_uncategorised_skills_are_not_dropped(self, db, test_user):
        """
        THE defect: the document importer writes `UserSkill` rows with no
        category, and the generator filtered `category == 'technical'`. Measured
        on a real profile, 0 of 33 technical skills came from an uploaded CV — so
        uploading a new CV appeared to work and changed nothing in the documents.
        """
        db.add(UserSkill(user_id=test_user.id, skill_name="Kubernetes", category=None))
        db.commit()

        ctx = build_master_context(db, test_user.id)
        assert "Kubernetes" in ctx["skills"], (
            "a skill with no category must still reach the writer — unknown is "
            "not a reason to exclude"
        )

    def test_languages_are_visible_to_the_writer(self, db, test_user):
        """
        A letter said "fluent in English and German". German IS on the profile —
        as a `language` skill — but the writer's view never passed languages, so
        a grounding check built on that view would call a true claim invented.
        """
        db.add(UserSkill(user_id=test_user.id, skill_name="German", category="language"))
        db.commit()

        ctx = build_master_context(db, test_user.id)
        assert "German" in ctx["languages"]
        assert "german" in build_grounding_terms(db, test_user.id)

    def test_certifications_are_visible(self, db, test_user):
        db.add(UserSkill(user_id=test_user.id, skill_name="ITIL v4",
                         category="certification"))
        db.commit()
        ctx = build_master_context(db, test_user.id)
        assert "ITIL v4" in ctx["certifications"]

    def test_education_reaches_the_writer(self, db, test_user):
        """
        `prepare_application()` queried UserEducation and then never put it in
        the context, so degrees could not be cited and a grounding check would
        have called them fabrications.
        """
        db.add(UserEducation(user_id=test_user.id, institution="ETH Zurich",
                             degree="MSc", field_of_study="Computer Science"))
        db.commit()

        ctx = build_master_context(db, test_user.id)
        assert any(e["institution"] == "ETH Zurich" for e in ctx["education"])
        assert "eth" in build_grounding_terms(db, test_user.id)

    def test_every_skill_in_the_database_lands_in_some_bucket(self, db, test_user):
        """No skill may be silently lost between the table and the writer."""
        for name, cat in [("Python", "technical"), ("French", "language"),
                          ("CISSP", "certification"), ("Mentoring", "soft"),
                          ("Terraform", None)]:
            db.add(UserSkill(user_id=test_user.id, skill_name=name, category=cat))
        db.commit()

        cov = profile_coverage(db, test_user.id)
        bucketed = (cov["skills"] + cov["strengths"]
                    + cov["languages"] + cov["certifications"])
        assert bucketed == cov["skills_in_db"], (
            f"{cov['skills_in_db']} skills in the database, {bucketed} reached "
            f"the writer"
        )

    def test_grounding_corpus_is_a_superset_of_the_writer_view(self, db, test_user):
        """
        A claim supported by an experience description is grounded even though it
        is not a skill row. If grounding saw less than the writer, the writer
        could produce text its own check rejects.
        """
        terms = build_grounding_terms(db, test_user.id)
        ctx = build_master_context(db, test_user.id)
        for skill in ctx["skills"]:
            first = skill.lower().split()[0].strip("(),")
            if len(first) > 2:
                assert first in terms, f"{skill!r} missing from the corpus"


# ── The deterministic checker ─────────────────────────────────────────────────

GROUNDED = {"dufry", "servicenow", "sap", "pms", "german", "migration",
            "infrastructure", "cloud"}


class TestUngroundedCredentialsAreBlocked:
    def test_a_named_regulation_not_on_the_profile_is_hard(self):
        """
        The observed claim: "absolute alignment with EFTA Swiss Regulations and
        global GDPR standards". Neither is on the profile.
        """
        rep = check_claims("We ensured full GDPR compliance across the estate.",
                           GROUNDED)
        assert not rep.is_grounded
        assert "GDPR" in {f.term for f in rep.hard}

    def test_efta_is_flagged_even_though_it_is_not_a_real_framework(self):
        rep = check_claims("Alignment with EFTA Swiss Regulations was maintained.",
                           GROUNDED)
        assert "EFTA" in {f.term.upper() for f in rep.hard}

    def test_a_credential_in_the_JOB_POSTING_is_still_hard(self):
        """
        The employer asking for GDPR experience is a REQUIREMENT, not evidence
        the candidate has it. Downgrading on that basis is precisely how the
        observed letter would have passed.
        """
        employer = employer_terms_from_job("We require deep GDPR and ITIL knowledge.")
        rep = check_claims("I bring hands-on GDPR expertise.", GROUNDED, employer)
        assert not rep.is_grounded
        assert "GDPR" in {f.term for f in rep.hard}

    def test_a_grounded_credential_passes(self):
        rep = check_claims("Delivered the SAP migration on time.", GROUNDED)
        assert rep.is_grounded


class TestAcronymReExpansionIsBlocked:
    def test_expanding_a_bare_acronym_into_invented_meaning_is_hard(self):
        """
        The subtlest observed failure. The profile holds the bare token `PMS`;
        for a hotel role the letter rendered it "Property Management Systems"
        (hospitality software) and built an achievement bullet around it.
        """
        rep = check_claims(
            "Integrated Property Management Systems (PMS) across twelve sites.",
            GROUNDED,
        )
        assert not rep.is_grounded
        kinds = {f.kind for f in rep.hard}
        assert "expansion" in kinds

    def test_an_expansion_the_profile_supports_is_fine(self):
        rep = check_claims(
            "Delivered Cloud Infrastructure (PMS) upgrades.",
            GROUNDED | {"property"},
        )
        assert rep.is_grounded


class TestTrueClaimsAreNotFlagged:
    def test_a_real_language_skill_is_not_a_fabrication(self):
        """
        "German Language" was reported as ungrounded by an early version that
        required every word of a phrase to be grounded. A gate that reports true
        claims gets switched off, and then it protects nothing.
        """
        rep = check_claims("Fluent in German Language and English.", GROUNDED)
        assert "German Language" not in {f.term for f in rep.findings}

    def test_cv_headings_and_field_labels_are_not_claims(self):
        text = ("## SKILLS\n- Marital Status: Married\n"
                "- Work Authorization: Swiss C-Permit\n")
        rep = check_claims(text, GROUNDED)
        flagged = {f.term.lower() for f in rep.findings}
        for label in ("skills", "marital status", "work authorization"):
            assert label not in flagged, f"{label!r} is structure, not a claim"

    def test_ordinary_acronyms_are_allowed(self):
        rep = check_claims("Reported to the CTO and partnered with HR and IT.",
                           GROUNDED)
        assert rep.is_grounded

    def test_a_general_ungrounded_acronym_is_advisory_not_blocking(self):
        """
        GRC, NPV and IRR are very likely real capabilities simply absent from a
        thin profile. Blocking on them produced 11 findings on one broadly
        accurate letter — calibration matters more than coverage.
        """
        rep = check_claims("Built the GRC module and modelled NPV and IRR.",
                           GROUNDED)
        assert rep.is_grounded, "general acronyms must not block"
        assert {"GRC", "NPV", "IRR"} <= {f.term for f in rep.soft}

    def test_naming_the_employer_is_not_a_claim_about_the_candidate(self):
        employer = employer_terms_from_job("Mandarin Oriental is a luxury hotel group.",
                                           company="Mandarin Oriental")
        rep = check_claims("I am writing regarding the role at Mandarin Oriental.",
                           GROUNDED, employer)
        assert rep.is_grounded


class TestAmbiguousCredentialTokensWereRemoved:
    @pytest.mark.parametrize("token", ["basel", "six", "safe", "iso", "pci"])
    def test_ambiguous_single_tokens_are_not_credentials(self, token):
        """
        These produced false positives: the user lives near Basel, "six" matches
        the bare number, "safe" is ordinary English, "iso" is a prefix without
        its number.
        """
        assert token not in KNOWN_CREDENTIAL_TERMS

    def test_the_multiword_forms_are_still_credentials(self):
        assert "six sigma" in KNOWN_CREDENTIAL_TERMS
        assert "basel iii" in KNOWN_CREDENTIAL_TERMS


class TestWholeTokenMatching:
    def test_substring_matches_do_not_count_as_grounded(self):
        """
        §5 invariant 4. `"pms" in text` also matches inside unrelated words and
        `"pos"` matches "post", "position", "proposed" — an earlier manual
        spot-check of this very problem reported a fabricated claim as verified
        because it used substring matching.
        """
        # "position" must not ground a claim about "POS".
        rep = check_claims("Deployed POS terminals.", {"position", "proposed"})
        assert "POS" in {f.term for f in rep.findings}


# ── Enforcement is in code, not in the prompt ────────────────────────────────

class TestTheAuditCanActuallyCheck:
    def test_audit_receives_the_master_data(self):
        """
        The whole defect. The prompt asked for claims "not in the Master Data"
        while the function had no parameter carrying it.
        """
        from agents.job_preparation_agent import JobPreparationAgent
        params = inspect.signature(JobPreparationAgent._audit_content).parameters
        assert "master_data" in params, (
            "the critic cannot check against data it is never given"
        )

    def test_audit_prompt_actually_embeds_the_master_data(self):
        from agents.job_preparation_agent import JobPreparationAgent
        src = inspect.getsource(JobPreparationAgent._audit_content)
        assert "master_blob" in src and "CANDIDATE MASTER DATA" in src

    def test_the_call_site_actually_passes_the_master_data(self):
        """
        Having the parameter is not the same as using it. A mutation that removed
        `master_data=user_master` from the call left the signature intact and the
        whole suite green, which is exactly the original defect in a new costume:
        a check that cannot see what it is checking.
        """
        from agents.job_preparation_agent import JobPreparationAgent
        src = inspect.getsource(JobPreparationAgent.prepare_application)
        assert "master_data=user_master" in src, (
            "_audit_content must be CALLED with the master data, not merely "
            "able to accept it"
        )
        assert "deterministic_findings=" in src, (
            "the deterministic findings must reach the critic so it adjudicates "
            "rather than re-derives"
        )

    def test_hallucination_check_is_read_in_code(self):
        """
        It appeared only inside the prompt text; nothing ever read the field back.
        The pipeline trusted `is_approved`, the model's blind self-report.
        """
        from agents.job_preparation_agent import JobPreparationAgent
        src = inspect.getsource(JobPreparationAgent.prepare_application)
        assert "hallucination_check" in src, "the verdict must be read, not just requested"
        assert "grounding.is_grounded" in src, "the deterministic gate must be enforced"

    def test_generator_no_longer_filters_the_profile_inline(self):
        from agents.job_preparation_agent import JobPreparationAgent
        src = inspect.getsource(JobPreparationAgent.prepare_application)
        assert "category == 'soft'" not in src, (
            "filtering on a category nothing writes made strengths always empty"
        )
        assert "build_master_context" in src


# ── The gate actually blocks, end to end ─────────────────────────────────────

class TestPreparationIsBlockedByUngroundedClaims:
    """
    A source-string check is not enough. An earlier version of this suite asserted
    that "grounding.is_grounded" appeared in the source, and a mutation that
    disabled the gate still passed because a second, harmless occurrence remained.
    These tests run the real pipeline.
    """

    @staticmethod
    def _fake_llm(fabricate: bool):
        """Canned LLM output, optionally containing an unsupported credential."""
        cl = (
            "Dear Hiring Manager,\n\n"
            "I led the platform programme.\n\n"
            "- Delivered the SAP migration across twelve countries.\n"
            + ("- Ensured full GDPR and EFTA compliance across the estate.\n"
               if fabricate else
               "- Consolidated infrastructure onto a single cloud platform.\n")
            + "\nRegards,\nTest User"
        )

        async def _gen(self, prompt: str):
            p = (prompt or "").lower()
            if "cover_letter" in p and "tailored_experiences" in p:
                return {
                    "tagline": "IT Director",
                    "expertise_summary": "Platform and infrastructure leadership.",
                    "tailored_experiences": [{
                        "company": "MegaCorp AG", "role": "Head of IT",
                        "start_date": "2019", "end_date": "2024",
                        "bullets": ["Ran the SAP migration."],
                    }],
                    "tailored_strengths": ["SAP"],
                    "cover_letter": cl,
                }
            if "senior recruiter and ats auditor" in p:
                # The critic approves — the deterministic gate must override it.
                return {"score": 9, "feedback": "Looks good.", "is_approved": True,
                        "hallucination_check": [], "keyword_saturation": "80%"}
            if "battle plan" in p or "top_skills" in p:
                return {"top_skills": ["SAP"], "company_voice": "Corporate",
                        "keywords": ["SAP"], "highlight_achievements": ["migration"]}
            return {"job_title": "IT Director", "company_name": "TestCo",
                    "location_work_mode": "Zurich", "company_profile": "x",
                    "must_have_skills": ["SAP"], "tech_stack_tools": ["SAP"],
                    "key_responsibilities": ["Lead"], "reporting_manager": "CIO",
                    "compensation_range": "CHF 200k",
                    "company_challenges_and_strategic_focus": ["growth"]}
        return _gen

    async def _prepare(self, db, test_user, fabricate: bool):
        from unittest.mock import patch
        from app.models.database import (JobApplication, JobOpportunity,
                                         JobSource, UserSkill)
        from agents.job_preparation_agent import JobPreparationAgent

        db.add(UserSkill(user_id=test_user.id, skill_name="SAP", category="technical"))
        src = JobSource(name="S", url="https://s.test", source_type="standard_portal",
                        country="Switzerland", is_active=True)
        db.add(src)
        db.flush()
        opp = JobOpportunity(
            source_id=src.id, title="IT Director", company="TestCo",
            application_url="https://s.test/job/1", is_live=True,
            description="We seek an IT Director to lead SAP and cloud programmes. " * 8,
        )
        db.add(opp)
        db.flush()
        app_row = JobApplication(user_id=test_user.id, job_opportunity_id=opp.id,
                                 application_url=opp.application_url, status="draft")
        db.add(app_row)
        db.commit()

        agent = JobPreparationAgent(db)
        with patch("app.services.llm_analysis.LLMAnalysisService.generate_json",
                   self._fake_llm(fabricate)), \
             patch("app.services.pdf_service.PDFService.create_cv_pdf",
                   new=lambda self, *a, **k: _true()), \
             patch("app.services.pdf_service.PDFService.create_cl_pdf",
                   new=lambda self, *a, **k: _true()):
            await agent.prepare_application(test_user.id, app_row.id)
        db.refresh(app_row)
        return app_row

    @pytest.mark.asyncio
    async def test_an_ungrounded_credential_marks_the_application_for_review(
        self, db, test_user
    ):
        app_row = await self._prepare(db, test_user, fabricate=True)

        assert app_row.status == "needs_review", (
            "a document asserting GDPR/EFTA experience the profile does not "
            "support must not be handed over as 'prepared'"
        )
        assert app_row.grounding_flags, "the user must be told which claims to check"
        assert "GDPR" in app_row.grounding_flags or "EFTA" in app_row.grounding_flags

    @pytest.mark.asyncio
    async def test_a_grounded_document_is_prepared_normally(self, db, test_user):
        app_row = await self._prepare(db, test_user, fabricate=False)
        assert app_row.status == "prepared"



    @pytest.mark.asyncio
    async def test_a_hard_finding_triggers_a_refinement_attempt(self, db, test_user):
        """
        The in-loop gate must give the model a chance to fix the document, not
        merely label it afterwards. Without this, an earlier mutation that
        disabled `if not grounding.is_grounded` passed the whole suite: the final
        status was still correct because the post-loop check set it, but no
        refinement was ever attempted, so nothing could improve.
        """
        from unittest.mock import patch
        from agents.job_preparation_agent import JobPreparationAgent

        calls = []
        real_refine = JobPreparationAgent._refine_content

        async def _spy(self, master_context, current, feedback):
            calls.append(feedback)
            return await real_refine(self, master_context, current, feedback)

        with patch.object(JobPreparationAgent, "_refine_content", _spy):
            await self._prepare(db, test_user, fabricate=True)

        assert calls, "an unsupported claim must trigger a refinement attempt"
        joined = " ".join(str(c) for c in calls)
        assert "GDPR" in joined or "EFTA" in joined, (
            "the refinement feedback must name the offending claims, or the "
            f"model cannot act on it. Got: {joined[:200]}"
        )

    @pytest.mark.asyncio
    async def test_a_critic_reported_hallucination_blocks_on_its_own(self, db, test_user):
        """
        `hallucination_check` was requested in the prompt and never read in code.
        Even with a clean deterministic result, a critic that reports a fabricated
        claim must block — otherwise the LLM half of the gate does nothing.
        """
        from unittest.mock import patch
        from agents.job_preparation_agent import JobPreparationAgent
        from app.models.database import (JobApplication, JobOpportunity,
                                         JobSource, UserSkill)

        db.add(UserSkill(user_id=test_user.id, skill_name="SAP", category="technical"))
        src = JobSource(name="S2", url="https://s2.test", source_type="standard_portal",
                        country="Switzerland", is_active=True)
        db.add(src)
        db.flush()
        opp = JobOpportunity(
            source_id=src.id, title="IT Director", company="TestCo",
            application_url="https://s2.test/job/1", is_live=True,
            description="Lead SAP and cloud programmes. " * 12,
        )
        db.add(opp)
        db.flush()
        row = JobApplication(user_id=test_user.id, job_opportunity_id=opp.id,
                             application_url=opp.application_url, status="draft")
        db.add(row)
        db.commit()

        async def _gen(self, prompt: str):
            p = (prompt or "").lower()
            if "cover_letter" in p and "tailored_experiences" in p:
                return {
                    "tagline": "IT Director",
                    "expertise_summary": "Platform leadership.",
                    "tailored_experiences": [{
                        "company": "MegaCorp AG", "role": "Head of IT",
                        "start_date": "2019", "end_date": "2024",
                        "bullets": ["Ran the SAP migration."]}],
                    "tailored_strengths": ["SAP"],
                    # Deterministically clean: no credentials, no expansions.
                    "cover_letter": ("Dear Hiring Manager,\n\n- Delivered the SAP "
                                     "migration.\n\nRegards,\nTest User"),
                }
            if "senior recruiter and ats auditor" in p:
                return {"score": 9, "feedback": "", "is_approved": True,
                        "hallucination_check": ["Claims a team of 400 engineers"],
                        "keyword_saturation": "80%"}
            if "battle plan" in p or "top_skills" in p:
                return {"top_skills": ["SAP"], "company_voice": "Corporate",
                        "keywords": ["SAP"], "highlight_achievements": ["migration"]}
            return {"job_title": "IT Director", "company_name": "TestCo",
                    "location_work_mode": "Zurich", "company_profile": "x",
                    "must_have_skills": ["SAP"], "tech_stack_tools": ["SAP"],
                    "key_responsibilities": ["Lead"], "reporting_manager": "CIO",
                    "compensation_range": "CHF 200k",
                    "company_challenges_and_strategic_focus": ["growth"]}

        calls = []
        real_refine = JobPreparationAgent._refine_content

        async def _spy(self, master_context, current, feedback):
            calls.append(feedback)
            return await real_refine(self, master_context, current, feedback)

        agent = JobPreparationAgent(db)
        with patch("app.services.llm_analysis.LLMAnalysisService.generate_json", _gen), \
             patch.object(JobPreparationAgent, "_refine_content", _spy), \
             patch("app.services.pdf_service.PDFService.create_cv_pdf",
                   new=lambda self, *a, **k: _true()), \
             patch("app.services.pdf_service.PDFService.create_cl_pdf",
                   new=lambda self, *a, **k: _true()):
            await agent.prepare_application(test_user.id, row.id)

        assert calls, (
            "a critic-reported hallucination must block approval even when the "
            "deterministic check is clean"
        )
        assert "400 engineers" in " ".join(str(c) for c in calls)
