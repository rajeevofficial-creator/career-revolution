"""
Market Intelligence & Profile Alignment Service.

Extracts market demand signals across cohorts of downloaded job opportunities
(e.g., "All Management & Executive roles where AI is mentioned in the body",
"CIO / Head of IT roles", "Digital & Cloud Transformation Leadership") and
compares those empirical signals against the user's Master Profile to propose
grounded profile evolutions (skills, executive summary reframing, experience
bullet enhancements, and evidence prompts).

Design Principles:
1. Two-Stage Extraction (0 LLM cost for cohort scan & prevalence statistics;
   1 optional metered LLM call for executive synthesis + profile gap proposals).
2. Grounded Safety: Never fabricates experience. Categorises every market signal
   into:
     - `matched`: already present in the user's skills or experience text.
     - `reframing`: underlying adjacent evidence exists in the user's experience,
       so we can reframe terminology safely.
     - `evidence_prompt`: high market demand where the profile is silent — asks
       the user to confirm whether they have the experience before adding.
"""

import json
import logging
import re
from collections import Counter
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple

from sqlalchemy.orm import Session

from app.models.database import (
    JobMatch,
    JobOpportunity,
    MarketIntelligenceReport,
    UserEducation,
    UserExperience,
    UserProfile,
    UserSkill,
)
from app.services.llm_analysis import LLMAnalysisService
from app.services.profile import ProfileService

logger = logging.getLogger(__name__)


# ── Role Family Definitions (Axis 1) ─────────────────────────────────────────

ROLE_FAMILIES: Dict[str, Dict[str, Any]] = {
    "management_exec": {
        "label": "All Management & Executive Roles (Manager, Head, Director, VP, C-Level)",
        "title_patterns": [
            r"\b(cio|cto|cdo|ciso|coo|ceo|chief)\b",
            r"\b(vp|vice president|svp|evp|avp)\b",
            r"\b(director|direktor|directeur|head of|head|bereichsleiter|abteilungsleiter)\b",
            r"\b(manager|management|lead|leader|teamlead|teamleiter|leiter|leiterin|programmleiter|practice lead)\b",
            r"\b(principal|partner|executive)\b",
        ],
        "levels": {"Executive", "Director", "Mid-Senior Level"},
    },
    "executive_only": {
        "label": "Executive & Director Only (CIO, CTO, CDO, VP, Head of, Director)",
        "title_patterns": [
            r"\b(cio|cto|cdo|ciso|coo|ceo|chief)\b",
            r"\b(vp|vice president|svp|evp|avp)\b",
            r"\b(director|direktor|directeur|head of|bereichsleiter)\b",
        ],
        "levels": {"Executive", "Director"},
    },
    "it_leadership": {
        "label": "CIO / Head of IT / Technology Leadership",
        "title_patterns": [
            r"\b(cio|cto|chief information|chief technology|chief digital)\b",
            r"\b(head of it|it director|director of it|director it|vp it|vp technology|head of technology)\b",
            r"\b(head of digital|head of infrastructure|head of enterprise|head of service delivery|it-leiter|leiter it)\b",
            r"\b(it management|it operations manager|enterprise architect|head of architecture)\b",
        ],
        "levels": {"Executive", "Director"},
    },
    "ai_data_leadership": {
        "label": "AI, Data & Digital Leadership Roles",
        "title_patterns": [
            r"\b(ai|artificial intelligence|genai|ki|data|analytics|digital|machine learning|automation)\b",
        ],
        "require_mgmt": True,
        "levels": {"Executive", "Director", "Mid-Senior Level"},
    },
    "all_roles": {
        "label": "All Roles (Any Seniority)",
        "title_patterns": [],
        "levels": set(),
    },
}


# ── Theme / Concept Clusters (Axis 2 — Multilingual EN/DE/FR) ────────────────

THEME_PRESETS: Dict[str, Dict[str, Any]] = {
    "ai_in_business": {
        "label": "Artificial Intelligence, GenAI & Automation (Mentioned Anywhere)",
        "description": "Finds roles where AI, GenAI, LLMs, Copilot, Machine Learning, or Intelligent Automation are mentioned in the title or job description.",
        "patterns": [
            r"\b(ai|artificial intelligence|genai|generative ai|agentic ai|llm|llms|large language model)\b",
            r"\b(machine learning|deep learning|copilot|openai|rag|mlops|ai strategy|ai governance|ai adoption)\b",
            r"\b(künstliche intelligenz|kuenstliche intelligenz|\bki\b|intelligence artificielle)\b",
            r"\b(intelligent automation|hyperautomation|cognitive)\b",
        ],
    },
    "cio_it_strategy": {
        "label": "CIO / IT Strategy, Governance & Operating Model",
        "description": "Finds roles focused on IT strategy, operating models, IT governance, vendor/outsourcing management, and enterprise architecture.",
        "patterns": [
            r"\b(it strategy|it-strategie|technology strategy|digital strategy)\b",
            r"\b(it governance|target operating model|operating model|enterprise architecture)\b",
            r"\b(it budget|p&l|cost optimization|vendor management|outsourcing|offshoring|nearshoring)\b",
            r"\b(cio|chief information officer|head of it|it director|it transformation)\b",
        ],
    },
    "digital_cloud_erp": {
        "label": "Digital Transformation, Cloud & ERP Modernization",
        "description": "Finds roles driving enterprise cloud migration, ERP/S4HANA transformation, M&A integration, or global platform modernization.",
        "patterns": [
            r"\b(digital transformation|digitale transformation|cloud transformation|cloud migration)\b",
            r"\b(erp|s/4hana|sap|servicenow|workday|salesforce)\b",
            r"\b(m&a|post-merger|carve-out|integration|modernization|legacy transformation)\b",
        ],
    },
    "cyber_risk_compliance": {
        "label": "Cybersecurity, Data Protection, DORA & AI/IT Risk",
        "description": "Finds roles emphasizing information security, data privacy, regulatory compliance (FINMA, GDPR, DORA, ISO 27001), and operational resilience.",
        "patterns": [
            r"\b(cybersecurity|cyber security|information security|infosec|ciso)\b",
            r"\b(data protection|data privacy|gdpr|dsgvo|finma|dora|iso 27001|nis2|sox)\b",
            r"\b(it risk|operational resilience|business continuity|grc)\b",
        ],
    },
    "any_theme": {
        "label": "All Topics (No Theme Filter — Rely on Role Family / Custom Keywords)",
        "description": "Analyzes all jobs in the selected Role Family without restricting to a specific theme.",
        "patterns": [],
    },
}


# ── Curated Executive & Technical Competency Taxonomy ────────────────────────
# Each item has: canonical name, category, and regex patterns to detect in job text
# and in the user's profile.

COMPETENCY_TAXONOMY: List[Dict[str, Any]] = [
    # AI & Data
    {
        "name": "AI Strategy & Roadmap",
        "category": "AI & Data Leadership",
        "patterns": [r"\b(ai strategy|ai roadmap|ki-strategie|ai vision|ai transformation|ai adoption|ai value)\b"],
    },
    {
        "name": "Generative AI / LLMs / Copilot",
        "category": "AI & Data Leadership",
        "patterns": [r"\b(generative ai|genai|gen ai|llm|llms|large language model|copilot|openai|chatgpt|rag|agentic)\b"],
    },
    {
        "name": "AI Governance, Ethics & EU AI Act",
        "category": "AI & Data Leadership",
        "patterns": [r"\b(ai governance|responsible ai|ai ethics|eu ai act|ai risk|ai compliance|ai policy)\b"],
    },
    {
        "name": "Data Strategy, Governance & Analytics",
        "category": "AI & Data Leadership",
        "patterns": [r"\b(data strategy|data governance|data mesh|data platform|business intelligence|advanced analytics|data quality|master data)\b"],
    },
    {
        "name": "Machine Learning & MLOps",
        "category": "AI & Data Leadership",
        "patterns": [r"\b(machine learning|mlops|data science|predictive|deep learning|databricks|snowflake)\b"],
    },
    {
        "name": "Intelligent Automation & RPA",
        "category": "AI & Data Leadership",
        "patterns": [r"\b(intelligent automation|hyperautomation|rpa|process automation|uipath|power automate)\b"],
    },
    # Executive IT & Governance
    {
        "name": "IT Strategy & Target Operating Model (TOM)",
        "category": "Executive Leadership",
        "patterns": [r"\b(it strategy|it-strategie|technology strategy|operating model|target operating model|\btom\b)\b"],
    },
    {
        "name": "Digital Transformation & Change Management",
        "category": "Executive Leadership",
        "patterns": [r"\b(digital transformation|digitale transformation|change management|organizational change|business transformation|cultural change)\b"],
    },
    {
        "name": "C-Level / Board Stakeholder Management",
        "category": "Executive Leadership",
        "patterns": [r"\b(c-level|c-suite|board of directors|executive committee|exco|steering committee|senior stakeholders)\b"],
    },
    {
        "name": "P&L, IT Budget & FinOps / Cost Optimization",
        "category": "Executive Leadership",
        "patterns": [r"\b(p&l|it budget|budget responsibility|budgetverantwortung|cost optimization|finops|tco|roi|business case)\b"],
    },
    {
        "name": "Vendor Management, Sourcing & Offshoring",
        "category": "Executive Leadership",
        "patterns": [r"\b(vendor management|supplier management|third-party|outsourcing|nearshoring|offshoring|procurement|contract negotiation|sla)\b"],
    },
    {
        "name": "M&A IT Integration & Carve-Outs",
        "category": "Executive Leadership",
        "patterns": [r"\b(m&a|mergers and acquisitions|post-merger|pmi|carve-out|divestiture|due diligence)\b"],
    },
    {
        "name": "Global / Matrix Team Leadership",
        "category": "Executive Leadership",
        "patterns": [
            r"\b(global team[s]?|matrix (?:team[s]?|organization|organisation|leadership|management|structure)?|matrix\b|cross-border team[s]?|cross-border|cross-functional|cross-divisional|interdisciplinary|distributed team[s]?|people leadership|team leadership|talent development|managing team[s]?)\b"
        ],
    },
    # Enterprise Platforms & Architecture
    {
        "name": "Enterprise Architecture (TOGAF / API / Microservices)",
        "category": "Architecture & Platforms",
        "patterns": [r"\b(enterprise architecture|enterprise architect|solution architecture|togaf|microservices|api-first|integration architecture)\b"],
    },
    {
        "name": "Cloud Platforms (Azure / AWS / GCP)",
        "category": "Architecture & Platforms",
        "patterns": [r"\b(azure|aws|amazon web services|google cloud|gcp|multi-cloud|hybrid cloud|cloud-native|cloud migration)\b"],
    },
    {
        "name": "SAP / S/4HANA / ERP Transformation",
        "category": "Architecture & Platforms",
        "patterns": [r"\b(sap|s/4hana|s4hana|\berp\b|oracle erp|dynamics 365)\b"],
    },
    {
        "name": "ServiceNow & IT Service Management (ITIL / ITSM)",
        "category": "Architecture & Platforms",
        "patterns": [r"\b(servicenow|itil|itsm|service delivery|service management|incident management)\b"],
    },
    {
        "name": "CRM & Digital Workplace (Salesforce / M365)",
        "category": "Architecture & Platforms",
        "patterns": [r"\b(salesforce|\bcrm\b|microsoft 365|m365|sharepoint|digital workplace)\b"],
    },
    # Delivery, Risk & Compliance
    {
        "name": "Agile / SAFe / Product Operating Model",
        "category": "Delivery & Governance",
        "patterns": [r"\b(agile|scrum|safe|scaled agile|kanban|product management|product owner|devops|devsecops)\b"],
    },
    {
        "name": "Program & Portfolio Management (PMO)",
        "category": "Delivery & Governance",
        "patterns": [r"\b(program management|programme management|portfolio management|\bpmo\b|project governance|prince2|pmp)\b"],
    },
    {
        "name": "Cybersecurity, ISO 27001 & NIS2 / DORA",
        "category": "Delivery & Governance",
        "patterns": [r"\b(cybersecurity|cyber security|information security|iso 27001|nist|dora|nis2|zero trust|soc)\b"],
    },
    {
        "name": "Data Privacy & Regulatory Compliance (GDPR / FINMA / GxP)",
        "category": "Delivery & Governance",
        "patterns": [r"\b(gdpr|dsgvo|data protection|data privacy|finma|gxp|fda|sox|regulatory compliance|audit)\b"],
    },
]

LANGUAGE_PATTERNS = [
    ("English", r"\b(english|englisch|anglais)\b"),
    ("German", r"\b(german|deutsch|allemand)\b"),
    ("French", r"\b(french|französisch|français|francais)\b"),
    ("Italian", r"\b(italian|italienisch|italien)\b"),
]


class MarketIntelligenceService:
    """Builds market cohorts from stored jobs, extracts demand statistics, and aligns the user's profile."""

    def __init__(self, db: Session):
        self.db = db
        self.llm = LLMAnalysisService()
        self.profile_svc = ProfileService()

    # ── 1. Cohort Filtering (0 LLM Cost) ─────────────────────────────────────

    def _matches_role_family(self, title: str, exp_level: Optional[str], role_family: str) -> bool:
        spec = ROLE_FAMILIES.get(role_family) or ROLE_FAMILIES["management_exec"]
        if role_family == "all_roles":
            return True

        t_low = (title or "").lower()
        patterns = spec.get("title_patterns") or []

        if spec.get("require_mgmt"):
            mgmt_pats = ROLE_FAMILIES["management_exec"]["title_patterns"]
            is_mgmt = any(re.search(p, t_low) for p in mgmt_pats) or (exp_level in ("Executive", "Director"))
            if not is_mgmt:
                return False

        if patterns:
            if any(re.search(p, t_low) for p in patterns):
                return True

        # For general management_exec or executive_only, also check inferred experience_level
        if role_family in ("management_exec", "executive_only") and exp_level in spec.get("levels", set()):
            # Avoid matching pure individual contributor titles unless title also signals leadership
            ic_guard = r"\b(intern|praktikant|junior|working student|werkstudent|apprentice|lehrstelle)\b"
            if not re.search(ic_guard, t_low):
                return True

        return False

    def _matches_theme(self, text: str, theme_key: str, custom_keywords: Optional[str] = None) -> Tuple[bool, List[str]]:
        t_low = (text or "").lower()
        matched_signals: List[str] = []

        preset = THEME_PRESETS.get(theme_key) or THEME_PRESETS["any_theme"]
        patterns = preset.get("patterns") or []

        if patterns:
            for pat in patterns:
                m = re.search(pat, t_low)
                if m:
                    matched_signals.append(m.group(0))
            if not matched_signals and not custom_keywords:
                return False, []

        if custom_keywords and custom_keywords.strip():
            # Split by comma or OR; support multi-word phrases or tokens
            raw_terms = [k.strip().lower() for k in re.split(r"[,;|]+", custom_keywords) if k.strip()]
            custom_hits = []
            for term in raw_terms:
                if re.search(r"(?<!\w)" + re.escape(term) + r"(?!\w)", t_low):
                    custom_hits.append(term)
            if raw_terms and not custom_hits:
                # If theme also had no patterns, or user explicitly supplied custom filter, require at least one hit
                if not matched_signals:
                    return False, []
            matched_signals.extend(custom_hits)

        return True, list(dict.fromkeys(matched_signals))

    def build_cohort(
        self,
        user_id: int,
        role_family: str = "management_exec",
        theme_key: str = "ai_in_business",
        title_keywords: Optional[str] = None,
        body_keywords: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        Scan the market corpus (open + recently closed jobs) and return the matching cohort
        along with deterministic competency prevalence and profile gap stats.
        """
        # The market corpus (job_retention): open jobs and jobs closed within
        # MARKET_CORPUS_DAYS. A closed job's requirements are still market
        # evidence; reading only open ones shrank this view whenever a job closed.
        from app.services.job_retention import market_corpus
        live_jobs = market_corpus(self.db).all()
        matches_by_opp = {
            m.job_opportunity_id: m.alignment_score
            for m in self.db.query(JobMatch).filter(JobMatch.user_id == user_id).all()
        }

        title_kw_list = [
            k.strip().lower()
            for k in re.split(r"[,;|]+", title_keywords or "")
            if k.strip()
        ]

        cohort_jobs: List[Tuple[JobOpportunity, List[str], Optional[int]]] = []

        for job in live_jobs:
            title = job.title or ""
            body = job.description_clean or job.description or ""
            combined = f"{title}\n{body}"

            if not self._matches_role_family(title, job.experience_level, role_family):
                continue

            if title_kw_list:
                t_low = title.lower()
                if not any(kw in t_low for kw in title_kw_list):
                    continue

            ok, signals = self._matches_theme(combined, theme_key, body_keywords)
            if not ok:
                continue

            score = matches_by_opp.get(job.id)
            cohort_jobs.append((job, signals, score))

        # Sort cohort by alignment score desc, then completeness/description length
        cohort_jobs.sort(
            key=lambda item: (
                item[2] if item[2] is not None else -1,
                len(item[0].description_clean or item[0].description or ""),
            ),
            reverse=True,
        )

        return {
            "total_live_scanned": len(live_jobs),
            "cohort_items": cohort_jobs,
        }

    # ── 2. Deterministic Corpus & Profile Gap Aggregation (0 LLM Cost) ───────

    def _get_user_corpus(self, user_id: int) -> Dict[str, Any]:
        profile = self.db.query(UserProfile).filter(UserProfile.user_id == user_id).first()
        skills = self.db.query(UserSkill).filter(UserSkill.user_id == user_id).all()
        experiences = (
            self.db.query(UserExperience)
            .filter(UserExperience.user_id == user_id)
            .order_by(UserExperience.start_date.desc())
            .all()
        )
        educations = self.db.query(UserEducation).filter(UserEducation.user_id == user_id).all()

        skill_names = [s.skill_name for s in skills if s.skill_name]
        summary_text = (profile.summary or "") if profile else ""
        desired_title = (profile.desired_job_title or "") if profile else ""

        exp_entries = []
        exp_blobs = []
        for e in experiences:
            desc = f"{e.position or ''} at {e.company or ''}: {e.description or ''} {e.achievements or ''}"
            exp_blobs.append(desc)
            exp_entries.append({
                "id": e.id,
                "company": e.company,
                "position": e.position,
                "is_current": e.is_current,
                "description": (e.description or "")[:500],
                "achievements": (e.achievements or "")[:500],
            })

        full_profile_text = " ".join([
            desired_title,
            summary_text,
            " ".join(skill_names),
            " ".join(exp_blobs),
        ]).lower()

        matrix_terms = []
        if profile and getattr(profile, "competency_matrix", None):
            try:
                m_data = json.loads(profile.competency_matrix) if isinstance(profile.competency_matrix, str) else profile.competency_matrix
                for p in (m_data or []):
                    if isinstance(p, dict):
                        matrix_terms.append(p.get("pillar") or "")
                        matrix_terms.extend(p.get("items") or [])
            except Exception:
                pass
        skills_summary_text = " ".join([desired_title, summary_text, " ".join(skill_names), " ".join(matrix_terms)]).lower()
        exp_only_text = " ".join(exp_blobs).lower()

        return {
            "profile": profile,
            "skill_names": skill_names,
            "summary": summary_text,
            "desired_title": desired_title,
            "experiences": exp_entries,
            "educations": [f"{ed.degree} - {ed.institution}" for ed in educations],
            "full_text": full_profile_text,
            "front_door_text": skills_summary_text,
            "experience_text": exp_only_text,
        }

    def compute_cohort_statistics(
        self,
        user_id: int,
        cohort_items: List[Tuple[JobOpportunity, List[str], Optional[int]]],
        total_live_scanned: int,
    ) -> Dict[str, Any]:
        n = len(cohort_items)
        user_data = self._get_user_corpus(user_id)

        if n == 0:
            return {
                "cohort_size": 0,
                "total_live_scanned": total_live_scanned,
                "enriched_count": 0,
                "avg_alignment_score": None,
                "competencies": [],
                "top_decision_keywords": [],
                "languages": [],
                "top_companies": [],
                "sample_jobs": [],
                "gap_summary": {"matched": 0, "reframing": 0, "missing": 0},
            }

        scores = [s for _, _, s in cohort_items if s is not None]
        avg_score = int(round(sum(scores) / len(scores))) if scores else None
        enriched_count = sum(
            1 for job, _, _ in cohort_items
            if len(job.description_clean or job.description or "") > 250
        )

        # Evaluate each competency across the cohort and against the user's profile
        competency_rows: List[Dict[str, Any]] = []
        matched_cnt = reframing_cnt = missing_cnt = 0

        try:
            from app.services.ontology import OntologyService
            active_taxonomy = OntologyService.get_competency_taxonomy(self.db) or COMPETENCY_TAXONOMY
        except Exception:
            active_taxonomy = COMPETENCY_TAXONOMY

        from app.services.job_refinement import (
            calibrate_seniority_tier,
            score_capability_in_sections,
            segment_job_sections,
        )

        # Pre-segment all cohort jobs into Mission (2.5x), Core (1.8x), and Nice-to-Have (0.7x)
        # and compute Seniority Calibration (L1–L4 + Action Verb Altitude)
        job_sections_cache: Dict[int, Dict[str, str]] = {}
        job_seniority_cache: Dict[int, Dict[str, Any]] = {}
        seniority_distribution: Dict[str, int] = {"L1": 0, "L2": 0, "L3": 0, "L4": 0}

        for job, _, _ in cohort_items:
            body_txt = (job.description_clean or job.description or "")[:6000]
            job_sections_cache[job.id] = segment_job_sections(job.title or "", body_txt)
            sen_info = calibrate_seniority_tier(job.title or "", body_txt, job.experience_level)
            job_seniority_cache[job.id] = sen_info
            tier_key = sen_info.get("seniority_tier", "L2")
            seniority_distribution[tier_key] = seniority_distribution.get(tier_key, 0) + 1

        for comp in active_taxonomy:
            pats = comp["patterns"]
            hit_jobs = 0
            total_weight = 0.0
            mission_hits = 0
            core_hits = 0
            nice_hits = 0
            example_companies: List[str] = []

            for job, _, _ in cohort_items:
                sections = job_sections_cache.get(job.id) or {"mission": (job.title or "").lower(), "core": "", "nice_to_have": ""}
                sc = score_capability_in_sections(sections, pats)
                if sc["matched"]:
                    hit_jobs += 1
                    total_weight += sc["weight"]
                    prim = sc.get("primary_section")
                    if prim == "mission":
                        mission_hits += 1
                    elif prim == "core":
                        core_hits += 1
                    else:
                        nice_hits += 1

                    if job.company and job.company not in ("Unknown", "") and job.company not in example_companies:
                        if len(example_companies) < 4:
                            example_companies.append(job.company)

            if hit_jobs == 0:
                continue

            pct = int(round(100 * hit_jobs / n))
            avg_weight = round(total_weight / hit_jobs, 2)
            # Determine predominant section importance across the cohort
            if mission_hits >= core_hits and mission_hits >= nice_hits and mission_hits > 0:
                dominant_section = "Role Mission (2.5x)"
            elif core_hits >= nice_hits and core_hits > 0:
                dominant_section = "Core Mandate (1.8x)"
            else:
                dominant_section = "Nice-to-Have (0.7x)"

            in_front_door = any(re.search(p, user_data["front_door_text"]) for p in pats)
            in_experience = any(re.search(p, user_data["experience_text"]) for p in pats)

            if in_front_door:
                profile_status = "matched"
                status_label = "In Profile & Skills"
                matched_cnt += 1
            elif in_experience:
                profile_status = "reframing"
                status_label = "In Work History — Surface in Summary/Skills"
                reframing_cnt += 1
            else:
                profile_status = "missing"
                status_label = "Not Detected in Profile"
                missing_cnt += 1

            competency_rows.append({
                "name": comp["name"],
                "category": comp["category"],
                "standard_source": comp.get("standard_source", "ESCO"),
                "external_uri": comp.get("external_uri"),
                "child_skills": comp.get("child_skills", []),
                "count": hit_jobs,
                "pct": pct,
                "avg_priority_weight": avg_weight,
                "dominant_section": dominant_section,
                "mission_hits": mission_hits,
                "core_hits": core_hits,
                "nice_hits": nice_hits,
                "profile_status": profile_status,
                "status_label": status_label,
                "example_companies": example_companies,
            })

        # Sort by combined market prevalence and section-weighted priority W_i
        competency_rows.sort(key=lambda r: (-r["count"], -r.get("avg_priority_weight", 0.0), r["name"]))

        # Aggregate decision_keywords from Stage 1c refinement
        kw_counter: Counter = Counter()
        for job, _, _ in cohort_items:
            if job.decision_keywords:
                try:
                    kws = json.loads(job.decision_keywords)
                    for k in set(kws):
                        if isinstance(k, str) and len(k) > 2:
                            kw_counter[k] += 1
                except Exception:
                    pass

        top_keywords = []
        for kw, cnt in kw_counter.most_common(24):
            in_prof = kw.lower() in user_data["full_text"]
            top_keywords.append({
                "term": kw,
                "count": cnt,
                "pct": int(round(100 * cnt / n)),
                "in_profile": in_prof,
            })

        # Languages requested
        lang_rows = []
        for lang_name, pat in LANGUAGE_PATTERNS:
            c = sum(
                1 for job, _, _ in cohort_items
                if re.search(pat, f"{job.title or ''}\n{job.description_clean or job.description or ''}".lower())
            )
            if c > 0:
                lang_rows.append({
                    "language": lang_name,
                    "count": c,
                    "pct": int(round(100 * c / n)),
                })
        lang_rows.sort(key=lambda x: -x["count"])

        # Top hiring companies
        comp_counter: Counter = Counter()
        for job, _, _ in cohort_items:
            c_name = (job.company or "").strip()
            if c_name and c_name.lower() not in ("unknown", "company", "n/a", "confidential"):
                comp_counter[c_name] += 1

        top_companies = [
            {"company": name, "count": cnt}
            for name, cnt in comp_counter.most_common(12)
        ]

        # Sample top jobs in cohort
        sample_jobs = []
        for job, signals, score in cohort_items[:20]:
            sen_info = job_seniority_cache.get(job.id) or {}
            sample_jobs.append({
                "id": job.id,
                "title": job.title,
                "company": job.company,
                "location": job.city or job.location or "Switzerland",
                "experience_level": job.experience_level or sen_info.get("experience_level"),
                "seniority_tier": sen_info.get("seniority_tier", "L2"),
                "seniority_label": sen_info.get("seniority_label", "L2: Manager / Principal"),
                "verb_altitude_score": sen_info.get("verb_altitude_score", 0.0),
                "alignment_score": score,
                "matched_signals": signals[:5],
                "application_url": job.application_url,
                "has_full_description": len(job.description_clean or job.description or "") > 250,
            })

        return {
            "cohort_size": n,
            "total_live_scanned": total_live_scanned,
            "enriched_count": enriched_count,
            "avg_alignment_score": avg_score,
            "seniority_distribution": seniority_distribution,
            "competencies": competency_rows,
            "top_decision_keywords": top_keywords,
            "languages": lang_rows,
            "top_companies": top_companies,
            "sample_jobs": sample_jobs,
            "user_experiences": user_data.get("experiences") or [],
            "gap_summary": {
                "matched": matched_cnt,
                "reframing": reframing_cnt,
                "missing": missing_cnt,
            },
        }

    # ── 3. Executive Synthesis & Profile Alignment Proposals (1 LLM Call) ────

    async def synthesize_profile_alignment(
        self,
        user_id: int,
        role_family: str,
        theme_key: str,
        stats: Dict[str, Any],
        cohort_items: List[Tuple[JobOpportunity, List[str], Optional[int]]],
    ) -> Dict[str, Any]:
        """
        Run a single metered LLM call (or deterministic fallback if LLM is
        unavailable/capped) to synthesize:
        1. Executive Market Brief (what companies are really buying in this cohort)
        2. Core Mandates & Employer Pain Points
        3. Grounded Profile Upgrade Proposals:
           - Recommended Target Title / Headline refinement
           - Recommended Executive Summary rewrite (grounded in user's real history)
           - Specific Skills to add to UserSkill
           - Experience Bullet Reframings (mapped to real `experience_id`s)
           - Evidence Discovery Questions (for high-demand gaps where CV is silent)
        """
        user_data = self._get_user_corpus(user_id)

        # Build representative snippets from the richest postings in the cohort
        rich_jobs = [
            (job, signals, score)
            for job, signals, score in cohort_items
            if len(job.description_clean or job.description or "") > 200
        ][:12]
        if not rich_jobs:
            rich_jobs = cohort_items[:12]

        job_snippets = []
        for job, signals, _ in rich_jobs:
            body_excerpt = (job.description_clean or job.description or "")[:450].replace("\n", " ")
            job_snippets.append(
                f"- {job.title} at {job.company} ({job.city or job.location}): {body_excerpt}"
            )

        top_comp_summary = [
            f"{c['name']} ({c['pct']}% of jobs, status={c['profile_status']})"
            for c in (stats.get("competencies") or [])[:15]
        ]

        role_label = (ROLE_FAMILIES.get(role_family) or {}).get("label", role_family)
        theme_label = (THEME_PRESETS.get(theme_key) or {}).get("label", theme_key)

        prompt = f"""
You are an Executive Career Strategist and Swiss Labor Market Intelligence Analyst.

We scanned {stats.get('total_live_scanned', 0)} live jobs and extracted a target cohort of {stats.get('cohort_size', 0)} postings matching:
- Role Family: {role_label}
- Market Theme: {theme_label}

EMPIRICAL COMPETENCY PREVALENCE ACROSS THIS COHORT:
{json.dumps(top_comp_summary, indent=2)}

REPRESENTATIVE JOB EXCERPTS FROM THIS COHORT:
{chr(10).join(job_snippets)}

CANDIDATE'S CURRENT MASTER PROFILE:
- Current Desired Job Title: {user_data['desired_title']}
- Current Executive Summary: {user_data['summary']}
- Current Skills ({len(user_data['skill_names'])}): {", ".join(user_data['skill_names'][:45])}
- Work History (with database IDs):
{json.dumps(user_data['experiences'][:6], indent=2)}

STRICT GROUNDING & INTEGRITY RULES:
1. NEVER invent employers, metrics, degrees, or project history the candidate does not have.
2. Differentiate between:
   a) **Reframing / Terminology Upgrades**: The candidate HAS relevant leadership/technology experience in their Work History, and we can reframe their Executive Summary, Desired Title, or an existing Experience bullet to explicitly surface the market's exact terminology.
   b) **Evidence Prompts**: High-demand market competencies where the candidate's profile is currently silent. Formulate a targeted question asking the candidate if they have done this work so they can add a grounded proof point.

Return ONLY a valid JSON object with this exact schema:
{{
  "market_headline": "1-sentence synthesis of what companies hiring in this cohort are actually looking for",
  "executive_brief": "2-3 sentences explaining how this theme (e.g. AI) shows up across management roles in the current job market",
  "employer_mandates": [
    {{
      "mandate": "Short title of mandate (e.g. Moving GenAI from Pilot to Enterprise Scale)",
      "detail": "1-2 sentences on what employers expect the leader to deliver",
      "prevalence": "High / Medium"
    }}
  ],
  "recommended_desired_title": {{
    "current": "{user_data['desired_title']}",
    "suggested": "Optimized target role title string (can include 2-3 high-impact role synonyms separated by | or /)",
    "rationale": "Why this helps alignment scoring and executive positioning"
  }},
  "recommended_summary": {{
    "suggested": "A 3-4 sentence executive summary grounded 100% in the candidate's real achievements and scale, reframed to foreground the top competencies demanded by this cohort",
    "key_terms_injected": ["list", "of", "market", "terms", "used"],
    "rationale": "How this bridges the candidate's background to the cohort demand"
  }},
  "recommended_skills_to_add": [
    {{
      "skill_name": "Exact skill/keyword to add",
      "category": "technical | leadership | governance",
      "grounding_basis": "Which part of the candidate's existing experience supports adding this skill",
      "market_pct": 45
    }}
  ],
  "experience_bullet_upgrades": [
    {{
      "experience_id": 1,
      "company": "Company Name from candidate's work history",
      "position": "Position from candidate's work history",
      "suggested_bullet": "1 high-impact achievement/responsibility line grounded in that role's real scope, phrased using the cohort's decision vocabulary",
      "target_competency": "Which market demand this addresses"
    }}
  ],
  "evidence_discovery_prompts": [
    {{
      "competency": "High-demand area currently missing from profile",
      "question": "Direct question to ask the user (e.g. 'Have you governed AI/automation use cases, vendor AI clauses, or data platforms in any of your leadership roles?')",
      "suggested_bullet_template": "Draft bullet with [ bracketed placeholders ] the user can fill in if true",
      "target_experience_id": 1,
      "target_company": "Company name from candidate's work history where this proof point best fits",
      "target_position": "Position name from candidate's work history where this proof point best fits"
    }}
  ]
}}
"""

        ai_result: Dict[str, Any] = {}
        if self.llm.is_available() and stats.get("cohort_size", 0) > 0:
            try:
                raw = await self.llm.generate_json(prompt)
                if isinstance(raw, dict) and "error" not in raw and raw.get("market_headline"):
                    ai_result = raw
            except Exception as e:
                logger.warning(f"Market intelligence LLM synthesis fallback triggered: {e}")

        if not ai_result:
            ai_result = self._build_deterministic_synthesis(user_data, role_label, theme_label, stats)

        return self._enrich_synthesis_with_ontology(ai_result)

    def _enrich_synthesis_with_ontology(self, ai_result: Dict[str, Any]) -> Dict[str, Any]:
        """
        Annotate every recommended skill/capability in `recommended_skills_to_add` with its
        exact 3-Tier Ontology destination (Level 2 Executive Competency Matrix Pillar vs.
        Level 3 ATS Skill Bank under a parent Level-2 capability).
        """
        if not isinstance(ai_result, dict):
            return ai_result
        try:
            from app.services.ontology import OntologyService
            rec_skills = ai_result.get("recommended_skills_to_add")
            if isinstance(rec_skills, list):
                for s in rec_skills:
                    if not isinstance(s, dict):
                        continue
                    s_name = (s.get("skill_name") or "").strip()
                    if not s_name:
                        continue
                    info = OntologyService.classify_skill_item(s_name)
                    s["ontology_level"] = info["ontology_level"]
                    s["parent_capability"] = info["parent_capability"]
                    s["target_pillar"] = info["target_pillar"]
                    s["matrix_label"] = info["matrix_label"]
                    s["external_uri"] = info["external_uri"]
        except Exception as e:
            logger.warning(f"Ontology enrichment on market synthesis skipped: {e}")
        return ai_result

    def _build_deterministic_synthesis(
        self,
        user_data: Dict[str, Any],
        role_label: str,
        theme_label: str,
        stats: Dict[str, Any],
    ) -> Dict[str, Any]:
        """Zero-LLM fallback so the feature works even when offline or budget-capped."""
        comps = stats.get("competencies") or []
        top_names = [c["name"] for c in comps[:5]]
        reframing_comps = [c for c in comps if c["profile_status"] == "reframing"]
        missing_comps = [c for c in comps if c["profile_status"] == "missing"]

        skills_to_add = []
        for c in (reframing_comps + missing_comps)[:8]:
            skills_to_add.append({
                "skill_name": c["name"],
                "category": "leadership" if "Leadership" in c["category"] else "technical",
                "grounding_basis": (
                    "Detected in your work history; adding to your explicit Skills list ensures immediate Stage 4 keyword matching."
                    if c["profile_status"] == "reframing"
                    else f"Requested in {c['pct']}% of matching roles — add if part of your executive toolkit."
                ),
                "market_pct": c["pct"],
            })

        first_exp = user_data["experiences"][0] if user_data["experiences"] else None
        exp_upgrades = []
        if first_exp and reframing_comps:
            exp_upgrades.append({
                "experience_id": first_exp["id"],
                "company": first_exp["company"],
                "position": first_exp["position"],
                "suggested_bullet": (
                    f"Directed enterprise technology strategy, {', '.join(c['name'] for c in reframing_comps[:2])}, "
                    f"and cross-functional governance to deliver measurable operational efficiencies."
                ),
                "target_competency": reframing_comps[0]["name"],
            })

        prompts = []
        for c in missing_comps[:4]:
            prompts.append({
                "competency": c["name"],
                "question": f"{c['pct']}% of roles in this cohort look for {c['name']}. Have you led or sponsored initiatives in this area?",
                "suggested_bullet_template": f"Spearheaded {c['name']} across [scope/region], achieving [key business outcome / metric].",
                "target_experience_id": first_exp["id"] if first_exp else None,
                "target_company": first_exp["company"] if first_exp else "",
                "target_position": first_exp["position"] if first_exp else "",
            })

        cur_summary = user_data.get("summary") or ""
        injected_terms = [c["name"] for c in comps[:4]]
        suggested_summary = cur_summary
        if cur_summary and injected_terms:
            suggested_summary = (
                f"{cur_summary.rstrip('.')}Core executive focus spans "
                f"{', '.join(injected_terms[:3])}, aligning global technology operations with business growth."
            )
        elif injected_terms:
            suggested_summary = (
                f"Technology and Transformation Executive with deep expertise in "
                f"{', '.join(injected_terms[:4])}, global IT operations, and stakeholder governance."
            )

        return {
            "market_headline": (
                f"Across {stats.get('cohort_size', 0)} {role_label} postings for '{theme_label}', "
                f"employers prioritize {', '.join(top_names[:3]) or 'strategic leadership'}."
            ),
            "executive_brief": (
                f"Companies hiring in this cohort combine classical executive governance "
                f"(operating model, vendor & budget leadership, transformation) with practical adoption of "
                f"{', '.join(top_names[:4]) or 'emerging technology'}."
            ),
            "employer_mandates": [
                {
                    "mandate": c["name"],
                    "detail": f"Appears in {c['pct']}% ({c['count']} jobs) of the analyzed cohort ({', '.join(c['example_companies'][:3]) or 'multiple employers'}).",
                    "prevalence": "High" if c["pct"] >= 30 else "Medium",
                }
                for c in comps[:4]
            ],
            "recommended_desired_title": {
                "current": user_data.get("desired_title") or "",
                "suggested": user_data.get("desired_title") or "",
                "rationale": "Your own target title; set one under Job Preferences if this is empty.",
            },
            "recommended_summary": {
                "suggested": suggested_summary,
                "key_terms_injected": injected_terms,
                "rationale": "Surfaces the highest-frequency cohort competencies directly in your executive summary.",
            },
            "recommended_skills_to_add": skills_to_add,
            "experience_bullet_upgrades": exp_upgrades,
            "evidence_discovery_prompts": prompts,
        }

    # ── 4. End-to-End Run & Persistence ──────────────────────────────────────

    async def analyze_and_save(
        self,
        user_id: int,
        role_family: str = "management_exec",
        theme_key: str = "ai_in_business",
        title_keywords: Optional[str] = None,
        body_keywords: Optional[str] = None,
        run_llm: bool = True,
    ) -> Dict[str, Any]:
        cohort_res = self.build_cohort(
            user_id=user_id,
            role_family=role_family,
            theme_key=theme_key,
            title_keywords=title_keywords,
            body_keywords=body_keywords,
        )
        cohort_items = cohort_res["cohort_items"]
        total_live = cohort_res["total_live_scanned"]

        stats = self.compute_cohort_statistics(user_id, cohort_items, total_live)

        if run_llm and stats["cohort_size"] > 0:
            ai_synthesis = await self.synthesize_profile_alignment(
                user_id, role_family, theme_key, stats, cohort_items
            )
        else:
            role_label = (ROLE_FAMILIES.get(role_family) or {}).get("label", role_family)
            theme_label = (THEME_PRESETS.get(theme_key) or {}).get("label", theme_key)
            user_data = self._get_user_corpus(user_id)
            ai_synthesis = self._enrich_synthesis_with_ontology(
                self._build_deterministic_synthesis(user_data, role_label, theme_label, stats)
            )

        report = MarketIntelligenceReport(
            user_id=user_id,
            role_family=role_family,
            theme_query=theme_key,
            title_keywords=title_keywords,
            body_keywords=body_keywords,
            cohort_size=stats["cohort_size"],
            total_live_scanned=total_live,
            avg_alignment_before=stats["avg_alignment_score"],
            cohort_stats=json.dumps(stats),
            ai_synthesis=json.dumps(ai_synthesis),
            applied_actions=json.dumps([]),
        )
        self.db.add(report)
        self.db.commit()
        self.db.refresh(report)

        return self.format_report(report)

    @staticmethod
    def format_report(report: MarketIntelligenceReport, db: Optional[Any] = None) -> Dict[str, Any]:
        try:
            stats = json.loads(report.cohort_stats or "{}")
        except Exception:
            stats = {}
        try:
            ai_synthesis = json.loads(report.ai_synthesis or "{}")
            if isinstance(ai_synthesis, dict) and isinstance(ai_synthesis.get("recommended_skills_to_add"), list):
                from app.services.ontology import OntologyService
                for s in ai_synthesis["recommended_skills_to_add"]:
                    if isinstance(s, dict) and s.get("skill_name") and "ontology_level" not in s:
                        info = OntologyService.classify_skill_item(s["skill_name"])
                        s["ontology_level"] = info["ontology_level"]
                        s["parent_capability"] = info["parent_capability"]
                        s["target_pillar"] = info["target_pillar"]
                        s["matrix_label"] = info["matrix_label"]
                        s["external_uri"] = info["external_uri"]
        except Exception:
            ai_synthesis = {}
        try:
            applied = json.loads(report.applied_actions or "[]")
        except Exception:
            applied = []

        if db and "user_experiences" not in stats:
            try:
                from app.models.database import UserExperience
                exps = db.query(UserExperience).filter(UserExperience.user_id == report.user_id).order_by(UserExperience.start_date.desc()).all()
                stats["user_experiences"] = [
                    {"id": e.id, "company": e.company, "position": e.position, "is_current": e.is_current}
                    for e in exps
                ]
            except Exception:
                pass

        return {
            "id": report.id,
            "role_family": report.role_family,
            "role_family_label": (ROLE_FAMILIES.get(report.role_family) or {}).get("label", report.role_family),
            "theme_query": report.theme_query,
            "theme_label": (THEME_PRESETS.get(report.theme_query) or {}).get("label", report.theme_query),
            "title_keywords": report.title_keywords,
            "body_keywords": report.body_keywords,
            "cohort_size": report.cohort_size,
            "total_live_scanned": report.total_live_scanned,
            "avg_alignment_before": report.avg_alignment_before,
            "stats": stats,
            "ai_synthesis": ai_synthesis,
            "applied_actions": applied,
            "created_at": report.created_at.isoformat() if report.created_at else None,
        }

    # ── 5. Apply Selected Profile Upgrades & Re-Score ────────────────────────

    async def apply_profile_upgrades(
        self,
        user_id: int,
        payload: Dict[str, Any],
    ) -> Dict[str, Any]:
        """
        Apply user-approved upgrades to Master Profile (`UserProfile`, `UserSkill`,
        `UserExperience`) and immediately re-score the job catalogue so the user
        sees the alignment improvement.
        """
        changes_applied: List[str] = []

        # 1. Update desired_job_title and/or summary on UserProfile
        profile_updates: Dict[str, Any] = {}
        if payload.get("desired_job_title") and str(payload["desired_job_title"]).strip():
            profile_updates["desired_job_title"] = str(payload["desired_job_title"]).strip()
            changes_applied.append("Updated target role title")

        if payload.get("summary") and str(payload["summary"]).strip():
            profile_updates["summary"] = str(payload["summary"]).strip()
            changes_applied.append("Updated executive summary")

        if profile_updates:
            self.profile_svc.update_user_profile(self.db, user_id, profile_updates)

        # 2. Add selected skills to UserSkill
        skills_to_add = payload.get("skills") or []
        added_skills = 0
        for item in skills_to_add:
            if isinstance(item, str):
                s_name, s_cat = item.strip(), "technical"
            elif isinstance(item, dict):
                s_name = (item.get("skill_name") or item.get("name") or "").strip()
                s_cat = item.get("category") or "technical"
            else:
                continue
            if s_name:
                self.profile_svc.add_skill(self.db, user_id, s_name, category=s_cat, proficiency="expert")
                added_skills += 1
        if added_skills:
            changes_applied.append(f"Added {added_skills} market-aligned skill(s)")
            try:
                from app.services.ontology import OntologyService
                rollup_res = OntologyService.classify_and_link_user_skills(
                    self.db, user_id, auto_promote_rollup=True
                )
                if rollup_res.get("promoted_to_matrix"):
                    changes_applied.append(
                        f"Rolled up {rollup_res['promoted_to_matrix']} Level-2 Capability(ies) into Executive Matrix"
                    )
            except Exception as e:
                logger.warning(f"Ontology roll-up after upgrade skipped: {e}")

        # 3. Append approved experience bullets to UserExperience
        exp_updates = payload.get("experience_bullets") or []
        updated_exps = 0
        for item in exp_updates:
            if not isinstance(item, dict):
                continue
            exp_id = item.get("experience_id")
            bullet = (item.get("bullet") or "").strip()
            if not bullet:
                continue

            exp_row = None
            if exp_id:
                exp_row = (
                    self.db.query(UserExperience)
                    .filter(UserExperience.id == int(exp_id), UserExperience.user_id == user_id)
                    .first()
                )
            if not exp_row:
                # Fallback to most recent experience
                exp_row = (
                    self.db.query(UserExperience)
                    .filter(UserExperience.user_id == user_id)
                    .order_by(UserExperience.start_date.desc())
                    .first()
                )
            if exp_row:
                existing_ach = (exp_row.achievements or "").strip()
                bullet_clean = bullet.lstrip("•-* ").strip()
                if bullet_clean.lower() not in existing_ach.lower():
                    sep = "\n" if existing_ach else ""
                    exp_row.achievements = f"{existing_ach}{sep}• {bullet_clean}"
                    exp_row.updated_at = datetime.utcnow()
                    updated_exps += 1

        if updated_exps:
            self.db.commit()
            changes_applied.append(f"Enhanced {updated_exps} work history entry(ies)")

        # 4. Record applied actions on the report if report_id is passed
        report_id = payload.get("report_id")
        if report_id:
            rep = (
                self.db.query(MarketIntelligenceReport)
                .filter(
                    MarketIntelligenceReport.id == int(report_id),
                    MarketIntelligenceReport.user_id == user_id,
                )
                .first()
            )
            if rep:
                try:
                    prev = json.loads(rep.applied_actions or "[]")
                except Exception:
                    prev = []
                prev.extend(changes_applied)
                rep.applied_actions = json.dumps(prev)
                self.db.commit()

        # 5. Re-align all live jobs against the newly updated Master Profile
        from agents.job_search_agent.job_finder_agent import JobFinderAgent
        finder = JobFinderAgent(self.db)
        align_res = await finder.align_jobs_to_user(user_id)

        # If a report_id was supplied, compute the new cohort average alignment score
        new_cohort_avg = None
        if report_id:
            rep = (
                self.db.query(MarketIntelligenceReport)
                .filter(
                    MarketIntelligenceReport.id == int(report_id),
                    MarketIntelligenceReport.user_id == user_id,
                )
                .first()
            )
            if rep:
                cohort_res = self.build_cohort(
                    user_id=user_id,
                    role_family=rep.role_family,
                    theme_key=rep.theme_query,
                    title_keywords=rep.title_keywords,
                    body_keywords=rep.body_keywords,
                )
                scores = [s for _, _, s in cohort_res["cohort_items"] if s is not None]
                if scores:
                    new_cohort_avg = int(round(sum(scores) / len(scores)))

        return {
            "status": "success",
            "changes_applied": changes_applied,
            "alignment_result": align_res,
            "new_cohort_avg_alignment": new_cohort_avg,
        }
