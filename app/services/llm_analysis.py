"""
LLM Analysis Service — document and career data extraction.

Wraps the LLMBridge so callers don't need to know which provider is active.
Existing API (analyze_text, analyze_file, generate_json, etc.) is preserved
for backward compatibility with JobPreparationAgent and other callers.
"""

import os
import json
import logging
from typing import Dict, List, Any, Optional
from app.config import settings

logger = logging.getLogger(__name__)

# Lazy import of the bridge — avoids import-time failures if SDKs missing
_bridge = None

def _get_bridge():
    global _bridge
    if _bridge is None:
        from agents.core.llm_bridge import build_bridge_from_settings
        _bridge = build_bridge_from_settings()
    return _bridge

class LLMAnalysisService:
    """
    Service for career document analysis and UI decision making.
    Delegates to LLMBridge for provider-agnostic calls.
    Keeps the legacy Gemini model reference for methods that need it directly
    (analyze_file uses the SDK's multimodal API directly).
    """

    def __init__(self):
        self.api_key = settings.gemini_api_key

        # This class holds NO model handle of its own. It used to build a
        # `genai.GenerativeModel` here and call `generate_content()` directly for
        # file analysis, page validation, and as a fallback whenever the bridge
        # returned an error — three paths that spent real money without passing
        # the budget guard, and the fallback also sent *text* to the vision-only
        # provider. Every model call now goes through `_get_bridge()`, which is
        # the only place a provider is reachable (CLAUDE.md invariant 12).

        self.json_schema = """
        {
            "personal_info": {
                "name": "string or null",
                "email": "string or null",
                "phone": "string or null",
                "location": "string or null",
                "desired_job_title": "target or current headline role title (e.g. CIO | Head of IT & AI Transformation) or null",
                "summary": "a professional executive summary of the candidate (3-4 sentences)",
                "linkedin_url": "string or null",
                "sector": "the broad sector the user works in (e.g., Technology, Healthcare, Finance) or null",
                "industry": "the specific industry the user works in (e.g., Enterprise IT, Software, Pharmaceuticals, Banking) or null"
            },
            "competency_matrix": [
                {
                    "pillar": "Executive IT Leadership & Governance | Enterprise Platforms & Operations | Emerging Tech & AI Architecture",
                    "items": ["list of 3-6 Level-2 systemic capabilities/competencies proven in the CV (e.g. Target Operating Model (TOM), IT Financial Governance (Capex/Opex/TCO), Autonomous Multi-Agent Systems)"]
                }
            ],
            "skills": ["list of specific Level-3 atomic tools, platforms, languages, and governance frameworks (e.g. LangGraph, RAG, ServiceNow ITSM, SAP S/4HANA, ISO 27001, NIS2, DORA, Python)"],
            "experience": [
                {
                    "title": "specific project role or job title",
                    "company": "client name or employer name",
                    "location": "city/country or null",
                    "start_date": "YYYY-MM or YYYY or null",
                    "end_date": "YYYY-MM or YYYY or 'Present' or null",
                    "is_current": true,
                    "description": "1-2 sentence overview of role scope, mandate, team size, or budget",
                    "achievements": ["bullet 1 with concrete business outcome/metric", "bullet 2 with technical/strategic achievement"]
                }
            ],
            "education": [
                {
                    "institution": "university/school name (academic institutions ONLY, not certifications)",
                    "degree": "academic degree name (e.g. MBA, M.Sc., B.Tech.)",
                    "start_date": "YYYY or null",
                    "end_date": "YYYY or null"
                }
            ],
            "certifications": [
                {
                    "name": "professional certification name (e.g. ITIL v4, SAFe 6.0, PRINCE2, PMP, TOGAF, CGEIT)",
                    "issuer": "issuing organization or null",
                    "date": "YYYY-MM or YYYY or null"
                }
            ]
        }
        """

    def is_available(self) -> bool:
        """
        True when the bridge can serve at least one modality.

        Text and vision have separate providers and separate keys, so either can
        be available without the other. Callers that specifically need vision
        should check `vision_available()`.
        """
        bridge = _get_bridge()
        return bridge.is_available() or bridge.vision_available()

    def vision_available(self) -> bool:
        """True when Gemini is configured — the only provider that sees images."""
        return _get_bridge().vision_available()

    async def analyze_text(self, text: str, document_context: str = "CV/Resume") -> Dict[str, Any]:
        """Analyze document text using Gemini and extract structured data."""
        if not self.is_available():
            return {"error": "LLM service not configured"}

        prompt = f"""
        Analyze the following text from a {document_context} and extract career-related information aligned with the global 3-Tier Talent Ontology (ESCO / Lightcast):
        IMPORTANT:
        - Tier 1 & Tier 2 (`competency_matrix`): Group high-level, outcome-oriented capabilities (e.g. Target Operating Model, IT Financial Governance, Enterprise Risk & Compliance, ServiceNow Transformation, SAP S/4HANA Rollouts, Autonomous Multi-Agent Systems) into the 3 Executive Pillars.
        - Tier 3 (`skills`): Extract granular, executable tools, technologies, frameworks, and methodologies (e.g. LangGraph, RAG, LLMOps, Python, ServiceNow ITSM, ISO 27001, DORA, NIS2).
        - For Experiences: Separate the role scope (`description`, 1-2 sentences) from concrete bullet points (`achievements`, array of strings). Set `is_current: true` if `end_date` is Present/Current.
        - Separate Academic Degrees (`education`) from Professional Certifications (`certifications`). Do NOT put certifications inside `education`.
        - For Dates: Look for year/month ranges like '2023-2024' or '2024-09 - Present'. If a date is missing, return null. Do NOT make up dates.
        
        Return the result ONLY as a valid JSON object with this exact structure:
        {self.json_schema}

        Document Text:
        ---
        {text}
        ---
        """
        return await self._get_gemini_response(prompt)

    async def generate_json(self, prompt: str) -> Dict[str, Any]:
        """
        Generic method to get a JSON response from Gemini without resume-specific wrapping.
        Expects the prompt to define the JSON structure.
        """
        if not self.is_available():
            return {"error": "LLM service not configured"}
        return await self._get_gemini_response(prompt)

    async def verify_alignment(self, content: str, profile_data: Dict[str, Any]) -> Dict[str, Any]:
        """Deeply verify if a job description fits a user profile."""
        if not self.is_available():
            return {"is_perfect_match": False, "reason": "LLM skip"}

        prompt = f"""
        Analyze this Job Description against the User Profile.
        
        User Profile:
        {json.dumps(profile_data, indent=2)}
        
        Job Description:
        ---
        {content[:4000]} # Limit for context window
        ---
        
        Task:
        1. Is this a strong match (85%+) for the user's skills and desired role?
        2. Extracted Job Title: (The actual title from the text)
        3. Extracted Company: (The actual company from the text)
        4. Summary of why matching:
        
        Return JSON object:
        {{
            "is_perfect_match": boolean,
            "match_score": 0-100,
            "extracted_title": "string",
            "extracted_company": "string",
            "reason": "string",
            "critical_skills_found": ["list"]
        }}
        """
        return await self._get_gemini_response(prompt)

    async def analyze_image(self, image_bytes: bytes, mime_type: str = "image/jpeg") -> Dict[str, Any]:
        """Analyze a document image (e.g., certificate or CV page) using Gemini Vision."""
        return await self.analyze_file(image_bytes, mime_type)

    async def analyze_file(self, file_bytes: bytes, mime_type: str) -> Dict[str, Any]:
        """Analyze a document file (image or PDF) using Gemini Vision/Multimodal."""
        if not self.is_available():
            return {"error": "LLM service not configured"}

        prompt = f"""
        Analyze this document and extract career information. 
        IMPORTANT: 
        - If this is a CV or Resume, look for contact details (Phone, Email, LinkedIn, Address) which are often located in a sidebar, column, or header.
        - For Experiences: Differentiate between the Client/Company and your specific Role in each project.
        - For Education: Extract institution, degree, and specific graduation years or months.
        - For Dates: Extract year or month intervals accurately.
        
        Return the result ONLY as a valid JSON object with this exact structure:
        {self.json_schema}
        """

        # Through the bridge, so the call is metered and capped. This used to
        # call `self.model.generate_content()` directly — real Gemini spend that
        # never reached the budget guard.
        return await _get_bridge().multimodal(prompt, file_bytes, mime_type)

    async def validate_job_page_image(self, screenshot_bytes: bytes, country: str = "Switzerland") -> Dict[str, Any]:
        """
        Use Gemini Vision to visually validate that a page screenshot shows actual job listings
        filtered to a specific country.

        Returns:
            {
                "shows_job_listings": bool,
                "country_specific": bool,
                "job_count_estimate": int or null,
                "confidence": "high|medium|low",
                "notes": "short explanation"
            }
        """
        if not self.is_available():
            return {"error": "LLM service not configured"}

        prompt = f"""
You are a QA engineer validating a job search portal page for the Career Revolution platform.

Look at this screenshot of a web page and answer the following questions:

1. Does this page show a LIST of job openings/vacancies (not just a careers landing page or homepage)?
2. Do the jobs appear to be filtered or targeted to {country} specifically?
   (Look for country filters, location labels, city names in {country}, or URL/breadcrumb indicators.)
3. Approximately how many job listings are visible on the page?

Return ONLY a valid JSON object:
{{
    "shows_job_listings": true or false,
    "country_specific": true or false,
    "job_count_estimate": number or null,
    "confidence": "high" or "medium" or "low",
    "notes": "1-2 sentence explanation of what the page shows"
}}
"""
        # Through the bridge — metered and capped. Safety-filter and truncation
        # handling now lives in `multimodal()`, which reports them as an error
        # rather than raising on `.text`.
        try:
            result = await _get_bridge().multimodal(
                prompt, screenshot_bytes, "image/png"
            )

            if isinstance(result, dict) and "shows_job_listings" in result:
                return result

            # No verdict — inconclusive, never a hard "this is not a job board".
            # A source wrongly judged invalid is removed from the registry and
            # its whole catalogue stops being crawled, so the safe direction
            # here is "we do not know".
            notes = (
                result.get("error") if isinstance(result, dict) and result.get("error")
                else "Could not parse LLM response"
            )
            return {"shows_job_listings": None, "country_specific": False,
                    "confidence": "low", "notes": notes,
                    "job_count_estimate": None,
                    "api_error": notes if "error" in (result or {}) else None}
        except Exception as e:
            logger.error(f"Visual job page validation failed: {e}")
            return {"error": str(e), "shows_job_listings": None}

    async def identify_ui_element(self, screenshot_bytes: bytes, goal_description: str) -> Dict[str, Any]:
        """
        Use vision to identify an interactive UI element from a labeled screenshot.
        Routes through LLMBridge (provider-agnostic).
        """
        if not self.is_available():
            return {"error": "LLM service not configured"}

        from agents.core.llm_bridge import LLMTier
        prompt = f"""
You are an AI browser assistant. I need to perform a specific action on this web page.
GOAL: {goal_description}

TASK:
1. Look at the screenshot. Many interactive elements have small colored labels with numbers (e.g. [1], [2], [15]).
2. Identify the EXACT element that corresponds to the GOAL.
   - For "Click the apply button": look for "Apply", "Easy Apply", "Jetzt bewerben", "Postuler", "I'm interested".
3. Return the number inside the label for that element (e.g. if the label is [15], return "15").

Return ONLY valid JSON:
{{
    "element_id": "number_as_string or null",
    "element_type": "button|link|input|unknown",
    "confidence": 0-100,
    "reasoning": "short explanation"
}}
"""
        return await _get_bridge().vision(prompt, screenshot_bytes, LLMTier.VISION)

    async def decide_universal_apply_action(
        self,
        screenshot_bytes: bytes,
        page_url: str,
        user_profile: Dict[str, Any],
        step_history: List[str],
    ) -> Dict[str, Any]:
        """
        Legacy entry point kept for backward compatibility.
        New code should use ApplyOrchestrator directly.
        Routes through LLMBridge (provider-agnostic).
        """
        if not self.is_available():
            return {"error": "LLM service not configured"}

        from agents.core.llm_bridge import LLMTier
        safe_profile = {k: v for k, v in user_profile.items()
                        if k not in ("linkedin_password", "email_password")}
        prompt = f"""
You are an autonomous Job Application Agent completing a job application.

USER PROFILE:
{json.dumps(safe_profile, indent=2)}

CONTEXT:
- URL: {page_url}
- Recent steps: {", ".join(step_history[-5:]) if step_history else "Start"}

Interactive elements are labeled [N]. Identify the next single action.

AVAILABLE ACTIONS: TYPE | CLICK | UPLOAD | SELECT | WAIT | FINISH_SUCCESS | INTERVENTION

Return ONLY valid JSON:
{{
    "action": "TYPE|CLICK|UPLOAD|SELECT|WAIT|FINISH_SUCCESS|INTERVENTION",
    "element_id": "string or null",
    "value": "string or null",
    "reasoning": "one sentence",
    "is_success_page": false,
    "current_stage": "LOGIN|REGISTER|PERSONAL_INFO|EXPERIENCE|QUESTIONS|REVIEW|SUCCESS",
    "account_metadata": {{
        "is_creating_account": false,
        "platform_name": null,
        "username": null,
        "password": null
    }}
}}
"""
        result = await _get_bridge().vision(prompt, screenshot_bytes, LLMTier.VISION)
        if "error" in result:
            return {"action": "INTERVENTION", "reason": result["error"]}
        return result

    async def _get_text_response(self, prompt: str) -> Dict[str, Any]:
        """
        Route a text prompt through the bridge, which means DeepSeek.

        There is deliberately NO fallback to Gemini. The previous version
        retried against a direct Gemini text model whenever the bridge returned
        any error — which defeated both provider policies at once: it sent text
        to the vision-only provider (§0.6), and because a budget refusal *is* an
        error, a call refused by the daily cap or the loop guard would spend
        money anyway (§0.7). A refusal must stay refused.
        """
        from agents.core.llm_bridge import LLMTier
        return await _get_bridge().text(prompt, LLMTier.MICRO)

    # Retained so existing call sites keep working; the name was misleading
    # once text stopped going to Gemini.
    _get_gemini_response = _get_text_response

    def _parse_json_response(self, response_text: str) -> Dict[str, Any]:
        """Parse JSON from Gemini response text."""
        try:
            # Look for JSON code blocks first
            if '```json' in response_text:
                json_start = response_text.find('```json') + 7
                json_end = response_text.rfind('```')
                json_data = response_text[json_start:json_end].strip()
            elif '```' in response_text:
                json_start = response_text.find('```') + 3
                json_end = response_text.rfind('```')
                json_data = response_text[json_start:json_end].strip()
            else:
                # Fallback to finding braces or brackets
                bracket_start = response_text.find('[')
                brace_start = response_text.find('{')
                
                # Pick the first one that appears
                if bracket_start != -1 and brace_start != -1:
                    json_start = min(bracket_start, brace_start)
                else:
                    json_start = bracket_start if bracket_start != -1 else brace_start
                
                # Find the matching end
                if json_start == bracket_start:
                    json_end = response_text.rfind(']') + 1
                else:
                    json_end = response_text.rfind('}') + 1
                
                if json_start != -1 and json_end > json_start:
                    json_data = response_text[json_start:json_end]
                else:
                    logger.error(f"Could not find JSON in Gemini response: {response_text}")
                    return {"error": "Invalid response format from LLM"}
            
            return json.loads(json_data)
        except Exception as e:
            logger.error(f"Error parsing Gemini JSON: {e}")
            return {"error": f"JSON Parse Error: {str(e)}"}
