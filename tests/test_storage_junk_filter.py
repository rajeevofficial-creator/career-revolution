"""
The storage junk filter, 2026-12-02 source audit.

One word list was matched as SUBSTRINGS of both the title and the URL. Every
KSBL (100) and Interroll (42) posting was read correctly and then discarded at
storage because "karriere" is in the URL; Federal Administration and Swiss Life
URLs carry "/home/"; "abo" is inside "Laborant/in". Whole tokens only (§5 inv. 4).
"""
import pytest

from agents.job_search_agent.job_finder_agent import junk_reason


@pytest.mark.parametrize("title,url", [
    ("KSBL – Offene Stelle: Beleghebamme Frauenklinik (a)",
     "https://karriere.ksbl.ch/de/offene-stellen/jobs/detail/job/beleghebamme-frauenklinik-a/c5e72"),
    ("Ausbildung zum Industriekaufmann (m/w/d)",
     "https://www.interroll.com/de/karriere/stellenangebote/job-detail/ausbildung-zum-industriekaufmann"),
    ("Fachspezialist/in Informatiksicherheit", "https://www.stelle.admin.ch/stelle/de/home/stellen/123.html"),
    ("Laborant/in EFZ Chemie 100%", "https://jobs.example.ch/job/88123"),
    ("Policy Advisor Digital Trade", "https://jobs.example.ch/job/88124"),
    ("Power BI Dashboard Developer", "https://jobs.example.ch/job/88125"),
    ("Home Care Nurse 80%", "https://jobs.example.ch/job/88126"),
    ("Registered Nurse", "https://jobs.example.ch/job/88127"),
    ("Teamleiter Navigationssysteme", "https://jobs.example.ch/job/88128"),
    ("Collaborateur/trice comptable 80%", "https://jobs.example.ch/job/88129"),
])
def test_a_real_posting_is_not_page_furniture(title, url):
    assert junk_reason(title, url) is None


@pytest.mark.parametrize("title,url", [
    ("Forgot password?", "https://www.linkedin.com/uas/request-password-reset"),
    ("Cookie Policy", "https://example.ch/legal/cookie-policy"),
    ("Datenschutz", "https://example.ch/datenschutz"),
    ("Meine Merkliste ()", "https://www.hays.ch/merkliste"),
    ("Kostenloses Jobabo", "https://www.ostjob.ch/jobabo"),
    ("Jobs Archive", "https://www.akros.ch/login"),
])
def test_page_furniture_is_refused(title, url):
    assert junk_reason(title, url)


@pytest.mark.asyncio
async def test_storage_keeps_a_career_site_posting_and_refuses_a_menu_link(db, job_source):
    """The path that discarded KSBL: postings read correctly, refused at storage."""
    from unittest.mock import patch
    from agents.job_search_agent.job_finder_agent import JobFinderAgent
    from app.models.database import JobOpportunity
    from app.services.discovery_engine import SearchResult

    keep = SearchResult(title="Beleghebamme Frauenklinik (a)", source="career_site:sitemap",
                        url="https://karriere.ksbl.ch/de/offene-stellen/jobs/detail/job/beleghebamme/c5e72",
                        snippet="", source_db_id=job_source.id, company="KSBL", description="x" * 400)
    menu = SearchResult(title="Cookie Policy and Settings", source="direct_KSBL", snippet="",
                        url="https://karriere.ksbl.ch/de/cookie-policy", source_db_id=job_source.id)
    with patch("app.services.ingestion_service.IngestionService.ingest_all_sources", return_value=[keep, menu]):
        await JobFinderAgent(db).ingest_jobs("Switzerland", capture_details=False)
    urls = {j.application_url for j in db.query(JobOpportunity).all()}
    assert keep.url in urls
    assert menu.url not in urls


@pytest.mark.asyncio
async def test_a_structured_posting_is_not_judged_by_the_scraper_heuristic(db, job_source):
    """Production: 1,433 jobs.ch API postings a run were discarded because a
    three-word German title is on no English noun list."""
    from unittest.mock import patch
    from agents.job_search_agent.job_finder_agent import JobFinderAgent
    from app.models.database import JobOpportunity
    from app.services.discovery_engine import SearchResult

    api = SearchResult(title="Sachbearbeitung Immobilienbewirtschaftung", source="api_jobs.ch",
                       url="https://www.jobs.ch/en/vacancies/detail/1a2b3c/", snippet="",
                       source_db_id=job_source.id, company="Livit AG")
    scraped_marked = SearchResult(title="Avaloq Parametrierer (m/w/d)", source="direct_Hays",
                                  url="https://www.hays.ch/jobsuche/detail-avaloq-904662/1", snippet="",
                                  source_db_id=job_source.id)
    scraped_menu = SearchResult(title="Unternehmen Standorte", source="direct_Glassdoor",
                                url="https://www.glassdoor.ch/Unternehmen", snippet="",
                                source_db_id=job_source.id)
    with patch("app.services.ingestion_service.IngestionService.ingest_all_sources",
               return_value=[api, scraped_marked, scraped_menu]):
        await JobFinderAgent(db).ingest_jobs("Switzerland", capture_details=False)
    urls = {j.application_url for j in db.query(JobOpportunity).all()}
    assert api.url in urls
    assert scraped_marked.url in urls, "a posting marker is evidence in any language"
    assert scraped_menu.url not in urls, "a scraped menu link is still refused"


@pytest.mark.parametrize("title", ["Pflegefachfrau HF 50 - 100%", "Responsable d'Atelier (H/F)",
                                   "Zusteller:in Abend", "Analytiker/-in", "Netzelektriker (alle)"])
def test_posting_markers_are_recognised_in_every_language(title):
    from agents.job_search_agent.job_finder_agent import POSTING_TITLE_MARKERS
    assert POSTING_TITLE_MARKERS.search(title)


@pytest.mark.parametrize("title", ["Unternehmen", "Business Development", "Hfstrasse", "Michels Backtipp"])
def test_menu_words_carry_no_posting_marker(title):
    from agents.job_search_agent.job_finder_agent import POSTING_TITLE_MARKERS
    assert not POSTING_TITLE_MARKERS.search(title)


def test_a_one_word_german_title_from_a_feed_is_a_posting():
    """437 postings a run ("Geschäftsführer:in", "Lagerist:in") were refused."""
    from agents.job_search_agent.job_finder_agent import refusal_reason
    for title in ("Geschäftsführer:in", "Lagerist:in", "Elektroinstallateur"):
        assert refusal_reason(title, "https://jobs.x.ch/job/12345", "api_jobs.ch", "Switzerland") is None
    assert refusal_reason("Übersicht", "https://x.ch/a", "direct_x", "Switzerland") is not None
