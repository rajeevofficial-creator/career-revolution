"""
ATS identity, consolidator resolution and the SuccessFactors / Workday account
playbooks.

Production symptoms this pins (2026-11-29/30):
* careers.ey.com, careers.swissre.com, careers.clariant.com, jobdetails.nestle.com
  — all SuccessFactors — were detected as GENERIC (host-only detection).
* Accounts were matched by company label; EY never found its own account and
  the agent tried to register again.
* A rejected password ended the run ("use Fix Login") although the mailbox the
  app reads could reset it.
* Workday's honeypot field ('beecatcher') had no rule against being filled.
"""

import pytest

from app.services.ats_identity import external_apply_links, identify, identify_from_host
from agents.apply_engine.playbooks.base import classify_messages, is_honeypot


# ── Identity ─────────────────────────────────────────────────────────────────

class TestIdentity:
    def test_workday_tenant_and_site_from_host(self):
        i = identify_from_host("https://lonza.wd3.myworkdayjobs.com/en-US/Lonza_Careers/job/CH---Stein/X_1")
        assert (i.platform, i.tenant, i.site) == ("workday", "lonza", "Lonza_Careers")
        assert i.login_url == "https://lonza.wd3.myworkdayjobs.com/en-US/Lonza_Careers"

    def test_successfactors_tenant_from_company_param(self):
        i = identify_from_host("https://career2.successfactors.eu/career?company=nestleHRprdBX&site=")
        assert (i.platform, i.tenant) == ("successfactors", "nestleHRprdBX")
        assert "company=nestleHRprdBX" in i.login_url

    def test_custom_domain_successfactors_site_is_recognised_from_the_page(self):
        """careers.ey.com used to be GENERIC."""
        html = "<script src='https://rmkcdn.successfactors.com/x.js'></script><script>var c = {\"CompanyId\" : 'EYHRISPRD1'};</script>"
        i = identify("https://careers.ey.com/ey/job/X/123/", html=html, fetch=False)
        assert (i.platform, i.tenant, i.via) == ("successfactors", "EYHRISPRD1", "page")

    def test_umantis_behind_the_prospective_connector(self):
        i = identify_from_host("https://atsconnector.prospective.ch/umantis/2960/de/apply/1886?x=1")
        assert (i.platform, i.tenant) == ("umantis", "2960")

    def test_softfactors_tenant_is_not_the_datacentre(self):
        i = identify_from_host("https://emea2.softfactors.com/job-opening/rgum-1ljlco06k5TM6QgYEu#!/")
        assert (i.platform, i.tenant) == ("softfactors", "rgum")

    def test_unknown_custom_form_stays_unknown(self):
        assert not identify("https://www.bertschi.com/de/karriere/jobs/x", html="<form></form>", fetch=False).known

    def test_platform_is_read_from_the_host_not_a_substring(self):
        """Invariant 18: a query string naming a platform is not that platform."""
        assert not identify_from_host("https://example.com/apply?ref=myworkdayjobs.com").known


# ── Consolidator → employer target ───────────────────────────────────────────

class TestApplicationTarget:
    def test_listing_resolves_to_the_linked_employer_ats(self):
        from app.services.application_target import resolve_application_target
        html = '<a href="https://lonza.wd3.myworkdayjobs.com/en-US/Lonza_Careers/job/X_1">Apply</a>'
        t = resolve_application_target("https://www.jobscout24.ch/de/job/1", html=html, fetch=False)
        assert (t.kind, t.outcome, t.identity.platform, t.identity.tenant) == ("consolidator", "apply", "workday", "lonza")

    def test_listing_without_a_portal_link_is_stopped_before_any_browser(self):
        from app.services.application_target import resolve_application_target
        t = resolve_application_target("https://www.jobscout24.ch/de/job/1", html="<p>send your CV by e-mail</p>", fetch=False)
        assert t.outcome == "unresolved" and "Nothing was submitted" in t.message

    def test_linkedin_and_tracking_links_are_not_portals(self):
        html = '<a href="https://www.linkedin.com/jobs/view/1">li</a><a href="https://x.com/?utm=myworkdayjobs.com">x</a>'
        assert external_apply_links(html, "https://www.jobs.ch/x") == []


# ── Message classification and honeypots ─────────────────────────────────────

def test_portal_messages_are_classified():
    assert classify_messages(["An account with this email address already exists."]) == "account_exists"
    assert classify_messages(["Invalid email address or password. Please re-enter your login info."]) == "invalid_credentials"
    assert classify_messages(["Please confirm that you are not a robot."]) == "captcha"
    assert classify_messages(["Password must contain at least 8 characters"]) == "password_policy"
    assert classify_messages(["Diese E-Mail-Adresse ist bereits registriert"]) == "account_exists"


def test_honeypots_are_recognised():
    assert is_honeypot("beecatcher") and is_honeypot(None, "website_hp") and not is_honeypot("email", "password")


# ── Playbooks in a real browser ──────────────────────────────────────────────

SF_REGISTER = """<html><head><title>Career Opportunities: Create an Account</title></head><body>
<div id="msg"></div>
<a href="#" onclick="return false">Please sign in</a>
<input id="fbclc_userName"><input id="fbclc_emailConf"><input id="fbclc_pwd" type="password"><input id="fbclc_pwdConf" type="password">
<input id="fbclc_fName"><input id="fbclc_lName">
<select id="fbclc_ituCode"><option>- Select -</option><option>AFGHANISTAN (+93)</option><option>SWITZERLAND (+41)</option></select>
<input id="fbclc_phoneNumber">
<select id="fbclc_country"><option>- Select -</option><option>AFGHANISTAN</option><option>SWITZERLAND</option></select>
<button id="fbclc_createAccountButton" onclick="
  if (document.getElementById('fbclc_userName').value === 'taken@x.ch') {
    document.getElementById('msg').innerHTML = '<div role=alert>An account with this email address already exists.</div>';
  } else { document.body.innerHTML = '<h1>Welcome</h1>'; }">Create Account</button>
</body></html>"""

SF_SIGNIN = """<html><body><div id="m"></div>
<form onsubmit="event.preventDefault();
  if (document.getElementById('password').value === 'right') { document.body.innerHTML = '<h1>Jobs</h1>'; }
  else { document.getElementById('m').innerHTML = '<div role=alert>Invalid email address or password.</div>'; }">
<input id="username"><input id="password" type="password"><button type="submit">Sign In</button></form>
<a href="#">Forgot your password?</a><a href="#">Create an account</a></body></html>"""

WD_REGISTER = """<html><body>
<input data-automation-id="email"><input data-automation-id="password" type="password">
<input data-automation-id="verifyPassword" type="password">
<input data-automation-id="beecatcher" id="hp">
<input type="checkbox" data-automation-id="createAccountCheckbox">
<button data-automation-id="createAccountSubmitButton">Create Account</button>
<div data-automation-id="click_filter" style="position:fixed;left:0;top:0;width:60px;height:20px"
     onclick="window.__submitted = {hp: document.getElementById('hp').value,
                                     terms: document.querySelector('[data-automation-id=createAccountCheckbox]').checked};
              document.body.innerHTML = '<h1>Verify your email</h1><div role=alert>Please verify your email</div>';"></div>
</body></html>"""


@pytest.fixture
async def page():
    from playwright.async_api import async_playwright
    async with async_playwright() as pw:
        browser = await pw.chromium.launch(headless=True)
        pg = await browser.new_page()
        yield pg
        await browser.close()


AD = {"first_name": "Rajeev", "last_name": "Sharma", "phone": "+41 79 928 86 70",
      "location": "Arisdörferstrasse 7, 4414 Füllinsdorf"}


async def test_successfactors_registration_fills_from_the_profile(page):
    from agents.apply_engine.playbooks.successfactors import SuccessFactorsPlaybook
    await page.set_content(SF_REGISTER)
    pb = SuccessFactorsPlaybook()
    assert await pb.screen(page) == "register"
    # read values before the submit replaces the page
    await page.evaluate("document.getElementById('fbclc_createAccountButton').setAttribute('onclick', 'window.__v = [fbclc_ituCode.value, fbclc_country.value, fbclc_phoneNumber.value]; document.body.innerHTML = \"<h1>ok</h1>\"')")
    out = await pb.register(page, AD, "new@x.ch", "Pw!12345Ab", [])
    assert out.status == "ok"
    assert await page.evaluate("window.__v") == ["SWITZERLAND (+41)", "SWITZERLAND", "79 928 86 70"]


async def test_successfactors_existing_account_is_recognised(page):
    from agents.apply_engine.playbooks.successfactors import SuccessFactorsPlaybook
    await page.set_content(SF_REGISTER)
    out = await SuccessFactorsPlaybook().register(page, AD, "taken@x.ch", "Pw!12345Ab", [])
    assert out.status == "account_exists"


async def test_successfactors_sign_in_outcomes(page):
    from agents.apply_engine.playbooks.successfactors import SuccessFactorsPlaybook
    pb = SuccessFactorsPlaybook()
    await page.set_content(SF_SIGNIN)
    assert await pb.screen(page) == "signin"
    assert (await pb.sign_in(page, "me@x.ch", "wrong", [])).status == "invalid_credentials"
    await page.set_content(SF_SIGNIN)
    assert (await pb.sign_in(page, "me@x.ch", "right", [])).status == "ok"


async def test_workday_registration_never_fills_the_honeypot(page):
    from agents.apply_engine.playbooks.workday import WorkdayPlaybook
    await page.set_content(WD_REGISTER)
    pb = WorkdayPlaybook()
    assert await pb.screen(page) == "register"
    out = await pb.register(page, AD, "new@x.ch", "Pw!12345Ab", [])
    sub = await page.evaluate("window.__submitted")
    assert sub == {"hp": "", "terms": True}
    assert out.status == "needs_verification"


# ── Orchestrator decisions ───────────────────────────────────────────────────

class _FakePB:
    platform = "successfactors"

    def __init__(self, screen, sign_in="ok", register="ok"):
        self._screen, self._si, self._reg = screen, sign_in, register
        self.calls = []

    async def screen(self, page):
        return self._screen

    async def go_to_sign_in(self, page):
        self.calls.append("go_sign_in"); return True

    async def go_to_register(self, page):
        self.calls.append("go_register"); return True

    async def sign_in(self, page, u, p, log):
        from agents.apply_engine.playbooks.base import AuthOutcome
        self.calls.append("sign_in"); return AuthOutcome(self._si)

    async def register(self, page, ad, u, p, log):
        from agents.apply_engine.playbooks.base import AuthOutcome
        self.calls.append("register"); return AuthOutcome(self._reg)


def _orch():
    from agents.apply_engine.orchestrator import ApplyOrchestrator
    o = ApplyOrchestrator.__new__(ApplyOrchestrator)
    o._portal_events, o._playbook_attempts, o._credential_update, o._new_account = [], 0, None, None
    return o


class _P:
    url = "https://career5.successfactors.eu/career?company=EYHRISPRD1"


async def test_saved_account_signs_in_and_never_registers(monkeypatch):
    pb = _FakePB("register")
    monkeypatch.setattr("agents.apply_engine.playbooks.playbook_for", lambda url, ident=None: pb)
    res = await _orch()._auth_via_playbook(_P(), {"has_existing_portal_account": True, "portal_password": "x"}, [])
    assert res == "CONTINUE" and pb.calls == ["go_sign_in", "sign_in"]


async def test_rejected_password_goes_to_automatic_recovery(monkeypatch):
    pb = _FakePB("signin", sign_in="invalid_credentials")
    monkeypatch.setattr("agents.apply_engine.playbooks.playbook_for", lambda url, ident=None: pb)
    o = _orch()
    called = {}

    async def fake_recover(pb_, page, app_data, log, user):
        called["yes"] = True
        return "CONTINUE"
    o._recover_password = fake_recover
    res = await o._auth_via_playbook(_P(), {"has_existing_portal_account": True}, [])
    assert res == "CONTINUE" and called.get("yes")


async def test_existing_account_on_registration_recovers_instead_of_stopping(monkeypatch):
    pb = _FakePB("register", register="account_exists")
    monkeypatch.setattr("agents.apply_engine.playbooks.playbook_for", lambda url, ident=None: pb)
    o = _orch()

    async def fake_recover(*a, **k):
        return "CONTINUE"
    o._recover_password = fake_recover
    assert await o._auth_via_playbook(_P(), {"has_existing_portal_account": False}, []) == "CONTINUE"
    assert [e["event"] for e in o._portal_events] == ["register"]


async def test_captcha_stops_once_and_is_recorded(monkeypatch):
    pb = _FakePB("register", register="captcha")
    monkeypatch.setattr("agents.apply_engine.playbooks.playbook_for", lambda url, ident=None: pb)
    o = _orch()
    assert await o._auth_via_playbook(_P(), {"has_existing_portal_account": False}, []) == "INTERVENTION"
    assert o._portal_events[0]["outcome"] == "captcha" and o._portal_events[0]["first_attempt"] is True


async def test_account_screens_cannot_loop(monkeypatch):
    pb = _FakePB("signin", sign_in="ok")
    monkeypatch.setattr("agents.apply_engine.playbooks.playbook_for", lambda url, ident=None: pb)
    o = _orch()
    for _ in range(3):
        await o._auth_via_playbook(_P(), {"has_existing_portal_account": True}, [])
    assert await o._auth_via_playbook(_P(), {"has_existing_portal_account": True}, []) == "INTERVENTION"


# ── Accounts by tenant, metrics ──────────────────────────────────────────────

def test_saved_account_is_found_by_platform_and_tenant(db, test_user):
    """EY's account was missed because 'EY Switzerland Jobs' matched nothing by name."""
    from app.models.database import AutoApplyAccount
    from app.services.ats_identity import AtsIdentity
    db.add(AutoApplyAccount(user_id=test_user.id, platform_name="anything", username="u", password="p",
                            ats_platform="successfactors", ats_tenant="EYHRISPRD1"))
    db.commit()
    acct = (db.query(AutoApplyAccount)
            .filter(AutoApplyAccount.ats_platform == "successfactors", AutoApplyAccount.ats_tenant.ilike("eyhrisprd1")).first())
    assert acct is not None
    assert AtsIdentity("successfactors", "EYHRISPRD1").known


def test_portal_metrics_report_first_time_account_success(client, db, test_user):
    from app.models.database import PortalEvent
    for outcome in ("ok", "ok", "captcha"):
        db.add(PortalEvent(user_id=test_user.id, platform="successfactors", event="register", outcome=outcome, first_attempt=True))
    db.add(PortalEvent(user_id=test_user.id, platform="successfactors", event="apply", outcome="applied"))
    db.commit()
    data = client.get("/auto-apply/portal-metrics").json()
    sf = next(p for p in data["platforms"] if p["platform"] == "successfactors")
    assert sf["accounts_created_first_time_pct"] == 67
    assert sf["applications_submitted_pct"] == 100
    assert ["register:captcha", 1] in [list(x) for x in sf["top_failures"]]


async def test_generic_filler_never_types_into_a_honeypot():
    """The model plans fields on unknown portals; Workday's 'beecatcher' must be refused there too."""
    from agents.apply_engine.form_filler import FormFiller

    class El:
        typed = False
        async def is_visible(self): return True
        async def evaluate(self, js, *a): return ["", "hp-1", "beecatcher", None]
        async def get_attribute(self, n): return "text"
        async def fill(self, v): El.typed = True

    class Pg:
        async def query_selector(self, sel): return El()

    f = FormFiller.__new__(FormFiller)
    log = []
    ok = await f._execute_action(Pg(), {"action": "TYPE", "element_id": "9", "value": "x"}, {}, log)
    assert ok is False and El.typed is False and any("honeypot" in l for l in log)
