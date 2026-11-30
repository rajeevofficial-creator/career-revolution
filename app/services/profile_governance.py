"""
Profile Governance Service — Unified Key & Filter Extraction Engine.
Extracts Tier 1 (Titles), Tier 2 (CV Domains), Tier 3 (Strategic Skills),
Seniority Level Constraints, and Role Class Exclusion Lists from UserProfile.
"""

import logging
import re
from typing import Any, Dict, List, Optional
from sqlalchemy.orm import Session
from app.models.database import UserProfile, UserSkill
from app.services.job_refinement import title_seniority_level, title_seniority_rank

logger = logging.getLogger(__name__)

# Hands-on worker keywords that MUST be excluded for Director / Executive candidates
WORKER_EXCLUSION_KEYWORDS = [
    "system engineer",
    "workplace engineer",
    "systems engineer",
    "network engineer",
    "support engineer",
    "helpdesk",
    "technician",
    "junior",
    "intern",
    "trainee",
    "first level",
    "1st level",
    "2nd level",
    "systemadministrator",
    "system admin",
]

# Senior leadership synonyms mapped to target roles
TITLE_SYNONYMS = {
    "it director": [
        "IT Director", "Head of IT", "Director IT", "Director of IT",
        "Director IT Operations", "Director Information Technology",
        "VP Information Technology", "VP IT", "Vice President IT",
        "Chief Information Officer", "CIO", "CTO", "Chief Technology Officer",
        "Head of Information Technology", "Head of Digital Transformation",
        "Head of Technology", "Leiter Informatik", "Leiter IT", "IT Manager",
    ],
    "head of it": [
        "Head of IT", "IT Director", "Director Information Technology",
        "Director of IT", "VP IT", "CIO", "Leiter Informatik", "Leiter IT",
    ],
    "cto": [
        "CTO", "Chief Technology Officer", "VP Engineering", "Head of Technology",
        "IT Director", "Chief Information Officer", "CIO",
    ],
    "cio": [
        "CIO", "Chief Information Officer", "IT Director", "VP IT",
        "Head of IT", "Chief Technology Officer", "CTO", "Leiter Informatik",
    ],
    "project manager": [
        "Project Manager", "Program Manager", "PMO Lead", "Senior Project Manager",
        "IT Program Manager", "Delivery Director",
    ],
}


#: Words that make a headline segment a job title rather than a tagline.
_ROLE_NOUNS = {
    "manager", "engineer", "consultant", "analyst", "specialist", "architect",
    "developer", "officer", "scientist", "designer", "accountant", "advisor",
    "adviser", "administrator", "coordinator", "controller", "auditor",
    "nurse", "teacher", "lawyer", "counsel", "economist", "researcher",
    "strategist", "planner", "owner", "partner", "expert",
}


def target_titles(desired: Optional[str]) -> List[str]:
    """
    The job titles inside a profile's target field.

    The field often holds a whole LinkedIn headline: "Head of IT & Digital
    Transformation | CIO-Track Leader | Enterprise AI, Cloud & TOM | ServiceNow
    & SAP S/4HANA | Swiss C-Permit". Matching on all of it made "swiss",
    "permit", "target", "model" and "operating" discipline words — and the only
    exact-title keywords left were a hardcoded "Head of IT" / "Director IT".
    A segment counts as a title if it states a level or a role noun.
    """
    if not desired:
        return []
    segments = [x.strip() for x in re.split(r"[|•·;]", desired) if x.strip()]
    titles = [
        seg for seg in segments
        if title_seniority_rank(seg) is not None
        or set(re.findall(r"[a-zäöüéèàç]+", seg.lower())) & _ROLE_NOUNS
    ]
    return titles or segments[:1]


class ProfileGovernanceService:
    """Extract unified governance parameters for both Job Finder and LinkedIn search engines."""

    @staticmethod
    def get_user_governance(db: Session, user_id: int) -> Dict[str, Any]:
        """
        Return structured governance rules for a user:
          - tier1_keywords: Target leadership titles & synonyms
          - tier2_keywords: Core CV domain competencies
          - tier3_keywords: Key strategic skills
          - exclusion_keywords: Roles to penalize/filter out
          - linkedin_seniority_codes: e.g. "4,5,6" (Mid-Senior, Director, Executive)
          - country: Target country (default: "Switzerland")
        """
        profile = db.query(UserProfile).filter(UserProfile.user_id == user_id).first()

        # Everything below comes from THIS user's profile. Each field used to
        # default to one user's own career ("IT Director", "IT Management",
        # "Technology", "Head of IT", "Digital Transformation", "IT Strategy"),
        # so a nurse or a tax adviser with a sparse profile was searched and
        # ranked as an IT director. Missing means empty, never someone else's.
        titles = target_titles(profile.desired_job_title if profile else None)
        target_role = titles[0] if titles else None
        industry = (profile.industry if profile else None) or None
        sector = (profile.sector if profile else None) or None
        exp_level = (title_seniority_level(target_role) if target_role else None) \
            or (profile.experience_level if profile else None)
        try:
            from app.services.country_resolver import resolve_country
            location = resolve_country(profile)
        except Exception:
            location = None

        # Tier 1: the user's target titles, plus synonyms for any title whose
        # words a known synonym family covers ("Head of IT & Digital
        # Transformation" ⊇ "head of it").
        tier1: List[str] = []
        for t in titles:
            if t not in tier1:
                tier1.append(t)
            t_tokens = set(re.findall(r"[a-zäöüéèàç]+", t.lower()))
            for key, syns in TITLE_SYNONYMS.items():
                if set(key.split()) <= t_tokens:
                    tier1.extend(s for s in syns if s not in tier1)

        # Tier 2: Core CV Domains & Level-2 Ontology Capabilities (with EN/DE/FR aliases)
        tier2 = []
        if industry:
            clean_ind = industry.split('&')[0].strip()
            if clean_ind not in tier2:
                tier2.append(clean_ind)
        if sector and sector not in tier2:
            tier2.append(sector)

        # Pull Level-2 capabilities from UserProfile.competency_matrix
        if profile and getattr(profile, "competency_matrix", None):
            try:
                import json
                matrix = json.loads(profile.competency_matrix) if isinstance(profile.competency_matrix, str) else profile.competency_matrix
                if isinstance(matrix, list):
                    for pillar in matrix:
                        if isinstance(pillar, dict):
                            for item in (pillar.get("items") or []):
                                clean_item = re.sub(r"\s*\([^)]*\)", "", str(item)).strip()
                                if clean_item and len(clean_item) > 2 and clean_item not in tier2:
                                    tier2.append(clean_item)
            except Exception:
                pass

        # Tier 3: Granular Level-3 Skills & Decomposed Tokens from Ontology + UserSkill
        tier3 = []
        try:
            skills = db.query(UserSkill).filter(UserSkill.user_id == user_id).all()
            for s in skills:
                if (getattr(s, 'category', None) or '').lower() == 'language':
                    continue
                name = (getattr(s, 'skill_name', '') or getattr(s, 'name', '')).strip()
                if not name or len(name) <= 2:
                    continue
                lvl = getattr(s, 'ontology_level', 3) or 3
                if lvl == 2:
                    # Also register short phrase in Tier 2
                    base_cap = re.sub(r"\s*\([^)]*\)", "", name).strip()
                    if base_cap and len(base_cap.split()) <= 4 and base_cap not in tier2:
                        tier2.append(base_cap)
                if name not in tier3:
                    tier3.append(name)
                # Extract parenthetical acronyms / tools (e.g. "Target Operating Model (TOM)" -> "TOM")
                for paren in re.findall(r"\(([^)]+)\)", name):
                    for sub in re.split(r"[/,|&]+", paren):
                        sub_c = sub.strip()
                        if 2 < len(sub_c) <= 25 and sub_c not in tier3:
                            tier3.append(sub_c)
        except Exception:
            pass
        # No fallback skills: an empty tier is the truth about a sparse profile.

        # LinkedIn f_E seniority filter (1 internship, 2 entry, 3 associate,
        # 4 mid-senior, 5 director, 6 executive), from the target's own level.
        # Unknown level -> no filter, rather than assuming a senior one.
        exp_lower = (exp_level or "").lower()
        if "executive" in exp_lower or "c-level" in exp_lower or "director" in exp_lower:
            linkedin_f_e = "5,6"
        elif "mid-senior" in exp_lower or "senior" in exp_lower:
            linkedin_f_e = "4,5"
        elif "associate" in exp_lower or "entry" in exp_lower:
            linkedin_f_e = "1,2,3"
        else:
            linkedin_f_e = ""

        return {
            "user_id": user_id,
            "target_role": target_role,
            "tier1_keywords": tier1,
            "tier2_keywords": tier2,
            "tier3_keywords": tier3,
            "exclusion_keywords": WORKER_EXCLUSION_KEYWORDS,
            "linkedin_seniority_codes": linkedin_f_e,
            "country": location,
            "experience_level": exp_level,
        }
