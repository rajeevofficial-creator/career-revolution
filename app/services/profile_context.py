"""
Profile Context — the one place the user's master data is assembled.

Two consumers need "everything we know about this person", and they must agree:

  * **generation** — what the CV/cover-letter writer is allowed to draw on
  * **grounding**  — what a generated claim is checked against

Building those separately is what produced the defect this module exists to fix.
`job_preparation_agent` assembled its own view inline, and that view silently
dropped most of the profile:

    skills      filtered to `category == 'technical'`
    strengths   filtered to `category == 'soft'` — a category NOTHING writes,
                so strengths was always an empty list
    education   queried from the database, then never added to the dict
    languages   never read at all
    certifications  never read at all

Measured on a real profile: 44 skills held, 33 reached the generator, 0 of those
33 came from an uploaded document — because the document import path writes
`category = NULL` and the filter excluded every one of them. Uploading a new CV
appeared to work and changed nothing about the documents produced.

Why the two views come from one function
----------------------------------------
If grounding used the generator's narrow view, a *true* statement would be
flagged as a fabrication. The observed case: a letter said "fluent in English and
German". German is genuinely in the profile — as a `language` skill — but the
generator's view never passed languages, so a naive check would have called a
true claim invented. A grounding gate that cries wolf on real credentials gets
switched off within a week, so it must see at least as much as the writer did.

`build_master_context()` is what the writer may use.
`build_grounding_corpus()` is what a claim is checked against, and is a superset:
it includes free-text achievement and description fields that are unsuitable as
writing input but are perfectly good evidence that the user really did something.
"""

import logging
import re
from typing import Any, Dict, List, Optional, Set

from sqlalchemy.orm import Session

from app.models.database import (
    User,
    UserEducation,
    UserExperience,
    UserProfile,
    UserSkill,
)

logger = logging.getLogger(__name__)

# Categories that describe a hard, citable capability. `None` is included
# deliberately: the document import path does not set a category, and "we did not
# label it" is not a reason to pretend the user lacks the skill (§0.2 rule 5).
TECHNICAL_CATEGORIES = {"technical", "tool", "platform", "domain", None, ""}
SOFT_CATEGORIES = {"soft", "leadership", "interpersonal"}
LANGUAGE_CATEGORIES = {"language"}
CERTIFICATION_CATEGORIES = {"certification", "certificate", "qualification"}


def _norm(cat: Optional[str]) -> Optional[str]:
    return cat.strip().lower() if isinstance(cat, str) and cat.strip() else None


def _year(d) -> str:
    try:
        return d.strftime("%Y")
    except Exception:
        return ""


def build_master_context(db: Session, user_id: int) -> Dict[str, Any]:
    """
    Everything the document writer may legitimately draw on.

    Reads the database on every call — no caching anywhere in this module, so a
    profile edit or a freshly processed CV is visible to the next generation
    without any invalidation step.
    """
    user = db.query(User).filter(User.id == user_id).first()
    profile = db.query(UserProfile).filter(UserProfile.user_id == user_id).first()
    skills = db.query(UserSkill).filter(UserSkill.user_id == user_id).all()
    experiences = db.query(UserExperience).filter(UserExperience.user_id == user_id).all()
    education = db.query(UserEducation).filter(UserEducation.user_id == user_id).all()

    buckets: Dict[str, List[str]] = {
        "technical": [], "soft": [], "languages": [], "certifications": [],
    }
    for s in skills:
        name = (s.skill_name or "").strip()
        if not name:
            continue
        cat = _norm(s.category)
        if cat in LANGUAGE_CATEGORIES:
            buckets["languages"].append(name)
        elif cat in CERTIFICATION_CATEGORIES:
            buckets["certifications"].append(name)
        elif cat in SOFT_CATEGORIES:
            buckets["soft"].append(name)
        else:
            # Includes category=None — see TECHNICAL_CATEGORIES.
            buckets["technical"].append(name)

    # Load the user's 3-Pillar Executive Competency Matrix (or default standard matrix)
    competency_matrix: List[Dict[str, Any]] = []
    if profile and getattr(profile, "competency_matrix", None):
        try:
            import json as _json
            raw_m = (
                _json.loads(profile.competency_matrix)
                if isinstance(profile.competency_matrix, str)
                else profile.competency_matrix
            )
            if isinstance(raw_m, list):
                competency_matrix = [
                    {"pillar": str(p.get("pillar") or ""), "items": list(p.get("items") or [])}
                    for p in raw_m
                    if isinstance(p, dict) and p.get("pillar")
                ]
        except Exception:
            competency_matrix = []

    if not competency_matrix:
        competency_matrix = [
            {
                "pillar": "Executive IT Leadership & Governance",
                "items": [
                    "Target Operating Model (TOM)",
                    "IT Financial Governance (Capex/Opex/TCO)",
                    "Enterprise Risk & Compliance (ISO 27001, NIS2, DORA, GDPR, FINMA)",
                    "C-Suite & Board Advisory",
                ],
            },
            {
                "pillar": "Enterprise Platforms & Operations",
                "items": [
                    "ServiceNow (ITSM/ITOM/ITBM/CSM)",
                    "SAP S/4HANA & Oracle ERP Rollouts",
                    "Global Service Delivery (ITIL)",
                    "M&A / Post-Merger IT Integration",
                ],
            },
            {
                "pillar": "Emerging Tech & AI Architecture",
                "items": [
                    "Autonomous Multi-Agent Systems",
                    "LangGraph, RAG, LLMOps & FinOps",
                    "M365 Copilot Rollout",
                    "Zero-Trust Architecture",
                ],
            },
        ]

    return {
        "name": user.full_name if user else "",
        "summary": (profile.summary if profile else "") or "",
        "current_title": (profile.current_job_title if profile else "") or "",
        "target_title": (profile.desired_job_title if profile else "") or "",
        "location": (profile.location if profile else "") or "",
        "work_auth": (profile.work_auth if profile else "") or "",
        "nationality": (profile.nationality if profile else "") or "",

        "competency_matrix": competency_matrix,
        "skills": buckets["technical"],
        # Emitted only when the profile actually has them. An empty list told the
        # writer "this person has no soft strengths", which was never true — it
        # was a filter matching a category nothing writes.
        "strengths": buckets["soft"],
        "languages": buckets["languages"],
        "certifications": buckets["certifications"],

        "experience": [
            (lambda e, st: {
                "id": e.id,
                "role": e.position,
                "company": e.company,
                "location": e.location,
                "dates": f"{_year(e.start_date)} - "
                         f"{_year(e.end_date) if e.end_date else 'Present'}",
                "description": st["clean_description"],
                "role_progression": st["role_progression"],
                "client_engagements": st["client_engagements"],
                "bullets": (
                    st["general_bullets"] if st["client_engagements"]
                    else [
                        b.strip().lstrip("•-* ").strip()
                        for b in ((st["clean_description"] or "").split("\n") + (e.achievements or "").split("\n"))
                        if b and b.strip().lstrip("•-* ").strip()
                    ]
                ),
                "achievements": (e.achievements or "").split("\n") if e.achievements else [],
            })(e, __import__("app.services.experience_structure", fromlist=["enrich_experience_structure"]).enrich_experience_structure(e))
            for e in experiences
        ],
        # Previously fetched and discarded, so degrees could never be cited — and
        # a grounding check would have called them fabrications.
        "education": [
            {
                "institution": ed.institution,
                "degree": ed.degree,
                "field": ed.field_of_study,
                "dates": f"{_year(ed.start_date)} - "
                         f"{_year(ed.end_date) if ed.end_date else 'Present'}",
                "grade": ed.grade,
            }
            for ed in education
        ],
    }


def profile_coverage(db: Session, user_id: int) -> Dict[str, int]:
    """
    What the writer received, for diagnostics. Used by tests and by the banner
    check so "your new CV changed nothing" is detectable rather than mysterious.
    """
    ctx = build_master_context(db, user_id)
    return {
        "skills": len(ctx["skills"]),
        "strengths": len(ctx["strengths"]),
        "languages": len(ctx["languages"]),
        "certifications": len(ctx["certifications"]),
        "experience": len(ctx["experience"]),
        "education": len(ctx["education"]),
        "skills_in_db": db.query(UserSkill).filter(UserSkill.user_id == user_id).count(),
    }


# ── Grounding corpus ─────────────────────────────────────────────────────────

def build_grounding_corpus(db: Session, user_id: int) -> str:
    """
    Every piece of text that could legitimately support a claim.

    A superset of `build_master_context()`. Free-text achievement and description
    fields are poor writing input (unstructured, inconsistent) but excellent
    evidence: if the user's experience description mentions GDPR, a letter citing
    GDPR is grounded even though "GDPR" is not a skill row.
    """
    ctx = build_master_context(db, user_id)
    parts: List[str] = [
        ctx["name"], ctx["summary"], ctx["current_title"], ctx["target_title"],
        ctx["location"], ctx["work_auth"], ctx["nationality"],
    ]
    parts += ctx["skills"] + ctx["strengths"] + ctx["languages"] + ctx["certifications"]
    for p in ctx.get("competency_matrix") or []:
        if isinstance(p, dict):
            parts.append(p.get("pillar") or "")
            parts.extend(p.get("items") or [])

    for e in ctx["experience"]:
        parts += [e.get("role") or "", e.get("company") or "",
                  e.get("location") or "", e.get("dates") or ""]
        parts += [b for b in e.get("bullets", []) if b]
        parts += [a for a in e.get("achievements", []) if a]
        for eng in e.get("client_engagements", []) or []:
            if isinstance(eng, dict):
                parts.append(eng.get("client") or "")
                parts.append(eng.get("role") or "")
                parts.extend(b for b in (eng.get("bullets") or []) if b)
        for prog in e.get("role_progression", []) or []:
            if isinstance(prog, dict):
                parts.append(prog.get("title") or "")

    for ed in ctx["education"]:
        parts += [ed.get("institution") or "", ed.get("degree") or "",
                  ed.get("field") or "", ed.get("grade") or ""]

    # Raw experience/education rows carry fields the structured view drops
    # (skills_used, achievements on education), and they are valid evidence.
    for e in db.query(UserExperience).filter(UserExperience.user_id == user_id).all():
        parts.append(e.skills_used or "")
    for ed in db.query(UserEducation).filter(UserEducation.user_id == user_id).all():
        parts.append(ed.achievements or "")

    return "\n".join(p for p in parts if p)


def build_grounding_terms(db: Session, user_id: int) -> Set[str]:
    """
    The corpus reduced to lower-cased word tokens, for whole-token matching.

    Whole tokens, never substrings (§5 invariant 4): `"pms" in text` also matches
    inside unrelated words, and `"pos"` matches "post", "position", "proposed".
    Getting this wrong is what made an earlier grounding spot-check report a
    fabricated claim as verified.
    """
    corpus = build_grounding_corpus(db, user_id).lower()
    return set(re.findall(r"[a-z0-9][a-z0-9+#./-]*", corpus))
