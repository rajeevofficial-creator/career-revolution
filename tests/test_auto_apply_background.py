# -*- coding: utf-8 -*-
"""Guards for APP-1 — auto-apply ran inside the HTTP request.

`POST /applications/{id}/apply` awaited `agent.run_automation(id)` in the
request. A real run takes minutes, so browsers and proxies gave up first: the
user saw an error for a run that was still going, with no id to check on.

Around it sat the defects that made applications "get stuck":

* a worker that died left the application `applying`, and the endpoint then
  refused every new run as "already running — check the browser window";
* a server restart did the same, permanently;
* "Resume Automation" stored the user's answer, set `applying`, and stopped —
  nothing read the answer and nothing restarted the run (AA-RESUME-1);
* the concurrency guard was per application, though all of a user's runs share
  one Chromium profile (MT-3);
* `find_active(db, user_id, ...)` ignored `user_id`, so every per-user guard was
  silently global.

Names describe the wrong behaviour, per CLAUDE.md §6.
"""

import json
from unittest.mock import patch

import pytest

from app.models.database import BackgroundTask, JobApplication, User
from app.services.auth import get_password_hash


@pytest.fixture
def launched(monkeypatch):
    """Capture launches instead of running a browser."""
    calls = []
    import app.services.task_runner as task_runner

    monkeypatch.setattr(task_runner, "launch", lambda task_id, worker: calls.append((task_id, worker)))
    return calls


@pytest.fixture
def ready_app(db, test_user):
    row = JobApplication(
        user_id=test_user.id,
        status="prepared",
        application_url="https://portal.example.com/apply",
        tailored_cv="# CV",
        cover_letter="Dear Hiring Manager,",
    )
    db.add(row)
    db.commit()
    return row


@pytest.fixture(autouse=True)
def _no_liveness_probe(monkeypatch):
    import app.main as main_module
    monkeypatch.setattr(main_module, "_check_job_liveness_jit", lambda db, app: None)


# ── the request returns instead of running the browser ──────────────────────

def test_apply_returns_a_task_instead_of_running_in_the_request(
    client, auth_headers, db, ready_app, launched
):
    res = client.post(f"/applications/{ready_app.id}/apply", headers=auth_headers)
    assert res.status_code == 202, res.text
    body = res.json()
    assert body["task_id"], "no task id to follow the run with"
    assert len(launched) == 1, "the run was not handed to a background task"
    task = db.query(BackgroundTask).get(body["task_id"])
    assert task.task_type == "auto_apply"
    db.refresh(ready_app)
    assert ready_app.status == "applying"


def test_the_endpoint_never_awaits_the_agent():
    """Structural: the request handler must not call the agent itself."""
    import inspect
    import app.main as main_module

    src = inspect.getsource(main_module.apply_to_job_automated)
    assert "run_automation" not in src, (
        "the apply endpoint runs the browser inside the request again"
    )


# ── one apply browser per user ──────────────────────────────────────────────

def test_a_second_run_for_the_same_user_is_refused(
    client, auth_headers, db, test_user, ready_app, launched
):
    """MT-3: all of a user's runs share one Chromium profile."""
    from app.services.task_runner import create_task

    other_app = JobApplication(
        user_id=test_user.id, status="prepared",
        application_url="https://other.example.com/apply",
        tailored_cv="# CV", cover_letter="Dear,",
    )
    db.add(other_app)
    db.commit()
    create_task(db, test_user.id, "auto_apply")  # pending

    res = client.post(f"/applications/{other_app.id}/apply", headers=auth_headers)
    assert res.status_code == 409
    assert res.json()["detail"]["error_code"] == "apply_already_running"
    assert launched == []


def test_a_running_batch_apply_also_blocks_a_single_run(
    client, auth_headers, db, test_user, ready_app, launched
):
    from app.services.task_runner import create_task

    create_task(db, test_user.id, "batch_apply")
    res = client.post(f"/applications/{ready_app.id}/apply", headers=auth_headers)
    assert res.status_code == 409


def test_another_users_run_does_not_block_mine(
    client, auth_headers, db, ready_app, launched
):
    """`find_active` took a `user_id` and never filtered on it."""
    from app.services.task_runner import create_task

    other = User(email="someone@example.com", password_hash=get_password_hash("x"),
                 full_name="Someone")
    db.add(other)
    db.commit()
    create_task(db, other.id, "auto_apply")

    res = client.post(f"/applications/{ready_app.id}/apply", headers=auth_headers)
    assert res.status_code == 202, res.text


def test_find_active_respects_scope(db, test_user):
    from app.services.task_runner import create_task, find_active

    other = User(email="b@example.com", password_hash=get_password_hash("x"), full_name="B")
    db.add(other)
    db.commit()
    mine = create_task(db, test_user.id, "batch_apply")

    assert find_active(db, other.id, "batch_apply") is None, "per-user scope leaked"
    assert find_active(db, test_user.id, "batch_apply").id == mine.id
    assert find_active(db, None, "batch_apply").id == mine.id, "global scope lost"
    assert find_active(db, test_user.id, ("auto_apply", "batch_apply")).id == mine.id


def test_shared_table_crawls_stay_global():
    """Crawls write the shared job pool, so one at a time across everyone."""
    import inspect
    import app.main as main_module

    src = inspect.getsource(main_module)
    for typ in ("ingest_jobs", "enrich_jobs", "liveness_sweep"):
        assert f'find_active(db, None, "{typ}")' in src, f"{typ} guard is no longer global"


# ── nothing is ever left stuck in `applying` ────────────────────────────────

def test_an_orphaned_applying_status_does_not_block_a_new_run(
    client, auth_headers, db, ready_app, launched
):
    """The stuck-forever bug: `applying` with no task behind it was refused as
    "already running — check the browser window"."""
    ready_app.status = "applying"
    db.commit()
    res = client.post(f"/applications/{ready_app.id}/apply", headers=auth_headers)
    assert res.status_code == 202, res.text


async def test_a_crashed_worker_releases_the_application(db, test_user, ready_app, monkeypatch):
    import agents.auto_apply_agent as agent_mod
    from app.services.job_tasks import auto_apply_worker

    ready_app.status = "applying"
    db.commit()

    async def _boom(self, application_id):
        raise RuntimeError("chromium exploded")

    monkeypatch.setattr(agent_mod.AutoApplyAgent, "run_automation", _boom)

    class _H:
        def set_total(self, n): pass
        def progress(self, *a, **k): pass

    with pytest.raises(RuntimeError):
        await auto_apply_worker(_H(), db, test_user.id, ready_app.id)
    db.refresh(ready_app)
    assert ready_app.status == "requires_intervention", (
        "a crashed worker left the application 'applying' — it can never run again"
    )
    assert "chromium exploded" in ready_app.intervention_message


@pytest.mark.real_reap_orphans
def test_a_restart_releases_applications_left_applying(db, test_user, ready_app, monkeypatch):
    from app.services import task_runner

    ready_app.status = "applying"
    db.commit()
    monkeypatch.setattr(task_runner, "SessionLocal", lambda: db)
    with patch.object(db, "close", lambda: None):
        task_runner.reap_orphans()
    db.refresh(ready_app)
    assert ready_app.status == "requires_intervention"
    assert "restart" in ready_app.intervention_message


# ── resume actually resumes ─────────────────────────────────────────────────

def test_resume_starts_a_new_run_with_the_answer(
    client, auth_headers, db, ready_app, launched
):
    """AA-RESUME-1: the answer used to be written to a column nothing read."""
    ready_app.status = "requires_intervention"
    db.commit()
    res = client.post(
        f"/applications/{ready_app.id}/intervention",
        json={"action": "resume", "intervention_data": "482913"},
        headers=auth_headers,
    )
    assert res.status_code == 200, res.text
    assert res.json()["task_id"]
    assert len(launched) == 1, "resume did not restart anything"
    db.refresh(ready_app)
    assert ready_app.auto_apply_intervention_data == "482913"
    assert ready_app.status == "applying"


def test_resume_is_not_a_side_door_around_the_grounding_gate(
    client, auth_headers, db, ready_app, launched
):
    """Resume relaunches a run, so it must refuse anything not actually paused
    — above all `needs_review` (§0.9)."""
    ready_app.status = "needs_review"
    db.commit()
    res = client.post(
        f"/applications/{ready_app.id}/intervention",
        json={"action": "resume", "intervention_data": ""},
        headers=auth_headers,
    )
    assert res.status_code == 409
    assert launched == []


def test_a_one_time_code_is_not_written_to_the_log(client, auth_headers, db, ready_app, launched):
    ready_app.status = "requires_intervention"
    db.commit()
    client.post(
        f"/applications/{ready_app.id}/intervention",
        json={"action": "resume", "intervention_data": "482913"},
        headers=auth_headers,
    )
    db.refresh(ready_app)
    assert "482913" not in (ready_app.auto_apply_log or "")


@pytest.mark.parametrize("answer,kind", [
    ("482913", "otp"), ("AB12-CD", "otp"), ("https://portal.example.com/verify?t=x", "link"),
])
def test_a_code_or_link_becomes_a_verification_action(answer, kind):
    from agents.apply_engine.orchestrator import _action_from_user_answer

    action = _action_from_user_answer(answer)
    assert action and action["type"] == kind


@pytest.mark.parametrize("answer", [None, "", "the traffic lights", "I already applied by email"])
def test_anything_else_is_ignored_rather_than_typed_into_the_portal(answer):
    """A CAPTCHA answer cannot be reused by a fresh browser, and a sentence
    typed into an OTP box would just fail verification."""
    from agents.apply_engine.orchestrator import _action_from_user_answer

    assert _action_from_user_answer(answer) is None


async def test_the_answer_is_handed_to_one_run_and_then_cleared(db, test_user, ready_app, monkeypatch):
    import agents.auto_apply_agent as agent_mod

    ready_app.auto_apply_intervention_data = "482913"
    db.commit()
    seen = {}

    def _session(ats, app_data, user_email, linkedin_cookies=None):
        seen["answer"] = app_data.get("user_intervention_answer")
        return {"success": False, "intervention": True, "message": "still stuck", "log": []}

    monkeypatch.setattr(agent_mod, "_run_playwright_in_thread", _session)
    await agent_mod.AutoApplyAgent(db).run_automation(ready_app.id)

    assert seen["answer"] == "482913", "the run never received the user's answer"
    db.refresh(ready_app)
    assert ready_app.auto_apply_intervention_data is None, (
        "the code survives to the next run, which would type a stale one-time code"
    )


# ── the test suite itself must not reach production ─────────────────────────

def test_tests_cannot_launch_a_real_background_task(request):
    """`launch()` opens the production `SessionLocal`. On 2026-11-26 a test's
    in-memory task id (1) was handed to a real worker, which overwrote
    production task #1 and ran `run_automation(1)` against the user's real
    application #1 — stopped only by its grounding gate."""
    import app.services.task_runner as task_runner

    task_runner.launch(999, lambda h, s: None)
    assert request.node.launched == [(999, request.node.launched[0][1])], (
        "the conftest seal on task_runner.launch is gone"
    )


def test_tests_cannot_drive_the_real_apply_browser():
    """Two liveness tests drove real Chromium sessions to linkedin.com on every
    full run — visible windows on the developer's desktop before MT-1."""
    import agents.auto_apply_agent as agent_mod

    with pytest.raises(AssertionError, match="reached the real auto-apply browser"):
        agent_mod._run_playwright_in_thread("linkedin", {}, "x@example.com")
