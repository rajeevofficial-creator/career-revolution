"""
"Portal Accounts Created" must link to a page the user can sign in on.

Production symptom (2026-11-29): EY linked to https://career5.successfactors.eu
(HTTP 404) and Novartis to https://novartis.wd3.myworkdayjobs.com (HTTP 406),
because account recording kept only scheme://host.
"""

import pathlib

from app.services.portal_links import (
    account_login_url, is_bare_host, sf_company_from, workday_site_url,
)


def test_successfactors_link_carries_the_tenant():
    url = account_login_url(
        "https://career5.successfactors.eu/career?_s.crb=abc%3d",
        page_html="<script>var x = {\"CompanyId\" : 'EYHRISPRD1'};</script>",
    )
    assert "company=EYHRISPRD1" in url and "navBarLevel=MY_PROFILE" in url


def test_successfactors_without_tenant_keeps_the_page_not_the_bare_host():
    page = "https://career5.successfactors.eu/career?_s.crb=abc%3d"
    assert account_login_url(page) == page
    assert not is_bare_host(account_login_url(page))


def test_tenant_found_in_the_url_or_hidden_input():
    assert sf_company_from("https://career2.successfactors.eu/career?company=nestleHRprdBX&site=") == "nestleHRprdBX"
    assert sf_company_from('<input type="hidden" name="company" value="SwissRe">') == "SwissRe"


def test_workday_link_keeps_the_site_path():
    assert workday_site_url("https://novartis.wd3.myworkdayjobs.com/en-US/Novartis_Careers/job/Basel/X_123") \
        == "https://novartis.wd3.myworkdayjobs.com/en-US/Novartis_Careers"
    assert account_login_url("https://lonza.wd3.myworkdayjobs.com/en-US/Lonza_Careers/login") \
        == "https://lonza.wd3.myworkdayjobs.com/en-US/Lonza_Careers"


def test_bare_host_detection():
    assert is_bare_host("https://career5.successfactors.eu")
    assert not is_bare_host("https://career5.successfactors.eu/career?company=X")


def test_account_recording_no_longer_stores_the_bare_host():
    src = pathlib.Path("agents/apply_engine/orchestrator.py").read_text(encoding="utf-8")
    assert '"platform_url": f"{parsed.scheme}://{parsed.netloc}"' not in src
    assert "account_login_url(" in src


def test_shared_host_is_not_an_account_identity():
    """EY and Endress+Hauser share career5.successfactors.eu; matching on the URL
    alone let one company's new password overwrite the other's."""
    src = pathlib.Path("agents/auto_apply_agent.py").read_text(encoding="utf-8")
    block = src[src.index('AutoApplyAccount.platform_url == new_acct.get("platform_url", "")'):][:600]
    assert "AutoApplyAccount.platform_name ==" in block


def test_new_portal_passwords_are_random_and_policy_compliant():
    """_generate_password returned one constant committed to the repo, so every
    agent-created account at every employer shared a public password."""
    import re
    from agents.auto_apply_agent import _generate_password
    pws = {_generate_password() for _ in range(50)}
    assert len(pws) == 50
    for pw in pws:
        assert len(pw) >= 14
        assert sum(c.isupper() for c in pw) >= 2 and sum(c.islower() for c in pw) >= 4
        assert sum(c.isdigit() for c in pw) >= 2 and re.search(r"[!@#$]", pw)
        assert not re.search(r"(.)\1\1", pw)


def test_short_company_names_match_their_own_account():
    """'EY Switzerland Jobs' reduced to nothing (words under 3 letters dropped),
    so EY never found its saved account and the agent registered again."""
    from app.services.portal_links import same_company
    assert same_company("EY Switzerland Jobs", "EY Switzerland Jobs (career5.successfactors.eu)")
    assert same_company("EY (Ernst & Young AG)", "EY Switzerland Jobs (career5.successfactors.eu)")
    assert not same_company("Endress+Hauser Careers", "EY Switzerland Jobs (career5.successfactors.eu)")
    assert not same_company("Swiss Re Careers Switzerland", "Clariant AG (career2.successfactors.eu)")


def test_a_registration_attempt_never_overwrites_a_stored_password():
    """A re-registration on an existing EY email generated a new random password,
    the portal refused it, and the save step replaced the working one with it."""
    src = pathlib.Path("agents/auto_apply_agent.py").read_text(encoding="utf-8")
    assert 'existing_acct.password = new_account.get("password"' not in src
    assert 'existing_acct.password = new_acct.get("password"' not in src
