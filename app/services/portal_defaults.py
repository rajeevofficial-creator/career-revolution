"""
Standard portal questionnaire defaults — ONE table, read by the settings API and
the apply agent alike (§0.5: one fact, one owner).

Every answer here is a claim the agent submits in the user's name (§0.13), so a
default may only be a *policy* that is true for anyone, never a fact about a
person. Until 2026-12-01 two copies existed (`app/main.py` and
`agents/auto_apply_agent.py`), and both defaulted every user to Swiss work
authorisation "Yes", "Permit C (Niederlassungsbewilligung C)", a two-month notice
period, "not previously employed", "willing to undergo a background check" and —
in one copy — one user's salary range "200,000 - 250,000" / "220000". A new user
in another country would have submitted all of it.

Gender and salutation are NOT here: they live on the profile
(`UserProfile.gender` / `.salutation`), which is their only owner. The
questionnaire used to keep a second, empty copy, so the user's choice appeared
not to save.
"""

from typing import Dict

#: Keys whose value is a fact about the person: blank until the user states it.
PERSONAL_KEYS = (
    "notice_period_dropdown", "notice_period_text", "salary_statement", "salary_range_chf",
    "salary_single_chf", "work_authorized_ch", "work_permit_type", "require_sponsorship",
    "previously_employed", "relatives_or_conflicts", "willing_background_check",
)

#: Profile-owned facts: never stored in portal defaults.
PROFILE_OWNED_KEYS = ("salutation", "gender")

DEFAULT_PORTAL_QUESTIONNAIRE: Dict[str, str] = {
    # A policy, true for anyone: leave salary questions blank unless required.
    "salary_policy": "blank_unless_required",
    "referral_source": "",
    **{k: "" for k in PERSONAL_KEYS},
}


def fresh_defaults() -> Dict[str, str]:
    return dict(DEFAULT_PORTAL_QUESTIONNAIRE)
