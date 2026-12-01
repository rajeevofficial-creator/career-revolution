"""
Generated application documents: the letter names the job applied for, never
repeats itself, and the generator carries no one's personal facts.

Production symptoms (reviewed 2026-11-30 across every stored letter):
  * Brack.Alltron #15 (submitted): "my interest in the Head of IT & Digital
    Transformation role" — the candidate's own headline — for a "Head of
    Engineering Market Insights" posting, with the same PMO achievement twice.
  * EY #5 (Tax Consultant, Graduate) and EY #7 (People Consulting), both
    submitted, and Clariant #10 named the same headline as the position.
  * The generator defaulted a missing date of birth, phone, address, LinkedIn,
    nationality, marital status and work permit to one user's own values, and
    its prompt told every letter to cite that user's "CHF 120M" synergies.
"""

import pathlib
import re

from agents.job_preparation_agent import JobPreparationAgent, _profile_titles
from app.services.claim_grounding import check_letter_consistency

HEADLINE = "Head of IT & Digital Transformation"

BRACK_LETTER = """Dear Hiring Manager,

As a CIO-track leader, I am writing to express my interest in the Head of IT & Digital Transformation role.

- Directed global PMOs delivering CHF 120M in post-merger synergies and CHF 70M in operational spend reductions across SAP S/4HANA and Oracle ERP rollouts, while cutting IT operational spend by 30%.
- Authored unified Target Operating Models with C-suite advisory and built global IT budgeting frameworks.
- Directed global PMOs across SAP S/4HANA and Oracle ERP rollouts, steering multi-vendor consulting ecosystems toward on-time delivery.
"""


def test_a_letter_naming_the_candidates_headline_as_the_job_is_blocked():
    f = check_letter_consistency(BRACK_LETTER, "Head of Engineering Market Insights", [HEADLINE])
    assert any(x.kind == "wrong_role" and x.severity == "hard" for x in f), f


def test_a_repeated_achievement_is_blocked():
    f = check_letter_consistency(BRACK_LETTER, "Head of Engineering Market Insights", [HEADLINE])
    assert any(x.kind == "duplicate" for x in f), f


def test_the_correct_role_with_portal_noise_is_not_flagged():
    letter = "I am applying for the Head of IT Development Global position at Bertschi.\n- Led ERP modernisation.\n- Built teams."
    assert check_letter_consistency(letter, "Head of IT Development Global (m/w/d)", [HEADLINE]) == []


def test_a_letter_that_does_not_name_the_role_is_not_flagged():
    letter = "Your mandate to modernise the ERP requires a leader who balances change and stability.\n- Led ERP.\n- Built teams."
    assert check_letter_consistency(letter, "Head of IT Development Global", [HEADLINE]) == []


def test_distinct_achievements_are_not_duplicates():
    letter = ("- Delivered CHF 120M in Year-1 IT synergies across two global acquisitions.\n"
              "- Embedded GDPR-aligned data privacy controls into platform and AI data flows.\n"
              "- Authored the unified group Target Operating Model and consolidated the vendor landscape.")
    assert check_letter_consistency(letter, "Senior Risk Manager", [HEADLINE]) == []


def test_profile_titles_include_each_part_of_a_compound_headline():
    class P:
        desired_job_title = "CIO | Head of IT & Digital Transformation | AI Leader"
        headline = None
    titles = _profile_titles(P(), {})
    assert HEADLINE in titles and "CIO" in titles


def test_the_generator_carries_no_users_personal_facts():
    src = pathlib.Path(__file__).parent.parent.joinpath("agents", "job_preparation_agent.py").read_text(encoding="utf-8")
    for leaked in ("16.12.1976", "928 86 70", "rajeevsharma7", "Arisdörferstrasse", "CHF 120M", "CHF 70M"):
        assert leaked not in src, f"a user's own data is hardcoded in the generator: {leaked!r}"
    assert not re.search(r"""or\s+["']Married["']""", src), "marital status is defaulted"
    assert not re.search(r"""or\s+["']India["']""", src), "nationality is defaulted"


def test_the_lead_directive_never_imposes_a_fixed_career_angle():
    """A three-way persona switch (IT operations / dealmaker / AI) — one user's
    career angles — forced every posting into one of them: Brack's market
    insights role counted 'data' and was written as an AI transformation."""
    d = JobPreparationAgent._lead_directive("Head of Engineering Market Insights", [])
    assert "Head of Engineering Market Insights" in d
    for angle in ("AI", "commercial", "dealmaker", "governance", "regulated"):
        assert not re.search(rf"{angle}", d, re.I), angle


def test_a_missing_profile_field_is_omitted_not_printed_as_na():
    """§0.15: the markdown CV printed 'Location: N/A' for any missing field."""
    md = JobPreparationAgent._generate_markdown_cv(None, {"name": "A B", "email": "a@example.com", "tagline": "t"})
    assert "N/A" not in md
    assert "- Email: a@example.com" in md and "Location" not in md and "## PERSONAL" not in md


def test_list_lookups_survive_a_null_field():
    """Bavarian Nordic (LinkedIn, 2026-12-01): a parsed field present but null
    crashed preparation with "NoneType + list"."""
    import re as _re
    src = pathlib.Path(__file__).parent.parent.joinpath("agents", "job_preparation_agent.py").read_text(encoding="utf-8")
    assert not _re.search(r"\b(structured_intel|battle_plan)\.get\('[a-z_]+', \[\]\)", src)


def test_a_wrongly_named_role_is_repaired_and_then_passes():
    """Aartesys (2026-12-01): the letter named the candidate's headline as the
    CTO position again; the gate held it, a rewrite had not fixed it."""
    from app.services.claim_grounding import display_title, repair_wrong_role
    title = "Chief Technology Officer (CTO) (m/w/d) - Technologie, Produktentwicklung - Mitglied der Geschäftsleitung"
    assert display_title(title) == "Chief Technology Officer (CTO)"
    fixed, n = repair_wrong_role(BRACK_LETTER, "Head of Engineering Market Insights", [HEADLINE])
    assert n == 1 and "Head of IT & Digital Transformation role" not in fixed
    assert "Head of Engineering Market Insights role" in fixed
    assert not [f for f in check_letter_consistency(fixed, "Head of Engineering Market Insights", [HEADLINE])
                if f.kind == "wrong_role"]


def test_the_right_role_is_left_alone():
    from app.services.claim_grounding import repair_wrong_role
    letter = "I am applying for the Head of IT Development Global position at Bertschi."
    assert repair_wrong_role(letter, "Head of IT Development Global (m/w/d)", [HEADLINE]) == (letter, 0)
