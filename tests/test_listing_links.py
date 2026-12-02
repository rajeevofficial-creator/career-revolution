"""
Source coverage, 2026-12-02: 131 of 231 active Swiss sources had produced no
job in 35 days. Each test pins a cause found in that audit.
"""
import pathlib
import re

import pytest
from bs4 import BeautifulSoup

from app.services.listing_links import anchors_from_html, posting_links, link_shape

HAYS = "https://www.hays.ch/jobsuche/stellenangebote-jobs"


def _hays_anchors():
    return [
        ("https://www.hays.ch/jobsuche/stellenangebote-jobs-detail-avaloq-parametrierer-zuerich-904662/1", ""),
        ("https://www.hays.ch/jobsuche/stellenangebote-jobs-detail-einkaeufer-zuerich-904207/1", ""),
        ("https://www.hays.ch/jobsuche/stellenangebote-jobs-detail-manufacturing-engineer-zuerich-903917/1", ""),
        ("https://www.hays.ch/jobsuche/stellenangebote-jobs?lang=en", "Update Language"),
        ("https://www.hays.ch/jobsuche/stellenangebote-jobs?lang=fr", "Update Language"),
        ("https://www.hays.ch/merkliste", "Meine Merkliste ()"),
        ("https://www.hays.ch/login", "Login"),
    ]


def test_hays_postings_are_found_and_its_language_links_are_not():
    """Production: the keyword scraper kept 'Update Language' x7 as Hays jobs
    and dropped every posting, whose last path segment is '1'."""
    got = posting_links(_hays_anchors(), HAYS)
    assert {p.url.split("-")[-1] for p in got} == {"904662/1", "904207/1", "903917/1"}
    titles = {p.title for p in got}
    assert "Avaloq Parametrierer Zuerich" in titles
    assert not any("Stellenangebote" in t for t in titles), "template words shared by every slug are dropped"


def test_filter_links_with_short_values_are_not_postings():
    """Production: Jobwinner and Alpha-Jobs' category tags (?tag=626) outnumber
    the postings on page 1 and were chosen as the listing."""
    anchors = [(f"https://www.jobwinner.ch/jobs?tag={n}", f"Category {n}") for n in range(620, 632)]
    anchors += [(f"https://www.jobwinner.ch/job/18698021{n}", f"Techniker/in Nummer {n}") for n in range(10, 14)]
    got = posting_links(anchors, "https://www.jobwinner.ch/jobs")
    assert got and all("/job/" in p.url for p in got)


def test_an_action_link_does_not_win_the_tie_with_its_posting():
    """Production: Phaidon's /job/<slug-id>/save_job links tied the postings
    one for one and every 'job' was titled 'Save Job'."""
    anchors = []
    for slug in ("recruitment-consultant-2027-start-6105228", "graduate-recruitment-consultant-6105229",
                 "experienced-recruitment-consultant-wmd-6105230", "senior-delivery-consultant-6105231"):
        u = f"https://www.phaidoninternational.com/job/{slug}"
        anchors += [(u, slug.replace("-", " ").title()), (u + "/save_job", "Save Job")]
    got = posting_links(anchors, "https://www.phaidoninternational.com/jobs")
    assert len(got) == 4 and not any(p.url.endswith("save_job") for p in got)


def test_a_page_with_no_listing_yields_nothing_not_its_menu():
    anchors = [("https://x.ch/about", "About us"), ("https://x.ch/contact", "Contact"),
               ("https://x.ch/jobs?lang=de", "Deutsch"), ("https://x.ch/jobs?lang=fr", "Français")]
    assert posting_links(anchors, "https://x.ch/jobs") == []


def test_an_article_list_is_not_a_listing():
    """Production: Zühlke's careers page and NZZ's job portal carry article
    lists shaped exactly like listings (/insights/<slug>, /ratgeber/artikel/1273)."""
    anchors = [(f"https://www.zuehlke.com/en/careers/insights/how-ai-is-reshaping-careers-part-{n}", f"Article {n}")
               for n in range(5)]
    anchors += [(f"https://jobs.nzz.ch/ratgeber/artikel/127{n}/some-title", f"Ratgeber {n}") for n in range(5)]
    assert posting_links(anchors, "https://www.zuehlke.com/en/careers") == []


def test_slugs_on_a_home_page_are_its_pages_not_postings():
    """Production: ERNI's and Kienbaum's registry URLs land on the home page;
    its blog posts are bare slugs."""
    anchors = [(f"https://www.betterask.erni/why-successful-projects-often-fail-{n}/", f"Post {n}") for n in range(6)]
    assert posting_links(anchors, "https://www.betterask.erni/") == []


def test_slugs_under_the_listings_own_path_are_postings():
    """Akros lists its jobs as /jobs/<slug>/<city>/ with no identifier."""
    anchors = [("https://www.akros.ch/jobs/ux-consultant-business-analyst/bern/", "UX Consultant"),
               ("https://www.akros.ch/jobs/java-software-engineer-fullstack/bern/", "Java Engineer"),
               ("https://www.akros.ch/jobs/senior-angular-frontend-engineer/zug/", "Angular Engineer")]
    assert len(posting_links(anchors, "https://www.akros.ch/jobs/")) == 3


def test_a_button_label_takes_its_cards_heading():
    """Production: every KSBL posting was titled 'Zur Stellenanzeige'."""
    html = "".join(
        f'<div class="card"><h3>Kliniksekretärin {n}</h3>'
        f'<a href="/de/offene-stellen/jobs/detail/job/kliniksekretaerin-kliniksekretaer-chirurgie-{n}/c5e7{n}">Zur Stellenanzeige</a></div>'
        for n in range(3))
    soup = BeautifulSoup(html, "html.parser")
    got = posting_links(anchors_from_html(soup, "https://karriere.ksbl.ch/de/offene-stellen"),
                        "https://karriere.ksbl.ch/de/offene-stellen")
    assert sorted(p.title for p in got) == ["Kliniksekretärin 0", "Kliniksekretärin 1", "Kliniksekretärin 2"]


def test_a_card_title_beats_its_longer_description_link():
    """Production: Ostjob and MyJob 'titles' were the first line of the description."""
    anchors = []
    for n in range(3):
        u = f"https://www.ostjob.ch/job/innenausbauer-im-fahrzeugbau/113525{n}"
        anchors += [(u, f"Innenausbauer {n}"),
                    (u, "Sie montieren Baugruppen, Komponenten und Geräte nach Plan und Vorgabe.")]
    got = posting_links(anchors, "https://www.ostjob.ch/jobs")
    assert sorted(p.title for p in got) == ["Innenausbauer 0", "Innenausbauer 1", "Innenausbauer 2"]


def test_a_short_number_is_a_filter_and_a_long_one_an_identifier():
    assert "{n}" in link_shape("https://x.ch/jobs?region=101")[1] or "={id}" not in link_shape(
        "https://x.ch/jobs?region=101")[1]
    assert "={id}" in link_shape("https://x.ch/view?id=625614273080534713")[1]


def test_the_scraper_puts_structure_first_and_keeps_its_keyword_results():
    """No source that works today may lose a job: the keyword pass stays as a
    second opinion, and its menu links are refused at storage as before."""
    from app.services.ingestion_service import IngestionService
    html = "".join(f'<a href="{u}">{t}</a>' for u, t in _hays_anchors())
    html += '<a href="https://www.hays.ch/jobsuche/stellen-uebersicht">Alle Stellen ansehen</a>'
    res, _ = IngestionService()._parse_job_links(html, HAYS, "Hays", set())
    urls = [r.url for r in res]
    assert urls[0].endswith("904662/1") or urls[0].endswith("904207/1") or urls[0].endswith("903917/1")
    assert sum(1 for u in urls if "detail" in u) == 3
    assert any(u.endswith("stellen-uebersicht") for u in urls), "keyword results are kept after the structural ones"


def test_one_editorial_rule_serves_the_selector_the_sitemap_and_liveness():
    """Production: ARYZTA's sitemap put /news/details/<slug>-1/ pages in the
    catalogue as 88 jobs, and NZZ's /ratgeber/ advice pages as 116. One owner
    decides 'editorial'; the sitemap reader and the liveness check ask it."""
    from app.services.career_sites import looks_like_job_url
    from app.services.job_liveness import NOT_A_POSTING, JobLivenessService
    news = "https://www.hiestand.ch/news/details/michels-backtipp-1/"
    assert not looks_like_job_url(news)
    assert looks_like_job_url("https://www.hilti.ch/content/hilti/jobs/details/12345")
    verdict = JobLivenessService.check_url_shape("https://jobs.nzz.ch/ratgeber/artikel/1273/some-title")
    assert verdict is not None and verdict.status == NOT_A_POSTING
    assert JobLivenessService.check_url_shape("https://www.hilti.ch/content/hilti/jobs/details/12345") is None
