"""
Job Parser Service — Structured Job Intelligence Extractor.

Parses unstructured job postings/HTML into a 5-dimension schema and calculates completeness.
"""

import logging
import json
import re
from typing import Dict, Any, List, Optional
from app.services.llm_analysis import LLMAnalysisService
from app.services.company_intelligence_service import CompanyIntelligenceService

logger = logging.getLogger(__name__)

# Key fields evaluated for completeness score
CORE_SCHEMA_FIELDS = [
    "job_title", "company_name", "location_work_mode", "company_profile",
    "must_have_skills", "tech_stack_tools", "key_responsibilities",
    "reporting_manager", "compensation_range", "company_challenges_and_strategic_focus"
]

class JobParserService:
    """Parses job descriptions into explicit structured sections and tracks completeness."""

    def __init__(self):
        self.llm = LLMAnalysisService()
        self.company_intel = CompanyIntelligenceService()

    def calculate_completeness_score(self, intelligence: Dict[str, Any]) -> int:
        """Calculate 0-100 completeness score based on captured vs missing schema fields."""
        if not intelligence:
            return 0

        captured = 0
        total = len(CORE_SCHEMA_FIELDS)

        for field in CORE_SCHEMA_FIELDS:
            val = intelligence.get(field)
            if val is not None and val != "" and val != [] and val != "Unknown" and val != "N/A":
                captured += 1

        return int((captured / total) * 100)

    async def parse_job_description(
        self,
        text: str,
        fallback_title: str = "",
        fallback_company: str = "",
        fallback_location: str = ""
    ) -> Dict[str, Any]:
        """
        Extract structured job intelligence from raw job text.
        Returns a dict matching the Structured Job Intelligence Schema.
        """
        if not text or len(text.strip()) < 50:
            # Low / missing text fallback
            schema = {
                "job_title": fallback_title or "Position",
                "company_name": fallback_company or "Company",
                "location_work_mode": fallback_location or "Switzerland",
                "employment_type": "Permanent",
                "compensation_range": None,
                "company_profile": f"{fallback_company} operations.",
                "company_culture_values": ["Professionalism"],
                "company_challenges_and_strategic_focus": [
                    f"Operational expansion and efficiency at {fallback_company or 'the employer'}."
                ],
                "reporting_manager": None,
                "hr_recruiter_contact": None,
                "leadership_team_structure": None,
                "key_responsibilities": [],
                "must_have_skills": [],
                "nice_to_have_skills": [],
                "tech_stack_tools": [],
                "required_languages": ["English"],
                "preferred_certifications": [],
                "strategic_pain_points": [],
                "target_vocabulary_keywords": []
            }
            schema["completeness_score"] = self.calculate_completeness_score(schema)
            return schema

        prompt = f"""
        Act as an Executive Recruiter and Job Data Analyst.
        Parse the following job posting into a structured intelligence schema.
        
        JOB POSTING TEXT:
        {text[:6000]}
        
        FALLBACK CONTEXT:
        Title: {fallback_title} | Company: {fallback_company} | Location: {fallback_location}
        
        OUTPUT SCHEMA REQUIREMENTS:
        1. **job_title**: Exact position title.
        2. **company_name**: Employer / organization name (exclude portal names).
        3. **location_work_mode**: City/Country and work arrangement (On-site, Hybrid, Remote).
        4. **employment_type**: Permanent, Contract, Full-time, Part-time.
        5. **compensation_range**: Salary or rate if mentioned, else null.
        6. **company_profile**: Brief company overview/industry summary.
        7. **company_culture_values**: List of 3-5 company values/culture traits mentioned or implied.
        8. **reporting_manager**: Reporting manager title/role if mentioned (e.g. "Reports to VP of Engineering"), else null.
        9. **hr_recruiter_contact**: HR/Recruiter contact name or title if mentioned, else null.
        10. **leadership_team_structure**: Team context or direct reports if mentioned, else null.
        11. **key_responsibilities**: List 5-8 main duties.
        12. **must_have_skills**: List 5-7 non-negotiable requirements.
        13. **nice_to_have_skills**: List 3-5 preferred qualifications.
        14. **tech_stack_tools**: List all technical tools, platforms, frameworks, software mentioned (e.g. SAP S/4HANA, AWS, Python, ServiceNow, TOGAF).
        15. **required_languages**: Languages mentioned (e.g. German C1, English Fluent).
        16. **preferred_certifications**: Certifications mentioned (e.g. PMP, AWS Certified, CISSP, ITIL).
        17. **strategic_pain_points**: What core business/operational problems is this role hired to solve?
        18. **target_vocabulary_keywords**: 10-15 exact industry terms, acronyms, and keywords for ATS matching.
        
        Return ONLY a valid JSON object with the above keys. Set missing values to null or empty lists.
        """

        try:
            parsed = await self.llm.generate_json(prompt)
            if not parsed or "error" in parsed:
                raise ValueError("Structured parsing failed")

            # Clean fallback overrides
            if fallback_title and (not parsed.get("job_title") or parsed["job_title"] == "Position"):
                parsed["job_title"] = fallback_title
            if fallback_company and (not parsed.get("company_name") or parsed["company_name"] == "Company"):
                parsed["company_name"] = fallback_company

            company_name = parsed.get("company_name") or fallback_company or "Company"
            job_title = parsed.get("job_title") or fallback_title or "Position"

            # Enrich with Company Intelligence Service (investor intel, strategic focus)
            intel = await self.company_intel.get_company_intelligence(
                company_name=company_name,
                job_title=job_title,
                industry=parsed.get("company_profile", "")
            )

            parsed["company_challenges_and_strategic_focus"] = intel.get(
                "company_challenges_and_strategic_focus", []
            )
            if not parsed.get("company_culture_values"):
                parsed["company_culture_values"] = intel.get("company_culture_values", [])

            # Compute completeness score
            parsed["completeness_score"] = self.calculate_completeness_score(parsed)
            return parsed

        except Exception as e:
            logger.error(f"Error parsing job description: {e}")
            fallback_schema = {
                "job_title": fallback_title or "Position",
                "company_name": fallback_company or "Company",
                "location_work_mode": fallback_location or "Switzerland",
                "employment_type": "Permanent",
                "compensation_range": None,
                "company_profile": f"{fallback_company} operations.",
                "company_culture_values": ["Professional Excellence"],
                "company_challenges_and_strategic_focus": [
                    f"Process and technology execution at {fallback_company or 'employer'}."
                ],
                "reporting_manager": None,
                "hr_recruiter_contact": None,
                "leadership_team_structure": None,
                "key_responsibilities": [],
                "must_have_skills": [],
                "nice_to_have_skills": [],
                "tech_stack_tools": [],
                "required_languages": ["English"],
                "preferred_certifications": [],
                "strategic_pain_points": [],
                "target_vocabulary_keywords": []
            }
            fallback_schema["completeness_score"] = self.calculate_completeness_score(fallback_schema)
            return fallback_schema
