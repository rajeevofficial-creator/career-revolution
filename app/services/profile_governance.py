"""
Profile Governance Service — Unified Key & Filter Extraction Engine.
Extracts Tier 1 (Titles), Tier 2 (CV Domains), Tier 3 (Strategic Skills),
Seniority Level Constraints, and Role Class Exclusion Lists from UserProfile.
"""

import logging
from typing import Dict, List, Any
from sqlalchemy.orm import Session
from app.models.database import UserProfile, UserSkill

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
        
        target_role = (profile.desired_job_title if profile else None) or "IT Director"
        industry = (profile.industry if profile else None) or "IT Management"
        sector = (profile.sector if profile else None) or "Technology"
        exp_level = (profile.experience_level if profile else None) or "Mid-Senior Level"
        location = (profile.desired_location if profile else None) or "Switzerland"

        # Tier 1: Leadership titles & synonyms
        role_key = target_role.lower().strip()
        tier1 = TITLE_SYNONYMS.get(role_key, [target_role, "Head of IT", "Director IT"])

        # Tier 2: Core CV Domains & Level-2 Ontology Capabilities (with EN/DE/FR aliases)
        tier2 = []
        if industry:
            clean_ind = industry.split('&')[0].strip()
            if clean_ind not in tier2:
                tier2.append(clean_ind)
        if sector and sector not in tier2:
            tier2.append(sector)
        if "Digital Transformation" not in tier2:
            tier2.append("Digital Transformation")

        # Pull Level-2 capabilities from UserProfile.competency_matrix
        if profile and getattr(profile, "competency_matrix", None):
            try:
                import json
                import re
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
            import re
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
        if not tier3:
            tier3 = ["IT Strategy", "Program Management", "IT Operations"]

        # Seniority Level Code Mapping for LinkedIn (f_E filter)
        # 4: Mid-Senior Level, 5: Director, 6: Executive
        exp_lower = exp_level.lower()
        if "executive" in exp_lower or "c-level" in exp_lower:
            linkedin_f_e = "5,6"
        elif "director" in exp_lower:
            linkedin_f_e = "5,6"
        else:
            linkedin_f_e = "4,5,6"

        return {
            "user_id": user_id,
            "target_role": target_role,
            "tier1_keywords": tier1,
            "tier2_keywords": tier2,
            "tier3_keywords": tier3,
            "exclusion_keywords": WORKER_EXCLUSION_KEYWORDS,
            "linkedin_seniority_codes": linkedin_f_e,
            "country": location or "Switzerland",
            "experience_level": exp_level,
        }
