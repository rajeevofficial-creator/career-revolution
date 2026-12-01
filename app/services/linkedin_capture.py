"""
LinkedIn capture health: tiered field capture with provenance, and the banner
escalation when capture degrades.

LinkedIn changes its markup without notice. In November 2026 every card's
company came back "Unknown" for weeks and nothing said so. So capture is tiered —
each field is taken from the first tier that yields it, and the tier is recorded
— and every fetch measures itself:

  tier 1  selector   LinkedIn's known class names (fast; breaks on redesigns)
  tier 2  structure  the card's reading order: title, company, location
  tier 3  slug       the public URL slug ("...-at-<company>-<id>")
  tier 4  guest_page LinkedIn's public job page (bounded; stops on HTTP 429)

Escalation (app/services/system_issues.py), each cleared by a healthy fetch:
  linkedin_capture_failed    critical  job links on the page, no card readable
  linkedin_capture_degraded  warning   > DEGRADED_SHARE of cards missing a field
  linkedin_layout_changed    warning   tier 1 read no card: running on fallbacks
"""

from dataclasses import dataclass, field
from typing import Dict, List, Tuple

TIERS = ("selector", "structure", "slug", "guest_page")
FIELDS = ("company", "location")
#: A field missing on more than this share of cards is a degraded capture.
DEGRADED_SHARE = 0.20
#: Below this many cards the shares are too noisy to judge.
MIN_CARDS_TO_JUDGE = 3


@dataclass
class CaptureStats:
    cards: int = 0
    links_seen: int = 0
    known_layout_cards: int = 0
    by_tier: Dict[str, Dict[str, int]] = field(default_factory=lambda: {f: {t: 0 for t in TIERS} for f in FIELDS})
    missing: Dict[str, int] = field(default_factory=lambda: {f: 0 for f in FIELDS})
    guest_rate_limited: bool = False
    evidence: str = ""

    def record(self, provenance: Dict[str, str]) -> None:
        self.cards += 1
        for f in FIELDS:
            tier = provenance.get(f)
            if tier in TIERS:
                self.by_tier[f][tier] += 1
            else:
                self.missing[f] += 1

    def filled_later(self, f: str, tier: str = "guest_page") -> None:
        if self.missing.get(f, 0) > 0:
            self.missing[f] -= 1
            self.by_tier[f][tier] += 1

    def as_dict(self) -> Dict:
        return {"cards": self.cards, "links_seen": self.links_seen,
                "known_layout_cards": self.known_layout_cards, "by_tier": self.by_tier,
                "missing": self.missing, "guest_rate_limited": self.guest_rate_limited,
                "evidence": self.evidence}


def resolve_card_fields(rc: Dict, lines_rule, metadata_check=None) -> Tuple[str, str, Dict[str, str]]:
    """(company, location, provenance) from one card's tiered answers."""
    prov: Dict[str, str] = {}
    co_lines, loc_lines = lines_rule(rc.get("lines") or [], rc.get("title") or "")
    company = ""
    for tier, val in (("selector", rc.get("companySel")), ("structure", co_lines), ("slug", rc.get("companySlug"))):
        if (val or "").strip():
            company, prov["company"] = val.strip(), tier
            break
    location = ""
    for tier, val in (("selector", rc.get("location")), ("structure", loc_lines)):
        # A selector that now lands on metadata ("Promoted by hirer") is not a location.
        if (val or "").strip() and not (metadata_check and metadata_check(val)):
            location, prov["location"] = val.strip(), tier
            break
    return company, location, prov


def assess_capture_health(stats: CaptureStats) -> Tuple[List[Tuple[str, str, str, str]], List[str]]:
    """(issues to raise as (code, severity, title, detail), codes to resolve)."""
    raise_, resolve = [], []
    ev = f" Evidence: {stats.evidence}." if stats.evidence else ""
    if stats.cards == 0 and stats.links_seen > 0:
        raise_.append(("linkedin_capture_failed", "critical", "LinkedIn jobs could not be read",
                       f"The LinkedIn page listed {stats.links_seen} job link(s) but no job card could be read — "
                       f"LinkedIn has changed its page layout.{ev}"))
    else:
        resolve.append("linkedin_capture_failed")
    if stats.cards >= MIN_CARDS_TO_JUDGE:
        bad = [(f, stats.missing[f] / stats.cards) for f in FIELDS if stats.missing[f] / stats.cards > DEGRADED_SHARE]
        if bad:
            names = ", ".join(f"{f} missing on {share:.0%}" for f, share in bad)
            raise_.append(("linkedin_capture_degraded", "warning", "LinkedIn jobs are captured incompletely",
                           f"Of {stats.cards} job cards: {names}. Every fallback was tried"
                           f"{' (LinkedIn rate-limited the guest page)' if stats.guest_rate_limited else ''}.{ev}"))
        else:
            resolve.append("linkedin_capture_degraded")
        if stats.by_tier["company"]["selector"] == 0 and stats.known_layout_cards == 0:
            used = {t: n for t, n in stats.by_tier["company"].items() if n}
            raise_.append(("linkedin_layout_changed", "warning", "LinkedIn changed its page layout",
                           f"None of {stats.cards} cards matched LinkedIn's known layout; capture is running on "
                           f"fallbacks ({', '.join(f'{t}: {n}' for t, n in used.items()) or 'none'}). Update the "
                           f"selectors in linkedin_browser before the fallbacks are needed too.{ev}"))
        else:
            resolve.append("linkedin_layout_changed")
    return raise_, resolve
