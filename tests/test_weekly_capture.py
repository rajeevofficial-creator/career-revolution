"""
Weekly capture CLI — the scheduler's entry point.

The 7-day freshness model has always assumed a weekly run. Nothing performed
one: `/admin/sources/sync-schedule` stored a frequency string that no code read,
so the app looked scheduled and was not. These tests cover the parts that would
fail silently at 06:00 on a Monday with nobody watching.

The overlap guard gets the most attention. Two concurrent crawls do not merely
duplicate work — they corrupt the retirement sweep, because the second run
stamps `last_seen_at` on postings while the first is still deciding which ones
are absent.
"""

import importlib
from datetime import datetime, timedelta

import pytest

from app.models.database import BackgroundTask, JobOpportunity, JobSource

wc = importlib.import_module("scripts.weekly_capture")


# ── Overlap guard ─────────────────────────────────────────────────────────────

class TestOnlyOneCaptureRunsAtATime:
    def test_claims_a_slot_when_nothing_is_running(self, db):
        slot, why = wc._claim_run_slot(db)
        assert slot is not None
        assert why == ""
        assert slot.task_type == wc.TASK_TYPE
        assert slot.status == "running"

    def test_refuses_when_a_scheduled_run_is_already_in_flight(self, db):
        first, _ = wc._claim_run_slot(db)
        assert first is not None

        second, why = wc._claim_run_slot(db)
        assert second is None
        assert "already running" in why

    def test_refuses_when_a_MANUAL_run_is_in_flight(self, db):
        """
        The exclusive resource is the crawl, not this script. A manual Refresh
        Jobs from the UI creates an `ingest_jobs` task, and the scheduled run
        must yield to it — otherwise two crawls race over the same sources and
        the sweep sees a half-stamped catalogue.
        """
        db.add(BackgroundTask(
            user_id=1, task_type="ingest_jobs", status="running",
            created_at=datetime.utcnow(), started_at=datetime.utcnow(),
        ))
        db.commit()

        slot, why = wc._claim_run_slot(db)
        assert slot is None
        assert "ingest_jobs" in why

    def test_a_completed_run_does_not_block(self, db):
        db.add(BackgroundTask(
            user_id=None, task_type=wc.TASK_TYPE, status="completed",
            created_at=datetime.utcnow(), started_at=datetime.utcnow(),
            finished_at=datetime.utcnow(),
        ))
        db.commit()

        slot, why = wc._claim_run_slot(db)
        assert slot is not None, "only pending/running tasks may block a new run"

    def test_stale_run_is_reaped_rather_than_blocking_forever(self, db):
        """
        A killed process leaves its row at "running". Without reaping, ONE crash
        blocks every future scheduled run permanently — and the scheduler has no
        way to notice it should clean up after itself.
        """
        old = BackgroundTask(
            user_id=None, task_type=wc.TASK_TYPE, status="running",
            created_at=datetime.utcnow() - timedelta(hours=9),
            started_at=datetime.utcnow() - timedelta(hours=9),
        )
        db.add(old)
        db.commit()

        slot, why = wc._claim_run_slot(db)

        assert slot is not None, "a stale run must not block a new one"
        db.refresh(old)
        assert old.status == "failed"
        assert "Abandoned" in (old.error or "")
        assert old.finished_at is not None

    def test_reaper_message_records_the_state_it_found(self, db):
        """
        The message read `row.status` after overwriting it, so every reaped task
        claimed to have been "still 'failed'" — which explains nothing.
        """
        old = BackgroundTask(
            user_id=None, task_type=wc.TASK_TYPE, status="running",
            created_at=datetime.utcnow() - timedelta(hours=9),
            started_at=datetime.utcnow() - timedelta(hours=9),
        )
        db.add(old)
        db.commit()

        wc._claim_run_slot(db)
        db.refresh(old)
        assert "still 'running'" in (old.error or ""), old.error

    def test_a_run_just_started_is_not_treated_as_stale(self, db):
        recent = BackgroundTask(
            user_id=None, task_type=wc.TASK_TYPE, status="running",
            created_at=datetime.utcnow() - timedelta(minutes=5),
            started_at=datetime.utcnow() - timedelta(minutes=5),
        )
        db.add(recent)
        db.commit()

        slot, why = wc._claim_run_slot(db)
        assert slot is None
        db.refresh(recent)
        assert recent.status == "running", "a live run must not be reaped"


# ── Progress reporting ────────────────────────────────────────────────────────

class TestScheduledRunIsVisibleInTheUI:
    def test_progress_is_written_to_the_task_row(self, db):
        """
        A scheduled run registers as a BackgroundTask, which is the same thing
        the Job Finder tab polls. A run nobody can see is indistinguishable from
        no run at all.
        """
        slot, _ = wc._claim_run_slot(db)
        handle = wc._TaskHandle(db, slot)

        handle.set_total(231)
        handle.progress(17, "Capturing Switzerland…")

        db.refresh(slot)
        assert slot.total == 231
        assert slot.current == 17
        assert "Capturing" in slot.message

    def test_long_message_is_truncated_to_fit_the_column(self, db):
        slot, _ = wc._claim_run_slot(db)
        handle = wc._TaskHandle(db, slot)
        handle.progress(1, "x" * 900)

        db.refresh(slot)
        assert len(slot.message) <= 500


# ── Country resolution ────────────────────────────────────────────────────────

class TestCountriesComeFromTheRegistry:
    @pytest.mark.asyncio
    async def test_unknown_country_is_a_configuration_error(self, db):
        """
        Exit 3, not 0. Task Scheduler shows the code as "Last Run Result", so a
        misconfigured run must not report success.
        """
        db.add(JobSource(name="S", url="https://s.test", source_type="standard_portal",
                         country="Switzerland", is_active=True))
        db.commit()

        code = await wc.run(country="Narnia", dry_run=True, db=db)
        assert code == wc.EXIT_MISCONFIGURED

    @pytest.mark.asyncio
    async def test_no_active_sources_is_a_configuration_error_and_raises_an_issue(
        self, db
    ):
        from app.services import system_issues as si


        code = await wc.run(dry_run=True, db=db)
        assert code == wc.EXIT_MISCONFIGURED

        codes = [i["code"] for i in si.active_issues(db)]
        assert si.CAPTURE_RUN_FAILED in codes, (
            "an unrunnable schedule must reach the operator's banner"
        )

    @pytest.mark.asyncio
    async def test_dry_run_writes_nothing(self, db):
        db.add(JobSource(name="S", url="https://s.test", source_type="standard_portal",
                         country="Switzerland", is_active=True))
        db.commit()

        code = await wc.run(dry_run=True, db=db)
        assert code == wc.EXIT_OK
        assert db.query(BackgroundTask).count() == 0, (
            "a dry run must not claim a slot or leave a task row behind"
        )


# ── Exit codes ────────────────────────────────────────────────────────────────

class TestExitCodesAreDistinct:
    def test_each_outcome_has_its_own_code(self):
        """
        Task Scheduler only surfaces the exit code, so 'skipped' and 'failed'
        must not collide — one is routine, the other needs attention.
        """
        codes = {wc.EXIT_OK, wc.EXIT_FAILED, wc.EXIT_SKIPPED, wc.EXIT_MISCONFIGURED}
        assert len(codes) == 4
        assert wc.EXIT_OK == 0, "0 must mean success for the scheduler's own reporting"

    @pytest.mark.asyncio
    async def test_skipped_run_reports_its_own_code(self, db):
        db.add(JobSource(name="S", url="https://s.test", source_type="standard_portal",
                         country="Switzerland", is_active=True))
        db.add(BackgroundTask(
            user_id=None, task_type="ingest_jobs", status="running",
            created_at=datetime.utcnow(), started_at=datetime.utcnow(),
        ))
        db.commit()

        code = await wc.run(db=db)
        assert code == wc.EXIT_SKIPPED


# ── SQLite concurrency ────────────────────────────────────────────────────────

class TestDatabaseSupportsTwoProcesses:
    def test_wal_and_busy_timeout_are_configured(self, db):
        """
        The server and the scheduled CLI now share one SQLite file. Without WAL
        and a busy timeout, a capture committing ~1,000 rows while the server
        reads raises "database is locked" and the run dies half-finished.

        Checked on a real connection, not by reading the source: the PRAGMAs are
        applied by an event hook, which is exactly the kind of thing that can
        silently stop firing.
        """
        from sqlalchemy import text
        from app.models.database import SessionLocal

        real = SessionLocal()
        try:
            assert real.execute(text("PRAGMA journal_mode")).scalar().lower() == "wal"
            assert real.execute(text("PRAGMA busy_timeout")).scalar() >= 10000
        finally:
            real.close()


# ── Cross-process ownership ───────────────────────────────────────────────────

class TestServerDoesNotReapTheSchedulersTask:
    """
    `weekly_capture` rows are owned by a separate process. A server restart says
    nothing about whether that process is still working.

    Observed in practice: the test suite's TestClient fired FastAPI's startup
    event, `reap_orphans()` ran against the real database, and a LIVE weekly
    capture was marked "Interrupted by a server restart" while it went on to
    capture another 400 postings. The row said failed, the banner reported a
    failed capture, and the overlap guard would then have permitted a second
    concurrent crawl.
    """

    @pytest.mark.real_reap_orphans
    def test_reap_orphans_leaves_weekly_capture_alone(self, db, monkeypatch):
        import app.services.task_runner as tr

        mine = BackgroundTask(
            user_id=None, task_type="weekly_capture", status="running",
            created_at=datetime.utcnow(), started_at=datetime.utcnow(),
        )
        theirs = BackgroundTask(
            user_id=1, task_type="ingest_jobs", status="running",
            created_at=datetime.utcnow(), started_at=datetime.utcnow(),
        )
        db.add_all([mine, theirs])
        db.commit()
        mine_id, theirs_id = mine.id, theirs.id

        # reap_orphans owns its own session, so point that at the test DB. It
        # closes the session on the way out, which detaches these instances —
        # hence re-querying by id rather than refreshing.
        monkeypatch.setattr(tr, "SessionLocal", lambda: db)
        tr.reap_orphans()

        after = {
            r.id: r.status
            for r in db.query(BackgroundTask)
                       .filter(BackgroundTask.id.in_([mine_id, theirs_id]))
                       .all()
        }
        assert after[mine_id] == "running", (
            "a server restart must not declare the scheduler's run dead"
        )
        assert after[theirs_id] == "failed", "in-process tasks are still reaped"

    def test_externally_owned_types_are_declared_explicitly(self):
        """
        A list, not a hardcoded string comparison, so adding another external
        runner is a one-line change in an obvious place.
        """
        from app.services.task_runner import EXTERNALLY_OWNED_TASK_TYPES
        assert "weekly_capture" in EXTERNALLY_OWNED_TASK_TYPES

    @pytest.mark.asyncio
    async def test_productive_only_skips_unreachable_and_unproductive_sources(self, db):
        """
        Twice-daily fast refreshes (`--productive-only`) crawl only
        qualified/validated/new sources so the run finishes in 2-4 minutes
        without timing out on 156 known dead/unproductive URLs.
        """
        db.add_all([
            JobSource(name="Good1", url="https://good1.test", source_type="standard_portal",
                      country="Switzerland", is_active=True, maturity_level="qualified"),
            JobSource(name="Good2", url="https://good2.test", source_type="company_career_page",
                      country="Switzerland", is_active=True, maturity_level="validated"),
            JobSource(name="Dead1", url="https://dead1.test", source_type="company_career_page",
                      country="Switzerland", is_active=True, maturity_level="unreachable"),
            JobSource(name="Empty1", url="https://empty1.test", source_type="company_career_page",
                      country="Switzerland", is_active=True, maturity_level="unproductive"),
        ])
        db.commit()

        from agents.job_search_agent.job_finder_agent import JobFinderAgent
        seen_urls = []

        async def _fake_ingest(self_ing, sources, location_filter=None, max_concurrent=10):
            seen_urls.extend(s["url"] for s in sources)
            return []

        from app.services.ingestion_service import IngestionService
        orig = IngestionService.ingest_all_sources
        IngestionService.ingest_all_sources = _fake_ingest
        try:
            agent = JobFinderAgent(db)
            await agent.ingest_jobs("Switzerland", capture_details=False, productive_only=True)
        finally:
            IngestionService.ingest_all_sources = orig

        assert sorted(seen_urls) == ["https://good1.test", "https://good2.test"]
