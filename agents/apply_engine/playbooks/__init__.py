"""
ATS playbooks — a structured, deterministic path through each applicant-tracking
system's account screens, instead of re-discovering them with the LLM page by page.

Most target employers run SAP SuccessFactors or Workday. On those, the
sign-in / create-account / password-reset screens are the same for every
company; only the tenant differs. A playbook encodes that once:

    identify platform + tenant  ->  sign in (saved account)
                                ->  or create the account (first time)
                                ->  verify by email when asked
                                ->  on a rejected password: reset it by email,
                                    store the new one, sign in

Success is measured as "account created correctly the first time, and the
application submitted automatically" — every step records a PortalEvent.

A platform without a playbook falls back to the generic orchestrator path.
"""

from typing import Optional

from agents.apply_engine.playbooks.base import AuthOutcome, AuthPlaybook, classify_messages  # noqa: F401


def playbook_for(url: str, identity: Optional[dict] = None) -> Optional[AuthPlaybook]:
    """The playbook for the portal at `url` (or the run's identified ATS), or None."""
    from app.services.ats_identity import identify_from_host
    platform = None
    here = identify_from_host(url or "")
    if here.known:
        platform = here.platform
    elif identity and identity.get("platform"):
        platform = identity["platform"]
    if platform == "successfactors":
        from agents.apply_engine.playbooks.successfactors import SuccessFactorsPlaybook
        return SuccessFactorsPlaybook()
    if platform == "workday":
        from agents.apply_engine.playbooks.workday import WorkdayPlaybook
        return WorkdayPlaybook()
    return None
