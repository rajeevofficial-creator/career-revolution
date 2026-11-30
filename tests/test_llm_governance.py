"""
LLM cost governance — the spend guard and the admin banner.

LLM calls are the only per-operation cost in this system, so the budget is
tested like a safety system, not a feature. Two failure modes are being
defended against and each has its own test: unbounded volume, and a retry loop
that turns a small bug into a large overnight bill.

The other thing under test is that refusal is LOUD. A budget that silently
disables features leaves the operator looking at a broken app with no reason
for it — worse than having no budget at all.
"""

import pytest

from app.models.database import LLMUsage, SystemIssue
from app.services import llm_budget, system_issues as si


@pytest.fixture(autouse=True)
def _clean_loop_state():
    """Loop detection is per-process in-memory; isolate every test."""
    llm_budget.reset_loop_state()
    yield
    llm_budget.reset_loop_state()


# ── Provider policy ───────────────────────────────────────────────────────────

class TestOnlyTwoProvidersExist:
    def test_deepseek_and_gemini_are_accepted(self):
        assert llm_budget.assert_provider_allowed("deepseek") == "deepseek"
        assert llm_budget.assert_provider_allowed("GEMINI") == "gemini"

    @pytest.mark.parametrize("bad", ["claude", "anthropic", "openai", "gpt-4", "", None])
    def test_any_other_provider_raises_rather_than_falling_back(self, bad):
        """
        A silent fallback to a different provider is how cost becomes
        untraceable — the bill arrives from a model nobody configured. The
        closed set must fail loudly.
        """
        with pytest.raises(ValueError):
            llm_budget.assert_provider_allowed(bad)

    def test_config_no_longer_exposes_an_llm_provider_choice(self):
        """
        `settings.llm_provider` selected Gemini or Claude for everything, so the
        same task could bill to different vendors on different days.
        """
        from app.config import settings
        assert not hasattr(settings, "llm_provider")
        assert not hasattr(settings, "anthropic_api_key")
        assert hasattr(settings, "deepseek_api_key")

    def test_bridge_takes_no_provider_argument(self):
        """
        The routing is a property of the task, not a runtime choice. A provider
        kwarg on the bridge would let a call site opt out of the policy.
        """
        import inspect
        from agents.core.llm_bridge import LLMBridge
        params = inspect.signature(LLMBridge.__init__).parameters
        assert "provider" not in params
        assert "anthropic_api_key" not in params
        assert "deepseek_api_key" in params


# ── Daily cap ─────────────────────────────────────────────────────────────────

class TestDailyCapIsEnforced:
    def test_calls_are_counted_before_being_made(self, db):
        """
        Reserved BEFORE the call, not recorded after: a call that is made and
        then fails still cost money, and a crash between the two must not
        create free allowance.
        """
        d = llm_budget.check_and_reserve("deepseek", prompt="p1", db=db)
        assert d.allowed is True
        assert d.calls_today == 1

        row = db.query(LLMUsage).filter(LLMUsage.provider == "deepseek").first()
        assert row.calls == 1

    def test_call_beyond_the_cap_is_refused(self, db, monkeypatch):
        monkeypatch.setattr(llm_budget, "DAILY_CALL_CAP", 3)

        for i in range(3):
            assert llm_budget.check_and_reserve(
                "deepseek", prompt=f"unique-{i}", db=db
            ).allowed is True

        blocked = llm_budget.check_and_reserve("deepseek", prompt="unique-x", db=db)
        assert blocked.allowed is False
        assert "limit" in blocked.reason.lower()

    def test_refusal_is_recorded_separately_from_calls(self, db, monkeypatch):
        """
        Refused calls must not inflate the call count — otherwise the counter
        no longer means "what we spent" and the cap ratchets against itself.
        """
        monkeypatch.setattr(llm_budget, "DAILY_CALL_CAP", 1)
        llm_budget.check_and_reserve("deepseek", prompt="a", db=db)
        llm_budget.check_and_reserve("deepseek", prompt="b", db=db)
        llm_budget.check_and_reserve("deepseek", prompt="c", db=db)

        row = db.query(LLMUsage).filter(LLMUsage.provider == "deepseek").first()
        assert row.calls == 1
        assert row.refused == 2

    def test_each_provider_has_its_own_budget(self, db, monkeypatch):
        monkeypatch.setattr(llm_budget, "DAILY_CALL_CAP", 1)
        assert llm_budget.check_and_reserve("deepseek", prompt="x", db=db).allowed
        assert llm_budget.check_and_reserve("gemini", prompt="y", db=db).allowed, (
            "exhausting the text budget must not disable vision"
        )

    def test_cap_survives_a_restart_because_it_is_persisted(self, db, monkeypatch):
        """
        An in-memory counter would hand the app a fresh 200 calls on every
        restart — meaningless precisely when something is crash-looping.
        """
        monkeypatch.setattr(llm_budget, "DAILY_CALL_CAP", 2)
        llm_budget.check_and_reserve("deepseek", prompt="p", db=db)

        # Simulate a restart: nothing in memory, only the DB row.
        llm_budget.reset_loop_state()

        row = db.query(LLMUsage).filter(LLMUsage.provider == "deepseek").first()
        assert row.calls == 1, "the count must live in the database"

    def test_reaching_the_cap_raises_an_issue_for_the_banner(self, db, monkeypatch):
        """
        The whole point: a budget that quietly disables features is worse than
        no budget. The operator must be told, with the number refused.
        """
        monkeypatch.setattr(llm_budget, "DAILY_CALL_CAP", 1)
        llm_budget.check_and_reserve("deepseek", prompt="a", db=db)
        llm_budget.check_and_reserve("deepseek", prompt="b", db=db)

        issue = db.query(SystemIssue).filter(
            SystemIssue.code == si.LLM_DAILY_CAP
        ).first()
        assert issue is not None
        assert issue.is_active is True
        assert "200" in (issue.detail or "") or "1" in (issue.detail or "")


# ── Loop detection ────────────────────────────────────────────────────────────

class TestLoopDetection:
    def test_identical_prompt_repeated_is_refused_as_a_loop(self, db, monkeypatch):
        """
        An agent retrying the same failing call is what turns a small bug into
        a large bill overnight.
        """
        monkeypatch.setattr(llm_budget, "LOOP_REPEAT_THRESHOLD", 3)

        allowed = 0
        for _ in range(10):
            if llm_budget.check_and_reserve("deepseek", prompt="same", db=db).allowed:
                allowed += 1

        assert allowed == 3, f"expected 3 through the loop guard, got {allowed}"

    def test_different_prompts_are_not_a_loop(self, db, monkeypatch):
        monkeypatch.setattr(llm_budget, "LOOP_REPEAT_THRESHOLD", 3)
        for i in range(8):
            assert llm_budget.check_and_reserve(
                "deepseek", prompt=f"distinct-{i}", db=db
            ).allowed is True

    def test_loop_refusal_is_critical_and_states_no_cost_was_incurred(self, db, monkeypatch):
        monkeypatch.setattr(llm_budget, "LOOP_REPEAT_THRESHOLD", 2)
        for _ in range(5):
            llm_budget.check_and_reserve("deepseek", prompt="stuck", db=db)

        issue = db.query(SystemIssue).filter(
            SystemIssue.code == si.LLM_LOOP_SUSPECTED
        ).first()
        assert issue is not None
        assert issue.severity == si.CRITICAL
        assert "not sent" in (issue.detail or "").lower()

    def test_loop_guard_does_not_consume_budget(self, db, monkeypatch):
        """
        A blocked call was never made, so it must not be billed against the
        daily allowance — otherwise a loop still exhausts the budget.
        """
        monkeypatch.setattr(llm_budget, "LOOP_REPEAT_THRESHOLD", 2)
        for _ in range(6):
            llm_budget.check_and_reserve("deepseek", prompt="loopy", db=db)

        row = db.query(LLMUsage).filter(LLMUsage.provider == "deepseek").first()
        assert row.calls == 2
        assert row.refused == 4


# ── Issue registry ────────────────────────────────────────────────────────────

class TestSystemIssues:
    def test_same_condition_updates_one_row_rather_than_appending(self, db):
        """
        Raising the same issue twice is one problem with a magnitude, not two
        problems. Appending would make the banner unusable within a day.
        """
        for _ in range(4):
            si.raise_issue(db, "test_code", "Something broke", "detail")

        rows = db.query(SystemIssue).filter(SystemIssue.code == "test_code").all()
        assert len(rows) == 1
        assert rows[0].occurrences == 4

    def test_resolve_is_safe_when_no_issue_exists(self, db):
        """
        Callers must be able to assert health unconditionally without first
        checking whether they had previously complained.
        """
        assert si.resolve_issue(db, "never_raised") is False

    def test_resolved_issue_disappears_from_the_banner(self, db):
        si.raise_issue(db, "gone_soon", "Temporary", None)
        assert any(i["code"] == "gone_soon" for i in si.active_issues(db))

        si.resolve_issue(db, "gone_soon")
        assert not any(i["code"] == "gone_soon" for i in si.active_issues(db))

    def test_dismissed_issue_returns_when_the_condition_recurs(self, db):
        """
        Dismissal is not resolution. A problem the app still has must not be
        permanently hideable.
        """
        si.raise_issue(db, "nagging", "Still broken", None)
        si.dismiss_issue(db, "nagging")
        assert not any(i["code"] == "nagging" for i in si.active_issues(db))

        si.raise_issue(db, "nagging", "Still broken", None)
        assert any(i["code"] == "nagging" for i in si.active_issues(db))

    def test_recurrence_after_resolution_starts_a_fresh_episode(self, db):
        si.raise_issue(db, "flaky", "Broke", None)
        si.raise_issue(db, "flaky", "Broke", None)
        si.resolve_issue(db, "flaky")

        si.raise_issue(db, "flaky", "Broke again", None)
        row = db.query(SystemIssue).filter(SystemIssue.code == "flaky").first()
        assert row.is_active is True
        assert row.occurrences == 1, "a new episode must not inherit the old count"
        assert row.resolved_at is None

    def test_critical_issues_sort_above_warnings(self, db):
        si.raise_issue(db, "warn_one", "Minor", None, severity=si.WARNING)
        si.raise_issue(db, "crit_one", "Major", None, severity=si.CRITICAL)
        si.raise_issue(db, "info_one", "FYI", None, severity=si.INFO)

        codes = [i["code"] for i in si.active_issues(db)]
        assert codes.index("crit_one") < codes.index("warn_one") < codes.index("info_one")


# ── Endpoint ──────────────────────────────────────────────────────────────────

class TestSystemIssuesEndpoint:
    def test_endpoint_reports_issues_and_llm_spend(self, client, auth_headers, db):
        si.raise_issue(db, si.LLM_DAILY_CAP, "Daily LLM limit reached", "detail",
                       severity=si.WARNING)

        resp = client.get("/system/issues", headers=auth_headers)
        assert resp.status_code == 200
        body = resp.json()

        assert body["count"] >= 1
        assert body["highest_severity"] in (si.CRITICAL, si.WARNING, si.INFO)
        assert "llm_usage" in body
        assert set(body["llm_usage"]["providers"]) == {"deepseek", "gemini"}, (
            "the usage surface must show exactly the two allowed providers"
        )

    def test_dismissing_an_unknown_issue_is_a_404_not_a_silent_success(
        self, client, auth_headers
    ):
        resp = client.post("/system/issues/no_such_code/dismiss", headers=auth_headers)
        assert resp.status_code == 404


# ── Agent Loop & Refusal Cascade Guards ───────────────────────────────────────

class TestAgentLoopAndRefusalGuards:
    def test_refused_text_analysis_does_not_escalate_to_vision(self):
        """
        A budget or loop refusal returns `{'error': ..., 'llm_refused': True}`
        with no `confidence` key (so confidence=0). If `needs_vision` only checks
        `confidence < 60`, a refused DeepSeek text call immediately cascades
        into a Gemini vision call.
        """
        from agents.apply_engine.page_analyst import PageAnalysis

        refused_raw = {
            "error": "Identical deepseek prompt sent 6 times in 5 minutes",
            "llm_refused": True,
            "provider": "deepseek",
        }
        pa = PageAnalysis(refused_raw, [{"id": "1", "tag": "input", "label": "Email"}])
        assert pa.llm_refused is True
        assert pa.needs_vision is False, (
            "a budget/loop refusal must stop analysis, never escalate to vision"
        )
