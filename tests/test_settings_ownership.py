"""
Auto-apply settings: one owner per fact, no secrets sent back, no one's data as
a default.

Production symptoms (2026-12-01, reported by the user):
  * Gender and salutation "did not save": the questionnaire kept its own empty
    copy while the profile (which the agent reads) held Male / Mr.
  * A corrected LinkedIn password was written straight into the session row, so
    the "password rejected" state stayed and the new password was never tried.
  * GET /auto-apply/settings returned both stored passwords decrypted, and the
    page pre-filled them into the form.
  * Defaults gave every user Swiss work authorisation, "Permit C", a two-month
    notice period and one user's salary range.
"""

import pathlib

import pytest

from app.models.database import AutoApplyCredential, LinkedInSession, UserProfile
from app.services.portal_defaults import DEFAULT_PORTAL_QUESTIONNAIRE, PERSONAL_KEYS
from app.utils.security import encrypt_value

ROOT = pathlib.Path(__file__).parent.parent


@pytest.fixture
def no_background_fetch(monkeypatch):
    import app.main as main
    calls = []

    async def _fake(user_id):
        calls.append(user_id)
    monkeypatch.setattr(main, "_fetch_linkedin_after_credentials_change", _fake)
    return calls


def _profile(db, user):
    p = db.query(UserProfile).filter_by(user_id=user.id).first()
    if p is None:
        p = UserProfile(user_id=user.id); db.add(p); db.commit()
    return p


def test_stored_passwords_never_leave_the_server(client, auth_headers, db, test_user):
    db.add(AutoApplyCredential(user_id=test_user.id, linkedin_username="a@example.com",
                               linkedin_password_enc=encrypt_value("s3cret-li"),
                               email_password_enc=encrypt_value("s3cret-mail")))
    db.commit()
    r = client.get("/auto-apply/settings", headers=auth_headers)
    assert r.status_code == 200
    body = r.text
    assert "s3cret-li" not in body and "s3cret-mail" not in body
    j = r.json()
    assert j["linkedin_password_set"] is True and "linkedin_password" not in j and "email_password" not in j


def test_gender_and_salutation_are_saved_to_the_profile(client, auth_headers, db, test_user, no_background_fetch):
    prof = _profile(db, test_user)
    r = client.post("/auto-apply/settings", headers=auth_headers,
                    json={"portal_defaults": {"gender": "Female", "salutation": "Ms", "referral_source": "LinkedIn"}})
    assert r.status_code == 200, r.text
    db.refresh(prof)
    assert (prof.gender, prof.salutation) == ("Female", "Ms")
    assert r.json()["portal_defaults"]["gender"] == "Female"
    creds = db.query(AutoApplyCredential).filter_by(user_id=test_user.id).first()
    assert '"gender"' not in (creds.other_credentials_enc or ""), "a second copy of gender was stored"


def test_the_form_shows_the_profiles_gender(client, auth_headers, db, test_user):
    prof = _profile(db, test_user)
    prof.gender, prof.salutation = "Male", "Mr"; db.commit()
    j = client.get("/auto-apply/settings", headers=auth_headers).json()
    assert (j["portal_defaults"]["gender"], j["portal_defaults"]["salutation"]) == ("Male", "Mr")


def test_a_corrected_linkedin_password_lifts_the_rejected_pause(client, auth_headers, db, test_user, no_background_fetch):
    from app.services.linkedin_browser import credentials_rejected
    db.add(LinkedInSession(user_id=test_user.id, linkedin_email_enc=encrypt_value("a@example.com"),
                           linkedin_pw_enc=encrypt_value("old-pw"), session_state="login_failed",
                           session_message="LinkedIn rejected the stored e-mail or password."))
    db.commit()
    r = client.post("/auto-apply/settings", headers=auth_headers,
                    json={"linkedin_username": "a@example.com", "linkedin_password": "new-pw"})
    assert r.status_code == 200, r.text
    row = db.query(LinkedInSession).filter_by(user_id=test_user.id).first()
    db.refresh(row)
    assert row.session_state == "checking", "a corrected password must be checked straight away"
    assert not credentials_rejected(row.session_message or "")
    assert no_background_fetch == [test_user.id], "the new password was not tried"


def test_no_personal_fact_is_a_default():
    for k in PERSONAL_KEYS:
        assert DEFAULT_PORTAL_QUESTIONNAIRE[k] == "", k
    for path in ("app/main.py", "agents/auto_apply_agent.py", "simple_frontend/index.html", "simple_frontend/app.js"):
        src = (ROOT / path).read_text(encoding="utf-8")
        for leaked in ("200,000 - 250,000", "Permit C (Settled", "Yes (Permit C)", "2 months (can be mutually decided)"):
            assert leaked not in src, f"{leaked!r} hardcoded in {path}"


def test_resaving_the_rejected_password_says_so(client, auth_headers, db, test_user, no_background_fetch):
    """2026-12-01: the page said 'LinkedIn will sign in with the new password'
    although the password saved was the one LinkedIn had rejected — nothing was
    retried and the user was told otherwise."""
    db.add(LinkedInSession(user_id=test_user.id, linkedin_email_enc=encrypt_value("a@example.com"),
                           linkedin_pw_enc=encrypt_value("same-pw"), session_state="login_failed",
                           session_message="LinkedIn rejected the stored e-mail or password."))
    db.commit()
    r = client.post("/auto-apply/settings", headers=auth_headers,
                    json={"linkedin_username": "a@example.com", "linkedin_password": "same-pw"})
    assert r.json()["linkedin_status"] == "unchanged_rejected"
    assert no_background_fetch == []
    r = client.post("/auto-apply/settings", headers=auth_headers,
                    json={"linkedin_username": "a@example.com", "linkedin_password": "other-pw"})
    assert r.json()["linkedin_status"] == "changed"


def test_the_owner_can_reveal_a_saved_password_on_request(client, auth_headers, db, test_user):
    """The owner keeps their passwords here and asked to see them (2026-12-01).
    Served on an explicit request only, never cached, never in the page payload."""
    db.add(AutoApplyCredential(user_id=test_user.id, email_password_enc=encrypt_value("mail-pw")))
    db.add(LinkedInSession(user_id=test_user.id, linkedin_pw_enc=encrypt_value("li-pw")))
    db.commit()
    assert client.get("/auto-apply/settings/password/linkedin", headers=auth_headers).status_code == 403,         "a password was shown without consent"
    assert client.post("/auto-apply/settings/password-reveal-consent", headers=auth_headers,
                       json={"consent": True}).json()["consent"] is True
    r = client.get("/auto-apply/settings/password/linkedin", headers=auth_headers)
    assert r.status_code == 200 and r.json()["password"] == "li-pw"
    assert "no-store" in r.headers.get("cache-control", "")
    assert client.get("/auto-apply/settings/password/email", headers=auth_headers).json()["password"] == "mail-pw"
    assert client.get("/auto-apply/settings/password/other", headers=auth_headers).status_code == 404
    # The test client overrides authentication for every request, so assert the
    # route itself requires the authenticated user.
    import app.main as main
    route = next(r for r in main.app.routes if getattr(r, "path", "") == "/auto-apply/settings/password/{which}")
    assert any(d.call is main.get_current_user for d in route.dependant.dependencies)
    assert "li-pw" not in client.get("/auto-apply/settings", headers=auth_headers).text


def test_verify_login_returns_at_once_and_marks_checking(client, auth_headers, db, test_user, no_background_fetch):
    """Nobody should watch a banner for minutes to learn whether a password works."""
    db.add(LinkedInSession(user_id=test_user.id, linkedin_email_enc=encrypt_value("a@example.com"),
                           linkedin_pw_enc=encrypt_value("pw"), session_state="login_failed"))
    db.commit()
    r = client.post("/linkedin/verify-login", headers=auth_headers)
    assert r.status_code == 202, r.text
    row = db.query(LinkedInSession).filter_by(user_id=test_user.id).first(); db.refresh(row)
    assert row.session_state == "checking"
    assert no_background_fetch == [test_user.id]
    assert client.post("/linkedin/verify-login", headers=auth_headers).json().get("already_running") is True


def test_an_abandoned_check_does_not_block_the_next(client, auth_headers, db, test_user, no_background_fetch):
    from datetime import datetime, timedelta
    db.add(LinkedInSession(user_id=test_user.id, linkedin_email_enc=encrypt_value("a@example.com"),
                           linkedin_pw_enc=encrypt_value("pw"), session_state="checking",
                           session_checked_at=datetime.utcnow() - timedelta(minutes=10)))
    db.commit()
    assert client.post("/linkedin/verify-login", headers=auth_headers).json().get("already_running") is None


def test_withdrawn_consent_hides_passwords_again(client, auth_headers, db, test_user):
    db.add(AutoApplyCredential(user_id=test_user.id, email_password_enc=encrypt_value("mail-pw"))); db.commit()
    client.post("/auto-apply/settings/password-reveal-consent", headers=auth_headers, json={"consent": True})
    assert client.get("/auto-apply/settings/password/email", headers=auth_headers).status_code == 200
    client.post("/auto-apply/settings/password-reveal-consent", headers=auth_headers, json={"consent": False})
    assert client.get("/auto-apply/settings/password/email", headers=auth_headers).status_code == 403


def test_portal_account_passwords_are_encrypted_at_rest_and_shown_only_with_consent(client, auth_headers, db, test_user):
    """2026-12-01: auto_apply_accounts.password was plaintext on disk."""
    import sqlite3
    from sqlalchemy import text
    from app.models.database import AutoApplyAccount
    acct = AutoApplyAccount(user_id=test_user.id, platform_name="Workday (Acme)", username="u@example.com",
                            password="Portal-Pw-9!")
    db.add(acct); db.commit()
    raw = db.execute(text("select password from auto_apply_accounts where id=:i"), {"i": acct.id}).scalar()
    assert raw != "Portal-Pw-9!" and raw.startswith("gAAAAA"), "stored in plaintext"
    db.expire_all()
    assert db.get(AutoApplyAccount, acct.id).password == "Portal-Pw-9!", "readers must still see plaintext"
    rows = client.get("/auto-apply/accounts", headers=auth_headers).json()
    mine = next(r for r in rows if r["id"] == acct.id)
    assert mine["password"] is None and mine["password_set"] is True
    client.post("/auto-apply/settings/password-reveal-consent", headers=auth_headers, json={"consent": True})
    mine = next(r for r in client.get("/auto-apply/accounts", headers=auth_headers).json() if r["id"] == acct.id)
    assert mine["password"] == "Portal-Pw-9!"


def test_a_new_email_password_is_verified_when_saved(client, auth_headers, db, test_user, monkeypatch, no_background_fetch):
    """A stored password must be known to work the moment it is stored."""
    from app.models.database import SystemIssue
    import app.services.email_verification as ev

    class _Svc:
        def __init__(self, u, p): self.p = p
        def test_connection(self):
            return {"ok": self.p == "good", "message": "Login OK" if self.p == "good" else "AUTHENTICATIONFAILED"}
    monkeypatch.setattr(ev, "EmailVerificationService", _Svc)
    r = client.post("/auto-apply/settings", headers=auth_headers, json={"email_username": "a@example.com", "email_password": "bad"})
    assert r.json()["email_status"]["ok"] is False
    assert db.query(SystemIssue).filter_by(code="email_login", is_active=True).first() is not None
    r = client.post("/auto-apply/settings", headers=auth_headers, json={"email_username": "a@example.com", "email_password": "good"})
    assert r.json()["email_status"]["ok"] is True
    issue = db.query(SystemIssue).filter_by(code="email_login").first(); db.refresh(issue)
    assert not issue.is_active
