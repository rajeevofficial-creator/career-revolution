"""
LinkedIn capture is tiered, measured, and escalated.

Production symptom: from November 2026 every LinkedIn card's company was
"Unknown" for weeks — LinkedIn changed its markup — and nothing reported it.
Each field now comes from the first tier that yields it (selector, structure,
slug, guest page), the tier is recorded, and a fetch that degrades says so on
the banner, early ("layout changed — running on fallbacks") and loudly ("jobs
could not be read").
"""

from app.services.linkedin_browser import LinkedInBrowserService, company_and_location_from_card_lines
from app.services.linkedin_capture import CaptureStats, assess_capture_health, resolve_card_fields


def _rc(**kw):
    base = {"title": "Head of IT", "companySel": "", "companySlug": "", "location": "", "lines": []}
    base.update(kw)
    return base


def test_the_first_tier_that_yields_wins_and_is_recorded():
    co, loc, prov = resolve_card_fields(_rc(companySel="Acme AG", location="Zug"), company_and_location_from_card_lines)
    assert (co, loc, prov) == ("Acme AG", "Zug", {"company": "selector", "location": "selector"})
    co, loc, prov = resolve_card_fields(_rc(lines=["Head of IT", "Beta Bank", "Zürich"]), company_and_location_from_card_lines)
    assert (co, prov["company"], loc, prov["location"]) == ("Beta Bank", "structure", "Zürich", "structure")
    co, _, prov = resolve_card_fields(_rc(companySlug="Gamma Ltd"), company_and_location_from_card_lines)
    assert (co, prov["company"]) == ("Gamma Ltd", "slug")


def test_nothing_found_is_recorded_as_missing():
    s = CaptureStats()
    s.record({"location": "selector"})
    assert s.missing["company"] == 1 and s.by_tier["location"]["selector"] == 1
    s.filled_later("company")
    assert s.missing["company"] == 0 and s.by_tier["company"]["guest_page"] == 1


def _stats(cards, missing_company=0, selector_company=None, known=None, links=None):
    s = CaptureStats()
    sel = cards - missing_company if selector_company is None else selector_company
    for i in range(cards):
        prov = {"location": "selector"}
        if i < cards - missing_company:
            prov["company"] = "selector" if i < sel else "structure"
        s.record(prov)
    s.known_layout_cards = cards if known is None else known
    s.links_seen = cards if links is None else links
    return s


def test_job_links_but_no_readable_card_is_critical():
    raise_, _ = assess_capture_health(_stats(0, links=12))
    assert [(c, sev) for c, sev, *_ in raise_] == [("linkedin_capture_failed", "critical")]


def test_a_field_missing_on_too_many_cards_is_degraded():
    raise_, _ = assess_capture_health(_stats(10, missing_company=4))
    codes = {c for c, *_ in raise_}
    assert "linkedin_capture_degraded" in codes
    assert any("company missing on 40%" in d for c, _, _, d in raise_ if c == "linkedin_capture_degraded")


def test_running_on_fallbacks_is_an_early_warning():
    """No card matched the known layout and tier 1 read no company: the fallbacks
    are carrying capture — say so before they fail too."""
    raise_, _ = assess_capture_health(_stats(10, selector_company=0, known=0))
    assert {c for c, *_ in raise_} == {"linkedin_layout_changed"}


def test_a_healthy_fetch_clears_every_capture_issue():
    raise_, resolve = assess_capture_health(_stats(10))
    assert raise_ == []
    assert set(resolve) == {"linkedin_capture_failed", "linkedin_capture_degraded", "linkedin_layout_changed"}


def test_too_few_cards_are_not_judged():
    raise_, _ = assess_capture_health(_stats(2, missing_company=2, selector_company=0, known=0))
    assert raise_ == []


def test_the_report_reaches_the_banner_and_the_session(db, test_user):
    import json
    from app.models.database import LinkedInSession, SystemIssue
    row = LinkedInSession(user_id=test_user.id); db.add(row); db.commit()
    svc = LinkedInBrowserService()
    svc._capture_stats = _stats(10, missing_company=5, selector_company=0, known=0)
    svc._report_capture_health(db, row)
    active = {i.code for i in db.query(SystemIssue).filter_by(is_active=True)}
    assert {"linkedin_capture_degraded", "linkedin_layout_changed"} <= active
    assert json.loads(row.capture_health)["missing"]["company"] == 5
    svc._capture_stats = _stats(10)
    svc._report_capture_health(db, row)
    active = {i.code for i in db.query(SystemIssue).filter_by(is_active=True)}
    assert not ({"linkedin_capture_degraded", "linkedin_layout_changed"} & active)


async def test_a_live_style_extraction_records_its_tiers():
    from playwright.async_api import async_playwright
    html = ('<main><div class="list">'
            '<div class="gz1"><p><a href="https://www.linkedin.com/jobs/view/111/">Head of IT</a></p>'
            '<div class="q1">Acme AG</div><div class="q2">Zug, Switzerland</div></div>'
            '<div class="gz1"><p><a href="https://www.linkedin.com/jobs/view/222/">CTO</a></p>'
            '<div class="q1">Beta Bank</div><div class="q2">Zürich, Switzerland</div></div>'
            '</div></main>')
    svc = LinkedInBrowserService()
    svc._last_auth_state = "public"
    svc._current_user_id = 0
    svc._capture_stats = CaptureStats()
    async with async_playwright() as pw:
        browser = await pw.chromium.launch(headless=True)
        page = await browser.new_page()
        await page.set_content(html)
        jobs = await svc._extract_job_cards(page, 10)
        await browser.close()
    s = svc._capture_stats
    assert s.cards == 2 and s.links_seen >= 2 and s.known_layout_cards == 0
    assert s.by_tier["company"]["structure"] == 2 and s.missing["company"] == 0
    assert all(j["provenance"]["company"] == "structure" for j in jobs)


def test_hirer_metadata_is_never_a_location():
    """Live 2026-12-01: 'Promoted by hirer · No response insights available yet'
    was stored as the location of two jobs."""
    from app.services.linkedin_browser import looks_like_card_metadata
    lines = ["Head of Software and Product Engineering", "Noir",
             "Promoted by hirer · No response insights available yet", "Zug, Switzerland (On-site)"]
    assert company_and_location_from_card_lines(lines, lines[0]) == ("Noir", "Zug, Switzerland (On-site)")
    assert looks_like_card_metadata("Promoted by hirer · Responses managed off LinkedIn")
    assert looks_like_card_metadata("12 applicants")
    assert not looks_like_card_metadata("Zürich, Switzerland (Hybrid)")
    assert not looks_like_card_metadata("Aktiengesellschaft Muster")   # 'aktiv' is a whole word only
    co, loc, prov = resolve_card_fields(
        _rc(location="Promoted by hirer · No response insights available yet",
            lines=["Head of IT", "Noir", "Promoted by hirer", "Bern, Switzerland"]),
        company_and_location_from_card_lines, looks_like_card_metadata)
    assert (loc, prov["location"]) == ("Bern, Switzerland", "structure")
