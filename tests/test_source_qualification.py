"""
Source qualification (JS1) — make `maturity_level` mean something.

The defect: a source was marked "qualified" by a vetting step that asked whether
the page LOOKED like a job board, and never whether it had produced a job. On the
live registry 229 of 231 active sources were marked qualified while only ~29%
had yielded anything. A label that reports health it does not have is worse than
no label, because it stops anyone looking.
"""

from datetime import datetime, timedelta
from unittest.mock import patch

import pytest

from app.models.database import JobOpportunity, JobSource
from app.services import source_qualification as sq


def _source(db, name="S", url="https://s.test/jobs", country="Switzerland",
            level="qualified", created_days_ago=90, failures=0):
    s = JobSource(
        name=name, url=url, source_type="standard_portal", country=country,
        is_active=True, maturity_level=level, validation_failures=failures,
        created_at=datetime.utcnow() - timedelta(days=created_days_ago),
    )
    db.add(s)
    db.commit()
    return s


def _job(db, source, days_ago=1, url=None):
    o = JobOpportunity(
        source_id=source.id, title="IT Director", company="X",
        application_url=url or f"https://s.test/job/{datetime.utcnow().timestamp()}",
        is_live=True,
        first_seen_at=datetime.utcnow() - timedelta(days=days_ago),
        last_seen_at=datetime.utcnow() - timedelta(days=days_ago),
    )
    db.add(o)
    db.commit()
    return o


def _reach(ok=True, diagnosis=sq.DIAG_OK, status=200, detail="HTTP 200"):
    return {"ok": ok, "diagnosis": diagnosis, "detail": detail, "status": status}


# ── Gate 6 decides qualification ─────────────────────────────────────────────

class TestOnlyDemonstratedYieldQualifies:
    def test_a_source_that_produced_jobs_is_qualified(self, db):
        s = _source(db, level="new")
        _job(db, s, days_ago=2)

        out = sq.qualify_source(db, s, check_http=False)
        assert out["level"] == sq.QUALIFIED
        assert s.jobs_last_run == 1
        assert s.last_productive_at is not None

    def test_a_reachable_source_with_no_jobs_is_NOT_qualified(self, db):
        """
        The whole defect. Reachable and job-board-shaped is not the same as
        productive, and only the second may set `qualified`.
        """
        s = _source(db, level="qualified")

        with patch.object(sq, "check_reachability", return_value=_reach()):
            out = sq.qualify_source(db, s)

        assert out["level"] == sq.UNPRODUCTIVE
        assert s.diagnosis == sq.DIAG_NO_YIELD

    def test_old_jobs_do_not_count_as_recent_yield(self, db):
        """
        A source that produced 300 jobs a year ago and nothing since is not
        productive on the strength of its history.
        """
        s = _source(db)
        _job(db, s, days_ago=sq.YIELD_WINDOW_DAYS + 10)

        with patch.object(sq, "check_reachability", return_value=_reach()):
            out = sq.qualify_source(db, s)

        assert out["level"] == sq.UNPRODUCTIVE
        assert s.jobs_last_run == 0

    def test_yield_outranks_a_failing_probe(self, db):
        """
        A portal may refuse a bare GET from us while the ingestion tier reaches
        it through an API. Evidence of actual output beats a synthetic probe.
        """
        s = _source(db)
        _job(db, s, days_ago=1)

        with patch.object(sq, "check_reachability",
                          return_value=_reach(False, sq.DIAG_BLOCKED, 403)):
            out = sq.qualify_source(db, s)

        assert out["level"] == sq.QUALIFIED

    def test_a_productive_source_is_not_probed_at_all(self, db):
        """Cheap by design: a monthly sweep should not hammer healthy sources."""
        s = _source(db)
        _job(db, s, days_ago=1)

        with patch.object(sq, "check_reachability") as probe:
            sq.qualify_source(db, s)
            assert probe.call_count == 0


# ── The stale-label bug ──────────────────────────────────────────────────────

class TestANonProductiveSourceNeverKeepsQualified:
    def test_first_strike_still_removes_the_qualified_label(self, db):
        """
        THE bug found by running this for real. The two-strike rule left
        `maturity_level` untouched on the first failure, so 78 dead sources kept
        a stale `qualified` and the registry reported 63% healthy instead of 29%.

        Two strikes govern how HARSH the demotion is, never whether the stale
        label survives.
        """
        s = _source(db, level="qualified", failures=0)

        with patch.object(sq, "check_reachability",
                          return_value=_reach(False, sq.DIAG_NOT_FOUND, 404)):
            out = sq.qualify_source(db, s)

        assert out["level"] != sq.QUALIFIED, "a dead source must lose 'qualified'"
        assert s.maturity_level == sq.UNPRODUCTIVE
        assert s.validation_failures == 1

    def test_second_strike_demotes_to_unreachable(self, db):
        s = _source(db, level="qualified", failures=sq.DEMOTE_AFTER_FAILURES - 1)

        with patch.object(sq, "check_reachability",
                          return_value=_reach(False, sq.DIAG_NOT_FOUND, 404)):
            sq.qualify_source(db, s)

        assert s.maturity_level == sq.UNREACHABLE
        assert s.validation_failures == sq.DEMOTE_AFTER_FAILURES

    def test_being_reachable_resets_the_strike_counter(self, db):
        """Strikes must be consecutive, as with the retirement sweep."""
        s = _source(db, failures=1)

        with patch.object(sq, "check_reachability", return_value=_reach()):
            sq.qualify_source(db, s)

        assert s.validation_failures == 0

    def test_qualification_never_deactivates_a_source(self, db):
        """
        Demotion is a label, not a deletion. Turning a source off is an operator
        decision — an automatic one would silently shrink coverage.
        """
        s = _source(db, failures=sq.DEMOTE_AFTER_FAILURES)

        with patch.object(sq, "check_reachability",
                          return_value=_reach(False, sq.DIAG_UNREACHABLE, None)):
            sq.qualify_source(db, s)

        assert s.is_active is True


# ── Diagnosis is specific ────────────────────────────────────────────────────

class TestFailuresAreDistinguished:
    @pytest.mark.parametrize("status,expected", [
        (404, sq.DIAG_NOT_FOUND),
        (403, sq.DIAG_BLOCKED),
        (429, sq.DIAG_BLOCKED),
        (500, sq.DIAG_HTTP_ERROR),
    ])
    def test_http_codes_map_to_distinct_diagnoses(self, status, expected):
        """
        A 404 needs URL repair; a 403 needs different headers; a 500 needs a
        retry. Collapsing them into "broken" would send the fix in the wrong
        direction — and 404 is the single largest cause at 33% of dead sources.
        """
        class _Resp:
            status_code = status
            url = "https://s.test/jobs"
            text = ""

        with patch.object(sq.requests, "get", return_value=_Resp()):
            out = sq.check_reachability("https://s.test/jobs")

        assert out["diagnosis"] == expected
        assert out["ok"] is False

    def test_a_network_error_is_unreachable_not_dead(self):
        with patch.object(sq.requests, "get",
                          side_effect=sq.requests.ConnectionError("boom")):
            out = sq.check_reachability("https://s.test/jobs")
        assert out["diagnosis"] == sq.DIAG_UNREACHABLE
        assert out["status"] is None

    def test_a_non_http_url_is_rejected_without_a_request(self):
        with patch.object(sq.requests, "get") as g:
            out = sq.check_reachability("not-a-url")
            assert g.call_count == 0
        assert out["ok"] is False

    def test_a_redirect_is_recorded_in_the_detail(self):
        class _Resp:
            status_code = 200
            url = "https://s.test/en-gb/jobs"
            text = ""

        with patch.object(sq.requests, "get", return_value=_Resp()):
            out = sq.check_reachability("https://s.test/jobs")

        assert out["ok"] is True
        assert "redirected" in out["detail"], (
            "a locale redirect is the country-specific-portal problem in "
            "miniature and must be visible"
        )


# ── New sources get a fair chance ────────────────────────────────────────────

class TestGracePeriod:
    def test_a_freshly_registered_source_is_not_condemned(self, db):
        s = _source(db, level="new", created_days_ago=1)

        with patch.object(sq, "check_reachability", return_value=_reach()):
            out = sq.qualify_source(db, s)

        assert out["level"] == sq.NEW
        assert s.diagnosis == sq.DIAG_NEVER_CRAWLED

    def test_a_source_past_the_grace_period_is_judged(self, db):
        s = _source(db, level="new", created_days_ago=sq.GRACE_PERIOD_DAYS + 5)

        with patch.object(sq, "check_reachability", return_value=_reach()):
            out = sq.qualify_source(db, s)

        assert out["level"] == sq.UNPRODUCTIVE


# ── Country-agnostic ─────────────────────────────────────────────────────────

class TestWorksForAnyCountry:
    @pytest.mark.asyncio
    async def test_sweep_scopes_to_the_requested_country(self, db):
        ch = _source(db, name="CH source", country="Switzerland")
        ae = _source(db, name="UAE source", country="UAE",
                     url="https://ae.test/jobs")
        _job(db, ch, days_ago=1)
        _job(db, ae, days_ago=1, url="https://ae.test/job/1")

        out = await sq.qualify_all(db, country="UAE", check_http=False)

        assert out["checked"] == 1, "only the UAE source should be swept"
        assert out["country"] == "UAE"

    @pytest.mark.asyncio
    async def test_no_country_sweeps_everything(self, db):
        _source(db, name="A", country="Switzerland")
        _source(db, name="B", country="UAE", url="https://b.test/jobs")

        with patch.object(sq, "check_reachability", return_value=_reach()):
            out = await sq.qualify_all(db, check_http=True)

        assert out["checked"] == 2

    @pytest.mark.asyncio
    async def test_an_empty_country_reports_why(self, db):
        out = await sq.qualify_all(db, country="Narnia", check_http=False)
        assert out["checked"] == 0
        assert out["skipped_reason"] == "no_active_sources"

    def test_uae_resolves_through_the_country_layer(self):
        """
        The UAE rollout needs the resolver to know the country at all — region
        knowledge lives in data, never in logic (§0.1).
        """
        from app.services.country_resolver import normalize_country
        assert normalize_country("UAE") == "UAE"
        assert normalize_country("AE") == "UAE"
        assert normalize_country("Dubai") == "UAE"
        assert normalize_country("United Arab Emirates") == "UAE"

    def test_the_airline_is_not_a_country(self):
        """`Emirates` is a carrier; a job there is not evidence of a location."""
        from app.services.country_resolver import normalize_country
        assert normalize_country("Emirates") is None


# ── Honest reporting ─────────────────────────────────────────────────────────

class TestRegistryHealthIsHonest:
    def test_health_counts_only_genuinely_qualified_sources(self, db):
        good = _source(db, name="good")
        _job(db, good, days_ago=1)
        _source(db, name="stale", level="qualified")   # claims qualified, no jobs

        with patch.object(sq, "check_reachability",
                          return_value=_reach(False, sq.DIAG_NOT_FOUND, 404)):
            for s in db.query(JobSource).all():
                sq.qualify_source(db, s)
        db.commit()

        h = sq.registry_health(db)
        assert h["qualified"] == 1
        assert h["active_sources"] == 2
        assert h["qualified_pct"] == 50

    def test_health_breaks_down_by_diagnosis(self, db):
        s = _source(db)
        with patch.object(sq, "check_reachability",
                          return_value=_reach(False, sq.DIAG_NOT_FOUND, 404)):
            sq.qualify_source(db, s)
        db.commit()

        h = sq.registry_health(db)
        assert sq.DIAG_NOT_FOUND in h["by_diagnosis"], (
            "the operator must be able to see WHY sources are dead, not just "
            "how many"
        )
