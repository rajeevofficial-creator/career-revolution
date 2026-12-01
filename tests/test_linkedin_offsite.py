"""
LinkedIn "Apply on company website" resolves to the employer before any browser
fills anything.

Live 2026-12-01 (Bavarian Nordic): the button opens a "Share your profile?"
dialog whose Continue link is linkedin.com/safety/go/?url=<Workday page>. The
probe never got past it (and, with a foreign browser identity, got the LinkedIn
session revoked). Tiers: new tab, dialog link, network redirect.
"""

import json
import pathlib

import pytest

from app.models.database import JobApplication, LinkedInSession
from app.utils.security import encrypt_value

WORKDAY = "https://bavariannordic.wd103.myworkdayjobs.com/en-US/BavarianNordic/job/Hellerup/Head-of-IT_JR101683-1"


def _app(db, user):
    a = JobApplication(user_id=user.id, status="draft", application_url="https://www.linkedin.com/jobs/view/4496294230/")
    db.add(a); db.commit()
    return a


def test_a_resolved_offsite_link_hands_off_to_the_employer(db, test_user, monkeypatch):
    import app.services.linkedin_browser as lb
    from agents.auto_apply_agent import AutoApplyAgent
    monkeypatch.setattr(lb, "resolve_offsite_apply_url_sync",
                        lambda uid, url: {"url": WORKDAY, "method": "dialog", "easy_apply": False, "note": ""})
    r = AutoApplyAgent(db)._resolve_target(_app(db, test_user), "https://www.linkedin.com/jobs/view/4496294230/")
    assert r["stop"] is None
    assert r["url"] == WORKDAY and r["ats"] != "linkedin"
    assert any("hands off to the employer" in l for l in r["log"])


def test_easy_apply_stays_on_linkedin(db, test_user, monkeypatch):
    import app.services.linkedin_browser as lb
    from agents.auto_apply_agent import AutoApplyAgent
    monkeypatch.setattr(lb, "resolve_offsite_apply_url_sync",
                        lambda uid, url: {"url": None, "method": None, "easy_apply": True, "note": "Easy Apply"})
    r = AutoApplyAgent(db)._resolve_target(_app(db, test_user), "https://www.linkedin.com/jobs/view/1/")
    assert r["stop"] is None and r["ats"] == "linkedin"


def test_an_unreadable_offsite_link_is_an_intervention_and_a_banner(db, test_user, monkeypatch):
    import app.services.linkedin_browser as lb
    from app.models.database import SystemIssue
    from agents.auto_apply_agent import AutoApplyAgent
    monkeypatch.setattr(lb, "resolve_offsite_apply_url_sync",
                        lambda uid, url: {"url": None, "method": None, "easy_apply": False, "note": "no button"})
    a = _app(db, test_user)
    r = AutoApplyAgent(db)._resolve_target(a, a.application_url)
    assert r["stop"] is not None
    db.refresh(a)
    assert a.status == "requires_intervention" and "[linkedin_offsite_unresolved]" in a.intervention_message
    assert "[consolidator_unresolved]" not in a.intervention_message, "documents must still be prepared for it"
    assert db.query(SystemIssue).filter_by(code="linkedin_apply_link_unresolved", is_active=True).first()


async def test_the_resolver_reads_the_share_dialogs_continue_link(db, test_user, tmp_path):
    """Run the real resolver in Chromium on a page built like LinkedIn's: the
    Apply button opens a dialog whose Continue link carries the employer URL."""
    from urllib.parse import quote
    from app.services.linkedin_browser import resolve_offsite_apply_url
    safety = "https://www.linkedin.com/safety/go/?url=" + quote(WORKDAY, safe="") + "&urlhash=x"
    page = tmp_path / "job.html"
    page.write_text(
        '<button aria-label="Apply on company website" onclick="document.getElementById(\'d\').style.display=\'block\'">Apply</button>'
        f'<div id="d" style="display:none"><h2>Share your profile?</h2><a href="{safety}" target="_blank" '
        'onclick="return false">Continue</a></div>', encoding="utf-8")
    db.add(LinkedInSession(user_id=test_user.id, cookies_enc=encrypt_value(json.dumps(
        [{"name": "li_at", "value": "x", "domain": ".linkedin.com", "path": "/"}]))))
    db.commit()
    out = await resolve_offsite_apply_url(db, test_user.id, page.as_uri())
    assert out["url"] == WORKDAY and out["method"] == "dialog", out
