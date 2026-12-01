import base64
import logging
import json
import os
import re
from datetime import datetime
from typing import Dict, Any, Optional, List
from sqlalchemy.orm import Session

from app.models.database import JobOpportunity, JobApplication, User, UserProfile, UserExperience, UserSkill, UserEducation
from app.services.llm_analysis import LLMAnalysisService
from app.services.extraction_service import ExtractionService
from app.services.pdf_service import PDFService
from app.services.linkedin_browser import LinkedInBrowserService
from app.services.job_parser_service import JobParserService
from PIL import Image
import io

logger = logging.getLogger(__name__)


def _upload_root() -> str:
    """The one upload root (`settings.upload_base_path`), read at call time.

    This path was hardcoded as "uploads" here, in the apply agent and in the
    document service, while the setting existed and nothing read it. Four
    roots meant the test suite could not redirect them, so every run wrote
    tailored-CV PDFs into the real user's `uploads/1/applications/1/` — test
    user #1 and the instance owner share an id.
    """
    from app.config import settings
    return settings.upload_base_path or "uploads"

def _profile_titles(profile, user_master) -> list:
    """The candidate's own headline / desired titles: a letter that names one of
    these as the position applied for has named the wrong job."""
    raw = [getattr(profile, "desired_job_title", None) if profile else None,
           getattr(profile, "headline", None) if profile else None,
           (user_master or {}).get("tagline") if isinstance(user_master, dict) else None]
    out = [t for t in raw if t]
    for t in list(out):
        out.extend(x.strip() for x in re.split(r"[|•,;]", t) if x.strip())
    return out


class JobPreparationAgent:
    """Agent for preparing job application materials."""
    
    def __init__(self, db: Session):
        self.db = db
        self.llm = LLMAnalysisService()
        self.extractor = ExtractionService()
        self.pdf_service = PDFService()
        self.parser = JobParserService()

    def _get_image_data_uri(self, file_path: str) -> Optional[str]:
        """Convert a local image file to a Base64 data URI."""
        if not file_path:
            return None
            
        try:
            # Normalize path: remove leading slash and ensure it exists relative to current dir
            clean_path = file_path.lstrip('/')
            abs_path = os.path.abspath(clean_path)
            
            if not os.path.exists(abs_path):
                logger.error(f"Image file not found at: {abs_path}")
                return None
            
            ext = os.path.splitext(abs_path)[1].lower().replace('.', '')
            if ext == 'jpg': ext = 'jpeg'
            
            with open(abs_path, "rb") as image_file:
                # Resize image if it's too large to prevent Playwright timeouts
                img = Image.open(image_file)
                
                # Max dimensions for CV photo (300x300 is plenty for high fidelity)
                max_size = (400, 400)
                if img.width > max_size[0] or img.height > max_size[1]:
                    img.thumbnail(max_size, Image.Resampling.LANCZOS)
                    
                    # Save back to bytes
                    img_byte_arr = io.BytesIO()
                    # Use original format if possible, otherwise JPEG
                    save_format = img.format if img.format else 'JPEG'
                    img.save(img_byte_arr, format=save_format, quality=85)
                    encoded_string = base64.b64encode(img_byte_arr.getvalue()).decode('utf-8')
                else:
                    # Small enough, use original
                    image_file.seek(0)
                    encoded_string = base64.b64encode(image_file.read()).decode('utf-8')
                
                return f"data:image/{ext};base64,{encoded_string}"
        except Exception as e:
            logger.error(f"Error encoding image: {e}")
            return None

    def _normalize_experience_dates(self, experiences: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """Strip month/day info from experience dates, keeping year only (e.g. '2025-01' -> '2025')."""
        def year_only(date_str: str) -> str:
            if not date_str:
                return date_str
            # Replace "YYYY-MM" or "YYYY/MM" with just "YYYY"
            cleaned = re.sub(r'(\d{4})[-/]\d{2}', r'\1', date_str)
            # Replace "Jan 2025" / "January 2025" style
            cleaned = re.sub(r'(?:Jan(?:uary)?|Feb(?:ruary)?|Mar(?:ch)?|Apr(?:il)?|May|Jun(?:e)?|Jul(?:y)?|Aug(?:ust)?|Sep(?:tember)?|Oct(?:ober)?|Nov(?:ember)?|Dec(?:ember)?)\s+(\d{4})', r'\1', cleaned, flags=re.IGNORECASE)
            return cleaned.strip()

        normalized = []
        for exp in experiences:
            exp_copy = dict(exp)
            if 'dates' in exp_copy:
                exp_copy['dates'] = year_only(exp_copy['dates'])
            normalized.append(exp_copy)
        return normalized

    @staticmethod
    def _prioritize_skills_for_job(
        user_skills: List[str],
        job_description: str,
        battle_plan: Optional[Dict[str, Any]] = None,
        structured_intel: Optional[Dict[str, Any]] = None,
    ) -> List[str]:
        """
        Reorder the candidate's grounded skills so job-relevant skills appear first.

        Preserves 100% of `user_skills` (never drops or invents a skill), while
        front-loading exact and token matches against `battle_plan`, `structured_intel`,
        and `job_description` so ATS parsers and 6-second human skimmers see the
        strongest overlap immediately.
        """
        if not user_skills:
            return []

        bp = battle_plan or {}
        si = structured_intel or {}

        priority_terms: List[str] = []
        for lst_key in ("top_skills", "keywords", "tech_stack_tools"):
            for item in (bp.get(lst_key) or []):
                if isinstance(item, str) and item.strip():
                    priority_terms.append(item.strip().lower())
        for lst_key in ("must_have_skills", "tech_stack_tools", "target_vocabulary_keywords"):
            for item in (si.get(lst_key) or []):
                if isinstance(item, str) and item.strip():
                    priority_terms.append(item.strip().lower())

        priority_blob = " ".join(priority_terms)
        jd_lower = (job_description or "").lower()

        def _skill_rank(idx_and_skill):
            idx, skill = idx_and_skill
            s_low = (skill or "").strip().lower()
            if not s_low:
                return (3, idx)
            # Tier 0: matches battle plan / structured intel priority terms
            if re.search(r"(?<!\w)" + re.escape(s_low) + r"(?!\w)", priority_blob):
                return (0, idx)
            # Tier 1: whole-token match in job description
            if re.search(r"(?<!\w)" + re.escape(s_low) + r"(?!\w)", jd_lower):
                return (1, idx)
            # Tier 2: significant sub-token (>3 chars) in priority terms or JD
            tokens = [t for t in re.findall(r"[a-z0-9+#.]+", s_low) if len(t) > 3]
            if any(re.search(r"(?<!\w)" + re.escape(t) + r"(?!\w)", priority_blob + " " + jd_lower) for t in tokens):
                return (2, idx)
            return (3, idx)

        ranked = sorted(enumerate(user_skills), key=_skill_rank)
        # Deduplicate case-insensitively, normalize title/case, and keep top 20 most relevant
        seen_skills = set()
        clean_ranked = []
        for _, s in ranked:
            if not s or not isinstance(s, str):
                continue
            clean = s.strip()
            # If all caps or messy, normalize cleanly while preserving acronyms (RAG, AWS, etc.)
            clean_norm = re.sub(r"\s+", " ", clean).strip()
            # Skip long sentence-like ontology strings or repetitive governance labels
            if len(clean_norm) > 40 or "—" in clean_norm or " / " in clean_norm:
                continue
            if clean_norm.lower() not in seen_skills and len(clean_norm) > 1:
                seen_skills.add(clean_norm.lower())
                clean_ranked.append(clean_norm)
        return clean_ranked[:18]

    @staticmethod
    def _lead_directive(job_title: str, top_requirements: Optional[List[Any]] = None) -> str:
        """
        What the CV summary and first bullets must lead with: THIS posting's own
        top requirements, answered from the candidate's data.

        Replaced a three-way persona switch (regulated IT operations /
        commercial dealmaker / AI architect) — one user's three career angles,
        chosen by keyword counts. Every posting was forced into one of them, so a
        "Head of Engineering Market Insights" role counted "data" and was
        written up as an AI/IT transformation, and a graduate tax role was given
        an executive persona. The posting decides the lead, not a persona list.
        """
        reqs = [str(r).strip() for r in (top_requirements or []) if str(r).strip()][:5]
        if reqs:
            joined = "; ".join(reqs)
            return (
                "Lead the summary and the first bullets under each role with the candidate's experience that "
                f"answers what \"{job_title}\" asks for most: {joined}. Use only experience recorded in "
                "USER MASTER DATA; where the data has no evidence for a requirement, leave it out rather than "
                "reframing unrelated experience to fit it."
            )
        return (
            "Lead with the candidate's experience from USER MASTER DATA that is most relevant to the "
            f"responsibilities in the JOB DESCRIPTION for \"{job_title}\"."
        )

    def _generate_markdown_cv(self, context: Dict[str, Any]) -> str:
        """Convert structured CV context into a clean Markdown string for editing."""
        # §0.15: a field the profile does not hold is omitted — never "N/A",
        # which would print on the CV an employer receives.
        def _rows(pairs):
            return "".join(f"- {label}: {context[key]}\n" for label, key in pairs if context.get(key))

        md = f"# {context.get('name') or ''}\n"
        md += f"{context.get('tagline') or ''}\n\n"

        contact = _rows([("Location", "location"), ("Phone", "phone"), ("Email", "email"),
                         ("LinkedIn", "linkedin_url")])
        if contact:
            md += "## CONTACT\n" + contact + "\n"

        personal = _rows([("Date of Birth", "dob"), ("Nationality", "nationality"),
                          ("Marital Status", "marital_status"), ("Work Authorization", "work_auth")])
        if personal:
            md += "## PERSONAL\n" + personal + "\n"

        md += "## EXPERTISE\n"
        md += f"{context.get('expertise_summary') or ''}\n\n"

        if context.get('competency_matrix'):
            md += "## EXECUTIVE COMPETENCY MATRIX\n"
            for p in context['competency_matrix']:
                if isinstance(p, dict) and p.get('pillar'):
                    items_str = ", ".join(p.get('items') or [])
                    md += f"- **{p['pillar']}**: {items_str}\n"
            md += "\n"

        md += "## PROFESSIONAL EXPERIENCE\n"
        for exp in context.get('experiences', []):
            md += f"### {exp.get('role', 'Position')} | {exp.get('company', 'Company')} | {exp.get('dates', 'Dates')}\n"
            for prog in (exp.get('role_progression') or []):
                if isinstance(prog, dict) and prog.get('title'):
                    md += f"  - ⬆️ **Promoted Role:** {prog.get('title')} ({prog.get('dates', '')})\n"
            for eng in (exp.get('client_engagements') or []):
                if isinstance(eng, dict) and eng.get('client'):
                    role_lbl = f" — {eng['role']}" if eng.get('role') else ""
                    date_lbl = f" ({eng['dates']})" if eng.get('dates') else ""
                    md += f"#### 🏢 {eng['client']}{role_lbl}{date_lbl}\n"
                    for eb in (eng.get('bullets') or []):
                        md += f"- {eb}\n"
            for bullet in exp.get('bullets', []):
                md += f"- {bullet}\n"
            md += "\n"
            
        md += "## EDUCATION\n"
        for edu in context.get('education', []):
            md += f"### {edu.get('degree', 'Degree')} | {edu.get('institution', 'Institution')} | {edu.get('year', '')}\n"
        md += "\n"
        
        md += "## LANGUAGES\n"
        for lang in context.get('languages', []):
            md += f"- {lang.get('name', 'Language')} (Level: {lang.get('level', '3')}/5)\n"
        md += "\n"
        
        md += "## IT SKILLS\n"
        md += ", ".join(context.get('it_skills', [])) + "\n\n"
        
        md += "## CERTIFICATIONS\n"
        for cert in context.get('certifications', []):
            md += f"- {cert}\n"
        md += "\n"
        
        md += "## SKILLS / STRENGTHS\n"
        for strength in context.get('strengths', []):
            md += f"- {strength}\n"
            
        return md

    async def _analyze_job(self, job_description: str) -> Dict[str, Any]:
        """Phase 1: The Analyzer Agent (The Strategist)."""
        prompt = f"""
        Act as a Strategic Recruitment Consultant and ATS Optimizer. Distill the following job description into a 'Battle Plan'.
        
        JOB DESCRIPTION:
        {job_description[:5000]}
        
        OUTPUT REQUIREMENTS:
        1. **top_skills**: List the 5 most critical 'Must-Have' technical or soft skills.
        2. **company_voice**: Identify the tone of the company (e.g., Innovative Startup, Blue Chip Corporate, Academic/Research, Modern Tech).
        3. **keywords**: Extract 10-15 high-impact keywords/entities (tools, certifications, methodologies) for ATS optimization.
        4. **highlight_achievements**: Based on the requirements, what 3 types of achievements should the candidate prioritize?
        
        Return ONLY a valid JSON object with keys: 'top_skills', 'company_voice', 'keywords', 'highlight_achievements'.
        """
        return await self.llm.generate_json(prompt)

    async def _audit_content(self, job_description: str, cv_text: str, cl_text: str,
                             target_keywords: List[str] = None,
                             master_data: Optional[Dict[str, Any]] = None,
                             deterministic_findings: str = "") -> Dict[str, Any]:
        """
        Phase 3: The Critic Agent (The 'Auto-Reviewer').

        `master_data` is required for the hallucination check to mean anything.
        This prompt asked the critic to "list any claims/metrics not in the
        Master Data" while never being given the Master Data — the check was
        structurally impossible and silently passed everything, including a
        letter asserting GDPR, cybersecurity and "EFTA Swiss Regulations"
        experience the profile does not support.

        `deterministic_findings` carries what `claim_grounding` already proved
        without a model, so the critic adjudicates rather than re-derives.
        """
        import json as _json
        master_blob = _json.dumps(master_data or {}, indent=2, default=str)[:6000]

        prompt = f"""
        Act as a Senior Recruiter and ATS Auditor. Audit the tailored CV and Cover Letter against the Job Description.

        === CANDIDATE MASTER DATA (the ONLY permitted source of facts about the candidate) ===
        {master_blob}

        TARGET KEYWORDS: {target_keywords or []}
        JOB DESCRIPTION: {job_description[:2000]}
        TAILORED CV (Markdown): {cv_text[:2000]}
        COVER LETTER: {cl_text[:1500]}

        DETERMINISTIC GROUNDING CHECK ALREADY PERFORMED (treat as established fact):
        {deterministic_findings or "(none)"}

        CRITERIA:
        1. **score**: 1-10.
        2. **feedback**: Specific improvements. Where a claim is unsupported, name the exact sentence to remove or rewrite.
        3. **scannability**: Does the cover letter use a 3-part structure with 3-4 bullet points for achievements? (Score < 5 and is_approved = False if it lacks '-' markdown bullets).
        4. **hallucination_check**: List EVERY claim, metric, skill, certification or
           domain experience asserted about the candidate that the MASTER DATA above
           does not support. Naming the employer or describing THEIR business is
           acceptable; asserting the CANDIDATE has done something is not. Return [] if clean.
        5. **keyword_saturation**: What % of target keywords were used?
        6. **is_approved**: True ONLY if score >= 8 AND hallucination_check is empty AND scannability is high.

        Return ONLY a valid JSON object with keys: 'score', 'feedback', 'is_approved', 'hallucination_check', 'keyword_saturation'.
        """
        return await self.llm.generate_json(prompt)

    async def _refine_content(self, master_context: Dict[str, Any], current_tailored_data: Dict[str, Any], feedback: str) -> Dict[str, Any]:
        """Phase 4: Refinement loop based on Critic feedback."""
        prompt = f"""
        Act as an expert CV writer. Refine the tailored CV/CL content based on the following recruiter feedback.
        
        FEEDBACK:
        {feedback}
        
        CURRENT TAILED DATA (JSON):
        {json.dumps(current_tailored_data, indent=2)}
        
        USER MASTER DATA:
        {json.dumps(master_context['user'], indent=2)}
        
        REQUIREMENTS:
        - Address the feedback precisely.
        - Maintain strict alignment with the USER MASTER DATA (no hallucinations).
        - Keep the professional tone.
        
        Return the result ONLY as a valid JSON object with keys: 'tagline', 'expertise_summary', 'tailored_experiences', 'tailored_strengths', 'cover_letter'.
        """
        return await self.llm.generate_json(prompt)

    async def prepare_application(self, user_id: int, application_id: int, job_description_override: Optional[str] = None) -> Dict[str, Any]:
        """
        1. Fetch application and related job/user data.
        2. If job description is missing (manual URL), scrape it.
        3. Phase 1-4: Multi-agent Analyze-Write-Audit-Refine pipeline.
        4. Render to high-fidelity PDF using Playwright.
        """
        app = self.db.query(JobApplication).filter(JobApplication.id == application_id).first()
        if not app:
            raise ValueError("Application not found")

        logger.info(f"PREPARE: application_id={application_id}, url={app.application_url}, job_opp_id={app.job_opportunity_id}")

        user = self.db.query(User).filter(User.id == user_id).first()
        profile = self.db.query(UserProfile).filter(UserProfile.user_id == user_id).first()
        
        job_title = "Position"
        company = "Company"
        job_description = "No description provided"

        # User-pasted override takes highest priority
        if job_description_override:
            job_description = job_description_override
            logger.info("Using user-provided job description override.")

        if app.job_opportunity_id:
            job = self.db.query(JobOpportunity).filter(JobOpportunity.id == app.job_opportunity_id).first()
            if job:
                job_title = job.title
                company = job.company
                # Use DB description only if no override was given
                if not job_description_override:
                    job_description = job.description or ""
        
        # If still no description, try to scrape from the application URL
        needs_description = not job_description or job_description in (
            "No description provided", "No description available — please ensure the job description is stored."
        ) or len(job_description.strip()) < 150

        if needs_description and app.application_url:
            raw_url = app.application_url

            # ── LinkedIn: attempt authenticated scrape if connected ──────────
            if "linkedin.com" in raw_url.lower():
                li_browser = LinkedInBrowserService()
                status = li_browser.session_status(self.db, user_id)
                
                if status.get("connected"):
                    logger.info(f"[LinkedIn] Attempting authenticated JD fetch for user {user_id}")
                    fetched_desc = await li_browser.fetch_job_description(self.db, user_id, raw_url)
                    if fetched_desc:
                        job_description = fetched_desc
                        needs_description = False
                        logger.info(f"[LinkedIn] Successfully retrieved JD via browser session")
                        # Persist so reprepare doesn't re-scrape every time
                        if app.job_opportunity_id:
                            _jobj = self.db.query(JobOpportunity).filter(
                                JobOpportunity.id == app.job_opportunity_id
                            ).first()
                            if _jobj:
                                _jobj.description = fetched_desc
                                self.db.commit()
                
                if needs_description:
                    # Extract job ID and build a clean canonical URL for the user to open
                    m = re.search(r'/jobs/view/(\d+)', raw_url)
                    if not m:
                        m = re.search(r'[?&]currentJobId=(\d+)', raw_url)
                    job_id = m.group(1) if m else None
                    canonical = f"https://www.linkedin.com/jobs/view/{job_id}/" if job_id else raw_url.split('?')[0]
                    msg = (
                        "LinkedIn job descriptions require you to be logged in — they cannot be accessed automatically. "
                        "Please connect your LinkedIn account or paste the description manually."
                    )
                    if status.get("connected"):
                        msg = (
                            "We tried to fetch the LinkedIn job description automatically, but LinkedIn blocked the request or the content was hidden. "
                            "Please open the job posting manually, copy the full description, and paste it below."
                        )
                    
                    return {
                        "status": "error",
                        "error_code": "description_required",
                        "scrape_status": "auth_required" if not status.get("connected") else "not_found",
                        "message": msg,
                        "url": canonical,
                    }
            else:
                # ── Other URLs: attempt scraping with diagnosis ───────────────────
                diagnosis = await self.extractor.extract_with_diagnosis(raw_url)
                if diagnosis["status"] == "success":
                    job_description = diagnosis["content"]
                    logger.info(f"Scraped job description ({len(job_description)} chars) from {raw_url}")
                else:
                    logger.warning(f"Job description unavailable: [{diagnosis['status']}] {diagnosis['reason']}")
                    return {
                        "status": "error",
                        "error_code": "description_required",
                        "scrape_status": diagnosis["status"],
                        "message": diagnosis["reason"],
                        "url": raw_url,
                    }

        elif needs_description and not app.application_url:
            return {
                "status": "error",
                "error_code": "description_required",
                "scrape_status": "no_url",
                "message": (
                    "No job URL is set and no description was pasted. "
                    "Please paste the full job description in the field below before generating your materials."
                ),
                "url": None,
            }

        # --- STRUCTURED JOB INTELLIGENCE EXTRACTION ---
        structured_intel = await self.parser.parse_job_description(
            job_description, fallback_title=job_title, fallback_company=company,
            fallback_location=getattr(job, 'location', '') if app.job_opportunity_id else ''
        )
        
        # Persist structured intelligence and completeness score on JobOpportunity
        # Persist structured intelligence and completeness score on both JobApplication and JobOpportunity
        app.structured_intelligence = json.dumps(structured_intel)
        app.completeness_score = structured_intel.get("completeness_score", 0)

        if app.job_opportunity_id:
            job_opp = self.db.query(JobOpportunity).filter(JobOpportunity.id == app.job_opportunity_id).first()
            if job_opp:
                job_opp.structured_intelligence = json.dumps(structured_intel)
                job_opp.completeness_score = structured_intel.get("completeness_score", 0)
                if structured_intel.get("job_title") and job_opp.title in ("Position", "Unknown Position"):
                    job_opp.title = structured_intel["job_title"]
                if structured_intel.get("company_name") and job_opp.company in ("Company", "Unknown"):
                    job_opp.company = structured_intel["company_name"]
        self.db.commit()

        # Gather formal master context from the canonical assembler.
        #
        # This was assembled inline here and silently dropped most of the
        # profile: skills filtered to category=='technical' (excluding every
        # skill the document importer writes, since it sets no category),
        # strengths filtered to category=='soft' which nothing writes, education
        # fetched and then never added to the dict, languages and certifications
        # never read at all. See app/services/profile_context.py.
        from app.services.profile_context import (
            build_grounding_terms,
            build_master_context,
        )
        from app.services.ontology import OntologyService

        experiences = self.db.query(UserExperience).filter(UserExperience.user_id == user_id).all()
        skills = self.db.query(UserSkill).filter(UserSkill.user_id == user_id).all()
        education = self.db.query(UserEducation).filter(UserEducation.user_id == user_id).all()
        user_master = build_master_context(self.db, user_id)
        grounding_terms = build_grounding_terms(self.db, user_id)

        # --- DETERMINISTIC 3-TIER CAPABILITY & PROOF-POINT RANKING ---
        # 1. Rank job's required capabilities (C1..Cn) by section priority weight W_i
        # 2. Build Exact Terminology Synchronization Map (Candidate -> Employer phrasing)
        # 3. Bubble highest-scoring proof-point bullets to the top of each chronological role
        # 4. Order the 3-Pillar Executive Competency Matrix so the highest-weighted pillar leads
        ontology_ranking = OntologyService.rank_profile_for_job(
            job_title=job_title,
            job_description=job_description,
            user_master=user_master,
        )
        user_master["experience"] = ontology_ranking["ranked_experiences"]
        user_master["competency_matrix"] = ontology_ranking["tailored_competency_matrix"]

        # Enrich structured_intel with the deterministic ranking & seniority calibration
        structured_intel["seniority_calibration"] = ontology_ranking["seniority_calibration"]
        structured_intel["weighted_capabilities"] = ontology_ranking["ranked_capabilities"]
        structured_intel["terminology_sync_map"] = ontology_ranking["terminology_sync_map"]
        structured_intel["bubbled_proof_points"] = ontology_ranking["bubbled_proof_points"]

        # Prepare context for LLM tailoring
        truncated_desc = job_description[:2500] if job_description else ""

        master_context = {
            "job": {
                "title": job_title,
                "company": company,
                "description": truncated_desc,
                "structured_intel": structured_intel
            },
            # The full profile, from the canonical assembler: all skills
            # regardless of category (the document importer sets none), plus
            # languages, certifications and education — none of which the writer
            # could previously see.
            "user": user_master
        }

        # --- PHASE 1: ANALYZE ---
        battle_plan = await self._analyze_job(job_description)
        battle_plan["tech_stack_tools"] = structured_intel.get("tech_stack_tools", [])
        battle_plan["company_challenges"] = structured_intel.get("company_challenges_and_strategic_focus", [])
        battle_plan["reporting_manager"] = structured_intel.get("reporting_manager")
        battle_plan["strategic_pain_points"] = structured_intel.get("strategic_pain_points", [])
        battle_plan["ranked_capabilities_wi"] = [
            f"{c['rank_tag']} ({c['normalized_score']} | W_i={c['weight']} {c['primary_section']}): {c['matrix_label']}"
            for c in ontology_ranking["ranked_capabilities"][:6]
        ]
        battle_plan["terminology_sync_map"] = ontology_ranking["terminology_sync_map"]
        logger.info(f"Battle Plan generated with Structured Intelligence: {json.dumps(battle_plan, indent=2)}")

        # Contact salutation for Cover Letter
        # In the posting's language: a German letter opened "Dear Hiring Manager,"
        # (Opacc, Stämpfli, 2026-11-30) because this was an English literal.
        from app.services.text_language import detect_language, salutation as _salutation
        letter_language = detect_language(job_description)
        self._letter_contact = structured_intel.get("reporting_manager") or structured_intel.get("hr_recruiter_contact")
        salutation = _salutation(letter_language, self._letter_contact)

        # --- PHASE 2: WRITE ---
        prompt = f"""
        Act as an expert CV writer and career strategist.
        Produce an ATS-optimized CV (at most 3 pages; shorter when the target is not a leadership role) and Cover Letter (strictly 1 page, max 280 words) for {user.full_name}, written at the level of the TARGET POSITION as calibrated below — not at the candidate's own headline level.
        
        TARGET POSITION: {job_title} at {company}
        CALIBRATED SENIORITY TIER: {json.dumps(ontology_ranking.get('seniority_calibration'), indent=2)}
        RANKED REQUIRED CAPABILITIES (by Section Weight W_i: Mission 2.5x, Core 1.8x, Nice-to-Have 0.7x):
        {json.dumps(battle_plan.get('ranked_capabilities_wi'), indent=2)}
        EXACT TERMINOLOGY SYNCHRONIZATION MAP (Mirror the employer's exact phrasing where grounded):
        {json.dumps(ontology_ranking.get('terminology_sync_map'), indent=2)}
        BATTLE PLAN & STRUCTURED INTELLIGENCE:
        {json.dumps(battle_plan, indent=2)}
        COMPANY PROFILE & CULTURE: {json.dumps(structured_intel.get('company_profile'), indent=2)}
        COMPANY CHALLENGES & INTEL: {json.dumps(structured_intel.get('company_challenges_and_strategic_focus'), indent=2)}
        TARGET VOCABULARY & TECH STACK: {json.dumps((structured_intel.get('tech_stack_tools') or []) + (structured_intel.get('target_vocabulary_keywords') or []), indent=2)}
        
        USER MASTER DATA (Note: experience bullets are ALREADY pre-sorted so the highest-scoring proof points for C1..Cn appear first under each role):
        {json.dumps(master_context['user'], indent=2)}
        
        NEGATIVE CONSTRAINTS (STRICT):
        - NO FLOWERY FLUFF: Maintain a professional tone matched to the seniority of the TARGET POSITION. NEVER use clichés like 'passionate professional', 'visionary leader', 'proven track record', 'dynamic expert', or 'results-oriented team player'.
        - ZERO HALLUCINATION: Do NOT invent companies, titles, degrees, or metrics NOT present in USER MASTER DATA.
        - NO DUPLICATE SIGN-OFF: In the `cover_letter` text, DO NOT include a final sign-off line (like 'Sincerely,' or 'Best regards' followed by a name) because the document template automatically renders the sign-off block.
        - STRICT PAGE BUDGET: Keep `tailored_experiences` focused on the 4-5 roles most relevant to THIS posting (3-4 concise bullets each).
        - LEVEL FIT: If the candidate is more senior than the TARGET POSITION, present the experience that fits the role's scope; never inflate the target role, and never understate or invent facts.
        
        ALIGNMENT GUIDELINES:
        1. **Relevance over repetition**: Choose the achievements from USER MASTER DATA that answer THIS posting's ranked capabilities. Do not default to the same headline achievements for every employer, and never state the same achievement twice.
        2. **Domain framing**: Describe the employer only from the JOB DESCRIPTION and COMPANY PROFILE above. Never transplant another industry's vocabulary (e.g. banking terms for a retailer) unless the posting uses it.
        3. **Dynamic Role Weighting**: {self._lead_directive(job_title, battle_plan.get('top_skills'))}
        4. **Proof-Point Bubbling & Chronology**: Keep roles in chronological order, and ensure the top 2-3 bullets under each role directly address the highest-weighted capabilities (`C1`, `C2`, `C3`) using the pre-ranked proof points from USER MASTER DATA.
        5. **Exact Terminology Synchronization**: Where a capability in `EXACT TERMINOLOGY SYNCHRONIZATION MAP` or `TARGET VOCABULARY & TECH STACK` is supported by USER MASTER DATA, synchronize the phrasing (e.g. if the JD uses 'Target Operating Model (TOM)', use that exact term).
        
        REQUIREMENTS:
        1. **tagline**: A one-line professional tagline built only from USER MASTER DATA and aimed at "{job_title}" (it must not claim the target title as a role the candidate holds).
        2. **expertise_summary**: A compelling 3-4 sentence summary of the candidate's strengths for THIS role ({(battle_plan.get('top_skills') or [])}), drawn only from USER MASTER DATA.
        3. **tailored_experiences**: Top 4-5 key experiences with 3-4 bullet points each. Format: 'role', 'company', 'dates' (year only, e.g. "2023 - Present"), and 'bullets'. Each bullet begins with a strong action verb; include a figure ONLY where USER MASTER DATA states that figure, never an estimate or an invented one.
        4. **tailored_strengths**: List of 8-10 core competencies from USER MASTER DATA, ordered by relevance to {job_title}.
        5. **cover_letter**: A powerful 1-page cover letter (STRICT MAX 280 WORDS):
           - Opening: Address '{salutation}'. If the letter names the position, it names it EXACTLY as "{job_title}", never the candidate's own headline or desired title. Connect the candidate to {company}'s needs ({(battle_plan.get('company_challenges') or [])[:2]}).
           - Body (Achievements): 3 distinct markdown bullet points, each a different achievement from USER MASTER DATA chosen for this posting; use figures only as USER MASTER DATA states them.
           - Closing: High-confidence value proposition and clear call-to-action for an interview. (DO NOT include 'Sincerely' or name sign-off line at the bottom).
        
        Return JSON object with keys: 'tagline', 'expertise_summary', 'tailored_experiences', 'tailored_strengths', 'cover_letter'.
        """

        try:
            response_data = await self.llm.generate_json(prompt)
            if "error" in response_data:
                raise ValueError(f"LLM Error: {response_data['error']}")

            response_data = self._post_process_generated(response_data)

            # --- PHASE 3 & 4: AUDIT & REFINEMENT LOOP ---
            max_attempts = 2
            attempt = 0
            is_approved = False
            
            while attempt < max_attempts and not is_approved:
                attempt += 1
                
                # Check Length Guard first
                cl_text = response_data.get('cover_letter', '')
                word_count = len(cl_text.split())
                if word_count > 350:
                    logger.warning(f"Length Guard Triggered: {word_count} words. Requesting reduction.")
                    response_data = await self._refine_content(
                        master_context, 
                        response_data, 
                        f"CRITICAL: The cover letter is too long ({word_count} words). Reduce to under 300 words while keeping the 3-part bulleted structure."
                    )
                    continue

                # Generate temporary markdown for audit
                temp_cv_context = {
                    "name": user.full_name,
                    "tagline": response_data.get('tagline', ''),
                    "expertise_summary": response_data.get('expertise_summary', ''),
                    "competency_matrix": user_master.get("competency_matrix", []),
                    "experiences": response_data.get('tailored_experiences', []),
                    "strengths": response_data.get('tailored_strengths', [])
                }
                temp_md_cv = self._generate_markdown_cv(temp_cv_context)
                
                # --- PHASE 3a: DETERMINISTIC GROUNDING (no model involved) ---
                from app.services.claim_grounding import (
                    check_generated_documents,
                    employer_terms_from_job,
                )
                grounding = check_generated_documents(
                    temp_md_cv, cl_text, grounding_terms,
                    employer_terms_from_job(job_description, company, job_title),
                )
                # Naming a different job, or repeating an achievement, is
                # falsifiable and blocks like an ungrounded credential.
                from app.services.claim_grounding import check_letter_consistency, repair_wrong_role
                # A wrongly named role is repaired deterministically first: the
                # wrong phrase is known exactly, and a model rewrite did not
                # reliably remove it (Aartesys, 2026-12-01).
                cl_fixed, n_fixed = repair_wrong_role(cl_text, job_title, _profile_titles(profile, user_master))
                if n_fixed:
                    logger.info(f"Repaired {n_fixed} wrongly named role(s) in the cover letter")
                    cl_text = cl_fixed
                    response_data['cover_letter'] = cl_fixed
                grounding.findings.extend(
                    check_letter_consistency(cl_text, job_title, _profile_titles(profile, user_master)))

                audit = await self._audit_content(
                    job_description,
                    temp_md_cv,
                    cl_text,
                    target_keywords=(battle_plan.get('keywords') or []),
                    master_data=user_master,
                    deterministic_findings=grounding.summary(),
                )

                is_approved = audit.get('is_approved', False)

                # --- ENFORCE IN CODE, do not trust `is_approved` ---
                #
                # `is_approved` is the model's verdict on its own output, and
                # `hallucination_check` was previously never read at all - it
                # existed only inside the prompt text. Both are enforced here now.
                llm_hallucinations = audit.get('hallucination_check') or []
                if isinstance(llm_hallucinations, str):
                    # Models sometimes answer with prose instead of a list.
                    llm_hallucinations = (
                        [] if llm_hallucinations.strip().lower() in
                        ("", "[]", "none", "no", "n/a", "none found", "passed", "clean")
                        else [llm_hallucinations]
                    )

                if llm_hallucinations:
                    is_approved = False
                    audit['feedback'] = (
                        "REMOVE these unsupported claims - they are not in the "
                        f"candidate's master data: {llm_hallucinations}. "
                        + str(audit.get('feedback') or "")
                    )

                # A hard grounding finding is a falsifiable claim: a named
                # regulation, standard or certification, or an acronym expanded
                # into something the profile does not support. It blocks approval
                # regardless of what the model concluded.
                if not grounding.is_grounded:
                    is_approved = False
                    hard_terms = sorted({f.term for f in grounding.hard})
                    logger.warning(f"Grounding gate blocked approval: {hard_terms}")
                    audit['feedback'] = (
                        "The following are NOT supported by the candidate's profile "
                        f"and must be removed entirely: {hard_terms}. Do not "
                        "rephrase them - delete the claims. "
                        + str(audit.get('feedback') or "")
                    )
                
                # FINAL FAIL-SAFE: If no bullets found in text, force rejection regardless of score
                if '-' not in cl_text and '*' not in cl_text:
                    logger.warning("Fail-Safe: No bullets found in cover letter. Forcing refinement.")
                    is_approved = False
                    audit['feedback'] = "The cover letter is missing bullet points. You MUST use markdown bullets (e.g., - Achievement) for the middle section."

                logger.info(f"Audit Attempt {attempt}: Score {audit.get('score')}/10 - Approved: {is_approved}")
                
                if not is_approved and attempt < max_attempts:
                    logger.info(f"Refinement triggered: {audit.get('feedback')}")
                    response_data = await self._refine_content(master_context, response_data, audit.get('feedback', 'Improve depth.'))
                    # Refined output is fresh model text and needs the SAME
                    # post-processing as the first pass. This previously
                    # re-normalised dates only, so every refined document kept
                    # the executive clichés the sanitiser exists to remove —
                    # and refinement fires on most generations, so the sanitiser
                    # was effectively bypassed in the common case.
                    response_data = self._post_process_generated(response_data)

            # After the loop: if claims are still unsupported, the document is
            # saved but FLAGGED. Failing outright would leave the user with
            # nothing and no explanation; saving silently would hand them an
            # application containing invented experience. So: save, mark, and name
            # exactly which claims to check.
            grounding_flags = []
            grounding_blocked = False
            try:
                if not grounding.is_grounded:
                    grounding_blocked = True
                    grounding_flags = grounding.as_list()
                    logger.error(
                        "Prepared with UNSUPPORTED CLAIMS after "
                        f"{attempt} attempt(s): {sorted({f.term for f in grounding.hard})}"
                    )
                elif grounding.soft:
                    grounding_flags = grounding.as_list()
            except NameError:
                pass   # the audit loop never ran

            # 4. Prepare Context for PDF Template
            # Map proficiency to dots
            prof_map = {
                "beginner": 1,
                "limited": 1,
                "intermediate": 2,
                "professional": 3,
                "advanced": 3,
                "fluent": 4,
                "native": 5,
                "expert": 5
            }
            
            # Clean, executive formatting for personal details
            raw_auth = (profile.work_auth or "").strip() if profile else ""
            if raw_auth in ("C", "C-Permit", "C Permit", "Permit C"):
                formatted_work_auth = "Swiss C-Permit (Permanent Residence & Full Work Authorization)"
            elif raw_auth in ("B", "B-Permit", "B Permit"):
                formatted_work_auth = "Swiss B-Permit (Full Work Authorization)"
            elif raw_auth:
                formatted_work_auth = f"{raw_auth} (Full Work Authorization)"
            else:
                # §0.13: a personal fact the profile does not hold is left blank,
                # never defaulted. These defaults were one user's own data and
                # would have been printed on every other user's CV.
                formatted_work_auth = ""

            formatted_marital = (profile.marital_status or "").strip().capitalize() if profile else ""
            formatted_nationality = (profile.nationality or "").strip() if profile else ""
            formatted_dob = (profile.dob or "").strip() if profile else ""

            # Explicit language ordering priority: English -> German -> Hindi -> Others
            lang_order = {"english": 0, "german": 1, "hindi": 2}
            lang_skills = [s for s in skills if s.category == 'language']
            lang_skills.sort(key=lambda s: (lang_order.get(s.skill_name.strip().lower(), 99), s.skill_name.strip().lower()))

            formatted_languages = [
                {
                    "name": s.skill_name.strip().capitalize(),
                    "level": prof_map.get((s.proficiency or "intermediate").lower(), 3)
                }
                for s in lang_skills
            ]

            # Merge structured promotions & consulting client engagements from master profile
            # onto tailored_experiences so the PDF template renders career progression & client blocks cleanly
            from app.services.experience_structure import enrich_experience_structure
            master_by_company = {
                re.sub(r"[^a-z0-9]", "", (m_exp.get("company") or "").lower()): m_exp
                for m_exp in (master_context["user"].get("experience") or [])
                if isinstance(m_exp, dict)
            }
            raw_tailored_exps = response_data.get('tailored_experiences', master_context['user']['experience'])
            enriched_tailored_exps = []
            for t_exp in (raw_tailored_exps or []):
                if not isinstance(t_exp, dict):
                    continue
                t_copy = dict(t_exp)
                c_key = re.sub(r"[^a-z0-9]", "", (t_copy.get("company") or "").lower())
                m_match = master_by_company.get(c_key)
                if not m_match:
                    for mk, mv in master_by_company.items():
                        if mk and c_key and (mk in c_key or c_key in mk):
                            m_match = mv
                            break
                if m_match:
                    if not t_copy.get("role_progression") and m_match.get("role_progression"):
                        t_copy["role_progression"] = m_match["role_progression"]
                    if not t_copy.get("client_engagements") and m_match.get("client_engagements"):
                        t_copy["client_engagements"] = m_match["client_engagements"]
                        # In client-based consulting roles, all bullets belong under their respective clients
                        t_copy["bullets"] = []
                    elif t_copy.get("client_engagements"):
                        # If client engagements already present, ensure generic bullets are stripped
                        t_copy["bullets"] = []
                else:
                    st_t = enrich_experience_structure(t_copy)
                    if st_t["role_progression"]:
                        t_copy["role_progression"] = st_t["role_progression"]
                    if st_t["client_engagements"]:
                        t_copy["client_engagements"] = st_t["client_engagements"]
                        t_copy["bullets"] = []
                enriched_tailored_exps.append(t_copy)

            cv_context = {
                "name": user.full_name,
                "tagline": response_data.get('tagline', 'Professional'),
                "expertise_summary": response_data.get('expertise_summary', profile.summary if profile else ""),
                "competency_matrix": user_master.get("competency_matrix", []),
                "experiences": enriched_tailored_exps,
                "education": [
                    {
                        "year": edu.end_date.strftime("%Y") if edu.end_date else "",
                        "degree": edu.degree,
                        "institution": edu.institution
                    } for edu in education
                ],
                "location": (profile.location or "") if profile else "",
                "phone": (profile.phone or "") if profile else "",
                "email": user.email,
                "linkedin_url": (profile.linkedin_url or "") if profile else "",
                "profile_picture_url": self._get_image_data_uri(profile.profile_picture_url) if profile else None,
                "dob": formatted_dob,
                "nationality": formatted_nationality,
                "marital_status": formatted_marital,
                "work_auth": formatted_work_auth,
                "languages": formatted_languages,
                # Same buckets the writer saw, so the rendered CV cannot list a
                # different skill set from the one the letter was written against.
                "it_skills": self._prioritize_skills_for_job(
                    user_master["skills"], job_description, battle_plan, structured_intel
                ),
                "certifications": user_master["certifications"],
                "strengths": response_data.get('tailored_strengths', master_context['user']['strengths'])
            }

            # Store deterministic tailoring manifest for 1-Click Diff-Viewer
            structured_intel["tailoring_manifest"] = {
                "generated_at": datetime.utcnow().isoformat() + "Z",
                "seniority_calibration": ontology_ranking.get("seniority_calibration"),
                "ranked_capabilities": ontology_ranking.get("ranked_capabilities", [])[:8],
                "terminology_sync_map": ontology_ranking.get("terminology_sync_map", []),
                "bubbled_proof_points": ontology_ranking.get("bubbled_proof_points", []),
                "tailored_competency_matrix": user_master.get("competency_matrix", []),
                "master_summary_before": (profile.summary if profile else "") or "",
                "tailored_summary_after": cv_context["expertise_summary"] or "",
                "master_tagline_before": (profile.desired_job_title if profile else "") or "",
                "tailored_tagline_after": cv_context["tagline"] or "",
            }

            # Generate Markdown Version for Editor
            markdown_cv = self._generate_markdown_cv(cv_context)

            # 5. Generate PDFs
            upload_dir = os.path.join(_upload_root(), str(user_id), "applications", str(application_id))
            os.makedirs(upload_dir, exist_ok=True)
            
            cv_filename = f"Tailored_CV_{datetime.now().strftime('%Y%m%d_%H%M%S')}.pdf"
            cl_filename = f"Cover_Letter_{datetime.now().strftime('%Y%m%d_%H%M%S')}.pdf"
            
            cv_path = os.path.join(upload_dir, cv_filename)
            cl_path = os.path.join(upload_dir, cl_filename)
            
            cl_context = {
                "name": user.full_name,
                "location": profile.location or "",
                "phone": profile.phone or "",
                "email": user.email,
                "company": company,
                "job_title": job_title,
                "content": response_data.get('cover_letter', ''),
                "date": datetime.now().strftime("%B %d, %Y")
            }

            cv_success = await self.pdf_service.create_cv_pdf(cv_context, cv_path)
            cl_success = await self.pdf_service.create_cl_pdf(cl_context, cl_path)

            if not cv_success or not cl_success:
                logger.warning("PDF generation partially failed.")

            # 6. Update Database
            app.tailored_cv = markdown_cv  # Store full markdown CV
            app.cover_letter = response_data.get('cover_letter', '')
            app.cv_path = cv_path if cv_success else None
            app.cl_path = cl_path if cl_success else None
            app.structured_intelligence = json.dumps(structured_intel)
            # 'prepared' when clean, 'needs_review' when unsupported claims
            # survived refinement. A distinct status so the Applying Engine can
            # refuse to auto-submit a document with invented experience in it.
            app.status = 'needs_review' if grounding_blocked else 'prepared'
            app.grounding_flags = json.dumps(grounding_flags) if grounding_flags else None
            app.generated_at = datetime.utcnow()
            
            self.db.commit()
            
            return {
                "status": "success",
                "job_title": job_title,
                "company": company,
                "tailored_cv": app.tailored_cv,
                "cover_letter": app.cover_letter,
                "cv_path": app.cv_path,
                "cl_path": app.cl_path,
                "structured_intelligence": app.structured_intelligence,
                "completeness_score": app.completeness_score
            }
            
        except Exception as e:
            logger.error(f"Error in JobPreparationAgent: {e}")
            import traceback
            logger.error(traceback.format_exc())
            return {"status": "error", "message": str(e)}

    async def regenerate_pdfs_from_text(self, user_id: int, application_id: int, cv_text: str, cl_text: str) -> Dict[str, Any]:
        """Parse edited Markdown back to JSON and regenerate PDFs."""
        app = self.db.query(JobApplication).filter(JobApplication.id == application_id).first()
        if not app:
            raise ValueError("Application not found")
            
        user = self.db.query(User).filter(User.id == user_id).first()
        profile = self.db.query(UserProfile).filter(UserProfile.user_id == user_id).first()
        
        job_title = "Position"
        company = "Company"
        if app.job_opportunity:
            job_title = app.job_opportunity.title
            company = app.job_opportunity.company

        # Prompt LLM to structure the edited Markdown back into JSON for the template
        parse_prompt = f"""
        Extract structured CV data from the following Markdown CV. 
        Return ONLY a JSON object compatible with the modern CV template.
        
        MARKDOWN CV:
        {cv_text}
        
        REQUIRED JSON SCHEMA:
        {{
          "tagline": "string",
          "expertise_summary": "string",
          "experiences": [{{ "role": "string", "company": "string", "dates": "string", "bullets": ["string"] }}],
          "education": [{{ "year": "string", "degree": "string", "institution": "string" }}],
          "location": "string",
          "phone": "string",
          "email": "string",
          "linkedin_url": "string",
          "dob": "string",
          "nationality": "string",
          "marital_status": "string",
          "work_auth": "string",
          "languages": [{{ "name": "string", "level": number }}],
          "it_skills": ["string"],
          "certifications": ["string"],
          "strengths": ["string"]
        }}
        """
        
        try:
            cv_context = await self.llm.generate_json(parse_prompt)
            if "error" in cv_context:
                raise ValueError("Could not parse edited CV")
            
            # Re-add image data URI and 3-pillar Executive Competency Matrix which aren't in edited markdown
            cv_context["name"] = user.full_name
            cv_context["profile_picture_url"] = self._get_image_data_uri(profile.profile_picture_url) if profile else None
            if not cv_context.get("competency_matrix"):
                try:
                    from app.services.profile_context import build_master_context
                    stored_intel = json.loads(app.structured_intelligence) if app.structured_intelligence else {}
                    tailored_matrix = (stored_intel.get("tailoring_manifest") or {}).get("tailored_competency_matrix")
                    cv_context["competency_matrix"] = tailored_matrix or build_master_context(self.db, user_id).get("competency_matrix", [])
                except Exception:
                    cv_context["competency_matrix"] = []
            
            # Generate new PDFs
            upload_dir = os.path.join(_upload_root(), str(user_id), "applications", str(application_id))
            os.makedirs(upload_dir, exist_ok=True)
            
            cv_filename = f"Tailored_CV_v2_{datetime.now().strftime('%Y%m%d_%H%M%S')}.pdf"
            cl_filename = f"Cover_Letter_v2_{datetime.now().strftime('%Y%m%d_%H%M%S')}.pdf"
            
            cv_path = os.path.join(upload_dir, cv_filename)
            cl_path = os.path.join(upload_dir, cl_filename)
            
            cl_context = {
                "name": user.full_name,
                "location": cv_context.get('location', ''),
                "phone": cv_context.get('phone', ''),
                "email": user.email,
                "company": company,
                "job_title": job_title,
                "content": cl_text,
                "date": datetime.now().strftime("%B %d, %Y")
            }

            cv_success = await self.pdf_service.create_cv_pdf(cv_context, cv_path)
            cl_success = await self.pdf_service.create_cl_pdf(cl_context, cl_path)
            
            if cv_success:
                app.cv_path = cv_path
            if cl_success:
                app.cl_path = cl_path
                
            app.tailored_cv = cv_text
            app.cover_letter = cl_text
            app.generated_at = datetime.utcnow()
            
            self.db.commit()
            
            return {
                "status": "success",
                "cv_path": app.cv_path,
                "cl_path": app.cl_path
            }
        except Exception as e:
            logger.error(f"Re-generation failed: {e}")
            return {"status": "error", "message": str(e)}

    def _post_process_generated(self, response_data: dict) -> dict:
        """
        Clean one generation of CV/cover-letter content.

        Must be applied after EVERY model response, including refinements. It
        used to be inlined after the first generation only; the refinement loop
        then replaced `response_data` wholesale and re-normalised dates but not
        the fluff, so any document that went through refinement — which is most
        of them — shipped with the clichés still in it.
        """
        if not isinstance(response_data, dict):
            return response_data

        if 'expertise_summary' in response_data:
            response_data['expertise_summary'] = self._sanitize_executive_fluff(
                response_data['expertise_summary']
            )

        if 'tagline' in response_data and isinstance(response_data['tagline'], str):
            response_data['tagline'] = self._sanitize_executive_fluff(response_data['tagline'])

        if 'tailored_strengths' in response_data and isinstance(
            response_data['tailored_strengths'], list
        ):
            response_data['tailored_strengths'] = [
                self._sanitize_executive_fluff(t) if isinstance(t, str) else t
                for t in response_data['tailored_strengths']
            ]

        if 'cover_letter' in response_data and isinstance(response_data['cover_letter'], str):
            cl_text = self._sanitize_executive_fluff(response_data['cover_letter'])
            # Strip trailing sign-offs to prevent duplicate rendering with the
            # HTML template, which adds its own.
            cl_text = re.sub(
                r'\n+(Sincerely|Best regards|Kind regards|Warm regards|Freundliche Gr(?:ü|ue|u)(?:ss|ß)e|'
                r'Mit freundlichen Gr(?:ü|ue|u)(?:ss|ß)en|Beste Gr(?:ü|ue|u)(?:ss|ß)e|Meilleures salutations|'
                r'Cordialement|Veuillez agréer[^\n]*|Cordiali saluti|Distinti saluti),?\s*(\n+.*)?$',
                '', cl_text, flags=re.IGNORECASE | re.DOTALL,
            ).strip()
            # The opening speaks the body's language (§0.16; Stämpfli 2026-11-30).
            from app.services.text_language import align_salutation
            cl_text = align_salutation(cl_text, getattr(self, "_letter_contact", None))
            response_data['cover_letter'] = cl_text

        if 'tailored_experiences' in response_data:
            response_data['tailored_experiences'] = self._normalize_experience_dates(
                response_data['tailored_experiences']
            )
            for exp in response_data['tailored_experiences']:
                if isinstance(exp, dict) and isinstance(exp.get('bullets'), list):
                    exp['bullets'] = [
                        self._sanitize_executive_fluff(b) if isinstance(b, str) else b
                        for b in exp['bullets']
                    ]

        return response_data

    def _sanitize_executive_fluff(self, text: str) -> str:
        """Post-processor to guarantee removal of flowery buzzwords and cliché phrases."""
        if not text or not isinstance(text, str):
            return text
        import re
        replacements = {
            "proven track record of": "demonstrated experience in",
            "proven track record in": "demonstrated experience in",
            "proven track record": "demonstrated experience",
            "passionate professional": "experienced professional",
            "visionary leader": "strategic leader",
            "results-oriented team player": "collaborative leader",
            "dynamic expert": "subject matter expert",
        }
        cleaned = text
        for cliché, replacement in replacements.items():
            pattern = re.compile(re.escape(cliché), re.IGNORECASE)
            cleaned = pattern.sub(replacement, cleaned)
        return cleaned
