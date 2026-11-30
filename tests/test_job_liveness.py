"""
Tests for the job liveness pipeline.

Pins the behaviour that matters most: a DEAD verdict requires positive
evidence, and a transient failure can never retire a live catalogue.
"""

import pytest
from datetime import datetime, timedelta
from unittest.mock import patch, MagicMock

import requests

from app.models.database import JobOpportunity
from app.services.job_liveness import (
    JobLivenessService, LivenessVerdict, ALIVE, DEAD, UNKNOWN, NOT_A_POSTING,
)


def _resp(status=200, text="", url="https://example.com/jobs/view/123"):
    r = MagicMock()
    r.status_code = status
    r.text = text
    r.url = url
    return r


@pytest.fixture
def svc():
    return JobLivenessService()


# ═══════════════════════════════════════════════════════════════════════════
# Tier 0 — URL shape
# ═══════════════════════════════════════════════════════════════════════════

class TestUrlShape:
    @pytest.mark.parametrize("url", [
        "https://www.alpha.ch/en/jobs?q=Head+of+technology",
        "https://www.alpha.ch/en/jobs?q=Head+of+innovation",
        "https://example.com/careers?search=director",
        "https://example.com/vacancies?keywords=it",
        "https://example.com/jobs",
        "https://example.com/stellen",
        "https://www.jobscout24.ch/en/jobs/data%20protection%20officer/",
        "https://www.michaelpage.ch/jobs/executive-search",
        "https://www.glassdoor.ch/Job/switzerland-cto-jobs-SRCH_IL.0,11_IN226_KO12,15.htm",
        "https://www.randstad.ch/en/jobs/s-it/s2-it-management/",
        "https://www.roberthalf.com/ch/en/insights/research-and-insights",
    ])
    def test_search_and_index_urls_are_not_postings(self, svc, url):
        """
        These return 200 forever, so they never look dead and sit in results
        permanently. Two such rows were scoring 55% in a live database.
        """
        v = svc.check_url_shape(url)
        assert v is not None and v.status == NOT_A_POSTING

    @pytest.mark.parametrize("url", [
        "https://www.linkedin.com/jobs/view/4446380533/",
        "https://www.michaelpage.ch/job-detail/it-director/ref/jn123",
        "https://www.novartis.com/careers/career-search/job/details/req-12345",
        "https://boards.greenhouse.io/acme/jobs/4567",
        "https://career2.successfactors.eu/career?company=Baloise&jobId=99",
    ])
    def test_real_postings_are_not_rejected(self, svc, url):
        """The shape check must not over-fire onto genuine postings."""
        assert svc.check_url_shape(url) is None

    def test_empty_url_is_not_a_posting(self, svc):
        assert svc.check_url_shape("").status == NOT_A_POSTING


# ═══════════════════════════════════════════════════════════════════════════
# Tiers 1-4
# ═══════════════════════════════════════════════════════════════════════════

class TestLivenessSignals:
    @pytest.mark.parametrize("code", [404, 410, 451])
    def test_gone_status_is_dead(self, svc, code):
        with patch("requests.get", return_value=_resp(code)):
            assert svc.check("https://x.com/job/1").status == DEAD

    @pytest.mark.parametrize("code", [401, 403, 429, 500, 502, 503])
    def test_inconclusive_status_is_unknown_not_dead(self, svc, code):
        """
        Absence of evidence is not evidence of death. Treating a 403 or a 500
        as dead would retire a live catalogue behind a WAF or during an outage.
        """
        with patch("requests.get", return_value=_resp(code)):
            assert svc.check("https://x.com/job/1").status == UNKNOWN

    def test_network_error_is_unknown_not_dead(self, svc):
        with patch("requests.get", side_effect=requests.Timeout()):
            assert svc.check("https://x.com/job/1").status == UNKNOWN

    def test_connection_reset_is_unknown_not_dead(self, svc):
        with patch("requests.get", side_effect=requests.ConnectionError()):
            assert svc.check("https://x.com/job/1").status == UNKNOWN

    @pytest.mark.parametrize("phrase", [
        "No longer accepting applications",
        "This job is no longer available",
        "Diese Stelle ist nicht mehr verfügbar",
        "Bewerbungsfrist abgelaufen",
        "Cette offre n'est plus disponible",
        "Sorry, this job has expired",
        "Sorry, this position is not posted any longer.",
        "This is an internally posted job only.",
        "Ce poste n'est plus à pourvoir.",
        "This position is not currently accepting applications.",
        "We're sorry, the job you are trying to apply for is not available anymore.",
        "Unfortunately, the ad you are looking for is not available.",
    ])
    def test_closure_phrases_multilingual(self, svc, phrase):
        html = f"<html><body><h1>Job</h1><p>{phrase}</p></body></html>"
        with patch("requests.get", return_value=_resp(200, html)):
            assert svc.check("https://x.com/job/1").status == DEAD

    def test_closure_phrase_inside_script_is_ignored(self, svc):
        """
        LinkedIn ships closure strings inside JS templates. Matching those
        would mark every live job on the site dead.
        """
        html = ("<html><body><script>var msgs={closed:'no longer accepting "
                "applications'};</script><h1>Live Job</h1>"
                "<p>Apply now</p></body></html>")
        with patch("requests.get", return_value=_resp(200, html)):
            assert svc.check("https://x.com/job/1").status == ALIVE

    def test_expired_jsonld_valid_through_is_dead(self, svc):
        past = (datetime.utcnow() - timedelta(days=10)).isoformat()
        html = ('<html><head><script type="application/ld+json">'
                f'{{"@type":"JobPosting","title":"X","validThrough":"{past}"}}'
                '</script></head><body>Job</body></html>')
        with patch("requests.get", return_value=_resp(200, html)):
            v = svc.check("https://x.com/job/1")
            assert v.status == DEAD and v.tier == "T3"

    def test_future_jsonld_valid_through_is_alive(self, svc):
        future = (datetime.utcnow() + timedelta(days=30)).isoformat()
        html = ('<html><head><script type="application/ld+json">'
                f'{{"@type":"JobPosting","title":"X","validThrough":"{future}"}}'
                '</script></head><body>Job</body></html>')
        with patch("requests.get", return_value=_resp(200, html)):
            assert svc.check("https://x.com/job/1").status == ALIVE

    def test_malformed_jsonld_does_not_crash(self, svc):
        html = ('<html><head><script type="application/ld+json">{not json,,,</script>'
                '</head><body>Job</body></html>')
        with patch("requests.get", return_value=_resp(200, html)):
            assert svc.check("https://x.com/job/1").status == ALIVE

    @pytest.mark.parametrize("redirect_url", [
        "https://x.com/careers",
        "https://www.novartis.com/careers/career-search",
        "https://www.jobs.ethz.ch/site/index",
    ])
    def test_redirect_to_careers_index_is_dead(self, svc, redirect_url):
        with patch("requests.get", return_value=_resp(
            200, "<html>All our jobs</html>", url=redirect_url
        )):
            v = svc.check("https://x.com/job/12345")
            assert v.status == DEAD and v.tier == "T2"

    def test_plain_reachable_page_is_alive(self, svc):
        with patch("requests.get", return_value=_resp(
            200, "<html><body>Senior Engineer. Apply now.</body></html>",
            url="https://x.com/job/1",
        )):
            assert svc.check("https://x.com/job/1").status == ALIVE


# ═══════════════════════════════════════════════════════════════════════════
# Two-strike rule
# ═══════════════════════════════════════════════════════════════════════════

class TestStrikeRule:
    @pytest.fixture
    def job(self, db, job_source):
        j = JobOpportunity(
            source_id=job_source.id, title="Head of IT", company="X",
            application_url="https://x.com/job/1", is_live=True,
            liveness_failures=0,
        )
        db.add(j)
        db.commit()
        return j

    def test_dead_verdict_retires(self, svc, db, job):
        retired = svc.apply_verdict(db, job, LivenessVerdict(DEAD, "gone", "T1"))
        assert retired is True
        assert job.is_live is False
        assert job.liveness_failures == 1
        assert "gone" in (job.validation_notes or "")

    def test_alive_verdict_resets_the_strike_count(self, svc, db, job):
        """A transient blip followed by a good check must not accumulate."""
        svc.apply_verdict(db, job, LivenessVerdict(DEAD, "gone", "T1"))
        svc.apply_verdict(db, job, LivenessVerdict(ALIVE, "ok", "T4"))
        assert job.liveness_failures == 0
        assert job.is_live is True

    def test_unknown_verdict_is_not_a_strike(self, svc, db, job):
        for _ in range(5):
            svc.apply_verdict(db, job, LivenessVerdict(UNKNOWN, "timeout", "T1"))
        assert job.liveness_failures == 0
        assert job.is_live is True, "network failures must never retire a job"

    def test_not_a_posting_retires_immediately(self, svc, db, job):
        """No amount of retrying turns a search page into a job posting."""
        retired = svc.apply_verdict(
            db, job, LivenessVerdict(NOT_A_POSTING, "search URL", "T0")
        )
        assert retired is True
        assert job.is_live is False

    def test_retirement_is_reversible_not_deletion(self, svc, db, job):
        svc.apply_verdict(db, job, LivenessVerdict(NOT_A_POSTING, "search URL", "T0"))
        still_there = db.query(JobOpportunity).filter(
            JobOpportunity.id == job.id
        ).first()
        assert still_there is not None, "jobs are retired, never deleted"
        assert still_there.validation_notes


# ═══════════════════════════════════════════════════════════════════════════
# API sweep
# ═══════════════════════════════════════════════════════════════════════════

class TestJustInTimeCheck:
    """
    The highest-value placement: validate at the moment the user acts, not
    only on a periodic sweep. Driving a multi-minute browser automation at a
    closed posting wastes the run and fails opaquely.
    """

    @pytest.mark.liveness_live
    def test_apply_is_blocked_when_posting_is_closed(
        self, client, auth_headers, prepared_application
    ):
        html = "<html><body>No longer accepting applications</body></html>"
        with patch("requests.get", return_value=_resp(200, html)):
            r = client.post(f"/applications/{prepared_application.id}/apply",
                            headers=auth_headers)
        assert r.status_code == 409
        detail = r.json()["detail"]
        assert detail["error_code"] == "job_no_longer_available"
        assert "no longer accepting" in detail["reason"].lower()

    @pytest.mark.liveness_live
    def test_apply_is_not_blocked_by_a_network_failure(
        self, client, auth_headers, prepared_application
    ):
        """
        A timeout must not stop a legitimate application — absence of evidence
        is not evidence the posting is closed.
        """
        with patch("requests.get", side_effect=requests.Timeout()), \
             patch("agents.auto_apply_agent.AutoApplyAgent") as agent_cls:
            inst = agent_cls.return_value
            inst.run = MagicMock()
            r = client.post(f"/applications/{prepared_application.id}/apply",
                            headers=auth_headers)
        assert r.status_code != 409, "a network blip must not block applying"

    @pytest.mark.liveness_live
    def test_jit_check_never_raises_into_the_apply_flow(
        self, client, auth_headers, prepared_application
    ):
        with patch("requests.get", side_effect=RuntimeError("boom")):
            r = client.post(f"/applications/{prepared_application.id}/apply",
                            headers=auth_headers)
        assert r.status_code != 500 or "boom" not in r.text


class TestSweepEndpoint:
    def test_sweep_reports_breakdown(self, client, auth_headers, db, job_opportunity):
        with patch("requests.get", return_value=_resp(404)):
            r = client.post("/jobs/validate-liveness?scope=all", headers=auth_headers)
        assert r.status_code == 200
        body = r.json()
        assert body["checked"] >= 1
        assert "breakdown" in body

    def test_sweep_retires_on_definitive_dead(self, client, auth_headers, db, job_opportunity):
        with patch("requests.get", return_value=_resp(404)):
            r = client.post("/jobs/validate-liveness?scope=all", headers=auth_headers)
        assert r.json()["retired"] >= 1
        db.refresh(job_opportunity)
        assert job_opportunity.is_live is False

    def test_sweep_does_not_retire_on_unknown(self, client, auth_headers, db, job_opportunity):
        with patch("requests.get", side_effect=requests.Timeout()):
            r = client.post("/jobs/validate-liveness?scope=all", headers=auth_headers)
        assert r.json()["retired"] == 0
        db.refresh(job_opportunity)
        assert job_opportunity.is_live is True


# ═══════════════════════════════════════════════════════════════════════════
# LinkedIn session health
# ═══════════════════════════════════════════════════════════════════════════

class TestLinkedInSessionState:
    """
    `is_valid` was set once at login and freshness judged by cookie AGE, so a
    session LinkedIn had already revoked still reported "Connected" while every
    fetch silently fell back to the logged-out public listing — generic jobs,
    no Easy Apply, no network overlap. Personalised results are the entire
    reason the user's own credentials are held.
    """

    def test_rejected_session_is_reported_degraded(self, db, test_user, linkedin_session):
        from app.services.linkedin_browser import LinkedInBrowserService
        svc = LinkedInBrowserService()

        svc._record_session_state(db, test_user.id, "public", "logged-out page")
        status = svc.session_status(db, test_user.id)

        assert status["degraded"] is True
        assert status["connected"] is False, "a rejected session must not read as connected"
        assert status["session_state"] == "public"

    def test_healthy_session_is_not_degraded(self, db, test_user, linkedin_session):
        from app.services.linkedin_browser import LinkedInBrowserService
        svc = LinkedInBrowserService()

        svc._record_session_state(db, test_user.id, "authenticated", "ok")
        status = svc.session_status(db, test_user.id)

        assert status["degraded"] is False
        assert status["connected"] is True

    def test_checkpoint_is_degraded(self, db, test_user, linkedin_session):
        from app.services.linkedin_browser import LinkedInBrowserService
        svc = LinkedInBrowserService()

        svc._record_session_state(db, test_user.id, "wall", "checkpoint")
        assert svc.session_status(db, test_user.id)["degraded"] is True

    def test_recording_a_bad_state_invalidates_the_session(
        self, db, test_user, linkedin_session
    ):
        from app.services.linkedin_browser import LinkedInBrowserService
        from app.models.database import LinkedInSession as LIS
        svc = LinkedInBrowserService()

        svc._record_session_state(db, test_user.id, "public", "logged-out")
        row = db.query(LIS).filter(LIS.user_id == test_user.id).first()
        assert row.is_valid is False, "a session LinkedIn refuses is not valid, whatever its age"

    def test_status_carries_a_message_for_the_banner(
        self, db, test_user, linkedin_session
    ):
        from app.services.linkedin_browser import LinkedInBrowserService
        svc = LinkedInBrowserService()

        svc._record_session_state(db, test_user.id, "public", "serving logged-out page")
        status = svc.session_status(db, test_user.id)
        assert status["session_message"]
        assert status["session_checked_at"]

    @pytest.mark.asyncio
    async def test_invalidated_session_self_heals_instead_of_locking_out(
        self, db, test_user, linkedin_session
    ):
        """
        Marking a session invalid used to make fetch_jobs refuse to run — which
        blocked the only action that could repair it (a re-login), locking the
        tab permanently. With credentials stored, an invalid session must
        trigger a re-login rather than an error.
        """
        from unittest.mock import AsyncMock, MagicMock
        from app.services.linkedin_browser import LinkedInBrowserService

        linkedin_session.is_valid = False
        db.commit()

        # A fake whose page reports an authenticated session, so the only
        # login in play is the self-heal one we are asserting on.
        pw = MagicMock()
        browser, ctx, page = AsyncMock(), AsyncMock(), AsyncMock()
        page.evaluate = AsyncMock(return_value="authenticated")
        ctx.new_page = AsyncMock(return_value=page)
        browser.new_context = AsyncMock(return_value=ctx)
        pw.chromium.launch = AsyncMock(return_value=browser)
        pw.__aexit__ = AsyncMock(return_value=None)

        svc = LinkedInBrowserService()
        with patch.object(svc, "login", new=AsyncMock(return_value=(True, "ok"))) as login, \
             patch.object(svc, "_scrape_jobs_for_you", new=AsyncMock(return_value=[])), \
             patch("playwright.async_api.async_playwright") as mock_pw:
            mock_pw.return_value.__aenter__ = AsyncMock(return_value=pw)
            await svc.fetch_jobs(db, test_user.id)

        assert login.await_count == 1, "an invalid session must attempt re-login exactly once"

    @pytest.mark.asyncio
    async def test_missing_credentials_still_reports_not_connected(self, db, test_user):
        """Self-healing only applies when there is something to heal with."""
        from app.services.linkedin_browser import LinkedInBrowserService
        ok, msg, _ = await LinkedInBrowserService().fetch_jobs(db, test_user.id)
        assert ok is False
        assert "connect" in msg.lower()
