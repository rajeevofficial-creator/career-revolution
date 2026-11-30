"""
What a portal account has actually achieved — derived from evidence, never
from free text.

The Dashboard's "Auto-Apply Mode" badge used to be guessed in the browser from
words in `notes` and the URL ("auto_apply:full", "greenhouse", "captcha"...).
Measured 2026-11-30: Swiss Re and EY were shown "Assisted (Human Review)" while
their applications had been submitted automatically and confirmed by the
employers' e-mails; Julius Baer was shown "Full Auto-Apply" on the strength of a
note reading "Ready for Run Auto". A badge that reports a capability the
evidence does not show is believed, and stops anyone checking (§0.8).

Evidence, in order of authority:
  1. Portal sign-in events: the latest credential failure after the latest
     success means the account cannot currently be used.
  2. Applications to this employer that reached a submitted status, and
     whether an employer e-mail confirmed them (the inbox watcher's
     "Confirmed by email: ..." / "Rejected by email: ..." evidence).
  3. An application to this employer currently stopped, with its reason code.
Otherwise the account exists and nothing has been proven with it.
"""

from __future__ import annotations

import re
from typing import Dict, Iterable, List, Optional

SUBMITTED = ("applied", "interviewing", "offered", "rejected")
_EMAIL_EVIDENCE = re.compile(r"(?i)^(confirmed|rejected|interview\w*|invited)\b.*\bby email\b")
_CREDENTIAL_FAILURES = ("invalid_credentials", "locked", "account_locked", "email_already_exists", "login_failed")


def _label_core(platform_name: Optional[str]) -> str:
    """'EY Switzerland Jobs (career5.successfactors.eu)' -> 'ey switzerland jobs'."""
    n = re.sub(r"\(.*?\)", " ", (platform_name or "").replace("&amp;", "&")).lower()
    return re.sub(r"\s+", " ", n).strip()


def _has_email_evidence(app) -> bool:
    for text in (getattr(app, "intervention_message", None), getattr(app, "notes", None)):
        if text and _EMAIL_EVIDENCE.search(text.strip()):
            return True
    return False


def _reason_code(msg: Optional[str]) -> Optional[str]:
    m = re.match(r"\s*\[([a-z0-9_]+)\]", msg or "")
    return m.group(1) if m else None


def applications_for_account(account, apps: Iterable, opp_by_id: Dict) -> List:
    """Applications to the employer this account belongs to: same ATS tenant
    (resolved from the URL), or the same employer label. The account's own
    `application_id` is used only when that application is to the same
    employer — some rows were linked to another company's application."""
    from app.services.ats_identity import identify_from_host

    core = _label_core(account.platform_name)
    tenant = (account.ats_tenant or "").lower()
    out = []
    for a in apps:
        opp = opp_by_id.get(a.job_opportunity_id)
        company = _label_core(getattr(opp, "company", None))
        url = a.application_url or getattr(opp, "application_url", None) or ""
        same_label = bool(core) and bool(company) and (company == core or core.startswith(company) or company.startswith(core))
        same_tenant = False
        if tenant and account.ats_platform:
            ident = identify_from_host(url)
            same_tenant = ident.platform == account.ats_platform and (ident.tenant or "").lower() == tenant
        if same_label or same_tenant:
            out.append(a)
    return out


def account_mode(account, apps: List, events: List) -> Dict[str, str]:
    """{'mode', 'label', 'evidence'} for one account. `apps` are this
    employer's applications, `events` this tenant's PortalEvents (any order)."""
    auth = sorted([e for e in events if e.event in ("sign_in", "register", "reset")],
                  key=lambda e: e.created_at)
    last_ok = max((e.created_at for e in auth if e.outcome == "ok"), default=None)
    fails = [e for e in auth if e.outcome in _CREDENTIAL_FAILURES and (last_ok is None or e.created_at > last_ok)]
    if fails:
        f = fails[-1]
        return {"mode": "login_problem", "label": "Login problem",
                "evidence": f"Portal refused the stored credentials ({f.outcome}) on {f.created_at:%d %b %Y}"}

    submitted = [a for a in apps if a.status in SUBMITTED]
    if submitted:
        confirmed = [a for a in submitted if _has_email_evidence(a)]
        ids = ", ".join(f"#{a.id}" for a in submitted)
        if confirmed:
            return {"mode": "full_auto", "label": "Full Auto-Apply",
                    "evidence": f"{len(submitted)} submitted automatically ({ids}); "
                                f"{len(confirmed)} confirmed by the employer's e-mail"}
        return {"mode": "auto_unconfirmed", "label": "Submitted, not confirmed",
                "evidence": f"{len(submitted)} submitted automatically ({ids}); no employer e-mail yet"}

    if any(e.outcome == "captcha" for e in events):
        return {"mode": "captcha", "label": "CAPTCHA",
                "evidence": "The portal presented a CAPTCHA; it is never bypassed"}

    stopped = [a for a in apps if a.status == "requires_intervention"]
    if stopped:
        a = stopped[-1]
        code = _reason_code(a.intervention_message) or "stopped"
        return {"mode": "stopped", "label": "Stopped",
                "evidence": f"#{a.id} stopped: {code}"}

    return {"mode": "not_proven", "label": "Not yet proven",
            "evidence": "Account exists; no application has been submitted with it yet"}


def modes_for_user(db, user_id: int, accounts: List) -> Dict[int, Dict[str, str]]:
    """Mode per account id, in three queries regardless of account count (§0.4)."""
    from app.models.database import JobApplication, JobOpportunity, PortalEvent

    apps = db.query(JobApplication).filter(JobApplication.user_id == user_id).all()
    opp_ids = {a.job_opportunity_id for a in apps if a.job_opportunity_id}
    opps = {o.id: o for o in db.query(JobOpportunity).filter(JobOpportunity.id.in_(opp_ids)).all()} if opp_ids else {}
    events = db.query(PortalEvent).filter(PortalEvent.user_id == user_id).all()
    out = {}
    for acct in accounts:
        tenant = (acct.ats_tenant or "").lower()
        evs = [e for e in events if tenant and (e.tenant or "").lower() == tenant and e.platform == acct.ats_platform]
        out[acct.id] = account_mode(acct, applications_for_account(acct, apps, opps), evs)
    return out
