"""
D7 — "has full text" is judged on evidence, not on 300 characters.

Production 2026-12-02: 1,554 job-room search extracts passed the length test and
were never captured; 510 Coop "jobs" held only navigation, 20 Robert Walters
"jobs" a bot check; all 945 publicjobs.ch postings were stored as "fÃ¼r".
"""
from types import SimpleNamespace

import pytest

from app.models.database import JobOpportunity
from app.services.http_identity import response_text
from app.services.job_store import incomplete_job_ids, is_better_text
from app.services.posting_text import (
    NO_ROLE, best_body, has_body, is_held, repair_mojibake, text_defect)

BODY = ("Für unser Team in Bern suchen wir eine Projektleiterin. Ihre Aufgaben: Sie planen Projekte, "
        "führen Lieferanten und berichten der Geschäftsleitung. Ihr Profil: abgeschlossenes Studium und "
        "fünf Jahre Erfahrung in der Projektleitung, fliessend Deutsch. ") * 2
EXTRACT = ("der Mitarbeitenden * Du bist zuständig für die Erfassung von Rechnungen und Mieterdossiers "
           "* Erfahrung mit ImmoTop und MS Office * Einwandfreie Deutschkenntnisse in Wort und Schrift "
           "* Gute Kenntnisse im Steuerrecht und in der Buchhaltung * Teamfähige Persönlichkeit * Gute IT "
           "Kenntnisse und Freude an der Arbeit")
NAV = ("Zum Hauptinhalt Jobs suchen Sprache Deutsch English Français Mein Profil "
       + "Wird auf einer neuen Registerkarte geöffnet. " * 6)
BOT = ("Please verify you are a human. Access to this page has been denied because we believe you are using "
       "automation tools to browse the website. Cookies are required. " * 3)

SOFT = ("Übernimm die Filiale Kreuzplatz und berate unsere Kundschaft erstklassig. Dein Fachwissen über "
        "Lebensmittel begeistert Gäste wie Kolleginnen gleichermassen, und deine Art trägt viel bei. ") * 2


def test_a_search_extract_is_not_a_body_although_it_is_300_long():
    assert len(EXTRACT) >= 300
    assert text_defect(EXTRACT) == "fragment"


def test_a_cut_off_teaser_is_a_fragment():
    t = "Das stärkste Netzwerk im Gesundheitsmarkt. " * 3 + "Wir suchen Menschen mit Erfahrung in der Pflege..."
    assert text_defect(t) == "fragment"


def test_navigation_and_bot_checks_are_not_postings():
    assert text_defect(NAV) == "page_shell"
    assert text_defect(BOT) == "page_shell"   # says "required": a role word must not save it


def test_a_short_genuine_posting_is_accepted():
    t = ("Nous recherchons une assistante dentaire pour lui confier des travaux de secrétariat dans notre "
         "laboratoire dentaire. Nous offrons de bonnes conditions.")
    assert len(t) < 300 and text_defect(t) is None


def test_no_recognised_role_phrase_never_holds_a_job_back():
    t = ("Übernimm die Filiale Kreuzplatz und berate unsere Kundschaft erstklassig. Dein Fachwissen über "
         "Lebensmittel begeistert Gäste wie Kolleginnen gleichermassen, und deine Art trägt viel bei. ") * 2
    assert text_defect(t) == NO_ROLE and not is_held(NO_ROLE)


def test_a_long_posting_mentioning_javascript_is_a_posting():
    assert text_defect(BODY + "Erfahrung mit Webseiten, die 'enable JavaScript' verlangen. " + BODY) is None


def test_utf8_without_a_charset_header_is_not_read_as_latin1():
    raw = "<p>für Zürich</p>".encode("utf-8")
    r = SimpleNamespace(headers={"content-type": "text/html"}, content=raw, text=raw.decode("latin-1"))
    assert "für Zürich" in response_text(r)
    legacy = SimpleNamespace(headers={"content-type": "text/html; charset=iso-8859-1"}, content=b"", text="Müller")
    assert response_text(legacy) == "Müller"


def test_garbled_text_is_flagged_and_repaired_exactly():
    good = "Führung für Zürich – wir’re là à Genève"
    bad = good.encode("utf-8").decode("latin-1")
    assert text_defect(bad * 10) == "garbled"
    assert repair_mojibake(bad) == good
    assert repair_mojibake(good) == good
    assert repair_mojibake("São Paulo, Ångström, â la carte") == "São Paulo, Ångström, â la carte"


def test_a_one_sentence_summary_loses_to_the_page():
    summary = "Wir suchen einen erfahrenen strategischen Einkäufer für die Beschaffung. " * 2
    page = BODY * 2
    assert best_body(summary, page) == page.strip()
    assert best_body(BODY, NAV) == BODY.strip()
    assert best_body(None, page) == page.strip()


def test_a_body_replaces_a_defect_and_never_the_reverse():
    garbled = BODY.encode("utf-8").decode("latin-1")
    assert len(garbled) > len(BODY)
    assert is_better_text(BODY, garbled)
    assert not is_better_text(garbled, BODY)
    assert not is_better_text(BOT, BODY)
    assert not is_better_text(SOFT * 5, BODY)


def _job(db, source, **kw):
    j = JobOpportunity(title="Projektleiterin", company="X", source_id=source.id, is_live=True,
                       application_url=f"https://x.ch/{kw.pop('n')}", **kw)
    db.add(j)
    db.commit()
    return j


def test_the_verdict_follows_the_text_and_the_stale_clean_copy_goes(db, job_source):
    """1,549 re-captured ads would still have been scored on the old fragment:
    scoring prefers `description_clean`."""
    j = _job(db, job_source, n=1, description=EXTRACT, description_clean=EXTRACT)
    assert j.text_defect == "fragment"
    assert db.query(JobOpportunity).filter(has_body(), JobOpportunity.id == j.id).count() == 0
    j.description = BODY
    db.commit()
    assert j.text_defect is None and j.description_clean is None
    assert db.query(JobOpportunity).filter(has_body(), JobOpportunity.id == j.id).count() == 1


def test_rewriting_the_same_text_keeps_the_clean_copy(db, job_source):
    j = _job(db, job_source, n=2, description=BODY, description_clean="clean")
    j.description = BODY
    j.city = "Bern"
    db.commit()
    assert j.description_clean == "clean"


def test_held_and_role_free_jobs_are_captured_once_held_first(db, job_source):
    from datetime import datetime
    soft = _job(db, job_source, n=3, description=SOFT)
    held = _job(db, job_source, n=4, description=EXTRACT)
    tried = _job(db, job_source, n=5, description=EXTRACT, enriched_at=datetime.utcnow())
    newer_soft = _job(db, job_source, n=6, description=SOFT)
    assert soft.text_defect == NO_ROLE
    ids = incomplete_job_ids(db)
    assert ids[0] == held.id and set(ids) == {soft.id, held.id, newer_soft.id} and tried.id not in ids


def test_job_room_highlighted_extract_is_never_stored_as_the_description(monkeypatch):
    import asyncio
    import app.services.ingestion_service as ing
    ad = {"id": "a", "jobContent": {"jobDescriptions": [
        {"title": "Dev", "description": "x " * 100 + "<em>IT</em> Kenntnisse"}]}}
    full = {"id": "b", "jobContent": {"jobDescriptions": [{"title": "Dev", "description": BODY}]}}
    monkeypatch.setattr(ing.requests, "post", lambda *a, **k: SimpleNamespace(
        status_code=200, headers={}, json=lambda: [{"jobAdvertisement": ad}, {"jobAdvertisement": full}]))
    out = asyncio.run(ing.IngestionService()._ingest_job_room(keyword="IT"))
    assert [bool(r.description) for r in out] == [False, True]
