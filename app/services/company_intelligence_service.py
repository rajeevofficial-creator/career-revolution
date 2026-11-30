"""
Company Intelligence Service — Extracts company challenges, strategic focus, and investor themes.

Provides high-impact commercial context for executive positioning and cover letter hooks.
"""

import logging
import json
from typing import Dict, Any, List, Optional
from app.services.llm_analysis import LLMAnalysisService

logger = logging.getLogger(__name__)

class CompanyIntelligenceService:
    """Extracts strategic company insights, investor call highlights, and core business challenges."""

    def __init__(self):
        self.llm = LLMAnalysisService()

    async def get_company_intelligence(self, company_name: str, job_title: str = "", industry: str = "") -> Dict[str, Any]:
        """
        Gather strategic company intelligence for a given employer.
        Returns a dict with company_profile, company_challenges_and_strategic_focus, and company_culture_values.
        """
        if not company_name or company_name.strip().lower() in ("unknown", "n/a", "company", "position"):
            return {
                "company_name": company_name or "Unknown Company",
                "company_profile": "General Enterprise",
                "company_culture_values": ["Professionalism", "Quality", "Customer Focus"],
                "company_challenges_and_strategic_focus": [
                    "Operational efficiency and process optimization",
                    "Digital transformation and technology modernization",
                    "Strategic market expansion and competitive positioning"
                ]
            }

        prompt = f"""
        Act as an Executive Strategy Consultant and Financial Analyst.
        Provide strategic intelligence for the following employer:
        
        COMPANY NAME: {company_name}
        ROLE CONTEXT: {job_title}
        INDUSTRY / SECTOR: {industry}
        
        REQUIREMENTS:
        Extract or infer real-world corporate strategy, market challenges, and management priorities for this company:
        1. **company_profile**: A concise 1-2 sentence overview of the company's market position, scale, and primary industry focus.
        2. **company_culture_values**: List 3-5 core cultural/organizational values (e.g. Data-Driven, High Compliance, Agile Innovation, Patient-Centric).
        3. **company_challenges_and_strategic_focus**: List 3-4 specific strategic challenges or focus areas currently facing this company (e.g., margin optimization, legacy modernization, Q3 market expansion, regulatory compliance, AI adoption, supply chain resilience).
        
        Return ONLY a valid JSON object with keys:
        'company_profile', 'company_culture_values', 'company_challenges_and_strategic_focus'.
        """

        try:
            result = await self.llm.generate_json(prompt)
            if not result or "error" in result:
                raise ValueError("LLM returned empty or error result")

            return {
                "company_name": company_name,
                "company_profile": result.get("company_profile", f"{company_name} corporate operations."),
                "company_culture_values": result.get("company_culture_values", ["Quality", "Innovation"]),
                "company_challenges_and_strategic_focus": result.get(
                    "company_challenges_and_strategic_focus",
                    [f"Digital transformation and market growth at {company_name}."]
                )
            }
        except Exception as e:
            logger.warning(f"Error fetching intelligence for {company_name}: {e}")
            return {
                "company_name": company_name,
                "company_profile": f"{company_name} enterprise.",
                "company_culture_values": ["Professional Excellence", "Customer Success"],
                "company_challenges_and_strategic_focus": [
                    f"Scaling technology and operations at {company_name}.",
                    "Optimizing operational efficiency and cross-functional execution."
                ]
            }
