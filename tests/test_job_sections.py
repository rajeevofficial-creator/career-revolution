"""
D8 — role text and employer text are separated, in any language.

Production 2026-12-02: the segmenter knew only three role zones. "Über uns",
"Wir bieten" and "Kontakt" fell into whichever zone preceded them, and an intro
at the top landed in *mission*, weighted 2.5×: the employer's self-description
was scored as the job's requirements. Headings were found in 8% of postings,
because captured text is flattened and the patterns demanded a line break.
"""

from app.services.job_refinement import (
    EMPLOYER_ZONES, ROLE_ZONES, role_text, section_spans, segment_job_sections)

DE = ("Die LANDI Reba AG ist ein Agrarunternehmen mit 300 Mitarbeitenden. Für unser Team suchen "
      "wir eine Leiterin Logistik. Ihre Aufgaben * Sie führen das Lager * Sie planen Touren. "
      "Ihr Profil Sie haben eine abgeschlossene Lehre. Wir bieten 5 Wochen Ferien und flexible "
      "Arbeitszeiten. Kontakt Frau Muster, 061 000 00 00")


def test_german_company_and_offer_text_is_not_role_text():
    s = segment_job_sections("Leiterin Logistik", DE)
    assert "agrarunternehmen" in s["company"]
    assert "5 wochen ferien" in s["offer"] and "frau muster" in s["offer"]
    assert "sie führen das lager" in s["core"]
    role = role_text(DE, "Leiterin Logistik")
    assert "Ferien" not in role and "Agrarunternehmen" not in role and "Lager" in role


def test_english_and_french_headings_are_recognised():
    en = ("About us We are a leading provider of payment software. Your responsibilities: Lead the "
          "platform team, own the delivery roadmap and coach six engineers across two sites. "
          "Requirements: Kubernetes, Go and five years of production operations at scale. "
          "What we offer: 25 vacation days.")
    fr = ("Qui sommes-nous Nous sommes une entreprise familiale. Vos missions : gérer la paie, "
          "établir les décomptes mensuels et conseiller les collaborateurs sur les assurances sociales. "
          "Votre profil : CFC de commerce et cinq ans d'expérience. Nous offrons : un cadre agréable.")
    for text, kept, gone in ((en, "Kubernetes", "vacation"), (fr, "paie", "cadre agréable")):
        r = role_text(text)
        assert kept in r and gone not in r


def test_flattened_headings_are_found():
    """Captured text has no newlines; 'Ihre Aufgaben Sie …' is a heading."""
    zones = {z for _, _, z in section_spans("Text davor. Ihre Aufgaben Sie planen Projekte. Ihr Profil Sie haben Erfahrung.")}
    assert "core" in zones


def test_heading_words_mid_sentence_are_not_headings():
    """'requirements' inside a sentence is not a section heading."""
    zones = {z for _, _, z in section_spans("We gather the requirements of our clients and build software.")}
    assert "core" not in zones
    # After a full stop and before a colon, but lower case: still not a heading.
    zones = {z for _, _, z in section_spans("Sie erstellen Berichte. anforderungen: werden von Kunden gesammelt.")}
    assert "core" not in zones


def test_an_employer_section_ends_at_the_first_role_sentence():
    """IKEA: 'Company description' followed by an unrecognised heading swallowed
    the whole posting (5,144 of 5,146 characters) into company text."""
    text = ("Company description Hej! We are a home furnishing company with stores worldwide. "
            "In this role you will own supplier risk and compliance across Switzerland. "
            "You have experience in procurement compliance and ISO 37001.")
    r = role_text(text)
    assert "supplier risk" in r and "ISO 37001" in r and "home furnishing" not in r


def test_employer_text_never_takes_more_than_half_a_posting():
    text = ("Python developer wanted for our trading desk. "
            "Benefits " + "Free fruit, gym and parking in the city centre. " * 30)
    r = role_text(text)
    assert len(r) >= len(text) / 2


def test_a_sentence_naming_the_job_title_stays_role_text():
    """A page header ran into the company sentence and took the title with it."""
    text = ("title: IT-Businesspartner HR --- IT-Businesspartner HR mylife Diabetes Care ist ein "
            "internationales Unternehmen. Ihre Aufgaben Sie betreuen SAP SuccessFactors.")
    assert "IT-Businesspartner HR" in role_text(text, "IT-Businesspartner HR")


def test_escaped_markdown_does_not_hide_headings():
    text = ("Your role: you will design data pipelines in Python and SQL for our risk analytics team and "
            "run them in production. Profile: five years of data engineering. "
            "\\*\\*What we offer\\*\\* \\* 25 days holiday \\* Gym")
    assert "holiday" not in role_text(text)


def test_scoring_reads_role_text_only():
    from agents.job_search_agent.job_finder_agent import JobFinderAgent

    class J:
        title = "Leiterin Logistik"
        description = DE
        description_clean = None
    t = JobFinderAgent._scoring_text(J())
    assert "Ferien" not in t and "Lager" in t


def test_role_and_employer_zones_partition_the_keys():
    s = segment_job_sections("T", DE)
    assert set(s) == set(ROLE_ZONES) | set(EMPLOYER_ZONES)

