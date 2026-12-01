"""
A letter, and everything around it, is in the posting's language; the grounding
gate recognises one instrument under its names in other languages.

Production symptoms (batch validation, 2026-11-30, before submission):
  * German letters to Opacc and Stämpfli opened "Dear Hiring Manager," and were
    framed by "To: / RE: Application for / Sincerely," and an English date.
  * Both were held as needs_review: "DSGVO" — the German name of the GDPR the
    profile genuinely lists — was flagged as an ungrounded credential.
  * The EY portal probe crashed: ApplyOrchestrator had no `_playbook_attempts`
    outside run().
"""

from datetime import datetime

from app.services.claim_grounding import check_claims
from app.services.text_language import (detect_language, format_letter_date, letter_labels,
                                        salutation)

DE = "Als Leiter der internen Informatik verantworten Sie die Stabilität und die Führung des IT-Teams für unsere Kunden."
FR = "Vous êtes responsable de la stratégie informatique et des équipes pour nos clients dans le canton de Vaud."


def test_the_posting_language_is_detected():
    assert detect_language(DE) == "de"
    assert detect_language(FR) == "fr"
    assert detect_language("You will lead the IT team and own the roadmap for our customers.") == "en"
    assert detect_language("") == "en"


def test_a_german_letter_gets_a_german_salutation_and_labels():
    assert salutation("de") == "Sehr geehrte Damen und Herren,"
    assert letter_labels("de")["closing"] == "Freundliche Grüsse"
    assert format_letter_date("de", datetime(2026, 11, 30)) == "30. November 2026"


def test_a_named_contact_gets_no_gendered_salutation():
    """§0.13: gender is never inferred from a name."""
    for lang in ("en", "de", "fr", "it"):
        s = salutation(lang, "Alex Muster")
        assert "Alex Muster" in s
        for gendered in ("Herr ", "Frau ", "Monsieur ", "Madame ", "Signor", "Mr ", "Ms "):
            assert gendered not in s, (lang, s)


def test_dsgvo_is_grounded_by_gdpr():
    letter = "Baute eine Datenarchitektur auf, die DSGVO-Anforderungen erfüllt."
    hard = [f for f in check_claims(letter, {"gdpr", "data"}).findings if f.severity == "hard"]
    assert not hard, hard


def test_a_different_law_is_not_an_equivalent():
    """Switzerland's revDSG is not the GDPR; a GDPR profile does not ground it."""
    hard = [f.term for f in check_claims("Compliant with REVDSG requirements.", {"gdpr"}).findings
            if f.severity == "hard"]
    assert "REVDSG" in hard


def test_the_orchestrator_has_run_state_without_run():
    from agents.apply_engine.orchestrator import ApplyOrchestrator
    o = ApplyOrchestrator.__new__(ApplyOrchestrator)
    o._reset_run_state()
    assert o._playbook_attempts == 0 and o._portal_events == []
    import inspect
    assert "_reset_run_state()" in inspect.getsource(ApplyOrchestrator.__init__)


def test_the_opening_follows_the_letter_body():
    """Stämpfli #37: German body, English 'Dear Hiring Manager,' — the stored
    posting was a 305-character snippet, too short to tell."""
    from app.services.text_language import align_salutation
    letter = "Dear Hiring Manager,\n\nStämpfli AG steht vor der Aufgabe, den Tech-Hub als Treiber der digitalen Transformation zu führen, und ich bringe die Erfahrung mit, die Sie dafür suchen."
    out = align_salutation(letter)
    assert out.startswith("Sehr geehrte Damen und Herren,"), out[:60]
    assert "Stämpfli AG steht" in out
    en = "Dear Hiring Manager,\n\nI am applying for the role and bring the experience you are looking for."
    assert align_salutation(en).startswith("Dear Hiring Manager,")


def test_a_german_sign_off_is_stripped_for_the_template():
    from agents.job_preparation_agent import JobPreparationAgent
    a = JobPreparationAgent.__new__(JobPreparationAgent)
    out = a._post_process_generated({"cover_letter": "Sehr geehrte Damen und Herren,\n\nText der Bewerbung mit Erfahrung für die Stelle.\n\nFreundliche Grüsse\nA B"})
    assert "Freundliche Grüsse" not in out["cover_letter"]


def test_a_role_is_not_greeted_as_a_person():
    """Live 2026-12-01: "Dear VP of IT," and "Dear Geschäftsleitung (Executive
    Board / Management Board),"."""
    from app.services.text_language import is_person_name
    for role in ("VP of IT", "Geschäftsleitung (Executive Board / Management Board)", "HR Team",
                 "Head of Talent Acquisition", "Personalabteilung"):
        assert not is_person_name(role), role
        assert salutation("en", role) == "Dear Hiring Manager,"
    assert salutation("de", "Sandra Aebi") == "Guten Tag Sandra Aebi,"
