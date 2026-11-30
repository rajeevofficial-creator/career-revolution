"""
The Dashboard's per-account "Auto-Apply Mode" is derived from evidence.

Production symptom (2026-11-30): the badge was guessed in the browser from words
in the account's notes and URL. Swiss Re and EY showed "Assisted (Human Review)"
while their applications had been submitted automatically and confirmed by the
employers' e-mails; Julius Baer showed "Full Auto-Apply" because its note said
"Ready for Run Auto".
"""

from datetime import datetime, timedelta
from types import SimpleNamespace as NS

from app.services.portal_account_mode import account_mode, applications_for_account

T0 = datetime(2026, 11, 30, 9, 0)


def _acct(**kw):
    base = dict(id=1, platform_name="Swiss Re Careers Switzerland (career2.successfactors.eu)",
                ats_platform="successfactors", ats_tenant="SwissRe", notes="", application_id=None)
    base.update(kw)
    return NS(**base)


def _app(id, status, msg="", company="Swiss Re Careers Switzerland", url="https://careers.swissre.com/job/x", notes=""):
    return NS(id=id, status=status, intervention_message=msg, notes=notes, job_opportunity_id=id, application_url=url), \
        NS(id=id, company=company, application_url=url)


def _ev(event, outcome, minutes=0):
    return NS(event=event, outcome=outcome, created_at=T0 + timedelta(minutes=minutes), platform="successfactors", tenant="SwissRe")


def test_a_submitted_and_email_confirmed_application_is_full_auto_whatever_the_notes_say():
    a, _ = _app(8, "applied", "Confirmed by email: Thank you for your application — from Swiss Re MyHR System on 30 Nov")
    m = account_mode(_acct(notes="Auto-created for Senior Risk Manager"), [a], [])
    assert m["mode"] == "full_auto", m


def test_a_note_saying_full_does_not_make_an_account_full_auto():
    m = account_mode(_acct(notes="auto_apply:full | Live Apply form verified — Ready for Run Auto"), [], [])
    assert m["mode"] == "not_proven", m


def test_submitted_without_an_employer_email_is_reported_as_unconfirmed():
    a, _ = _app(11, "applied")
    assert account_mode(_acct(), [a], [])["mode"] == "auto_unconfirmed"


def test_a_rejection_email_still_proves_the_submission():
    a, _ = _app(4, "rejected", "Rejected by email: Your application for the position IT Team Lead")
    assert account_mode(_acct(), [a], [])["mode"] == "full_auto"


def test_a_credential_failure_after_the_last_good_sign_in_is_a_login_problem():
    a, _ = _app(8, "applied", "Confirmed by email: x")
    m = account_mode(_acct(), [a], [_ev("sign_in", "ok", 0), _ev("sign_in", "invalid_credentials", 10)])
    assert m["mode"] == "login_problem", m


def test_a_good_sign_in_after_a_failure_clears_it():
    a, _ = _app(8, "applied", "Confirmed by email: x")
    m = account_mode(_acct(), [a], [_ev("sign_in", "invalid_credentials", 0), _ev("sign_in", "ok", 10)])
    assert m["mode"] == "full_auto", m


def test_another_employers_application_linked_by_id_is_not_counted():
    """The Valora account row carried application_id=8 — a Swiss Re application."""
    a, opp = _app(8, "applied", "Confirmed by email: x")
    valora = _acct(id=4, platform_name="Valora (Umantis)", ats_platform=None, ats_tenant=None, application_id=8)
    assert applications_for_account(valora, [a], {8: opp}) == []


def test_applications_on_the_same_workday_tenant_are_matched_by_url():
    a, opp = _app(3, "applied", company="Some other label",
                  url="https://novartis.wd3.myworkdayjobs.com/en-US/Novartis_Careers/job/X_1")
    acct = _acct(platform_name="Novartis Switzerland Careers (novartis.wd3.myworkdayjobs.com)",
                 ats_platform="workday", ats_tenant="novartis")
    assert applications_for_account(acct, [a], {3: opp}) == [a]
