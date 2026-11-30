"""
Tests for background task execution and job enrichment.

Long work used to run inside the HTTP request: a crawl over ~230 sources could
exceed browser and proxy timeouts, leaving the UI on an indefinite spinner with
no way to tell a finished run from a dropped connection.
"""

import asyncio
import json
import pytest
from datetime import datetime, timedelta
from unittest.mock import AsyncMock, MagicMock, patch

from app.models.database import BackgroundTask, JobOpportunity, JobMatch, UserProfile
from app.services.job_enrichment import JobEnrichmentService, EnrichedJob


# ═══════════════════════════════════════════════════════════════════════════
# Task lifecycle
# ═══════════════════════════════════════════════════════════════════════════

class TestTaskRunner:
    def test_create_task_starts_pending(self, db, test_user):
        from app.services.task_runner import create_task
        row = create_task(db, test_user.id, "ingest_jobs")
        assert row.id and row.status == "pending"

    def test_percent_is_zero_when_total_unknown(self, db, test_user):
        from app.services.task_runner import create_task
        row = create_task(db, test_user.id, "ingest_jobs")
        assert row.percent == 0

    def test_percent_tracks_progress(self, db, test_user):
        from app.services.task_runner import create_task
        row = create_task(db, test_user.id, "ingest_jobs")
        row.total, row.current = 200, 50
        db.commit()
        assert row.percent == 25

    def test_find_active_ignores_finished_tasks(self, db, test_user):
        from app.services.task_runner import create_task, find_active
        row = create_task(db, test_user.id, "ingest_jobs")
        row.status = "completed"
        db.commit()
        assert find_active(db, test_user.id, "ingest_jobs") is None

    def test_find_active_returns_running_task(self, db, test_user):
        from app.services.task_runner import create_task, find_active
        row = create_task(db, test_user.id, "ingest_jobs")
        row.status = "running"
        db.commit()
        assert find_active(db, test_user.id, "ingest_jobs").id == row.id

    def test_serialize_shape(self, db, test_user):
        from app.services.task_runner import create_task, serialize
        row = create_task(db, test_user.id, "enrich_jobs")
        out = serialize(row)
        for key in ("id", "task_type", "status", "percent", "message", "result", "error"):
            assert key in out

    @pytest.mark.real_reap_orphans
    def test_reap_orphans_fails_interrupted_tasks(self, db, test_user, monkeypatch):
        """
        A task left "running" by a restart can never finish, so the UI would
        poll a spinner that never resolves — the exact failure this mechanism
        exists to remove.

        Opts out of the conftest stub that otherwise keeps `reap_orphans` away
        from the real database — this test IS the reaper's test.
        """
        from app.services import task_runner
        from app.services.task_runner import create_task

        row = create_task(db, test_user.id, "ingest_jobs")
        row.status = "running"
        db.commit()

        monkeypatch.setattr(task_runner, "SessionLocal", lambda: db)
        # Keep the shared in-memory session alive across the reaper.
        with patch.object(db, "close", lambda: None):
            task_runner.reap_orphans()

        db.refresh(row)
        assert row.status == "failed"
        assert "restart" in (row.error or "").lower()


# ═══════════════════════════════════════════════════════════════════════════
# Enrichment parsing
# ═══════════════════════════════════════════════════════════════════════════

class TestEnrichmentParsing:
    @pytest.fixture
    def svc(self):
        return JobEnrichmentService()

    def test_jsonld_yields_description_company_location_and_date(self, svc):
        """
        One parse gives everything bulk ingestion never captured: the posting
        body, the real employer (portals hide it) and the true posting date.
        """
        html = ('<html><head><script type="application/ld+json">' + json.dumps({
            "@type": "JobPosting",
            "title": "IT Director",
            "description": "<p>Lead the <b>IT strategy</b> and cloud migration programme.</p>",
            "hiringOrganization": {"@type": "Organization", "name": "Acme AG"},
            "jobLocation": {"address": {"addressLocality": "Basel"}},
            "datePosted": "2026-07-15T00:00:00",
        }) + '</script></head><body>x</body></html>')

        with patch("requests.get", return_value=_ok(html)):
            out = svc.fetch("https://x.com/job/1")

        assert out.source == "jsonld"
        assert "IT strategy" in out.description
        assert "<b>" not in out.description, "HTML must be stripped"
        assert out.company == "Acme AG"
        assert out.location == "Basel"
        assert out.posted_at.date() == datetime(2026, 7, 15).date()

    def test_jsonld_inside_graph_wrapper_is_found(self, svc):
        html = ('<html><script type="application/ld+json">' + json.dumps({
            "@graph": [
                {"@type": "WebSite"},
                {"@type": "JobPosting",
                 "description": "A long and detailed description of the role. " * 5,
                 "hiringOrganization": {"name": "GraphCo"}},
            ]
        }) + '</script></html>')
        with patch("requests.get", return_value=_ok(html)):
            out = svc.fetch("https://x.com/job/1")
        assert out.company == "GraphCo"

    def test_falls_back_to_readable_text(self, svc):
        html = ("<html><body><nav>Menu Home Careers</nav><main>"
                "<h1>Head of IT</h1><p>" + ("Responsibilities include leading. " * 12) +
                "</p></main><footer>Imprint</footer></body></html>")
        with patch("requests.get", return_value=_ok(html)):
            out = svc.fetch("https://x.com/job/1")
        assert out.source == "text"
        assert "Responsibilities" in out.description
        assert "Imprint" not in out.description, "page chrome must be dropped"

    def test_non_200_yields_nothing(self, svc):
        with patch("requests.get", return_value=_ok("", status=404)):
            assert svc.fetch("https://x.com/job/1").has_content is False

    def test_network_error_yields_nothing(self, svc):
        import requests as rq
        with patch("requests.get", side_effect=rq.Timeout()):
            assert svc.fetch("https://x.com/job/1").has_content is False

    def test_short_page_is_not_treated_as_content(self, svc):
        with patch("requests.get", return_value=_ok("<html><body>Hi</body></html>")):
            assert svc.fetch("https://x.com/job/1").has_content is False


def _ok(text, status=200):
    r = MagicMock()
    r.status_code = status
    r.text = text
    r.url = "https://x.com/job/1"
    return r


# ═══════════════════════════════════════════════════════════════════════════
# Enrichment worker
# ═══════════════════════════════════════════════════════════════════════════

class TestEnrichmentWorker:
    @pytest.fixture
    def seeded(self, db, test_user, job_source):
        profile = db.query(UserProfile).filter(UserProfile.user_id == test_user.id).first()
        profile.desired_job_title = "IT Director"
        profile.industry = "IT Management"
        db.commit()

        job = JobOpportunity(
            source_id=job_source.id,
            title="IT Director",
            company="Unknown",                 # portal could not see the employer
            application_url="https://x.com/job/1",
            description=None,
            is_live=True,
            first_seen_at=datetime.utcnow(),
        )
        db.add(job)
        db.flush()
        db.add(JobMatch(user_id=test_user.id, job_opportunity_id=job.id,
                        alignment_score=40, is_eligible=True))
        db.commit()
        return job

    @pytest.mark.asyncio
    async def test_worker_fills_description_company_and_date(self, db, test_user, seeded):
        from app.services.job_tasks import enrich_jobs_worker

        enriched = EnrichedJob(
            description="Lead IT strategy, cloud migration and programme delivery. " * 4,
            company="Acme AG",
            location="Basel",
            posted_at=datetime(2026, 7, 15),
            source="jsonld",
        )
        handle = MagicMock()
        with patch.object(JobEnrichmentService, "fetch_many",
                          new=AsyncMock(return_value=[enriched])):
            result = await enrich_jobs_worker(handle, db, test_user.id)

        db.refresh(seeded)
        assert result["enriched"] == 1
        assert seeded.description and "cloud migration" in seeded.description
        assert seeded.company == "Acme AG", "the real employer must replace 'Unknown'"
        assert seeded.posted_at == datetime(2026, 7, 15)
        assert seeded.enriched_at is not None

    @pytest.mark.asyncio
    async def test_worker_marks_attempted_even_when_page_is_unreadable(
        self, db, test_user, seeded
    ):
        """Otherwise a permanently unreadable page is refetched on every run."""
        from app.services.job_tasks import enrich_jobs_worker

        handle = MagicMock()
        with patch.object(JobEnrichmentService, "fetch_many",
                          new=AsyncMock(return_value=[EnrichedJob()])):
            result = await enrich_jobs_worker(handle, db, test_user.id)

        db.refresh(seeded)
        assert result["enriched"] == 0
        assert seeded.enriched_at is not None

    @pytest.mark.asyncio
    async def test_worker_does_not_overwrite_a_known_employer(
        self, db, test_user, seeded
    ):
        from app.services.job_tasks import enrich_jobs_worker
        seeded.company = "Novartis"
        db.commit()

        enriched = EnrichedJob(
            description="Detailed responsibilities for this senior role. " * 6,
            company="SomethingElse GmbH", source="jsonld",
        )
        handle = MagicMock()
        with patch.object(JobEnrichmentService, "fetch_many",
                          new=AsyncMock(return_value=[enriched])):
            await enrich_jobs_worker(handle, db, test_user.id)

        db.refresh(seeded)
        assert seeded.company == "Novartis"

    @pytest.mark.asyncio
    async def test_enriched_jobs_are_not_refetched(self, db, test_user, seeded):
        from app.services.job_tasks import enrich_jobs_worker
        seeded.enriched_at = datetime.utcnow()
        db.commit()

        handle = MagicMock()
        with patch.object(JobEnrichmentService, "fetch_many",
                          new=AsyncMock(return_value=[])) as fetch:
            result = await enrich_jobs_worker(handle, db, test_user.id)

        assert result["attempted"] == 0 or result.get("enriched") == 0
        fetch.assert_not_awaited()


# ═══════════════════════════════════════════════════════════════════════════
# API
# ═══════════════════════════════════════════════════════════════════════════

class TestTaskEndpoints:
    def test_refresh_async_returns_a_task_id_immediately(self, client, auth_headers):
        with patch("app.services.task_runner.launch") as launch:
            r = client.post("/jobs/refresh-async", headers=auth_headers)
        assert r.status_code == 200
        assert "task_id" in r.json()
        launch.assert_called_once()

    def test_second_crawl_is_rejected_while_one_runs(self, client, auth_headers, db, test_user):
        """Two concurrent crawls would double-write the shared job pool."""
        from app.services.task_runner import create_task
        row = create_task(db, test_user.id, "ingest_jobs")
        row.status = "running"
        db.commit()

        with patch("app.services.task_runner.launch") as launch:
            r = client.post("/jobs/refresh-async", headers=auth_headers)
        assert r.json()["already_running"] is True
        launch.assert_not_called()

    def test_get_task_returns_progress(self, client, auth_headers, db, test_user):
        from app.services.task_runner import create_task
        row = create_task(db, test_user.id, "enrich_jobs")
        row.total, row.current, row.status = 100, 40, "running"
        db.commit()

        r = client.get(f"/tasks/{row.id}", headers=auth_headers)
        assert r.status_code == 200
        assert r.json()["percent"] == 40

    def test_unknown_task_is_404(self, client, auth_headers):
        assert client.get("/tasks/999999", headers=auth_headers).status_code == 404

    def test_enrich_endpoint_starts_a_task(self, client, auth_headers):
        with patch("app.services.task_runner.launch") as launch:
            r = client.post("/jobs/enrich", headers=auth_headers)
        assert r.status_code == 200 and "task_id" in r.json()
        launch.assert_called_once()
