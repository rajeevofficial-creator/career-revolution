"""
Stage 1 capture — what a job posting actually says.

Every test here pins a defect that shipped. The headline one: `ingest_jobs`
stored the search *snippet* in the `description` column, so on a real 1,528-job
database 93% of jobs had under 200 characters of "description", 96% had no
posted_at, and the alignment score degenerated into a report of our own fetch
coverage (avg 64.0 with real text, 12.1 without).

Naming follows the suite convention: the test is named after the WRONG
behaviour, and the docstring states the production symptom, so a future reader
knows what breaks if it fails.
"""

from datetime import datetime, timedelta
from unittest.mock import patch

import pytest

from agents.job_search_agent.job_finder_agent import JobFinderAgent
from app.models.database import JobOpportunity
from app.services.discovery_engine import SearchResult
from app.services.ingestion_service import _clean_api_description, _parse_api_date
from app.services.job_liveness import ALIVE, DEAD, NOT_A_POSTING, UNKNOWN
from app.services.posting_capture import (
    DATE_ESTIMATED,
    DATE_EXACT,
    CapturedPosting,
    PostingCaptureService,
)

REAL_BODY = (
    "We are hiring an IT Infrastructure Director to lead a team of 40 engineers "
    "across our Basel and Zurich sites. You will own cloud architecture, budget "
    "responsibility of CHF 12M, and report to the CTO. Requirements: 12 years of "
    "IT leadership, Kubernetes, SAP, and fluent German."
)


# ── The transport object ──────────────────────────────────────────────────────

class TestSearchResultCarriesPostingData:
    def test_search_result_can_carry_a_description(self):
        """
        SearchResult had no description field at all, so ingest had nothing to
        store but the snippet. The absence of the field WAS the bug.
        """
        r = SearchResult(
            title="IT Director", url="https://x.test/1", snippet="Basel",
            source="t", description=REAL_BODY,
        )
        assert r.description == REAL_BODY
        assert r.snippet == "Basel", "snippet must stay a teaser, not become the body"

    def test_search_result_defaults_posting_data_to_none_not_empty_string(self):
        """
        A scraper that cannot determine a date must yield None, so the caller
        can mark the age estimated. An empty string would read as 'known blank'.
        """
        r = SearchResult(title="x", url="https://x.test/2", snippet="s", source="t")
        assert r.description is None
        assert r.posted_at is None


# ── API payload parsing ───────────────────────────────────────────────────────

class TestApiPayloadsAreNotDiscarded:
    def test_greenhouse_content_is_not_dropped(self):
        """
        The Greenhouse API is called with `?content=true` — the full posting
        body was in every response and the code stored the location string as
        the description instead.
        """
        escaped = "&lt;p&gt;" + REAL_BODY + "&lt;/p&gt;"
        assert _clean_api_description(escaped) == REAL_BODY

    def test_one_line_teaser_is_not_accepted_as_a_description(self):
        """
        Storing 'Zurich' as a description is what made the corpus unscoreable
        while still looking populated. Too-short bodies must return None so the
        posting is queued for a real fetch.
        """
        assert _clean_api_description("<p>Zurich</p>") is None
        assert _clean_api_description("") is None
        assert _clean_api_description(None) is None

    def test_lever_epoch_milliseconds_is_not_read_as_year_1970(self):
        """
        Lever reports createdAt in epoch MILLIseconds. Parsed as seconds it
        lands in 1970 and every Lever job looks 56 years old.
        """
        dt = _parse_api_date(1754035200000)
        assert dt is not None and dt.year == 2025

    def test_unparseable_date_is_none_rather_than_a_guess(self):
        """
        A wrong date is worse than a missing one: missing falls back to crawl
        time and is honestly labelled estimated.
        """
        for bad in ("last week", "", None, 0, "not-a-date"):
            assert _parse_api_date(bad) is None


# ── Capture semantics ─────────────────────────────────────────────────────────

def _capture_with_html(html: str, status: int = 200, url: str = "https://x.test/job/1"):
    """Run capture against canned HTML without touching the network."""
    svc = PostingCaptureService()

    class _Resp:
        status_code = status
        text = html
        def __init__(self, u): self.url = u

    with patch("app.services.posting_capture.requests.get", return_value=_Resp(url)):
        return svc.capture(url)


JSONLD_PAGE = """
<html><head>
<script type="application/ld+json">
{"@type":"JobPosting","title":"IT Infrastructure Director",
 "description":"<p>%s</p>",
 "datePosted":"2026-08-15",
 "hiringOrganization":{"name":"Roche"},
 "jobLocation":{"address":{"addressLocality":"Basel"}}}
</script>
</head><body>page</body></html>
""" % REAL_BODY


class TestCaptureExtractsWhatIsPublished:
    def test_jsonld_description_date_and_employer_are_all_captured(self):
        """
        These three lived in three different code paths (enrichment, liveness,
        nowhere) across two separate fetches of the same page.
        """
        got = _capture_with_html(JSONLD_PAGE)
        assert got.has_description
        assert "Infrastructure Director" in got.description
        assert got.posted_at == datetime(2026, 8, 15)
        assert got.company == "Roche"
        assert got.location == "Basel"
        assert got.content_source == "jsonld"

    def test_real_date_is_marked_exact_not_estimated(self):
        got = _capture_with_html(JSONLD_PAGE)
        assert got.date_confidence == DATE_EXACT

    def test_missing_date_is_marked_estimated_rather_than_invented(self):
        """
        'Posted Within 7 days' returned zero results because posted_at was
        absent on 96% of jobs and the filter silently used scrape time. The fix
        depends on the two cases being distinguishable.
        """
        got = _capture_with_html(
            "<html><body><p>" + REAL_BODY + "</p></body></html>"
        )
        assert got.posted_at is None
        assert got.date_confidence == DATE_ESTIMATED

    def test_body_text_is_used_when_there_is_no_structured_data(self):
        got = _capture_with_html("<html><body><p>" + REAL_BODY + "</p></body></html>")
        assert got.has_description
        assert got.content_source == "text"


class TestCaptureNeverInventsAClosure:
    def test_unreachable_posting_is_unknown_not_dead(self):
        """
        Treating a network failure as a closed job would retire a live
        catalogue during an outage. Absence of evidence is not evidence.
        """
        import requests as _rq
        svc = PostingCaptureService()
        with patch("app.services.posting_capture.requests.get",
                   side_effect=_rq.ConnectionError("boom")):
            got = svc.capture("https://x.test/job/9")
        assert got.accepting == UNKNOWN
        assert got.is_open is False
        assert got.fetched is False

    def test_server_error_is_unknown_not_dead(self):
        got = _capture_with_html("", status=503)
        assert got.accepting == UNKNOWN

    def test_http_404_is_a_definitive_closure(self):
        got = _capture_with_html("", status=404)
        assert got.accepting == DEAD

    def test_closure_phrase_closes_the_posting(self):
        got = _capture_with_html(
            "<html><body><h1>Role</h1>"
            "<p>This job is no longer available</p></body></html>"
        )
        assert got.accepting == DEAD
        assert "no longer available" in got.accepting_reason.lower()

    def test_search_url_is_rejected_without_a_fetch(self):
        """
        A listing/search URL is not a posting. Fetching it stored a results
        page's text as a job description.
        """
        svc = PostingCaptureService()
        with patch("app.services.posting_capture.requests.get") as g:
            got = svc.capture("https://jobs.test/search?q=director")
            assert g.call_count == 0, "must not fetch a non-posting URL"
        assert got.accepting == NOT_A_POSTING

    def test_capture_verdict_is_expressed_in_liveness_vocabulary(self):
        """
        Capture must hand its verdict to JobLivenessService.apply_verdict so
        both paths share ONE two-strike retirement policy. If capture invented
        its own status strings, apply_verdict would silently treat them as
        not-alive and not-unknown.
        """
        got = _capture_with_html(JSONLD_PAGE)
        assert got.accepting == ALIVE
        v = got.verdict()
        assert v.status == ALIVE
        assert v.is_definitive_dead is False


# ── Persistence through ingest ────────────────────────────────────────────────

def _ingest(db, source, results, capture_details=False):
    agent = JobFinderAgent(db)
    with patch("app.services.ingestion_service.IngestionService.ingest_all_sources",
               return_value=results):
        import asyncio
        return asyncio.get_event_loop().run_until_complete(
            agent.ingest_jobs("Switzerland", capture_details=capture_details)
        )


class TestIngestStoresPostingsNotSnippets:
    @pytest.mark.asyncio
    async def test_snippet_is_never_stored_as_the_description(self, db, job_source):
        """
        THE headline defect: description=candidate.snippet. It made 93% of a
        real catalogue unscoreable while the rows looked populated, and turned
        the alignment score into a measure of fetch coverage.
        """
        agent = JobFinderAgent(db)
        result = SearchResult(
            title="IT Infrastructure Director", url="https://x.test/job/aa",
            snippet="Basel · 2026-08-01", source="portal",
            source_db_id=job_source.id, company="Roche",
        )
        with patch("app.services.ingestion_service.IngestionService.ingest_all_sources",
                   return_value=[result]):
            await agent.ingest_jobs("Switzerland", capture_details=False)

        job = db.query(JobOpportunity).filter(
            JobOpportunity.application_url == "https://x.test/job/aa"
        ).first()
        assert job is not None
        assert not job.description, (
            "the listing snippet must not be stored as a posting description"
        )

    @pytest.mark.asyncio
    async def test_source_supplied_description_is_stored(self, db, job_source):
        agent = JobFinderAgent(db)
        result = SearchResult(
            title="IT Infrastructure Director", url="https://x.test/job/bb",
            snippet="Basel", source="ats_greenhouse_roche",
            source_db_id=job_source.id, company="Roche",
            description=REAL_BODY, posted_at=datetime(2026, 8, 10),
        )
        with patch("app.services.ingestion_service.IngestionService.ingest_all_sources",
                   return_value=[result]):
            await agent.ingest_jobs("Switzerland", capture_details=False)

        job = db.query(JobOpportunity).filter(
            JobOpportunity.application_url == "https://x.test/job/bb"
        ).first()
        assert job.description == REAL_BODY
        assert job.posted_at == datetime(2026, 8, 10)
        assert job.date_confidence == DATE_EXACT

    @pytest.mark.asyncio
    async def test_recapture_does_not_downgrade_a_body_to_a_teaser(self, db, job_source):
        """
        The old upgrade rule compared the incoming SNIPPET against the stored
        description, so a later crawl could overwrite an 8,000-character
        captured posting with a 40-character teaser.
        """
        job = JobOpportunity(
            source_id=job_source.id, title="IT Infrastructure Director",
            company="Roche", location="Basel",
            application_url="https://x.test/job/cc",
            description=REAL_BODY, is_live=True,
            first_seen_at=datetime.utcnow() - timedelta(days=3),
        )
        db.add(job)
        db.commit()

        agent = JobFinderAgent(db)
        thin = SearchResult(
            title="IT Infrastructure Director", url="https://x.test/job/cc",
            snippet="Basel", source="portal", source_db_id=job_source.id,
            company="Roche",
        )
        with patch("app.services.ingestion_service.IngestionService.ingest_all_sources",
                   return_value=[thin]):
            await agent.ingest_jobs("Switzerland", capture_details=False)

        db.refresh(job)
        assert job.description == REAL_BODY

    @pytest.mark.asyncio
    async def test_reseeing_a_job_refreshes_last_seen_at(self, db, job_source):
        """
        last_seen_at is how the retirement sweep learns a posting is still on
        its source. Without it, 'gone from the board' is unrepresentable and
        stale jobs accumulate forever.
        """
        old = datetime.utcnow() - timedelta(days=30)
        job = JobOpportunity(
            source_id=job_source.id, title="IT Infrastructure Director",
            company="Roche", application_url="https://x.test/job/dd",
            description=REAL_BODY, is_live=True,
            first_seen_at=old, last_seen_at=old,
        )
        db.add(job)
        db.commit()

        agent = JobFinderAgent(db)
        again = SearchResult(
            title="IT Infrastructure Director", url="https://x.test/job/dd",
            snippet="Basel", source="portal", source_db_id=job_source.id,
            company="Roche",
        )
        with patch("app.services.ingestion_service.IngestionService.ingest_all_sources",
                   return_value=[again]):
            await agent.ingest_jobs("Switzerland", capture_details=False)

        db.refresh(job)
        assert job.last_seen_at > old
        assert job.first_seen_at == old, "first_seen_at must not move"

    @pytest.mark.asyncio
    async def test_posting_without_a_body_is_queued_for_capture(self, db, job_source):
        """
        A listing that yields only a link must trigger a detail fetch. When
        this stopped happening, capture coverage sat at 8% and ranking
        collapsed to title-matching.
        """
        agent = JobFinderAgent(db)
        result = SearchResult(
            title="IT Infrastructure Director", url="https://x.test/job/ee",
            snippet="Basel", source="portal", source_db_id=job_source.id,
            company="Roche",
        )

        captured_ids = {}

        # **kwargs so this double does not pin the signature: it previously
        # broke when capture gained a `country` argument, which is a change
        # to the caller, not to what this test is checking.
        async def _fake_capture(self, job_ids, task=None, max_concurrent=8, **kwargs):
            captured_ids["ids"] = list(job_ids)
            return {"attempted": len(job_ids)}

        with patch("app.services.ingestion_service.IngestionService.ingest_all_sources",
                   return_value=[result]), \
             patch.object(JobFinderAgent, "_capture_posting_details", _fake_capture):
            res = await agent.ingest_jobs("Switzerland", capture_details=True)

        job = db.query(JobOpportunity).filter(
            JobOpportunity.application_url == "https://x.test/job/ee"
        ).first()
        assert captured_ids.get("ids") == [job.id]
        assert res["capture"]["attempted"] == 1


class TestCapturePersistence:
    @pytest.mark.asyncio
    async def test_capture_fills_description_and_marks_date_exact(self, db, job_source):
        job = JobOpportunity(
            source_id=job_source.id, title="IT Infrastructure Director",
            company="Unknown", application_url="https://x.test/job/ff",
            description=None, is_live=True,
            first_seen_at=datetime.utcnow(), date_confidence=DATE_ESTIMATED,
        )
        db.add(job)
        db.commit()

        agent = JobFinderAgent(db)
        result = CapturedPosting(
            url="https://x.test/job/ff", description=REAL_BODY,
            company="Roche", location="Basel",
            posted_at=datetime(2026, 8, 12), accepting=ALIVE,
            accepting_reason="ok", tier="T4", http_status=200, fetched=True,
        )
        async def _fake_many(self, urls, max_concurrent=8, on_progress=None):
            return {u: result for u in urls}

        with patch("app.services.posting_capture.PostingCaptureService.capture_many",
                   _fake_many):
            stats = await agent._capture_posting_details([job.id])

        db.refresh(job)
        assert job.description == REAL_BODY
        assert job.posted_at == datetime(2026, 8, 12)
        assert job.date_confidence == DATE_EXACT
        assert job.company == "Roche", "Unknown employer must be fixed from the page"
        assert job.enriched_at is not None
        assert stats["described"] == 1 and stats["dates_found"] == 1

    @pytest.mark.asyncio
    async def test_unreachable_posting_is_not_retired_by_capture(self, db, job_source):
        """
        A capture run during a network blip must not close live jobs. This is
        the failure mode that would empty the catalogue in one pass.
        """
        job = JobOpportunity(
            source_id=job_source.id, title="IT Infrastructure Director",
            company="Roche", application_url="https://x.test/job/gg",
            description=None, is_live=True, first_seen_at=datetime.utcnow(),
        )
        db.add(job)
        db.commit()

        agent = JobFinderAgent(db)
        result = CapturedPosting(
            url="https://x.test/job/gg", accepting=UNKNOWN,
            accepting_reason="Unreachable (ConnectionError)", tier="T1",
        )
        async def _fake_many(self, urls, max_concurrent=8, on_progress=None):
            return {u: result for u in urls}

        with patch("app.services.posting_capture.PostingCaptureService.capture_many",
                   _fake_many):
            stats = await agent._capture_posting_details([job.id])

        db.refresh(job)
        assert job.is_live is True
        assert job.closed_reason is None
        assert stats["unreachable"] == 1

    @pytest.mark.asyncio
    async def test_closed_posting_records_why_and_when(self, db, job_source):
        """
        is_live=False alone cannot distinguish 'applications closed' from
        'vanished from source' from 'never was a posting'. An empty state that
        cannot explain itself is the defect this guards.
        """
        job = JobOpportunity(
            source_id=job_source.id, title="IT Infrastructure Director",
            company="Roche", application_url="https://x.test/job/hh",
            description=None, is_live=True, first_seen_at=datetime.utcnow(),
            liveness_failures=1,   # already one strike
        )
        db.add(job)
        db.commit()

        agent = JobFinderAgent(db)
        result = CapturedPosting(
            url="https://x.test/job/hh", accepting=DEAD,
            accepting_reason='Page states: "applications are closed"',
            tier="T4", http_status=200, fetched=True,
        )
        async def _fake_many(self, urls, max_concurrent=8, on_progress=None):
            return {u: result for u in urls}

        with patch("app.services.posting_capture.PostingCaptureService.capture_many",
                   _fake_many):
            stats = await agent._capture_posting_details([job.id])

        db.refresh(job)
        assert job.is_live is False
        assert "applications are closed" in (job.closed_reason or "")
        assert job.closed_at is not None
        assert stats["closed"] == 1

    @pytest.mark.asyncio
    async def test_single_dead_verdict_does_not_retire_on_first_strike(self, db, job_source):
        """
        Two-strike rule: one DEAD verdict is recorded but does not close the
        job, so a single bad moment cannot mass-retire a live catalogue.
        """
        job = JobOpportunity(
            source_id=job_source.id, title="IT Infrastructure Director",
            company="Roche", application_url="https://x.test/job/ii",
            description=None, is_live=True, first_seen_at=datetime.utcnow(),
            liveness_failures=0,
        )
        db.add(job)
        db.commit()

        agent = JobFinderAgent(db)
        result = CapturedPosting(
            url="https://x.test/job/ii", accepting=DEAD,
            accepting_reason="Posting returned HTTP 404", tier="T1",
            http_status=404, fetched=True,
        )
        async def _fake_many(self, urls, max_concurrent=8, on_progress=None):
            return {u: result for u in urls}

        with patch("app.services.posting_capture.PostingCaptureService.capture_many",
                   _fake_many):
            await agent._capture_posting_details([job.id])

        db.refresh(job)
        assert job.is_live is True, "first strike must not retire the job"
        assert job.liveness_failures == 1
