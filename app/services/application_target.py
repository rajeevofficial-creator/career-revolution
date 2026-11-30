"""
Where an application is actually made — resolved before any browser starts.

A consolidator (jobs.ch, job-room.ch, jobup.ch, a recruiter's board) is a
listing, not an application form. Driving the listing page as if it were the
employer's portal is how the agent ended up looping inside jobs.ch, recording
"accounts" on auth.jobs.ch and spending LLM calls on pages that can never
accept an application.

job-room.ch and jobs.ch are resolved through their public APIs by the apply
agent (they also carry closure status). Every other consolidator is resolved
here generically: the listing page's outbound link to a known applicant-
tracking system is the destination. No such link means the listing cannot be
applied to automatically — the agent says so instead of improvising.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import List, Optional

from app.services.ats_identity import AtsIdentity, external_apply_links, identify



@dataclass
class ApplicationTarget:
    kind: str                      # "employer" | "consolidator" — what the given URL was
    outcome: str                   # "apply" | "unresolved"
    url: str                       # where to apply
    identity: AtsIdentity
    steps: List[str] = field(default_factory=list)
    message: str = ""


def resolve_application_target(url: str, html: Optional[str] = None, fetch: bool = True) -> ApplicationTarget:
    from app.services.consolidator_resolver import is_consolidator_url

    steps: List[str] = []
    if is_consolidator_url(url) and "linkedin.com" not in (url or "").lower():
        steps.append(f"{url} is a consolidator listing, not an employer portal")
        if html is None and fetch:
            from app.services import ats_identity as _ai
            _, html = _ai.fetch_page(url)
        links = external_apply_links(html or "", url)
        if links:
            dest = links[0]
            ident = identify(dest, fetch=fetch)
            steps.append(f"listing links to the employer's portal: {ident.label()} ({dest})")
            return ApplicationTarget("consolidator", "apply", dest, ident, steps)
        return ApplicationTarget(
            "consolidator", "unresolved", url, AtsIdentity(host=url), steps,
            "This listing does not link to the employer's application portal, so it cannot be "
            "applied to automatically. Nothing was submitted.",
        )
    ident = identify(url, html=html, fetch=fetch)
    steps.append(f"employer portal: {ident.label()}")
    return ApplicationTarget("employer", "apply", url, ident, steps)
