# -*- coding: utf-8 -*-
"""Guards for APP-2 — job-room.ch, 56% of the catalogue.

Every job-room ad went to the `generic` apply strategy, which drove the
job-room page itself. But a job-room ad is a listing, not a form: its
`applyChannel` names where to apply. Measured on a random 200 live ads:

* 36.5% were CANCELLED or ARCHIVED at the source while live in My Matches —
  the HTML liveness check saw an Angular shell answering 200 and called them
  alive;
* of the published ones, a third resolve to jobs.ch or a known ATS;
* 38% of `formUrl` values carry no scheme, so a naive host check saw nothing.

Names describe the wrong behaviour, per CLAUDE.md §6.
"""

import json

import pytest
import requests

from app.services import job_room
from app.services.job_room import JobRoomAd, normalise_url, parse_ad

AD_ID = "c55a064b-c869-46b4-a7fa-f149896b1344"
AD_URL = f"https://www.job-room.ch/home/job-seeker/job-detail/{AD_ID}"


def _payload(status="PUBLISHED_PUBLIC", form_url=None, external=None, email=None,
             phone=None, post=None, company="Audemars Piguet SA"):
    return {
        "status": status,
        "jobContent": {
            "company": {"name": company},
            "externalUrl": external,
            "applyChannel": {
                "formUrl": form_url, "emailAddress": email, "phoneNumber": phone,
                "postAddress": post, "rawPostAddress": None, "additionalInfo": None,
            },
        },
    }


# ── URL handling ────────────────────────────────────────────────────────────

def test_a_scheme_less_form_url_is_not_read_as_having_no_host():
    """38% of sampled formUrls look like `www.jobs.ch/de/...`."""
    assert normalise_url("www.jobs.ch/de/stellenangebote/detail/x") == \
        "https://www.jobs.ch/de/stellenangebote/detail/x"


@pytest.mark.parametrize("raw", [None, "", "  ", "mailto:hr@example.com",
                                 "tel:+41441234567", "javascript:void(0)", "not a url"])
def test_unusable_urls_become_none_rather_than_a_bad_destination(raw):
    assert normalise_url(raw) is None


def test_a_portal_link_mentioning_job_room_in_a_tracking_parameter_is_not_job_room():
    """job-room hands out jobup.ch links with `utm_source=job-room.ch`.
    A substring check would send them straight back into the resolver."""
    url = "https://www.jobup.ch/fr/emplois/detail/1/?utm_source=job-room.ch"
    assert not job_room.is_job_room_url(url)
    assert job_room.ad_id_from_url(url) is None


def test_the_ad_id_is_read_from_the_job_detail_path():
    assert job_room.ad_id_from_url(AD_URL) == AD_ID
    assert job_room.ad_id_from_url("https://www.job-room.ch/aav") is None


# ── reading an ad ───────────────────────────────────────────────────────────

@pytest.mark.parametrize("status,expected", [
    ("PUBLISHED_PUBLIC", True), ("PUBLISHED_RESTRICTED", True),
    ("CANCELLED", False), ("ARCHIVED", False), ("REJECTED", False),
    ("INSPECTING", None), ("CREATED", None),
])
def test_status_maps_to_open_closed_or_unknown(status, expected):
    """A workflow status we do not recognise is UNKNOWN — never guessed closed."""
    assert parse_ad(AD_ID, _payload(status=status)).is_open is expected


def test_the_form_url_is_preferred_and_external_url_is_the_fallback():
    ad = parse_ad(AD_ID, _payload(form_url="www.jobs.ch/x", external="https://other.ch/y"))
    assert ad.apply_url == "https://www.jobs.ch/x"
    ad = parse_ad(AD_ID, _payload(form_url=None, external="https://other.ch/y"))
    assert ad.apply_url == "https://other.ch/y", "26 of 200 ads carry only externalUrl"


@pytest.mark.parametrize("kw,channel", [
    ({"form_url": "https://a.ch/x"}, "url"),
    ({"email": "jobs@example.ch"}, "email"),
    ({"phone": "+41 44 123 45 67"}, "phone"),
    ({"post": {"name": "HR", "street": "Bahnhofstrasse", "houseNumber": "1",
               "postalCode": "8001", "city": "Zürich"}}, "post"),
    ({}, "none"),
])
def test_the_application_channel_is_identified(kw, channel):
    assert parse_ad(AD_ID, _payload(**kw)).channel == channel


def test_an_unreachable_api_is_not_evidence_the_ad_is_closed(monkeypatch):
    """§5 invariant 11: a timeout is UNKNOWN, forever."""
    def _boom(*a, **k):
        raise requests.Timeout()
    monkeypatch.setattr(job_room.requests, "get", _boom)
    ad = job_room.fetch_ad(AD_URL)
    assert ad.is_open is None and ad.error


def test_an_http_error_is_not_evidence_the_ad_is_closed(monkeypatch):
    class _R:
        status_code = 404
    monkeypatch.setattr(job_room.requests, "get", lambda *a, **k: _R())
    assert job_room.fetch_ad(AD_URL).is_open is None


# ── liveness: one rule for the sweep and the apply path ─────────────────────

def _fake_fetch(ad):
    return lambda url, session=None: ad


def test_a_cancelled_job_room_ad_is_dead_not_alive(monkeypatch):
    """The HTML route got an Angular shell with HTTP 200 and called it alive."""
    from app.services.job_liveness import DEAD, JobLivenessService

    monkeypatch.setattr(job_room, "fetch_ad",
                        _fake_fetch(JobRoomAd(ad_id=AD_ID, status="CANCELLED")))
    monkeypatch.setattr("app.services.job_liveness.requests.get",
                        lambda *a, **k: pytest.fail("fetched the HTML shell instead of the API"))
    v = JobLivenessService().check(AD_URL)
    assert v.status == DEAD and v.tier == "TAPI"


def test_an_inconclusive_api_answer_never_counts_as_a_strike(monkeypatch, db, job_opportunity):
    from app.services.job_liveness import UNKNOWN, JobLivenessService

    monkeypatch.setattr(job_room, "fetch_ad",
                        _fake_fetch(JobRoomAd(ad_id=AD_ID, error="HTTP 503")))
    svc = JobLivenessService()
    v = svc.check(AD_URL)
    assert v.status == UNKNOWN
    job_opportunity.application_url = AD_URL
    assert svc.apply_verdict(db, job_opportunity, v) is False
    assert job_opportunity.is_live is True


def test_non_job_room_urls_do_not_consult_the_api(monkeypatch):
    monkeypatch.setattr(job_room, "fetch_ad",
                        lambda *a, **k: pytest.fail("consulted job-room for another site"))
    from app.services.job_liveness import JobLivenessService
    assert JobLivenessService._job_room_verdict("https://www.jobs.ch/de/x") is None


# ── ATS detection is by host ────────────────────────────────────────────────

@pytest.mark.parametrize("url,ats", [
    ("https://www.jobs.ch/de/x", "jobsch"),
    ("www.jobs.ch/de/x", "jobsch"),
    ("https://ictjobs.ch/job/1", "generic"),        # was misrouted to jobsch
    ("https://www.jobup.ch/fr/emplois/detail/1/?utm_source=job-room.ch", "generic"),
    ("https://www.job-room.ch/home/job-seeker/job-detail/x", "jobroom"),
    ("https://sunrise.wd3.myworkdayjobs.com/x", "workday"),
    ("https://example.com/careers?ref=linkedin.com", "generic"),
])
def test_ats_detection_matches_the_host_not_a_substring(url, ats):
    from agents.auto_apply_agent import _detect_ats
    assert _detect_ats(url) == ats


# ── the apply path ──────────────────────────────────────────────────────────

@pytest.fixture
def jr_application(db, test_user, job_opportunity):
    from app.models.database import JobApplication

    job_opportunity.application_url = AD_URL
    job_opportunity.is_live = True
    row = JobApplication(
        user_id=test_user.id, job_opportunity_id=job_opportunity.id,
        application_url=AD_URL, status="prepared",
        tailored_cv="# CV", cover_letter="Dear Hiring Manager,",
    )
    db.add(row)
    db.commit()
    return row


@pytest.fixture
def browser(monkeypatch):
    """Record what the browser session would have been asked to do."""
    import agents.auto_apply_agent as agent_mod

    calls = []

    def _session(ats, app_data, user_email, linkedin_cookies=None):
        calls.append((ats, app_data["url"]))
        return {"success": False, "intervention": True, "message": "stub", "log": []}

    monkeypatch.setattr(agent_mod, "_run_playwright_in_thread", _session)
    return calls


async def test_a_job_room_ad_is_applied_at_its_destination(db, jr_application, browser, monkeypatch):
    import agents.auto_apply_agent as agent_mod

    monkeypatch.setattr(job_room, "fetch_ad", _fake_fetch(parse_ad(AD_ID, _payload(
        form_url="lonza.wd3.myworkdayjobs.com/en-US/Lonza_Careers/job/CH---Stein/X_1"))))
    await agent_mod.AutoApplyAgent(db).run_automation(jr_application.id)

    assert browser, "no browser run happened"
    ats, url = browser[0]
    assert url == "https://lonza.wd3.myworkdayjobs.com/en-US/Lonza_Careers/job/CH---Stein/X_1", (
        "the browser was sent to the job-room page instead of where it says to apply"
    )
    assert ats == "workday", "the destination's ATS was not re-detected"


async def test_a_job_room_ad_pointing_at_another_listing_is_not_driven_as_a_form(db, jr_application, browser, monkeypatch):
    """A destination that is itself a job board (jobs.ch) with no link to the
    employer's portal is a listing, not an application form. It used to be
    opened in the browser and filled as if it were one."""
    import agents.auto_apply_agent as agent_mod

    monkeypatch.setattr(job_room, "fetch_ad", _fake_fetch(parse_ad(AD_ID, _payload(
        form_url="www.jobs.ch/de/stellenangebote/detail/5d566f3f"))))
    res = await agent_mod.AutoApplyAgent(db).run_automation(jr_application.id)

    assert browser == [], "a job board's listing page was driven as an application form"
    assert res["status"] == "intervention"
    db.refresh(jr_application)
    assert jr_application.intervention_message.startswith("[consolidator_unresolved]")


async def test_a_withdrawn_ad_starts_no_browser_and_leaves_the_matches(
    db, jr_application, job_opportunity, browser, monkeypatch
):
    import agents.auto_apply_agent as agent_mod

    monkeypatch.setattr(job_room, "fetch_ad", _fake_fetch(
        parse_ad(AD_ID, _payload(status="CANCELLED", form_url="https://a.ch/x"))))
    res = await agent_mod.AutoApplyAgent(db).run_automation(jr_application.id)

    assert browser == [], "a browser was launched for a withdrawn posting"
    assert res["status"] == "closed"
    db.refresh(jr_application)
    db.refresh(job_opportunity)
    assert jr_application.status == "closed", (
        "a withdrawn ad went back to draft, so Run Auto offered a dead job again")
    assert "CANCELLED" in jr_application.intervention_message
    assert job_opportunity.is_live is False, "the dead job stays in My Matches"


async def test_an_email_only_ad_says_where_to_send_rather_than_failing(
    db, jr_application, browser, monkeypatch
):
    """The app does not send e-mail on the user's behalf — it must say so."""
    import agents.auto_apply_agent as agent_mod

    monkeypatch.setattr(job_room, "fetch_ad", _fake_fetch(
        parse_ad(AD_ID, _payload(email="jobs@audemarspiguet.com"))))
    res = await agent_mod.AutoApplyAgent(db).run_automation(jr_application.id)

    assert browser == []
    assert res["status"] == "intervention"
    db.refresh(jr_application)
    assert "jobs@audemarspiguet.com" in jr_application.intervention_message


async def test_an_unreachable_api_stops_rather_than_driving_the_job_room_page(
    db, jr_application, browser, monkeypatch
):
    import agents.auto_apply_agent as agent_mod

    monkeypatch.setattr(job_room, "fetch_ad", _fake_fetch(
        JobRoomAd(ad_id=AD_ID, error="unreachable (Timeout)")))
    res = await agent_mod.AutoApplyAgent(db).run_automation(jr_application.id)

    assert browser == [], "fell back to driving the job-room page"
    assert res["status"] == "intervention"
    db.refresh(jr_application)
    assert jr_application.status == "requires_intervention"


async def test_a_job_room_link_without_an_ad_id_is_refused_clearly(db, test_user, browser):
    """The catalogue holds the RAV sign-up page as a "job" (id 2210)."""
    import agents.auto_apply_agent as agent_mod
    from app.models.database import JobApplication

    row = JobApplication(user_id=test_user.id, application_url="https://www.job-room.ch/aav",
                         status="prepared", tailored_cv="# CV", cover_letter="Dear,")
    db.add(row)
    db.commit()
    res = await agent_mod.AutoApplyAgent(db).run_automation(row.id)
    assert browser == []
    assert res["status"] == "intervention"


async def test_the_prepare_time_probe_resolves_the_target_before_any_browser(
    db, jr_application, job_opportunity, monkeypatch
):
    """The Prepare-time portal probe skipped target resolution and drove a
    CANCELLED job-room listing's own login page in a browser until the LLM loop
    guard refused the sixth identical prompt (EY #33, 2026-11-30)."""
    import agents.auto_apply_agent as agent_mod
    import playwright.async_api as pa

    def _no_browser(*a, **k):
        raise AssertionError("a browser was started for a withdrawn posting")

    monkeypatch.setattr(pa, "async_playwright", _no_browser)
    monkeypatch.setattr(job_room, "fetch_ad", _fake_fetch(
        parse_ad(AD_ID, _payload(status="CANCELLED", form_url="https://a.ch/x"))))
    res = await agent_mod.AutoApplyAgent(db).probe_and_prepare_portal(jr_application.id)

    assert res["status"] == "closed"
    db.refresh(jr_application)
    assert jr_application.status == "closed"


def test_a_german_jobs_ch_link_is_resolved():
    """Stämpfli #37 (2026-11-30): job-room handed over
    jobs.ch/de/stellenangebote/detail/<id>; only /vacancies/detail/ was parsed,
    so the application stopped as unresolved."""
    from app.services.consolidator_resolver import _JOBS_CH_ID_RE
    ad = "75cc32b9-6fa4-4aa0-a663-ae517dd09ca4"
    for path in ("en/vacancies", "de/stellenangebote", "fr/offres-emplois"):
        m = _JOBS_CH_ID_RE.search(f"https://www.jobs.ch/{path}/detail/{ad}/?utm_source=job-room.ch")
        assert m and m.group(1) == ad, path


# ── job-room is the public portal, searched with the users' own titles ───────

def test_job_room_is_identified_by_host_not_substring():
    """'"rav" in source_name' matched "Travel"; the flag is by host (invariant 18)."""
    from app.main import _is_job_room_host
    assert _is_job_room_host("https://www.job-room.ch/home/job-seeker/job-detail/x")
    assert _is_job_room_host("www.work.swiss/job/1")
    assert not _is_job_room_host("https://www.travel-jobs.ch/rav")
    assert not _is_job_room_host("https://job-room.ch.evil.example/x")


def test_nothing_claims_early_access():
    """The app reads PUBLIC job-room ads only; the RAV-restricted 5-day window
    needs a RAV-linked login it does not use. The UI said "RAV Pre-Access"."""
    import pathlib
    root = pathlib.Path(__file__).parent.parent
    for rel in ("simple_frontend/app.js", "simple_frontend/index.html", "app/main.py", "app/services/ingestion_service.py"):
        src = (root / rel).read_text(encoding="utf-8")
        assert "RAV Pre-Access" not in src and "is_early_access" not in src, rel


def _jr_page(n, start=0):
    return [{"jobAdvertisement": {"id": f"ad{start + i}", "status": "PUBLISHED_PUBLIC",
             "jobContent": {"jobDescriptions": [{"title": f"Job {start + i}", "description": "x" * 50}],
                            "company": {"name": "Acme"}}}} for i in range(n)]


class _Resp:
    def __init__(self, items, total):
        self.status_code = 200
        self._items = items
        self.headers = {"x-total-count": str(total)}

    def json(self):
        return self._items


def _run_jr(monkeypatch, pages, known_after=None):
    import asyncio
    import app.services.ingestion_service as ing
    calls = []

    def fake_post(url, json=None, headers=None, timeout=None):
        calls.append(json)
        page = int(url.split("page=")[1].split("&")[0])
        return _Resp(pages[page] if page < len(pages) else [], sum(len(p) for p in pages))
    monkeypatch.setattr(ing.requests, "post", fake_post)
    monkeypatch.setattr(ing, "catalogue_page_already_known",
                        lambda results: known_after is not None and len(calls) >= known_after)
    res = asyncio.run(ing.IngestionService()._ingest_job_room(location="Switzerland", keyword=""))
    return res, calls


def test_job_room_capture_is_not_keyword_filtered(monkeypatch):
    """Capture records what is published; relevance is decided per user later.
    A fixed IT list saw 2,441 of 12,576 weekly ads; titles as phrases saw 33."""
    from app.config import JOB_ROOM_PAGE_SIZE
    _, calls = _run_jr(monkeypatch, [_jr_page(10)])
    assert calls[0]["keywords"] == []


def test_job_room_pages_until_it_reaches_known_ads(monkeypatch):
    """It read one page of 80 and never paged: a sync after any gap lost the rest."""
    from app.config import JOB_ROOM_PAGE_SIZE
    full = JOB_ROOM_PAGE_SIZE
    res, calls = _run_jr(monkeypatch, [_jr_page(full), _jr_page(full, full), _jr_page(full, 2 * full)], known_after=2)
    assert len(calls) == 2 and len(res) == 2 * full


def test_job_room_stops_at_the_end_of_results(monkeypatch):
    from app.config import JOB_ROOM_PAGE_SIZE
    res, calls = _run_jr(monkeypatch, [_jr_page(JOB_ROOM_PAGE_SIZE), _jr_page(7, JOB_ROOM_PAGE_SIZE)])
    assert len(calls) == 2 and len(res) == JOB_ROOM_PAGE_SIZE + 7


def test_job_room_paging_is_bounded(monkeypatch):
    from app.config import JOB_ROOM_PAGE_SIZE, JOB_ROOM_MAX_PAGES
    pages = [_jr_page(JOB_ROOM_PAGE_SIZE, i * JOB_ROOM_PAGE_SIZE) for i in range(JOB_ROOM_MAX_PAGES + 5)]
    _, calls = _run_jr(monkeypatch, pages)
    assert len(calls) == JOB_ROOM_MAX_PAGES
