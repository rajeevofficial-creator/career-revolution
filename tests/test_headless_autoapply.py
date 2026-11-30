# -*- coding: utf-8 -*-
"""Guards for MT-1 — the auto-apply browser opened a window on the server.

`launch_persistent_context(..., headless=False)` was hardcoded. On a hosted
instance there is no desktop to open a Chromium window on, so this one argument
made a second user impossible — and even locally the instruction the agent
produced ("check the browser window") could not be followed, because the
context is torn down before the user is asked anything.

The browser is now headless and the user instead receives what the agent was
looking at: a screenshot plus the page's visible form fields, captured *before*
the context closes and served through an authenticated route.

Names describe the wrong behaviour, per CLAUDE.md §6.
"""

import json
import os

import re

import pytest

from app.config import settings


def _original_source(name: str) -> str:
    """Source of a top-level function in `agents/auto_apply_agent.py`, read from
    the file. `inspect.getsource` on the attribute would return the conftest
    stub that seals the real browser away from tests."""
    import agents.auto_apply_agent as agent_mod
    from pathlib import Path

    text = Path(agent_mod.__file__).read_text(encoding="utf-8")
    start = text.index(f"\ndef {name}(")
    nxt = re.search(r"\n(?:def |class |async def )", text[start + 1:])
    return text[start: start + 1 + nxt.start()] if nxt else text[start:]


# ── the launch itself ───────────────────────────────────────────────────────

def test_the_apply_browser_does_not_open_a_window_on_the_server():
    """`headless=False` was hardcoded. It must now come from configuration,
    and the default must be headless."""
    import inspect

    import agents.auto_apply_agent as agent_mod

    src = _original_source("_run_playwright_in_thread")
    assert "headless=False" not in src, (
        "the apply browser is hardcoded headed again — that opens a Chromium "
        "window on the server's desktop and blocks multi-user"
    )
    assert "headless=headless" in src, "the launch no longer reads the setting"


def test_headless_is_the_default():
    assert settings.auto_apply_headless is True


@pytest.mark.parametrize("value,expected", [
    ("false", False), ("False", False), ("0", False), ("no", False), ("off", False),
    ("true", True), ("1", True), ("", True), ("anything", True),
])
def test_the_debug_escape_hatch_reads_the_env_var(monkeypatch, value, expected):
    """A developer may watch a run locally. The *default* must stay headless,
    so a missing or misspelt value never silently opens a window on a server."""
    # A throwaway Settings(), never `importlib.reload(app.config)`: a reload
    # replaces the module's `settings` object, every module that already
    # imported the old one keeps it, and later tests then patch one object
    # while the code reads another. That made a screenshot test order-dependent.
    from app.config import Settings

    monkeypatch.setenv("AUTO_APPLY_HEADLESS", value)
    assert Settings().auto_apply_headless is expected


def test_bring_to_front_is_not_called_when_headless():
    """`page.bring_to_front()` on a headless context is meaningless, and its
    presence is a sign the headed assumption survived somewhere."""
    import inspect

    import agents.auto_apply_agent as agent_mod

    src = _original_source("_run_playwright_in_thread")
    i = src.find("bring_to_front")
    assert i != -1, "the call vanished entirely — the headed debug mode needs it"
    assert "if not headless:" in src[max(0, i - 300):i], (
        "bring_to_front is called unconditionally"
    )


# ── the evidence capture ────────────────────────────────────────────────────

class _FakePage:
    """The smallest thing that behaves like a Playwright page for this test."""

    def __init__(self, url="https://portal.example.com/apply/step2",
                 title="Step 2 of 4", fields=None, fail=None):
        self.url = url
        self._title = title
        self._fields = fields if fields is not None else [
            {"label": "Why do you want this role?", "type": "textarea",
             "required": True, "filled": False},
        ]
        self._fail = fail or set()
        self.screenshot_calls = []

    async def title(self):
        if "title" in self._fail:
            raise RuntimeError("detached")
        return self._title

    async def evaluate(self, _script):
        if "fields" in self._fail:
            raise RuntimeError("execution context destroyed")
        return self._fields

    async def screenshot(self, path=None, full_page=False):
        if "screenshot" in self._fail:
            raise RuntimeError("target closed")
        self.screenshot_calls.append((path, full_page))
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "wb") as f:
            f.write(b"\x89PNG\r\n\x1a\n" + b"fake")


@pytest.fixture
def app_data(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    return {"application_id": 42, "user_id": 7,
            "url": "https://portal.example.com/apply/step2"}


async def test_evidence_records_the_page_the_agent_stopped_on(app_data):
    from agents.auto_apply_agent import _capture_intervention_evidence

    page = _FakePage()
    ev = await _capture_intervention_evidence(page, app_data, "user@example.com")

    assert ev["url"] == "https://portal.example.com/apply/step2"
    assert ev["title"] == "Step 2 of 4"
    assert ev["fields"][0]["label"] == "Why do you want this role?"
    assert ev["screenshot_path"], "no screenshot was recorded"
    assert os.path.exists(ev["screenshot_path"])


async def test_the_screenshot_lands_under_the_users_own_directory(app_data):
    """It is a picture of a page the user was signing into, so it is private
    and must sit where the authenticated file routes can reach it (§0.11)."""
    from agents.auto_apply_agent import _capture_intervention_evidence

    ev = await _capture_intervention_evidence(_FakePage(), app_data, "user@example.com")
    root = os.path.abspath(settings.upload_base_path)
    shot = os.path.abspath(ev["screenshot_path"])
    assert os.path.commonpath([shot, root]) == root, "the screenshot is outside the upload root"
    parts = os.path.relpath(shot, root).replace("\\", "/").split("/")
    assert parts[0] == "7", "the screenshot is not scoped to the owning user"
    assert parts[1] == "applications" and parts[2] == "42"


async def test_the_screenshot_is_full_page(app_data):
    """A closure banner or a validation error below the fold is exactly what
    the user needs to see, and a viewport shot would crop it."""
    from agents.auto_apply_agent import _capture_intervention_evidence

    page = _FakePage()
    await _capture_intervention_evidence(page, app_data, "user@example.com")
    assert page.screenshot_calls[0][1] is True


@pytest.mark.parametrize("failing", ["screenshot", "fields", "title"])
async def test_a_capture_failure_never_breaks_the_intervention(app_data, failing):
    """A diagnostic must never break what it describes (§0.8).

    If the page has navigated away or the target is closed, we lose the
    evidence — not the user's ability to answer.
    """
    from agents.auto_apply_agent import _capture_intervention_evidence

    ev = await _capture_intervention_evidence(
        _FakePage(fail={failing}), app_data, "user@example.com"
    )
    assert isinstance(ev, dict)
    # Whatever did not fail is still reported.
    assert ev or failing == "screenshot"


async def test_the_field_list_is_bounded(app_data):
    """A long portal form has dozens of inputs; the point is to show what the
    agent saw, not to mirror the page into the modal."""
    from agents.auto_apply_agent import (_MAX_REPORTED_FIELDS,
                                         _capture_intervention_evidence)

    many = [{"label": f"Field {i}", "type": "text", "required": False, "filled": False}
            for i in range(200)]
    ev = await _capture_intervention_evidence(
        _FakePage(fields=many), app_data, "user@example.com"
    )
    assert len(ev["fields"]) == _MAX_REPORTED_FIELDS


# ── serving it back ─────────────────────────────────────────────────────────

@pytest.fixture
def stuck_application(db, test_user, tmp_path):
    from app.models.database import JobApplication

    shot_dir = os.path.join(settings.upload_base_path, str(test_user.id), "applications", "99")
    os.makedirs(shot_dir, exist_ok=True)
    shot = os.path.join(shot_dir, "intervention_20261126_120000.png")
    with open(shot, "wb") as f:
        f.write(b"\x89PNG\r\n\x1a\n" + b"fake")

    row = JobApplication(
        user_id=test_user.id,
        status="requires_intervention",
        intervention_message="CAPTCHA detected — human intervention required.",
        intervention_screenshot_path=shot,
        intervention_context=json.dumps({
            "url": "https://portal.example.com/apply/step2",
            "title": "Step 2 of 4",
            "fields": [{"label": "Notice period", "type": "text",
                        "required": True, "filled": False}],
        }),
    )
    db.add(row)
    db.commit()
    yield row
    try:
        os.remove(shot)
    except OSError:
        pass


def test_the_status_endpoint_reports_what_the_agent_saw(
    client, auth_headers, stuck_application
):
    res = client.get(f"/applications/{stuck_application.id}/status", headers=auth_headers)
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["has_screenshot"] is True
    assert body["page_url"] == "https://portal.example.com/apply/step2"
    assert body["page_title"] == "Step 2 of 4"
    assert body["page_fields"][0]["label"] == "Notice period"


def test_the_status_endpoint_never_leaks_the_path_on_disk(
    client, auth_headers, stuck_application
):
    """The client gets `has_screenshot`, not a path. A path in the response is
    a path a client will eventually try to fetch directly (SEC-1)."""
    res = client.get(f"/applications/{stuck_application.id}/status", headers=auth_headers)
    assert "uploads" not in res.text
    assert "intervention_screenshot_path" not in res.text


def test_the_screenshot_is_not_readable_without_a_token(db, stuck_application):
    from starlette.testclient import TestClient

    import app.main as main_module

    def override_get_db():
        yield db

    main_module.app.dependency_overrides[main_module.get_db] = override_get_db
    try:
        with TestClient(main_module.app, raise_server_exceptions=False) as c:
            res = c.get(f"/applications/{stuck_application.id}/intervention/screenshot")
        assert res.status_code in (401, 403), res.status_code
    finally:
        main_module.app.dependency_overrides.clear()


def test_the_screenshot_is_served_to_its_owner(client, auth_headers, stuck_application):
    res = client.get(
        f"/applications/{stuck_application.id}/intervention/screenshot",
        headers=auth_headers,
    )
    assert res.status_code == 200, res.text
    assert res.headers["content-type"] == "image/png"
    assert res.headers["x-content-type-options"] == "nosniff"
    assert res.content.startswith(b"\x89PNG")


def test_another_users_screenshot_is_not_readable(client, auth_headers, db):
    from app.models.database import JobApplication, User
    from app.services.auth import get_password_hash

    other = User(email="nosy@example.com",
                 password_hash=get_password_hash("x"), full_name="Nosy")
    db.add(other)
    db.commit()
    row = JobApplication(
        user_id=other.id, status="requires_intervention",
        intervention_screenshot_path=os.path.join(
            "uploads", str(other.id), "applications", "1", "intervention.png"),
    )
    db.add(row)
    db.commit()
    res = client.get(
        f"/applications/{row.id}/intervention/screenshot", headers=auth_headers
    )
    assert res.status_code == 404


def test_no_screenshot_says_so_rather_than_failing_blankly(
    client, auth_headers, db, test_user
):
    """§0.2 rule 7 — an empty state diagnoses itself."""
    from app.models.database import JobApplication

    row = JobApplication(user_id=test_user.id, status="requires_intervention")
    db.add(row)
    db.commit()
    res = client.get(
        f"/applications/{row.id}/intervention/screenshot", headers=auth_headers
    )
    assert res.status_code == 404
    assert "screenshot" in res.json()["detail"].lower()


# ── the modal is actually opened ────────────────────────────────────────────

def test_the_intervention_modal_is_wired_to_something():
    """`showInterventionModal` was defined, exported — and called by nothing.

    The user got a toast and no way to answer, while CLAUDE.md §2 described a
    prompt modal that resumes the automation. With the browser headless there
    is no window to fall back on, so this is the only channel there is.
    """
    with open("simple_frontend/app.js", encoding="utf-8") as f:
        js = f.read()
    # Name the two call sites rather than counting occurrences: a count also
    # rises when someone adds a second definition, which would pass while the
    # modal still never opened.
    # Since APP-1 the apply request returns as soon as the run is queued, so
    # the status poller is the only path that can open the modal — and the
    # apply handler must start that poller.
    assert "showInterventionModal(appId, data.intervention_message, data.log)" in js, (
        "the status poller does not open the intervention modal"
    )
    run = js[js.index("async function runAutoApply("):]
    run = run[: run.index("\n}\n")]
    assert "_startInterventionPoll(appId)" in run, (
        "runAutoApply no longer starts the poller, so nothing will ever open the modal"
    )
    assert "_renderInterventionPage(appId)" in js, (
        "the modal no longer loads the screenshot of the page the agent stopped on"
    )


def test_the_capture_is_actually_called_on_the_intervention_path():
    """Found by mutation: disabling the call site left the whole suite green.

    `_capture_intervention_evidence` was covered directly and nothing asserted
    that the browser session invokes it — so the helper could work perfectly
    while the user still saw an intervention with no screenshot. The capture
    must happen inside the session, before `context.close()`, because
    afterwards there is no page left to photograph.
    """
    import inspect

    import agents.auto_apply_agent as agent_mod

    src = _original_source("_run_playwright_in_thread")
    assert "_attach_evidence(" in src, (
        "the browser session never captures intervention evidence — the modal "
        "will show an intervention with nothing to look at"
    )
    # Both intervention exits must go through it: the orchestrator's result,
    # and the LinkedIn session failure that returns before the orchestrator.
    assert src.count("_attach_evidence(") == 2, (
        f"found {src.count('_attach_evidence(')} call sites; both the "
        f"orchestrator result and the LinkedIn early return need one"
    )
    # And it must sit before the teardown, not in the `finally`.
    assert src.index("_attach_evidence(") < src.index("context.close()")


def test_evidence_reaches_the_database_on_an_intervention():
    """The capture is useless if `run_automation` drops it on the floor."""
    import inspect

    import agents.auto_apply_agent as agent_mod

    src = inspect.getsource(agent_mod.AutoApplyAgent.run_automation)
    assert 'result.get("evidence")' in src
    assert "application.intervention_screenshot_path" in src
    assert "application.intervention_context" in src


def test_the_previous_runs_evidence_is_cleared_before_a_new_run():
    """A stale screenshot is worse than none, because it is believed."""
    import inspect

    import agents.auto_apply_agent as agent_mod

    src = inspect.getsource(agent_mod.AutoApplyAgent.run_automation)
    clear = src.find("application.intervention_screenshot_path = None")
    launch = src.find("run_in_executor")
    assert clear != -1, "a new run keeps the last run's screenshot"
    assert clear < launch, "the clear happens after the browser has already run"


async def test_an_intervention_result_gets_evidence_attached(app_data):
    """The branch that decides whether to capture, tested on its own.

    Lives in `_attach_evidence` precisely so this test can exist: with the
    decision inline in the browser session, a mutation that disabled it left
    the suite green.
    """
    from agents.auto_apply_agent import _attach_evidence

    page = _FakePage()
    result = await _attach_evidence(
        page, app_data, "user@example.com",
        {"success": False, "intervention": True, "message": "CAPTCHA", "log": []},
    )
    assert result["evidence"]["screenshot_path"]
    assert result["evidence"]["url"] == "https://portal.example.com/apply/step2"


async def test_a_successful_application_is_not_screenshotted(app_data):
    """A success is not a diagnosis, and a full-page render on every
    application is a cost with no reader."""
    from agents.auto_apply_agent import _attach_evidence

    page = _FakePage()
    result = await _attach_evidence(
        page, app_data, "user@example.com",
        {"success": True, "intervention": False, "message": "Applied.", "log": []},
    )
    assert "evidence" not in result
    assert page.screenshot_calls == []


async def test_the_evidence_is_persisted_to_the_application_row(db, test_user, monkeypatch, tmp_path):
    """End to end through `run_automation`, with Playwright stubbed out.

    This is the test that catches the evidence being captured and then dropped
    on the floor — which a source-level assertion could not, because the same
    attribute name also appears on the line that *clears* it.
    """
    import agents.auto_apply_agent as agent_mod
    from app.models.database import JobApplication

    row = JobApplication(
        user_id=test_user.id,
        status="prepared",
        application_url="https://portal.example.com/apply",
        tailored_cv="# CV",
        cover_letter="Dear Hiring Manager,",
    )
    db.add(row)
    db.commit()

    shot = str(tmp_path / "shot.png")
    with open(shot, "wb") as f:
        f.write(b"\x89PNG\r\n\x1a\n")

    def _fake_session(ats, app_data, user_email, linkedin_cookies=None):
        assert app_data["application_id"] == row.id, "the capture has no application to file under"
        assert app_data["user_id"] == test_user.id, "the capture has no owner to file under"
        return {
            "success": False,
            "intervention": True,
            "message": "CAPTCHA detected.",
            "log": ["Navigated to the portal."],
            "evidence": {
                "screenshot_path": shot,
                "url": "https://portal.example.com/apply/step2",
                "title": "Step 2 of 4",
                "fields": [{"label": "Notice period", "type": "text",
                            "required": True, "filled": False}],
            },
        }

    monkeypatch.setattr(agent_mod, "_run_playwright_in_thread", _fake_session)

    agent = agent_mod.AutoApplyAgent(db)
    result = await agent.run_automation(row.id)

    assert result["status"] == "intervention", result
    db.refresh(row)
    assert row.status == "requires_intervention"
    assert row.intervention_screenshot_path == shot, (
        "the screenshot was captured and then not stored — the modal has "
        "nothing to show"
    )
    context = json.loads(row.intervention_context)
    assert context["url"] == "https://portal.example.com/apply/step2"
    assert context["fields"][0]["label"] == "Notice period"
    assert "screenshot_path" not in context, (
        "the on-disk path leaked into the context blob the client reads"
    )
