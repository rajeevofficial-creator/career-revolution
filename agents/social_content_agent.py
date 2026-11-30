"""
SocialContentAgent — AI-powered Executive Personal Branding, Portal Algorithm SEO,
and Autonomous Social Visibility Engine.

Capabilities:
  - Build rich, 3-Tier Ontology & Market-Demand grounded author context (`build_master_context`)
  - Calibrate thought-leadership altitude across all seniority tiers (`L1` Specialist to `L4` CXO)
  - Suggest high-authority topic ideas targeting exact recruiter search keywords & market skill gaps
  - Generate LinkedIn articles, short posts, and threads optimized for portal algorithm dwell-time
  - 1-Click Article -> 3 LinkedIn Posts Content Multiplier (`repurpose_article_to_posts`)
  - 1-Click Weekly Executive PR Autopilot Campaign (`generate_weekly_autopilot_campaign`)
  - Unified Visibility & Recruiter Algorithm Readiness Dashboard
"""

import json
import logging
import re
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional

from sqlalchemy.orm import Session

from app.models.database import (
    JobOpportunity,
    LinkedInProfileAudit,
    MarketIntelligenceReport,
    SocialContentPiece,
    SocialTopicIdea,
    User,
    UserExperience,
    UserProfile,
    UserSkill,
)
from app.services.job_refinement import calibrate_seniority_tier
from app.services.llm_analysis import LLMAnalysisService
from app.services.ontology import CANONICAL_L2_CAPABILITIES, OntologyService
from app.services.profile_context import build_master_context

logger = logging.getLogger(__name__)


# ─────────────────────────────────────────────────────────────────────────────
# Tone presets & Seniority Altitude Calibration (L1–L4)
# ─────────────────────────────────────────────────────────────────────────────
TONE_DESCRIPTIONS = {
    "thought_leader": "authoritative, insightful, data-backed — the voice of a seasoned leader sharing hard-won architectural and strategic knowledge",
    "conversational": "warm, accessible, first-person — like a candid field note from a trusted peer",
    "professional": "formal, precise, executive-ready — structured for C-suite, board, and enterprise B2B audiences",
    "storytelling": "narrative-driven, personal, uses a high-stakes problem → trade-off → measurable outcome arc",
}

ALTITUDE_PERSONAS = {
    "L1": {
        "code": "L1",
        "label": "L1 — Hands-On Specialist / Individual Contributor",
        "voice": (
            "Write from the perspective of a deeply technical, hands-on specialist/engineer. "
            "Focus on implementation trade-offs, production debugging, architecture patterns, "
            "code/system benchmarks, and real lessons learned building systems."
        ),
    },
    "L2": {
        "code": "L2",
        "label": "L2 — Team Lead / Manager / Solution Architect",
        "voice": (
            "Write from the perspective of an engineering/IT manager or solution architect. "
            "Focus on delivery playbooks, architectural governance, scaling cross-functional teams, "
            "bridging business requirements with technical execution, and removing delivery bottlenecks."
        ),
    },
    "L3": {
        "code": "L3",
        "label": "L3 — Director / VP / Head of Function",
        "voice": (
            "Write from the perspective of an enterprise Director / Head of IT & Transformation. "
            "Focus on Target Operating Models (TOM), multi-million budget/portfolio governance, "
            "global matrix execution, enterprise platform rollouts (ERP/ServiceNow/Cloud/AI), "
            "regulatory resilience (NIS2/DORA/ISO), and organizational change leadership."
        ),
    },
    "L4": {
        "code": "L4",
        "label": "L4 — CXO / C-Suite / Board Advisor",
        "voice": (
            "Write from the perspective of a C-Level Executive (CIO/CTO/CDO) and Board Advisor. "
            "Focus on boardroom strategy, P&L/EBITDA value creation, M&A/post-merger integration, "
            "enterprise AI economics (FinOps/TCO), sovereign risk, and macro-industry shifts."
        ),
    },
}

PLATFORM_CONSTRAINTS = {
    "linkedin": {
        "article": {"min_words": 700, "max_words": 1400, "format": "markdown with ## subheadings"},
        "post":    {"min_words": 110, "max_words": 280,  "format": "plain text with crisp line breaks, zero markdown headers"},
    },
    "twitter": {
        "post":    {"min_words": 20,  "max_words": 60,   "format": "concise, punchy, single insight"},
        "thread":  {"min_words": 150, "max_words": 350,  "format": "numbered tweets 1/ 2/ 3/ ... format"},
    },
    "medium": {
        "article": {"min_words": 900, "max_words": 2000, "format": "markdown with # title, ## sections, SEO-friendly"},
    },
    "github": {
        "about":   {"min_words": 30,  "max_words": 80,   "format": "plain text, 3 lines max"},
    },
}


class SocialContentAgent:

    def __init__(self, db: Session):
        self.db = db
        self.llm = LLMAnalysisService()

    # ─────────────────────────────────────────────────────────────────────────
    # Internal helpers: 3-Tier Ontology + Market Gap + Seniority Calibration
    # ─────────────────────────────────────────────────────────────────────────

    def _compute_career_years(self, experiences: List[UserExperience], summary: str = "") -> int:
        """
        Compute actual career span in years from earliest start_date or summary text,
        never `len(experiences)`.
        """
        years_from_dates = 0
        earliest_year = None
        current_year = datetime.utcnow().year
        for e in experiences:
            if e.start_date:
                try:
                    y = e.start_date.year
                    if 1975 <= y <= current_year:
                        if earliest_year is None or y < earliest_year:
                            earliest_year = y
                except Exception:
                    pass
        if earliest_year:
            years_from_dates = max(1, current_year - earliest_year)

        # Also check explicit "20+ years" in summary
        years_from_text = 0
        if summary:
            m = re.search(r"(\d{1,2})\+?\s*years?\b", summary, re.I)
            if m:
                try:
                    years_from_text = int(m.group(1))
                except Exception:
                    pass

        best = max(years_from_dates, years_from_text)
        if best > 0:
            return min(best, 45)
        return max(len(experiences) * 3, 5) if experiences else 8

    def _build_user_context(self, user_id: int, override_altitude: Optional[str] = None) -> Dict[str, Any]:
        """
        Compile a rich 3-Tier Ontology & Market-Intelligence grounded profile snapshot
        for executive ghostwriting and recruiter algorithm SEO.
        """
        user = self.db.query(User).filter(User.id == user_id).first()
        profile = self.db.query(UserProfile).filter(UserProfile.user_id == user_id).first()
        experiences = (
            self.db.query(UserExperience)
            .filter(UserExperience.user_id == user_id)
            .order_by(UserExperience.start_date.desc())
            .all()
        )
        master_ctx = build_master_context(self.db, user_id) or {}

        current_role = (
            (profile.current_job_title if profile and profile.current_job_title else "")
            or (experiences[0].position if experiences and experiences[0].position else "")
            or master_ctx.get("target_title")
            or "Senior Technology & Transformation Leader"
        )
        target_role = (
            (profile.desired_job_title if profile and profile.desired_job_title else "")
            or master_ctx.get("target_title")
            or current_role
        )
        summary_text = (profile.summary if profile and profile.summary else "") or master_ctx.get("summary") or ""
        experience_years = self._compute_career_years(experiences, summary_text)

        # Calibrate L1–L4 seniority tier from target role + summary
        sen_info = calibrate_seniority_tier(
            target_role or current_role,
            f"{summary_text}\n" + "\n".join(f"{e.position} {e.description or ''}" for e in experiences[:4]),
            None,
        )
        detected_tier = (sen_info.get("seniority_tier") or sen_info.get("seniority_code") or "L3").upper()
        if detected_tier not in ALTITUDE_PERSONAS:
            detected_tier = "L3"
        active_tier = (override_altitude or detected_tier).upper()
        if active_tier not in ALTITUDE_PERSONAS:
            active_tier = detected_tier
        altitude_meta = ALTITUDE_PERSONAS[active_tier]

        # Extract 3-Pillar Executive Competency Matrix
        competency_matrix = master_ctx.get("competency_matrix") or []
        pillar_lines = []
        canonical_keywords = []
        for p in competency_matrix:
            if isinstance(p, dict) and p.get("pillar"):
                items = [str(x) for x in (p.get("items") or []) if x]
                pillar_lines.append(f"  * {p['pillar']}: {', '.join(items[:6])}")
                canonical_keywords.extend(items[:4])

        # Extract concrete career proof points & achievements
        exp_lines = []
        proof_points = []
        for e in experiences[:6]:
            line = f"- {e.position} at {e.company}"
            if e.start_date:
                end = e.end_date.strftime("%Y") if e.end_date else "Present"
                line += f" ({e.start_date.strftime('%Y')}–{end})"
            exp_lines.append(line)
            for raw_text in [e.achievements or "", e.description or ""]:
                for b in raw_text.split("\n"):
                    b_clean = b.strip().lstrip("•-* ").strip()
                    if len(b_clean) >= 35 and len(proof_points) < 8:
                        proof_points.append(f"[{e.company}] {b_clean}")

        # Pull latest Market Intelligence Report or LinkedIn Profile Audit gaps so content
        # addresses the exact high-demand keywords recruiters search for
        market_hot_themes: List[str] = []
        latest_mi = (
            self.db.query(MarketIntelligenceReport)
            .filter(MarketIntelligenceReport.user_id == user_id)
            .order_by(MarketIntelligenceReport.created_at.desc())
            .first()
        )
        if latest_mi and latest_mi.cohort_stats:
            try:
                stats_obj = json.loads(latest_mi.cohort_stats) if isinstance(latest_mi.cohort_stats, str) else latest_mi.cohort_stats
                sigs = (stats_obj.get("top_capabilities") or stats_obj.get("top_signals") or []) if isinstance(stats_obj, dict) else []
                for s in sigs[:8]:
                    if isinstance(s, dict):
                        lbl = s.get("name") or s.get("label") or s.get("capability")
                        pct = s.get("prevalence_pct") or s.get("pct") or 25
                        if lbl:
                            market_hot_themes.append(f"{lbl} ({pct}% demand)")
            except Exception:
                pass

        latest_audit = (
            self.db.query(LinkedInProfileAudit)
            .filter(LinkedInProfileAudit.user_id == user_id)
            .order_by(LinkedInProfileAudit.audited_at.desc())
            .first()
        )
        if latest_audit and latest_audit.gaps:
            try:
                gaps_list = latest_audit.gaps if isinstance(latest_audit.gaps, list) else json.loads(latest_audit.gaps)
                for g in gaps_list[:5]:
                    if isinstance(g, dict) and g.get("capability"):
                        label = f"{g['capability']} ({g.get('market_demand_pct', 20)}% recruiter demand)"
                        if label not in market_hot_themes:
                            market_hot_themes.append(label)
            except Exception:
                pass

        if not market_hot_themes:
            # Fallback to canonical L2 capabilities
            market_hot_themes = [c["label"] for c in CANONICAL_L2_CAPABILITIES[:6]]

        tech_skills = (master_ctx.get("skills") or [])[:20]
        certifications = (master_ctx.get("certifications") or [])[:8]

        return {
            "name": user.full_name if user and user.full_name else "Executive Professional",
            "current_role": current_role,
            "target_role": target_role,
            "summary": summary_text[:550],
            "location": (profile.location if profile and profile.location else "Switzerland"),
            "industry": (profile.industry if profile and profile.industry else "Enterprise Technology & Transformation"),
            "experience_years": experience_years,
            "seniority_tier": active_tier,
            "seniority_label": altitude_meta["label"],
            "altitude_voice": altitude_meta["voice"],
            "recent_experience": "\n".join(exp_lines) or "- Senior Leadership & Transformation Roles",
            "proof_points": "\n".join(f"  - {pp}" for pp in proof_points[:6]) or "  - Delivered enterprise-scale transformation programs",
            "competency_pillars": "\n".join(pillar_lines),
            "canonical_keywords": canonical_keywords[:12],
            "market_hot_themes": market_hot_themes[:8],
            "technical_skills": tech_skills,
            "certifications": certifications,
        }

    # ─────────────────────────────────────────────────────────────────────────
    # Topic suggestion (3-Tier Ontology + Market Demand + Recruiter SEO)
    # ─────────────────────────────────────────────────────────────────────────

    async def suggest_topics(
        self,
        user_id: int,
        count: int = 9,
        altitude: Optional[str] = None,
    ) -> list[dict]:
        """
        Generate AI-suggested topic ideas grounded in the user's 3-Tier Competency Matrix,
        real career proof points, and live market demand gaps.
        Saves them to DB and returns the full topic list.
        """
        ctx = self._build_user_context(user_id, override_altitude=altitude)

        prompt = f"""
You are an elite Executive PR & Personal Branding Strategist (replacing a $8,000/month CXO branding agency).
Your goal is to make this professional rank #1 in LinkedIn Recruiter / portal search algorithms and establish unmistakable domain authority.

AUTHOR PROFILE:
- Name: {ctx['name']}
- Current Role: {ctx['current_role']}
- Target Role: {ctx['target_role']}
- Location / Market: {ctx['location']} ({ctx['industry']})
- Career Experience: {ctx['experience_years']}+ years
- Calibrated Seniority Altitude: {ctx['seniority_label']}
- Altitude Voice Directive: {ctx['altitude_voice']}
- Executive Summary: {ctx['summary']}
- 3-Pillar Executive Competency Matrix:
{ctx['competency_pillars']}
- Verified Career Proof Points & Roles:
{ctx['recent_experience']}
{ctx['proof_points']}
- High-Demand Market & Recruiter Search Themes to Target:
  {', '.join(ctx['market_hot_themes'])}
- Key Skills & Certifications: {', '.join(ctx['technical_skills'][:12])} | {', '.join(ctx['certifications'])}

TASK: Generate {count} high-impact thought-leadership topic ideas tailored to this person's {ctx['seniority_tier']} altitude.
Each topic MUST:
1. Combine a real proof point from their career with a high-demand Market/Recruiter search theme so their profile indexes for those exact keywords.
2. Sound like a battle-tested practitioner at the {ctx['seniority_tier']} level (contrarian trade-offs, governance frameworks, real numbers/outcomes — zero generic AI fluff).
3. Include the primary 3-Tier Ontology / Recruiter SEO keyword phrase it targets.

For each topic return:
- title: Punchy, scroll-stopping title (max 14 words)
- summary: 2-sentence hook explaining the specific angle, proof point, and why hiring decision-makers care (include `[SEO Pillar: <keyword>]` at the end)
- category: one of [thought_leadership, case_study, industry_insight, how_to, career_story]
- relevance_score: integer 8-10
- suggested_platform: linkedin
- suggested_tone: thought_leader | storytelling | professional | conversational

Return ONLY a valid JSON object: {{ "topics": [ ... ] }}
"""
        result = await self.llm.generate_json(prompt)
        topics_raw = result.get("topics", []) if isinstance(result, dict) else []

        # Fallback deterministic high-authority topics if LLM is offline or returns empty
        if not topics_raw:
            top_themes = ctx["market_hot_themes"][:4] or [
                "Target Operating Model (TOM)",
                "Enterprise AI Governance",
                "ServiceNow & ERP Transformation",
                "IT Financial Governance (FinOps/TCO)",
            ]
            topics_raw = [
                {
                    "title": f"Why 70% of {top_themes[0].split('(')[0].strip()} Programs Stall Before Year Two",
                    "summary": f"Lessons from {ctx['experience_years']}+ years leading enterprise transformation: how to align operating model governance with measurable P&L outcomes. [SEO Pillar: {top_themes[0]}]",
                    "category": "thought_leadership",
                    "relevance_score": 10,
                    "suggested_platform": "linkedin",
                    "suggested_tone": "thought_leader",
                },
                {
                    "title": f"From Pilot Purgatory to Production ROI: Scaling Enterprise AI & Automation",
                    "summary": f"A practical governance framework for moving multi-agent AI and enterprise platforms from boardroom slides into audited production. [SEO Pillar: Enterprise AI & Governance]",
                    "category": "case_study",
                    "relevance_score": 9,
                    "suggested_platform": "linkedin",
                    "suggested_tone": "storytelling",
                },
                {
                    "title": f"The Hidden TCO Trap in Global ERP & Platform Consolidations",
                    "summary": f"How senior technology leaders protect delivery velocity and Capex/Opex discipline during complex multi-country rollouts. [SEO Pillar: IT Financial Governance & ERP]",
                    "category": "industry_insight",
                    "relevance_score": 9,
                    "suggested_platform": "linkedin",
                    "suggested_tone": "professional",
                },
            ]

        saved = []
        for t in topics_raw[:count]:
            title_clean = (t.get("title") or "Untitled").strip()
            # Avoid exact duplicate titles for the same user
            existing = (
                self.db.query(SocialTopicIdea)
                .filter(SocialTopicIdea.user_id == user_id, SocialTopicIdea.title == title_clean)
                .first()
            )
            if existing:
                saved.append(_topic_to_dict(existing))
                continue

            idea = SocialTopicIdea(
                user_id=user_id,
                title=title_clean,
                summary=t.get("summary", ""),
                source="ai_suggested",
                category=t.get("category", "thought_leadership"),
                relevance_score=int(t.get("relevance_score", 9)),
            )
            self.db.add(idea)
            self.db.flush()
            d = _topic_to_dict(idea)
            d["suggested_platform"] = t.get("suggested_platform", "linkedin")
            d["suggested_tone"] = t.get("suggested_tone", "thought_leader")
            saved.append(d)

        self.db.commit()
        return self.list_topics(user_id)

    async def save_user_topic(self, user_id: int, title: str, summary: str = "") -> dict:
        """Save a manually-entered topic from the user."""
        idea = SocialTopicIdea(
            user_id=user_id,
            title=title.strip(),
            summary=(summary or "").strip(),
            source="user_provided",
            category="thought_leadership",
            relevance_score=9,
        )
        self.db.add(idea)
        self.db.commit()
        self.db.refresh(idea)
        return _topic_to_dict(idea)

    # ─────────────────────────────────────────────────────────────────────────
    # Content generation (Altitude-Calibrated + Algorithm SEO Optimized)
    # ─────────────────────────────────────────────────────────────────────────

    async def generate_content(
        self,
        user_id: int,
        topic_id: Optional[int] = None,
        custom_topic: Optional[str] = None,
        content_type: str = "article",   # article | post | thread
        platform: str = "linkedin",      # linkedin | twitter | medium | github
        tone: str = "thought_leader",
        altitude: Optional[str] = None,  # L1 | L2 | L3 | L4
    ) -> dict:
        """
        Generate a full content piece using the LLM, calibrated to the user's L1-L4
        altitude and enriched with 3-Tier Ontology keywords for portal search ranking.
        Returns the saved SocialContentPiece as a dict.
        """
        ctx = self._build_user_context(user_id, override_altitude=altitude)
        tone_desc = TONE_DESCRIPTIONS.get(tone, TONE_DESCRIPTIONS["thought_leader"])
        constraints = PLATFORM_CONSTRAINTS.get(platform, {}).get(content_type, {
            "min_words": 200, "max_words": 600, "format": "markdown"
        })

        # Resolve topic
        topic_title, topic_summary, topic_idea_id = "", "", None
        if topic_id:
            idea = self.db.query(SocialTopicIdea).filter(
                SocialTopicIdea.id == topic_id,
                SocialTopicIdea.user_id == user_id
            ).first()
            if idea:
                topic_title = idea.title
                topic_summary = idea.summary or ""
                topic_idea_id = idea.id
                idea.used = True
                self.db.commit()
        if custom_topic:
            topic_title = custom_topic.strip()

        if not topic_title:
            return {"error": "No topic provided"}

        structure_instructions = _get_structure_instructions(content_type, platform, constraints)

        prompt = f"""
You are a world-class Executive Ghostwriter & LinkedIn Algorithm Strategist producing content for:

AUTHOR PROFILE:
- Name: {ctx['name']}
- Current Role: {ctx['current_role']} → Target Role: {ctx['target_role']}
- Location / Market: {ctx['location']} ({ctx['industry']})
- Career Experience: {ctx['experience_years']}+ years
- Calibrated Seniority Level: {ctx['seniority_label']}
- Altitude Voice Directive: {ctx['altitude_voice']}
- 3-Pillar Executive Competency Matrix:
{ctx['competency_pillars']}
- Verified Career Roles & Proof Points:
{ctx['recent_experience']}
{ctx['proof_points']}
- Target Recruiter Search / Market Keywords to Weave in Naturally:
  {', '.join(ctx['market_hot_themes'][:6])}
- Core Technical / Governance Skills: {', '.join(ctx['technical_skills'][:12])}

TOPIC: {topic_title}
TOPIC CONTEXT: {topic_summary}

PLATFORM: {platform.upper()}
CONTENT TYPE: {content_type.upper()}
TONE: {tone_desc}
TARGET LENGTH: {constraints['min_words']}–{constraints['max_words']} words
FORMAT: {constraints['format']}

{structure_instructions}

PORTAL ALGORITHM & EXECUTIVE BRANDING RULES:
1. DWELL-TIME & READABILITY: Use short paragraphs (1-3 sentences max), crisp spacing, and concrete numbered frameworks so the LinkedIn/portal feed algorithm boosts dwell-time score.
2. RECRUITER KEYWORD SEO: Naturally weave 3-4 canonical competency terms from the author's 3-Pillar Matrix and Market Keywords into the headline, subheadings, and body so recruiter Boolean searches rank this author at the top.
3. EARNED AUTHORITY ({ctx['seniority_tier']}): Write in first-person ("I") grounded in their {ctx['experience_years']}+ years of real experience. Never invent fake employers; cite real patterns, governance trade-offs, and metrics from their actual background.
4. ZERO AI CLICHÉS: Ban phrases like "In today's fast-paced world", "I'm thrilled to announce", "delve into", "tapestry", or "game-changer".
5. ENGAGEMENT VELOCITY CTA: End with a sharp, specific strategic question that compels senior peers, hiring managers, and recruiters to comment (comments drive 8x algorithmic reach on LinkedIn).

Return ONLY a valid JSON object with these keys:
{{
  "title": "Final scroll-stopping title for the piece",
  "body": "The full content ({constraints['format']})",
  "hook_a": "Opening hook variant A (contrarian/data-driven 1-2 sentences)",
  "hook_b": "Opening hook variant B (executive story/problem-led 1-2 sentences)",
  "hashtags": ["tag1", "tag2", ...],
  "word_count": <integer>,
  "estimated_read_minutes": <integer>,
  "ai_score": <1-10 quality & algorithm readiness score>,
  "ai_feedback": "1-2 sentences explaining which 3-Tier SEO keywords and engagement triggers make this piece rank high"
}}
"""

        result = await self.llm.generate_json(prompt)

        if not isinstance(result, dict) or "error" in result or not result.get("body"):
            err_msg = result.get("error") if isinstance(result, dict) else "LLM generation failed"
            return {"error": err_msg or "Failed to generate content"}

        body_text = result.get("body", "")
        word_cnt = result.get("word_count") or len(body_text.split())
        read_min = result.get("estimated_read_minutes") or max(1, round(word_cnt / 200))

        piece = SocialContentPiece(
            user_id=user_id,
            topic_idea_id=topic_idea_id,
            title=result.get("title", topic_title),
            content_type=content_type,
            platform=platform,
            status="draft",
            body=body_text,
            hook_a=result.get("hook_a", ""),
            hook_b=result.get("hook_b", ""),
            hashtags=json.dumps(result.get("hashtags", [])),
            word_count=word_cnt,
            estimated_read_minutes=read_min,
            ai_score=result.get("ai_score") or 9,
            ai_feedback=result.get("ai_feedback", ""),
            tone=tone,
            generation_context=json.dumps({
                "topic": topic_title,
                "platform": platform,
                "content_type": content_type,
                "tone": tone,
                "seniority_tier": ctx["seniority_tier"],
            }),
        )
        self.db.add(piece)
        self.db.commit()
        self.db.refresh(piece)

        return _piece_to_dict(piece)

    # ─────────────────────────────────────────────────────────────────────────
    # Content Multiplier: Repurpose 1 Flagship Article -> 3 High-Impact Posts
    # ─────────────────────────────────────────────────────────────────────────

    async def repurpose_article_to_posts(
        self,
        user_id: int,
        piece_id: int,
        auto_schedule: bool = True,
    ) -> Dict[str, Any]:
        """
        Take an existing flagship article (or long piece) and slice it into 3 distinct,
        high-velocity LinkedIn posts (1 Contrarian Hook, 1 Framework Breakdown,
        1 Executive Takeaway / Discussion Question), optionally auto-scheduled onto the
        next optimal Tue/Wed/Thu 08:30 publishing windows.
        """
        source = (
            self.db.query(SocialContentPiece)
            .filter(SocialContentPiece.id == piece_id, SocialContentPiece.user_id == user_id)
            .first()
        )
        if not source:
            return {"error": "Source content piece not found"}

        ctx = self._build_user_context(user_id)
        prompt = f"""
You are an Executive Personal Branding Agency repurposing a client's flagship article into a 3-part LinkedIn Post Series for maximum feed algorithm reach.

AUTHOR: {ctx['name']} ({ctx['current_role']} | {ctx['seniority_label']})
SOURCE ARTICLE TITLE: {source.title}
SOURCE ARTICLE BODY:
{(source.body or '')[:4500]}

TASK: Create 3 distinct, standalone LinkedIn Posts derived from this article:
1. Post 1 (Contrarian / Pattern-Interrupt Hook): Challenge a common industry misconception using the article's core thesis.
2. Post 2 (Tactical Framework / Playbook): Distill the article's methodology into a crisp 3-to-5 point executive checklist.
3. Post 3 (Case-Study Lesson & Peer Debate): Highlight the real-world trade-off / business outcome and end with a high-engagement question for peers.

Each post must be 120–240 words, formatted in plain text with clean line breaks (no markdown ## headers), and include 6–8 targeted hashtags (without #).

Return ONLY a valid JSON object:
{{
  "posts": [
    {{
      "angle": "Contrarian Hook | Tactical Playbook | Executive Debate",
      "title": "Internal reference title for the post",
      "body": "Full LinkedIn post body text with line breaks",
      "hashtags": ["tag1", "tag2"],
      "ai_score": 9,
      "ai_feedback": "Why this post triggers LinkedIn feed dwell-time and comments"
    }}
  ]
}}
"""
        result = await self.llm.generate_json(prompt)
        posts_raw = result.get("posts", []) if isinstance(result, dict) else []
        if not posts_raw:
            return {"error": result.get("error", "Could not repurpose article into posts")}

        slot_dates = _compute_optimal_publishing_slots(count=len(posts_raw))
        created_pieces = []

        for idx, p in enumerate(posts_raw[:3]):
            body_txt = (p.get("body") or "").strip()
            if not body_txt:
                continue
            sched_dt = slot_dates[idx] if (auto_schedule and idx < len(slot_dates)) else None
            new_piece = SocialContentPiece(
                user_id=user_id,
                topic_idea_id=source.topic_idea_id,
                title=p.get("title") or f"[{p.get('angle', f'Part {idx+1}')}] {source.title}",
                content_type="post",
                platform="linkedin",
                status="scheduled" if sched_dt else "draft",
                body=body_txt,
                hook_a="",
                hook_b="",
                hashtags=json.dumps(p.get("hashtags", [])),
                word_count=len(body_txt.split()),
                estimated_read_minutes=1,
                ai_score=p.get("ai_score", 9),
                ai_feedback=p.get("ai_feedback", f"Repurposed from '{source.title}'"),
                tone=source.tone or "thought_leader",
                scheduled_at=sched_dt,
                generation_context=json.dumps({
                    "repurposed_from_id": source.id,
                    "angle": p.get("angle", f"Part {idx+1}"),
                    "seniority_tier": ctx["seniority_tier"],
                }),
            )
            self.db.add(new_piece)
            self.db.flush()
            created_pieces.append(_piece_to_dict(new_piece))

        self.db.commit()
        return {
            "source_id": source.id,
            "created_count": len(created_pieces),
            "posts": created_pieces,
        }

    # ─────────────────────────────────────────────────────────────────────────
    # 1-Click Weekly Executive PR Autopilot Campaign (Replaces Branding Agency)
    # ─────────────────────────────────────────────────────────────────────────

    async def generate_weekly_autopilot_campaign(
        self,
        user_id: int,
        altitude: Optional[str] = None,
        focus_theme: Optional[str] = None,
        auto_schedule: bool = True,
    ) -> Dict[str, Any]:
        """
        End-to-end Executive PR Agency replacement workflow:
        1. Diagnoses the user's 3-Tier Competency Matrix + top Market Demand gaps.
        2. Selects (or creates) the highest-leverage strategic topic for the week.
        3. Generates 1 Flagship Long-Form Article + 3 High-Impact LinkedIn Posts
           (Tuesday Contrarian Hook, Wednesday Playbook/Framework, Thursday Executive Debate).
        4. Automatically schedules all 4 pieces onto optimal Tue/Wed/Thu morning windows
           so the background scheduler can publish them hands-free.
        """
        ctx = self._build_user_context(user_id, override_altitude=altitude)
        chosen_theme = (focus_theme or "").strip()
        if not chosen_theme:
            # Pick highest-relevance unused topic or top market theme
            unused_idea = (
                self.db.query(SocialTopicIdea)
                .filter(SocialTopicIdea.user_id == user_id, SocialTopicIdea.used == False)
                .order_by(SocialTopicIdea.relevance_score.desc())
                .first()
            )
            if unused_idea:
                chosen_theme = unused_idea.title
                unused_idea.used = True
                self.db.commit()
            else:
                top_m = (ctx["market_hot_themes"][0] if ctx["market_hot_themes"] else "Enterprise AI & Transformation Governance")
                chosen_theme = f"Strategic Playbook: Scaling {top_m.split('(')[0].strip()} with Measurable ROI"

        # 1. Generate the Flagship Article
        article_res = await self.generate_content(
            user_id=user_id,
            custom_topic=chosen_theme,
            content_type="article",
            platform="linkedin",
            tone="thought_leader",
            altitude=ctx["seniority_tier"],
        )
        if "error" in article_res:
            return {"error": article_res["error"]}

        article_id = article_res["id"]

        # Schedule the flagship article for the first slot, and the 3 posts for the next 3 slots
        slots = _compute_optimal_publishing_slots(count=4)
        if auto_schedule and slots:
            self.update_content(
                user_id,
                article_id,
                {"status": "scheduled", "scheduled_at": slots[0].isoformat()},
            )
            article_res = self.get_content(user_id, article_id) or article_res

        # 2. Slice Flagship Article into 3 Coordinated LinkedIn Posts
        repurpose_res = await self.repurpose_article_to_posts(
            user_id=user_id,
            piece_id=article_id,
            auto_schedule=auto_schedule,
        )
        posts_created = repurpose_res.get("posts", []) if isinstance(repurpose_res, dict) else []

        # Re-align post slots to slots[1..3] so Article leads first
        if auto_schedule and len(slots) >= 4:
            for idx, p_dict in enumerate(posts_created[:3]):
                updated_p = self.update_content(
                    user_id,
                    p_dict["id"],
                    {"status": "scheduled", "scheduled_at": slots[idx + 1].isoformat()},
                )
                if updated_p:
                    posts_created[idx] = updated_p

        return {
            "status": "ok",
            "seniority_tier": ctx["seniority_tier"],
            "seniority_label": ctx["seniority_label"],
            "campaign_theme": chosen_theme,
            "market_keywords_targeted": ctx["market_hot_themes"][:5],
            "flagship_article": article_res,
            "linkedin_posts": posts_created,
            "total_scheduled": (1 if auto_schedule else 0) + len(posts_created),
        }

    # ─────────────────────────────────────────────────────────────────────────
    # Content management
    # ─────────────────────────────────────────────────────────────────────────

    def list_content(self, user_id: int, status: Optional[str] = None,
                     platform: Optional[str] = None, content_type: Optional[str] = None) -> list[dict]:
        q = self.db.query(SocialContentPiece).filter(SocialContentPiece.user_id == user_id)
        if status:
            q = q.filter(SocialContentPiece.status == status)
        if platform:
            q = q.filter(SocialContentPiece.platform == platform)
        if content_type:
            q = q.filter(SocialContentPiece.content_type == content_type)
        return [_piece_to_dict(p) for p in q.order_by(SocialContentPiece.created_at.desc()).all()]

    def get_content(self, user_id: int, piece_id: int) -> Optional[dict]:
        p = self.db.query(SocialContentPiece).filter(
            SocialContentPiece.id == piece_id,
            SocialContentPiece.user_id == user_id
        ).first()
        return _piece_to_dict(p) if p else None

    def update_content(self, user_id: int, piece_id: int, updates: dict) -> Optional[dict]:
        p = self.db.query(SocialContentPiece).filter(
            SocialContentPiece.id == piece_id,
            SocialContentPiece.user_id == user_id
        ).first()
        if not p:
            return None
        allowed = ["title", "body", "hook_a", "hook_b", "hashtags", "status",
                   "scheduled_at", "published_at", "published_url", "engagement_notes"]
        for key, val in updates.items():
            if key in allowed:
                if key == "hashtags" and isinstance(val, list):
                    val = json.dumps(val)
                elif key in ("scheduled_at", "published_at") and isinstance(val, str) and val:
                    try:
                        val = datetime.fromisoformat(val.replace("Z", "+00:00")).replace(tzinfo=None)
                    except Exception:
                        pass
                setattr(p, key, val)
        p.updated_at = datetime.utcnow()
        self.db.commit()
        self.db.refresh(p)
        return _piece_to_dict(p)

    def delete_content(self, user_id: int, piece_id: int) -> bool:
        p = self.db.query(SocialContentPiece).filter(
            SocialContentPiece.id == piece_id,
            SocialContentPiece.user_id == user_id
        ).first()
        if not p:
            return False
        self.db.delete(p)
        self.db.commit()
        return True

    def get_dashboard(self, user_id: int) -> dict:
        """
        Unified Visibility & Portal Algorithm Readiness Dashboard:
        Combines Content Publishing Velocity + 3-Tier LinkedIn Profile Audit + Seniority Calibration.
        """
        all_pieces = self.db.query(SocialContentPiece).filter(
            SocialContentPiece.user_id == user_id
        ).all()
        published = [p for p in all_pieces if p.status == "published"]
        scheduled = [p for p in all_pieces if p.status == "scheduled"]
        drafts = [p for p in all_pieces if p.status == "draft"]
        topics = self.db.query(SocialTopicIdea).filter(
            SocialTopicIdea.user_id == user_id
        ).count()

        all_scores = [p.ai_score for p in all_pieces if p.ai_score]
        avg_score = round(sum(all_scores) / len(all_scores), 1) if all_scores else 0

        # Content publishing velocity score (0-100)
        pub_scores = [p.ai_score for p in published if p.ai_score]
        avg_pub_score = round(sum(pub_scores) / len(pub_scores), 1) if pub_scores else avg_score
        published_platforms = set(p.platform for p in published)

        pub_count_score = min(len(published) * 12, 50)               # up to 50 pts — published pieces
        sched_pipeline_score = min(len(scheduled) * 5, 15)           # up to 15 pts — active scheduled queue
        platform_diversity = min(len(published_platforms) * 10, 20)  # up to 20 pts — platform reach
        quality_score = int((avg_pub_score / 10) * 15)               # up to 15 pts — AI quality score
        content_velocity_score = min(100, pub_count_score + sched_pipeline_score + platform_diversity + quality_score)

        # Pull latest 3-Tier LinkedIn Profile Audit (if none exists yet, compute a lightweight snapshot)
        latest_audit = (
            self.db.query(LinkedInProfileAudit)
            .filter(LinkedInProfileAudit.user_id == user_id)
            .order_by(LinkedInProfileAudit.audited_at.desc())
            .first()
        )
        ctx = self._build_user_context(user_id)
        profile_audit_summary = None
        if latest_audit:
            raw_gaps = latest_audit.gaps
            if isinstance(raw_gaps, str):
                try:
                    raw_gaps = json.loads(raw_gaps)
                except Exception:
                    raw_gaps = []
            raw_actions = latest_audit.action_items
            if isinstance(raw_actions, str):
                try:
                    raw_actions = json.loads(raw_actions)
                except Exception:
                    raw_actions = []
            profile_audit_summary = {
                "id": latest_audit.id,
                "audited_at": latest_audit.audited_at.isoformat() if latest_audit.audited_at else None,
                "overall_score": latest_audit.overall_score or 0,
                "completeness_score": latest_audit.completeness_score or 0,
                "recruiter_visibility_score": latest_audit.visibility_score or 0,
                "headline_current": latest_audit.headline_current,
                "headline_suggested": latest_audit.headline_suggested,
                "gaps": raw_gaps or [],
                "action_items": raw_actions or [],
            }

        # Combined Portal & Social Visibility Score:
        # 50% Recruiter Search / Profile Brand Readiness + 50% Content Publishing Velocity
        if profile_audit_summary:
            combined_visibility = int(round(
                0.50 * profile_audit_summary["overall_score"] + 0.50 * content_velocity_score
            ))
        else:
            combined_visibility = content_velocity_score

        next_scheduled = None
        future = [p for p in scheduled if p.scheduled_at and p.scheduled_at > datetime.utcnow()]
        if future:
            next_scheduled = min(future, key=lambda p: p.scheduled_at).scheduled_at.isoformat()

        by_platform: dict = {}
        for p in all_pieces:
            by_platform.setdefault(p.platform, 0)
            by_platform[p.platform] += 1

        by_type: dict = {}
        for p in all_pieces:
            by_type.setdefault(p.content_type, 0)
            by_type[p.content_type] += 1

        return {
            "visibility_score": min(combined_visibility, 100),
            "content_velocity_score": content_velocity_score,
            "seniority_tier": ctx["seniority_tier"],
            "seniority_label": ctx["seniority_label"],
            "experience_years": ctx["experience_years"],
            "market_hot_themes": ctx["market_hot_themes"][:6],
            "profile_audit": profile_audit_summary,
            "total_pieces": len(all_pieces),
            "published": len(published),
            "scheduled": len(scheduled),
            "drafts": len(drafts),
            "topics_available": topics,
            "avg_ai_quality_score": avg_score,
            "next_scheduled": next_scheduled,
            "by_platform": by_platform,
            "by_type": by_type,
        }

    def list_topics(self, user_id: int) -> list[dict]:
        ideas = self.db.query(SocialTopicIdea).filter(
            SocialTopicIdea.user_id == user_id
        ).order_by(SocialTopicIdea.relevance_score.desc(), SocialTopicIdea.created_at.desc()).all()
        return [_topic_to_dict(t) for t in ideas]

    def delete_topic(self, user_id: int, topic_id: int) -> bool:
        t = self.db.query(SocialTopicIdea).filter(
            SocialTopicIdea.id == topic_id,
            SocialTopicIdea.user_id == user_id
        ).first()
        if not t:
            return False
        self.db.delete(t)
        self.db.commit()
        return True


# ─────────────────────────────────────────────────────────────────────────────
# Helpers
# ─────────────────────────────────────────────────────────────────────────────

def _compute_optimal_publishing_slots(count: int = 4) -> List[datetime]:
    """
    Compute the next `count` optimal B2B / Executive LinkedIn publishing slots:
    Tuesday, Wednesday, and Thursday mornings at 08:30 UTC/CET.
    """
    slots: List[datetime] = []
    cursor = datetime.utcnow().replace(hour=7, minute=30, second=0, microsecond=0)
    if cursor <= datetime.utcnow():
        cursor += timedelta(days=1)

    # Preferred days: Tuesday (1), Wednesday (2), Thursday (3)
    while len(slots) < count:
        if cursor.weekday() in (1, 2, 3):
            slots.append(cursor)
        cursor += timedelta(days=1)
    return slots


def _get_structure_instructions(content_type: str, platform: str, constraints: dict) -> str:
    if platform == "linkedin" and content_type == "article":
        return """
ARTICLE STRUCTURE (LinkedIn Long-Form Authority):
1. Opening Hook (2-3 sentences) — start with a counterintuitive executive insight or hard metric
2. The Strategic Tension / Why Conventional Wisdom Fails (1 crisp paragraph)
3. 3-4 Deep-Dive Sections with ## Subheadings — each section makes ONE concrete architectural or leadership point backed by real trade-offs
4. Executive Playbook / Key Takeaways (3-5 actionable bullet points)
5. Closing Peer Question — invite other leaders/practitioners to weigh in
"""
    if platform == "linkedin" and content_type == "post":
        return """
POST STRUCTURE (LinkedIn Algorithm High-Dwell Format):
Line 1: Scroll-stopping Hook — one bold, specific sentence (never "I'm excited to share")
[blank line]
Lines 2-3: Context / The costly mistake most teams make
[blank line]
Lines 4-9: 3-5 numbered insights or framework steps (1→, 2→, 3→) with crisp line breaks
[blank line]
Final 2 lines: Sharp bottom-line takeaway + 1 specific question for peers to debate in the comments
"""
    if platform == "twitter" and content_type == "thread":
        return """
THREAD STRUCTURE (Twitter/X):
1/ Hook tweet — bold claim or surprising insight
2/-N/: Each tweet = one idea, punchy, self-contained
Final tweet: Summary + question or CTA
"""
    if platform == "medium" and content_type == "article":
        return """
ARTICLE STRUCTURE (Medium/Blog):
# Title (SEO-optimised, 8-12 words)
Intro paragraph — what the reader will learn and why it matters
## Section 1 (practical)
## Section 2 (deeper insight)
## Section 3 (application / example)
## Key Takeaways
Closing paragraph with CTA
"""
    return "Write in a clear, structured format appropriate for the platform."


def _piece_to_dict(p: SocialContentPiece) -> dict:
    hashtags = []
    try:
        hashtags = json.loads(p.hashtags) if p.hashtags else []
    except Exception:
        pass
    gen_ctx = {}
    try:
        gen_ctx = json.loads(p.generation_context) if p.generation_context else {}
    except Exception:
        pass
    return {
        "id": p.id,
        "user_id": p.user_id,
        "topic_idea_id": p.topic_idea_id,
        "title": p.title,
        "content_type": p.content_type,
        "platform": p.platform,
        "status": p.status,
        "body": p.body,
        "hook_a": p.hook_a,
        "hook_b": p.hook_b,
        "hashtags": hashtags,
        "word_count": p.word_count,
        "estimated_read_minutes": p.estimated_read_minutes,
        "ai_score": p.ai_score,
        "ai_feedback": p.ai_feedback,
        "tone": p.tone,
        "seniority_tier": gen_ctx.get("seniority_tier"),
        "scheduled_at": p.scheduled_at.isoformat() if p.scheduled_at else None,
        "published_at": p.published_at.isoformat() if p.published_at else None,
        "published_url": p.published_url,
        "engagement_notes": p.engagement_notes,
        "created_at": p.created_at.isoformat() if p.created_at else None,
        "updated_at": p.updated_at.isoformat() if p.updated_at else None,
    }


def _topic_to_dict(t: SocialTopicIdea) -> dict:
    return {
        "id": t.id,
        "title": t.title,
        "summary": t.summary,
        "category": t.category,
        "relevance_score": t.relevance_score,
        "source": t.source,
        "used": t.used,
        "created_at": t.created_at.isoformat() if t.created_at else None,
    }
