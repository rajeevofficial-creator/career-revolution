"""
Matching and generation read THIS user's profile — never one user's career.

Production symptoms (reviewed 2026-11-30):
  * profile_context fell back to one user's competency matrix (ISO 27001, NIS2,
    DORA, FINMA, SAP S/4HANA ...) for any profile without one. The same
    function feeds the grounding corpus, so those claims were both handed to the
    writer AND approved by the claim check.
  * Governance defaulted the target to "IT Director", industry to "IT
    Management", always added "Digital Transformation", and used "Head of IT" /
    "Director IT" as the exact-title keywords whenever the target was a headline.
  * Seniority: any level word matched any other — "IT Manager" scored as a
    level match for an IT Director — and "graduate" was not recognised, so EY
    "Tax Consultant (Graduate)" was prepared and submitted for a director.
  * The target field held a whole headline; "Swiss C-Permit" and "ServiceNow &
    SAP" became discipline words.
"""

import pathlib
from types import SimpleNamespace as NS

import pytest

from app.services.job_refinement import calibrate_seniority_tier, title_seniority_rank
from app.services.profile_governance import ProfileGovernanceService, target_titles

HEADLINE = ("Head of IT & Digital Transformation | CIO-Track Leader | Enterprise AI, Cloud & "
            "Target Operating Model (TOM) | ServiceNow & SAP S/4HANA | Swiss C-Permit")


@pytest.mark.parametrize("title,rank", [
    # The standard L1-L4 tiers (LEVEL_TO_TIER), not a parallel scale.
    ("Tax Consultant (Graduate)", 1),
    ("Junior Project Manager", 1),
    ("Werkstudent Data", 1),
    ("Associate", 1),                      # LinkedIn's own Associate level
    ("Senior Associate", 2),
    ("IT Manager", 2),
    ("Senior Risk Manager", 2),
    ("Head of Engineering Market Insights", 3),
    ("Head of Graduate Recruiting", 3),
    ("Leiter Informatik", 3),
    ("Leiter Finanzen", 3),                # not only IT leaders (§0.1)
    ("Managing Director", 4),
    ("Executive Assistant", None),
    ("Executive Assistant to CFO", None),          # supports an executive; is not one
    ("Persönliche Assistenz des CEO (m/w/d)", None),
    ("Leiter:in Controlling & Stellvertretung CFO", 3),  # deputy caps at Director
    ("Vice President Finance", 4),
    ("Data Analyst", None),
])
def test_title_seniority_is_ranked(title, rank):
    assert title_seniority_rank(title) == rank


def test_the_title_rank_is_the_standard_tier():
    """One seniority scale: the rank IS the L-tier calibrate_seniority_tier reports."""
    for t in ("Tax Consultant (Graduate)", "IT Manager", "Head of IT", "Chief Information Officer"):
        tier = calibrate_seniority_tier(t, "")["seniority_tier"]
        assert tier == f"L{title_seniority_rank(t)}", (t, tier)


def test_a_graduate_role_is_not_calibrated_mid_senior():
    assert calibrate_seniority_tier("Tax Consultant (Graduate)", "")["experience_level"] == "Associate"


def test_a_headline_target_yields_only_its_titles():
    assert target_titles(HEADLINE) == ["Head of IT & Digital Transformation", "CIO-Track Leader"]


def _profile(**kw):
    base = dict(user_id=1, desired_job_title=None, industry=None, sector=None, experience_level=None,
                desired_location=None, location=None, competency_matrix=None)
    base.update(kw)
    return NS(**base)


def test_governance_carries_no_one_elses_career(db, test_user):
    from app.models.database import UserProfile
    db.query(UserProfile).filter(UserProfile.user_id == test_user.id).delete()
    db.add(UserProfile(user_id=test_user.id, desired_job_title="Registered Nurse"))
    db.commit()
    gov = ProfileGovernanceService.get_user_governance(db, test_user.id)
    words = " ".join(gov["tier1_keywords"] + gov["tier2_keywords"] + gov["tier3_keywords"]).lower()
    for leaked in ("head of it", "director it", "digital transformation", "it management", "it strategy"):
        assert leaked not in words, leaked
    assert gov["tier1_keywords"][0] == "Registered Nurse"


def test_a_headline_target_gets_its_own_synonyms(db, test_user):
    from app.models.database import UserProfile
    db.query(UserProfile).filter(UserProfile.user_id == test_user.id).delete()
    db.add(UserProfile(user_id=test_user.id, desired_job_title=HEADLINE))
    db.commit()
    gov = ProfileGovernanceService.get_user_governance(db, test_user.id)
    assert "Head of IT & Digital Transformation" in gov["tier1_keywords"]
    assert "Leiter Informatik" in gov["tier1_keywords"]          # synonym family of "head of it"
    assert not any("Permit" in k for k in gov["tier1_keywords"])
    assert gov["linkedin_seniority_codes"] == "5,6"


def test_a_profile_without_a_matrix_gets_none(db, test_user):
    from app.services.profile_context import build_master_context, build_grounding_corpus
    ctx = build_master_context(db, test_user.id)
    if ctx.get("competency_matrix"):
        pytest.skip("test user has its own matrix")
    corpus = build_grounding_corpus(db, test_user.id)
    for leaked in ("FINMA", "DORA", "NIS2", "ServiceNow"):
        assert leaked not in corpus, f"{leaked} is grounded for a user who never claimed it"


def test_no_hardcoded_user_matrix_in_profile_context():
    src = pathlib.Path(__file__).parent.parent.joinpath("app", "services", "profile_context.py").read_text(encoding="utf-8")
    assert "IT Financial Governance (Capex/Opex/TCO)" not in src


class TestSeniorityInMatching:
    def _agent(self, db):
        from agents.job_search_agent.job_finder_agent import JobFinderAgent
        return JobFinderAgent(db)

    def test_a_graduate_role_is_ineligible_for_a_director_target(self, db):
        p = _profile(desired_job_title=HEADLINE)
        ok, why = self._agent(db)._evaluate_eligibility("Tax Consultant (Graduate)", "", p, gov={})
        assert not ok and "Seniority" in why

    def test_an_adjacent_level_stays_eligible(self, db):
        p = _profile(desired_job_title="IT Director")
        assert self._agent(db)._evaluate_eligibility("IT Manager", "", p, gov={})[0]

    def test_a_title_without_a_level_is_not_rejected(self, db):
        p = _profile(desired_job_title="IT Director")
        assert self._agent(db)._evaluate_eligibility("Informatik Spezialist", "", p, gov={})[0]

    def test_a_manager_is_not_scored_as_a_director_level_match(self, db):
        """Any seniority word used to count: "IT Team Lead" got the full role
        match against an "IT Director" target."""
        agent = self._agent(db)
        p = _profile(desired_job_title="IT Director", user=None)
        gov = {"tier1_keywords": [], "tier2_keywords": [], "tier3_keywords": []}
        head = agent.explain_alignment_score("Head of Information Technology", "", p, gov)
        assert "title_role" in head["components"]
        for below in ("IT Team Lead", "IT Manager", "Junior IT Support"):
            r = agent.explain_alignment_score(below, "", p, gov)
            assert "title_role" not in r["components"], (below, r["components"])
            assert "seniority" not in r["components"], (below, r["components"])
        # one level below is still the right field
        assert "title_discipline" in agent.explain_alignment_score("IT Manager", "", p, gov)["components"]

    def test_headline_tags_are_not_discipline_words(self, db):
        agent = self._agent(db)
        p = _profile(desired_job_title=HEADLINE, user=None)
        gov = {"tier1_keywords": [], "tier2_keywords": [], "tier3_keywords": []}
        r = agent.explain_alignment_score("Swiss Permit Officer", "", p, gov)
        assert not r["title_matched"], r["components"]


def test_function_words_are_not_a_discipline(db):
    """Batch validation 2026-11-30: "of" from "Head of IT" made every "Head of X"
    a right-field, right-level match — Supplier Innovation and Logistics scored 98."""
    from agents.job_search_agent.job_finder_agent import JobFinderAgent, split_target_title
    _, disc = split_target_title("Head of IT & Digital Transformation CIO-Track Leader")
    assert "of" not in disc and "track" not in disc
    agent = JobFinderAgent(db)
    p = _profile(desired_job_title=HEADLINE, user=None)
    gov = {"tier1_keywords": [], "tier2_keywords": [], "tier3_keywords": []}
    for off_field in ("Head of Supplier Innovation & Sustainability", "Head of Integrated Logistics",
                      "Head of Compliance & Regulatory"):
        r = agent.explain_alignment_score(off_field, "", p, gov)
        assert not r["title_matched"], (off_field, r["components"])
    assert "title_role" in agent.explain_alignment_score("Head of IT Infrastructure", "", p, gov)["components"]


def test_titles_are_stored_without_markup():
    """job-room embeds search highlighting: 1,450 titles were stored as
    '<em>Head</em> Global <em>IT</em>' and would have reached a CV and letter."""
    from agents.job_search_agent.job_finder_agent import clean_job_title
    assert clean_job_title("<em>Head</em> Global <em>IT</em>") == "Head Global IT"
    assert clean_job_title("R&amp;D  Manager\n") == "R&D Manager"
    assert clean_job_title(None) == ""
