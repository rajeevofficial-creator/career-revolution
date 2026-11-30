"""
Stage 2 retirement — closing postings that left their source.

The tests that matter here are the SAFETY ones. Retirement acts on inference
("we didn't see it this time"), and the naive version of that closes an entire
employer's catalogue the first time a selector breaks — a silently emptied
screen, not an error. Each guard below has its own test.
"""

from datetime import datetime, timedelta

import pytest

from app.models.database import JobApplication, JobOpportunity
from app.services.discovery_engine import SearchResult
from app.services.job_retirement import (
    ABSENCE_STRIKES_TO_RETIRE,
    CLOSED_ABSENT,
    revive_reappeared_job,
    successful_source_ids,
    sweep_absent_jobs,
)

RUN_AT = datetime(2026, 8, 19, 12, 0, 0)
EARLIER = RUN_AT - timedelta(days=7)


def _job(db, source, url, *, last_seen, live=True, strikes=0,
         closed_reason=None, title="IT Director"):
    j = JobOpportunity(
        source_id=source.id, title=title, company="Roche",
        application_url=url, description="x" * 300,
        is_live=live, first_seen_at=EARLIER, last_seen_at=last_seen,
        absence_strikes=strikes, closed_reason=closed_reason,
    )
    db.add(j)
    db.commit()
    return j


# ── Guard 1: per-source gating ────────────────────────────────────────────────

class TestOnlySuccessfulSourcesCanRetire:
    def test_job_from_a_source_that_failed_to_crawl_is_untouched(self, db, job_source):
        """
        A source that timed out tells us nothing about its jobs. Retiring on its
        silence is how one bad crawl closes an employer's whole catalogue.
        """
        job = _job(db, job_source, "https://x.test/a", last_seen=EARLIER)

        stats = sweep_absent_jobs(db, ok_source_ids=set(), run_started_at=RUN_AT)

        db.refresh(job)
        assert job.is_live is True
        assert job.absence_strikes == 0
        assert stats["retired"] == 0
        assert stats["skipped_reason"] == "no_successful_source"

    def test_zero_result_crawl_is_not_treated_as_a_successful_crawl(self):
        """
        We cannot tell "board is empty today" from "our selectors broke", so a
        source that returned nothing must not authorise retiring its jobs.
        """
        assert successful_source_ids([]) == set()

    def test_source_that_returned_listings_is_marked_successful(self, job_source):
        results = [
            SearchResult(title="a", url="https://x.test/1", snippet="",
                         source="s", source_db_id=job_source.id),
            SearchResult(title="b", url="https://x.test/2", snippet="",
                         source="s", source_db_id=None),
        ]
        assert successful_source_ids(results) == {job_source.id}

    def test_only_the_crawled_source_is_swept(self, db, job_source):
        """
        Two sources, one crawled. The uncrawled source's jobs must not take a
        strike just because a different source ran.
        """
        from app.models.database import JobSource
        other = JobSource(name="Other", url="https://other.test",
                          source_type="company_career_page",
                          country="Switzerland", is_active=True)
        db.add(other)
        db.commit()

        crawled = _job(db, job_source, "https://x.test/c1", last_seen=EARLIER)
        untouched = JobOpportunity(
            source_id=other.id, title="IT Director", company="Roche",
            application_url="https://other.test/c2", description="x" * 300,
            is_live=True, first_seen_at=EARLIER, last_seen_at=EARLIER,
            absence_strikes=0,
        )
        db.add(untouched)
        db.commit()

        sweep_absent_jobs(db, ok_source_ids={job_source.id}, run_started_at=RUN_AT)

        db.refresh(crawled)
        db.refresh(untouched)
        assert crawled.absence_strikes == 1
        assert untouched.absence_strikes == 0


# ── Guard 2: two strikes ──────────────────────────────────────────────────────

class TestTwoStrikesBeforeClosing:
    def test_single_absence_records_a_strike_but_does_not_close(self, db, job_source):
        """
        A source that half-loads on one run must not be able to retire
        anything. One absence is a note, not a verdict.
        """
        job = _job(db, job_source, "https://x.test/b", last_seen=EARLIER)

        stats = sweep_absent_jobs(db, ok_source_ids={job_source.id},
                                  run_started_at=RUN_AT)

        db.refresh(job)
        assert job.is_live is True
        assert job.absence_strikes == 1
        assert job.closed_reason is None
        assert stats["struck"] == 1 and stats["retired"] == 0

    def test_second_absence_nominates_a_suspect_but_does_not_close(self, db, job_source):
        """
        Absence alone must never close a job. Closing on the second strike
        retired 714 jobs in one afternoon, 25 of 25 sampled still accepting
        applications — paginated portals drop postings from their listings long
        before they close.
        """
        job = _job(db, job_source, "https://x.test/c", last_seen=EARLIER,
                   strikes=ABSENCE_STRIKES_TO_RETIRE - 1)

        stats = sweep_absent_jobs(db, ok_source_ids={job_source.id},
                                  run_started_at=RUN_AT)

        db.refresh(job)
        assert job.is_live is True, "the sweep may not close a job on its own"
        assert job.closed_reason is None
        assert stats["retired"] == 0
        assert job.id in stats["suspects"], "it must be handed to the liveness check"

    def test_job_seen_this_run_is_not_considered_absent(self, db, job_source):
        """
        last_seen_at == the run stamp means the job was on the board. Comparing
        with >= instead of < here would retire everything we just saw.
        """
        job = _job(db, job_source, "https://x.test/d", last_seen=RUN_AT)

        stats = sweep_absent_jobs(db, ok_source_ids={job_source.id},
                                  run_started_at=RUN_AT)

        db.refresh(job)
        assert job.absence_strikes == 0
        assert stats["considered"] == 0

    def test_already_closed_job_is_not_re_swept(self, db, job_source):
        """
        Closed jobs must not keep accruing strikes — that would inflate the
        counter so a future revive-then-vanish closes on the first absence.
        """
        job = _job(db, job_source, "https://x.test/e", last_seen=EARLIER,
                   live=False, strikes=2, closed_reason=CLOSED_ABSENT)

        sweep_absent_jobs(db, ok_source_ids={job_source.id}, run_started_at=RUN_AT)

        db.refresh(job)
        assert job.absence_strikes == 2


# ── Guard 3: applied-to jobs are history ──────────────────────────────────────

class TestAppliedJobsAreNeverRetired:
    def test_job_with_an_application_is_protected(self, db, job_source, test_user):
        """
        An applied-to posting is the user's own history and is still referenced
        by job_applications. Retiring it removes a row the Applying Engine shows.
        """
        job = _job(db, job_source, "https://x.test/f", last_seen=EARLIER,
                   strikes=ABSENCE_STRIKES_TO_RETIRE - 1)
        db.add(JobApplication(
            user_id=test_user.id, job_opportunity_id=job.id,
            application_url=job.application_url, status="applied",
        ))
        db.commit()

        stats = sweep_absent_jobs(db, ok_source_ids={job_source.id},
                                  run_started_at=RUN_AT)

        db.refresh(job)
        assert job.is_live is True
        assert job.closed_reason is None
        assert stats["protected"] == 1
        assert stats["retired"] == 0


# ── Guard 4: the verdict reverses itself ──────────────────────────────────────

class TestReappearanceRevivesTheJob:
    def test_job_closed_for_absence_is_revived_when_it_returns(self, db, job_source):
        """
        The sweep infers, so it will sometimes be wrong — two broken runs would
        close live jobs. When the evidence reverses, the verdict must too,
        without anyone having to notice (§0.2 self-healing).
        """
        job = _job(db, job_source, "https://x.test/g", last_seen=EARLIER,
                   live=False, strikes=2, closed_reason=CLOSED_ABSENT)

        assert revive_reappeared_job(job) is True
        assert job.is_live is True
        assert job.closed_reason is None
        assert job.closed_at is None
        assert job.absence_strikes == 0

    def test_job_closed_because_the_page_said_so_is_not_revived(self, db, job_source):
        """
        A stale listing index is weaker evidence than the posting's own words.
        Reviving on reappearance would re-open genuinely closed roles.
        """
        job = _job(db, job_source, "https://x.test/h", last_seen=EARLIER,
                   live=False, strikes=0,
                   closed_reason='Page states: "applications are closed"')

        assert revive_reappeared_job(job) is False
        assert job.is_live is False

    def test_being_seen_clears_the_strike_counter(self, db, job_source):
        """
        Strikes must be CONSECUTIVE. Without a reset, a job that goes missing
        every other week eventually retires despite always coming back.
        """
        job = _job(db, job_source, "https://x.test/i", last_seen=EARLIER, strikes=1)

        assert revive_reappeared_job(job) is False   # was never closed
        assert job.absence_strikes == 0
        assert job.is_live is True


# ── Integration through ingest ────────────────────────────────────────────────

class TestSweepRunsInsideCapture:
    @pytest.mark.asyncio
    async def test_ingest_sweeps_and_reports_retirement(self, db, job_source):
        """
        The sweep must be part of the capture run, not a separate button — the
        manual-button pattern is exactly why enrichment ran once in four months.
        """
        from unittest.mock import patch
        from agents.job_search_agent.job_finder_agent import JobFinderAgent

        # Present on the board, and one that has already missed a run.
        seen = _job(db, job_source, "https://x.test/keep", last_seen=EARLIER)
        vanishing = _job(db, job_source, "https://x.test/gone", last_seen=EARLIER,
                         strikes=ABSENCE_STRIKES_TO_RETIRE - 1)

        listing = SearchResult(
            title="IT Infrastructure Director", url="https://x.test/keep",
            snippet="Basel", source="portal", source_db_id=job_source.id,
            company="Roche", description="y" * 400,
        )

        # The vanishing job has already taken its first strike on an earlier
        # occasion, so this run can legitimately record the second.
        vanishing.last_absence_strike_at = datetime.utcnow() - timedelta(days=7)
        db.commit()

        from app.services.job_liveness import DEAD, LivenessVerdict

        async def _dead(self, urls, max_concurrent=8):
            return [LivenessVerdict(DEAD, "Posting returned HTTP 404", "T1", 404)
                    for _ in urls]

        agent = JobFinderAgent(db)
        with patch("app.services.ingestion_service.IngestionService.ingest_all_sources",
                   return_value=[listing]),              patch("app.services.job_liveness.JobLivenessService.check_many", _dead):
            res = await agent.ingest_jobs("Switzerland", capture_details=False)

        db.refresh(seen)
        db.refresh(vanishing)

        assert seen.is_live is True, "a job still on the board must survive"
        assert vanishing.is_live is False, (
            "missing twice AND confirmed dead by its own page must close"
        )
        assert CLOSED_ABSENT in vanishing.closed_reason
        assert res["retirement"]["retired"] == 1

    @pytest.mark.asyncio
    async def test_a_totally_failed_crawl_retires_nothing(self, db, job_source):
        """
        The catastrophic case: every source fails, discovery returns nothing.
        The catalogue must be exactly as it was.
        """
        from unittest.mock import patch
        from agents.job_search_agent.job_finder_agent import JobFinderAgent

        one = _job(db, job_source, "https://x.test/s1", last_seen=EARLIER, strikes=1)
        two = _job(db, job_source, "https://x.test/s2", last_seen=EARLIER, strikes=1)

        agent = JobFinderAgent(db)
        with patch("app.services.ingestion_service.IngestionService.ingest_all_sources",
                   return_value=[]):
            res = await agent.ingest_jobs("Switzerland", capture_details=False)

        db.refresh(one)
        db.refresh(two)
        assert one.is_live is True and two.is_live is True
        assert one.absence_strikes == 1 and two.absence_strikes == 1
        assert res["retirement"]["retired"] == 0


# ── Positive evidence is required to close ────────────────────────────────────

class TestOnlyThePostingPageCanCloseAJob:
    """
    The regression that made this necessary: run the capture twice 23 minutes
    apart and it retired 714 jobs. A liveness sample of what it closed found
    25 of 25 still accepting applications.
    """

    @pytest.mark.asyncio
    async def test_suspect_that_is_still_alive_is_kept_and_strikes_reset(
        self, db, job_source
    ):
        from unittest.mock import patch
        from app.services.job_liveness import ALIVE, LivenessVerdict
        from app.services.job_retirement import confirm_and_retire_suspects

        job = _job(db, job_source, "https://x.test/alive", last_seen=EARLIER, strikes=2)

        async def _fake(self, urls, max_concurrent=8):
            return [LivenessVerdict(ALIVE, "Reachable, no closure signal", "T4", 200)]

        with patch("app.services.job_liveness.JobLivenessService.check_many", _fake):
            stats = await confirm_and_retire_suspects(db, [job.id])

        db.refresh(job)
        assert job.is_live is True
        assert job.absence_strikes == 0, "a confirmed-live job must lose its strikes"
        assert job.last_absence_strike_at is None
        assert stats["kept_alive"] == 1 and stats["retired"] == 0

    @pytest.mark.asyncio
    async def test_suspect_the_page_says_is_closed_is_retired_with_the_reason(
        self, db, job_source
    ):
        from unittest.mock import patch
        from app.services.job_liveness import DEAD, LivenessVerdict
        from app.services.job_retirement import confirm_and_retire_suspects

        job = _job(db, job_source, "https://x.test/dead", last_seen=EARLIER, strikes=2)

        async def _fake(self, urls, max_concurrent=8):
            return [LivenessVerdict(DEAD, 'Page states: "applications are closed"',
                                    "T4", 200)]

        with patch("app.services.job_liveness.JobLivenessService.check_many", _fake):
            stats = await confirm_and_retire_suspects(db, [job.id])

        db.refresh(job)
        assert job.is_live is False
        assert CLOSED_ABSENT in job.closed_reason
        assert "applications are closed" in job.closed_reason
        assert stats["retired"] == 1

    @pytest.mark.asyncio
    async def test_unreachable_suspect_is_neither_retired_nor_reset(self, db, job_source):
        """
        UNKNOWN means try again next run. Retiring would punish a network blip;
        resetting would let an unreachable page dodge retirement forever.
        """
        from unittest.mock import patch
        from app.services.job_liveness import UNKNOWN, LivenessVerdict
        from app.services.job_retirement import confirm_and_retire_suspects

        job = _job(db, job_source, "https://x.test/unknown", last_seen=EARLIER, strikes=2)

        async def _fake(self, urls, max_concurrent=8):
            return [LivenessVerdict(UNKNOWN, "Unreachable (ConnectionError)", "T1")]

        with patch("app.services.job_liveness.JobLivenessService.check_many", _fake):
            stats = await confirm_and_retire_suspects(db, [job.id])

        db.refresh(job)
        assert job.is_live is True
        assert job.absence_strikes == 2, "strikes must persist through an outage"
        assert stats["inconclusive"] == 1


class TestStrikesMustBeSeparatedInTime:
    def test_two_runs_in_quick_succession_only_count_one_strike(self, db, job_source):
        """
        THE root cause of the 714-job over-retirement. Strikes counted
        observations rather than occasions, so two runs minutes apart spent both
        strikes on effectively one observation.
        """
        job = _job(db, job_source, "https://x.test/quick", last_seen=EARLIER)

        first = sweep_absent_jobs(db, ok_source_ids={job_source.id},
                                  run_started_at=RUN_AT)
        db.refresh(job)
        assert job.absence_strikes == 1
        assert first["suspects"] == []

        # A second run 20 minutes later — as happened in production.
        second = sweep_absent_jobs(db, ok_source_ids={job_source.id},
                                   run_started_at=RUN_AT + timedelta(minutes=20))
        db.refresh(job)
        assert job.absence_strikes == 1, "a back-to-back run must not add a strike"
        assert second["struck"] == 0
        assert second["suspects"] == []

    def test_a_strike_a_week_later_does_count(self, db, job_source):
        from app.services.job_retirement import MIN_STRIKE_INTERVAL
        from datetime import datetime as _dt

        job = _job(db, job_source, "https://x.test/weekly", last_seen=EARLIER,
                   strikes=1)
        job.last_absence_strike_at = _dt.utcnow() - (MIN_STRIKE_INTERVAL + timedelta(days=1))
        db.commit()

        stats = sweep_absent_jobs(db, ok_source_ids={job_source.id},
                                  run_started_at=RUN_AT)
        db.refresh(job)
        assert job.absence_strikes == 2
        assert job.id in stats["suspects"]
