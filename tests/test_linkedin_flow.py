"""
LinkedIn keeps flowing, and says so when it stops.

Production symptoms (found 2026-12-01):
  * LinkedIn ran only when a button was clicked; the last fetch was 13 Nov and
    the one before that in August. Nothing schedules it and nothing warned.
  * Every settings save set is_valid=False while session_state still read
    "authenticated" — the UI said connected, the next fetch had to sign in again.
  * A failed sign-in ("Unexpected page: /login/") raised no banner, although
    CLAUDE.md lists "LinkedIn session invalid" as a banner condition.
  * Login evidence was written to the git-tracked scratch/ folder.
"""

import pathlib
from datetime import datetime, timedelta
from types import SimpleNamespace as NS

from app.services.linkedin_browser import (LINKEDIN_STALE_AFTER_DAYS, LinkedInBrowserService,
                                           scheduled_fetch_verdict)

NOW = datetime(2026, 12, 1, 9, 0)


def _row(**kw):
    base = dict(cookies_enc="x", linkedin_email_enc="e", linkedin_pw_enc="p", last_fetch_at=None,
                session_state="authenticated", session_checked_at=None, session_message="")
    base.update(kw)
    return NS(**base)


def test_a_session_never_fetched_is_due_and_stale():
    assert scheduled_fetch_verdict(_row(), NOW) == (True, True)


def test_a_fetch_18_days_old_is_due_and_stale():
    assert scheduled_fetch_verdict(_row(last_fetch_at=NOW - timedelta(days=18)), NOW) == (True, True)


def test_a_fresh_fetch_is_neither():
    assert scheduled_fetch_verdict(_row(last_fetch_at=NOW - timedelta(hours=3)), NOW) == (False, False)


def test_a_failed_login_is_not_retried_within_a_day():
    """Repeated failed sign-ins are how an account gets locked."""
    r = _row(last_fetch_at=NOW - timedelta(days=18), session_state="login_failed",
             session_checked_at=NOW - timedelta(hours=2))
    due, stale = scheduled_fetch_verdict(r, NOW)
    assert not due and stale


def test_no_credentials_and_no_cookies_means_nothing_to_do():
    assert scheduled_fetch_verdict(_row(cookies_enc=None, linkedin_pw_enc=None), NOW) == (False, False)


def test_a_failed_session_is_on_the_banner_and_recovery_clears_it(db, test_user):
    from app.models.database import LinkedInSession, SystemIssue
    db.add(LinkedInSession(user_id=test_user.id, session_state="authenticated", is_valid=True)); db.commit()
    svc = LinkedInBrowserService()
    svc._record_session_state(db, test_user.id, "login_failed", "Login failed: Unexpected page")
    issue = db.query(SystemIssue).filter_by(code="linkedin_session").first()
    assert issue is not None and issue.is_active
    svc._record_session_state(db, test_user.id, "authenticated", "ok")
    db.refresh(issue)
    assert not issue.is_active


def test_saving_unchanged_credentials_keeps_the_session(db, test_user):
    from app.models.database import LinkedInSession
    from app.utils.security import encrypt_value
    db.add(LinkedInSession(user_id=test_user.id, linkedin_email_enc=encrypt_value("a@example.com"),
                           linkedin_pw_enc=encrypt_value("pw-1"), is_valid=True, session_state="authenticated"))
    db.commit()
    svc = LinkedInBrowserService()
    svc.save_credentials(db, test_user.id, "a@example.com", "pw-1")
    row = db.query(LinkedInSession).filter_by(user_id=test_user.id).first()
    assert row.is_valid and row.session_state == "authenticated"
    svc.save_credentials(db, test_user.id, "a@example.com", "pw-2")
    db.refresh(row)
    assert not row.is_valid and row.session_state == "credentials_changed"


def test_login_evidence_never_goes_to_the_tracked_scratch_folder():
    src = pathlib.Path(__file__).parent.parent.joinpath("app", "services", "linkedin_browser.py").read_text(encoding="utf-8")
    assert 'path="scratch/' not in src


def test_the_daily_loop_is_started():
    src = pathlib.Path(__file__).parent.parent.joinpath("app", "main.py").read_text(encoding="utf-8")
    assert "loop.create_task(_linkedin_daily_fetch_loop())" in src
    assert LINKEDIN_STALE_AFTER_DAYS <= 7


def test_rejected_credentials_are_never_retried_until_they_change():
    """2026-12-01: LinkedIn said 'Falsche E-Mail-Adresse oder falsches Passwort'.
    Retrying a rejected password is how an account gets locked."""
    from app.services.linkedin_browser import credentials_rejected
    msg = "Login failed: Unexpected page — page said: Falsche E-Mail-Adresse oder falsches Passwort."
    assert credentials_rejected(msg)
    r = _row(last_fetch_at=NOW - timedelta(days=18), session_state="login_failed",
             session_checked_at=NOW - timedelta(days=5), session_message=msg)
    assert scheduled_fetch_verdict(r, NOW) == (False, True)
    r.session_state, r.session_message = "credentials_changed", "New LinkedIn credentials saved"
    assert scheduled_fetch_verdict(r, NOW)[0] is True


def test_a_redirect_through_login_submit_is_not_a_failure():
    """2026-12-01: the new password worked — LinkedIn showed the feed — but the
    check read the page mid-redirect, crashed, and reported a failure."""
    from app.services.linkedin_browser import _is_signed_in_url
    assert _is_signed_in_url("https://www.linkedin.com/feed/")
    assert _is_signed_in_url("https://www.linkedin.com/feed/?trk=guest_homepage")
    assert not _is_signed_in_url("https://www.linkedin.com/checkpoint/lg/login-submit")
    assert not _is_signed_in_url("https://www.linkedin.com/login/")


async def test_verify_login_records_a_rejected_password(db, test_user, monkeypatch):
    from app.models.database import LinkedInSession
    from app.services.linkedin_browser import credentials_rejected
    db.add(LinkedInSession(user_id=test_user.id, session_state="credentials_changed")); db.commit()
    svc = LinkedInBrowserService()

    async def _fake_login(db_, uid):
        return False, "LinkedIn rejected the stored e-mail or password."
    monkeypatch.setattr(svc, "login", _fake_login)
    ok, msg = await svc.verify_login(db, test_user.id)
    row = db.query(LinkedInSession).filter_by(user_id=test_user.id).first()
    assert not ok and row.session_state == "login_failed" and credentials_rejected(row.session_message)


def test_linkedin_browser_work_never_runs_on_the_server_loop():
    """2026-12-01: a LinkedIn sign-in on the server's event loop froze the whole
    app — the status poll timed out after 30 s. Every browser call goes through
    run_linkedin_isolated (own loop, own thread, own DB session)."""
    import re
    src = (pathlib.Path(__file__).parent.parent / "app" / "main.py").read_text(encoding="utf-8")
    direct = re.findall(r"await _li_browser\.(fetch_jobs|verify_login|login)\(", src)
    assert not direct, f"LinkedIn browser work awaited on the server loop: {direct}"


async def test_the_isolated_runner_uses_its_own_loop_and_session():
    import asyncio
    from app.services.linkedin_browser import run_linkedin_isolated
    outer = asyncio.get_running_loop()

    async def work(db):
        return asyncio.get_running_loop() is not outer, db is not None
    assert await run_linkedin_isolated(work) == (True, True)


def test_the_session_cookie_is_the_evidence_of_a_sign_in():
    """LinkedIn rendered the feed while the URL still read /login/."""
    import asyncio
    from app.services.linkedin_browser import _has_session_cookie

    class Ctx:
        def __init__(self, cookies): self._c = cookies
        async def cookies(self, *a): return self._c
    assert asyncio.run(_has_session_cookie(Ctx([{"name": "li_at", "value": "x"}])))
    assert not asyncio.run(_has_session_cookie(Ctx([{"name": "bcookie", "value": "x"}])))
