"""
Executive CV Export Service
Generates high-fidelity, printable, executive-ready HTML CVs from the candidate's Master Profile.
"""
from datetime import datetime
from typing import List, Dict, Any, Optional
import html
import json
import re


def clean_text(text: Optional[str]) -> str:
    if not text:
        return ""
    s = str(text)
    s = (
        s.replace("\ufffd", "-")
        .replace("â€¢", "•")
        .replace("â€“", "–")
        .replace("â€”", "—")
    )
    return html.escape(s)


def format_date(dt: Optional[datetime]) -> str:
    if not dt:
        return ""
    try:
        if isinstance(dt, str):
            dt = datetime.fromisoformat(dt.replace("Z", "+00:00"))
        if dt.year <= 1900:
            return ""
        return dt.strftime("%b %Y")
    except Exception:
        return str(dt).split("T")[0]


def _build_competency_matrix(profile, skills) -> List[Dict[str, Any]]:
    """
    Return the curated 3-pillar Executive Competency Matrix.
    Reads profile.competency_matrix if configured; otherwise synthesizes a clean,
    deduplicated 3-pillar summary from stored skills (never dumping an uncurated tag cloud).
    """
    raw_matrix = getattr(profile, "competency_matrix", None) if profile else None
    if raw_matrix:
        try:
            parsed = json.loads(raw_matrix) if isinstance(raw_matrix, str) else raw_matrix
            if isinstance(parsed, list) and any(p.get("items") for p in parsed if isinstance(p, dict)):
                return [
                    {
                        "pillar": str(p.get("pillar") or "Core Competency"),
                        "items": [str(x).strip() for x in (p.get("items") or []) if str(x).strip()],
                    }
                    for p in parsed
                    if isinstance(p, dict) and (p.get("items") or p.get("pillar"))
                ]
        except Exception:
            pass

    # Fallback: categorize cleanly without duplicates or UI status artifacts (max 5 per pillar)
    pillars = [
        {"pillar": "Executive IT Leadership & Governance", "items": []},
        {"pillar": "Enterprise Platforms & Operations", "items": []},
        {"pillar": "Emerging Tech & AI Architecture", "items": []},
    ]
    seen = set()
    for s in (skills or []):
        cat = (getattr(s, "category", "") or "").lower()
        if cat in ("language", "certification"):
            continue
        name = (getattr(s, "skill_name", "") or "").strip()
        name = re.sub(r"\s*\(\s*STATUS\s*=[^)]*\)", "", name, flags=re.IGNORECASE)
        name = re.sub(r"\s*[—\-–]+\s*STATUS\s*=.*$", "", name, flags=re.IGNORECASE).strip()
        if not name or name.lower() in seen:
            continue
        seen.add(name.lower())
        low = name.lower()
        if any(k in low for k in ("ai", "llm", "rag", "langgraph", "agent", "copilot", "python", "ml", "cloud", "zero-trust")):
            if len(pillars[2]["items"]) < 6:
                pillars[2]["items"].append(name)
        elif any(k in low for k in ("servicenow", "sap", "erp", "oracle", "m&a", "merger", "itil", "crm", "delivery", "vendor")):
            if len(pillars[1]["items"]) < 6:
                pillars[1]["items"].append(name)
        else:
            if len(pillars[0]["items"]) < 6:
                pillars[0]["items"].append(name)
    return [p for p in pillars if p["items"]]


def _partition_education_and_certs(educations, skills):
    """
    Separate real academic degrees from certification rows stored in user_education
    (where degree == institution) and merge with certification skills cleanly without duplicates.
    """
    degrees = []
    certs = []
    seen_certs = set()

    cert_keywords = ("itil", "cgeit", "pmp", "safe ", "prince2", "togaf", "scrum", "aws certified", "azure certified", "cissp")

    for edu in (educations or []):
        deg = (edu.degree or "").strip()
        inst = (edu.institution or "").strip()
        is_same = deg.lower() == inst.lower() and deg != ""
        is_cert_kw = any(kw in deg.lower() or kw in inst.lower() for kw in cert_keywords) and not any(
            u in inst.lower() for u in ("university", "school", "imd", "institute of", "college")
        )
        if is_same or is_cert_kw:
            c_name = deg or inst
            if c_name and c_name.lower() not in seen_certs:
                seen_certs.add(c_name.lower())
                certs.append(c_name)
        else:
            degrees.append(edu)

    for s in (skills or []):
        if (getattr(s, "category", "") or "").lower() == "certification":
            c_name = (s.skill_name or "").strip().replace("â€“", "–")
            if c_name and c_name.lower() not in seen_certs:
                seen_certs.add(c_name.lower())
                certs.append(c_name)

    return degrees, certs


def generate_master_cv_html(user, profile, experiences, skills, educations) -> str:
    full_name = getattr(user, "full_name", "") or "Executive Candidate"
    email = getattr(user, "email", "") or ""

    title = (getattr(profile, "desired_job_title", "") if profile else "") or (
        experiences[0].position if experiences else "Professional"
    )
    location = getattr(profile, "location", "") if profile else ""
    phone = getattr(profile, "phone", "") if profile else ""
    linkedin = getattr(profile, "linkedin_url", "") if profile else ""
    summary = getattr(profile, "summary", "") if profile else ""

    # Sort experiences newest first
    sorted_exps = sorted(
        experiences or [],
        key=lambda e: e.start_date.isoformat() if e.start_date else "",
        reverse=True,
    )

    matrix_pillars = _build_competency_matrix(profile, skills)
    degrees, certifications = _partition_education_and_certs(educations, skills)
    languages = [s for s in (skills or []) if getattr(s, "category", "") == "language"]

    from app.services.experience_structure import enrich_experience_structure

    exp_blocks = []
    for exp in sorted_exps:
        start_str = format_date(exp.start_date)
        end_str = "Present" if (getattr(exp, "is_current", False) or not exp.end_date) else format_date(exp.end_date)
        dates = f"{start_str} – {end_str}" if start_str else ""

        company_loc = clean_text(exp.company)
        if exp.location:
            company_loc += f" &bull; {clean_text(exp.location)}"

        st = enrich_experience_structure(exp)
        clean_desc = st["clean_description"]
        promotions = st["role_progression"]
        engagements = st["client_engagements"]
        gen_bullets = st["general_bullets"]

        prog_html = ""
        if promotions:
            p_rows = []
            for idx, p in enumerate(promotions):
                badge = "↑ Promoted" if idx < len(promotions) - 1 else "Initial Role"
                p_dates = f'<span class="exp-prog-dates">{clean_text(p.get("dates"))}</span>' if p.get("dates") else ""
                p_rows.append(
                    f'<div class="exp-prog-row">'
                    f'<div><span class="exp-prog-badge">{badge}</span><strong>{clean_text(p.get("title"))}</strong></div>'
                    f'{p_dates}</div>'
                )
            prog_html = f'<div class="exp-prog-box">{"".join(p_rows)}</div>'

        eng_html = ""
        if engagements:
            e_blocks = []
            for eng in engagements:
                e_role = f' &mdash; <span class="exp-eng-role">{clean_text(eng.get("role"))}</span>' if eng.get("role") else ""
                e_dates = f'<span class="exp-eng-dates">{clean_text(eng.get("dates"))}</span>' if eng.get("dates") else ""
                e_items = "".join(f"<li>{clean_text(b)}</li>" for b in (eng.get("bullets") or []))
                e_blocks.append(
                    f'<div class="exp-eng-block">'
                    f'<div class="exp-eng-head"><span>🏢 {clean_text(eng.get("client"))}{e_role}</span>{e_dates}</div>'
                    f'<ul class="exp-bullets">{e_items}</ul>'
                    f'</div>'
                )
            eng_html = "".join(e_blocks)

        bullets_html = ""
        if gen_bullets:
            items = "".join(f"<li>{clean_text(b.lstrip('•-* '))}</li>" for b in gen_bullets)
            bullets_html = f'<ul class="exp-bullets">{items}</ul>'

        desc_html = f'<div class="exp-desc">{clean_text(clean_desc)}</div>' if clean_desc else ""

        exp_blocks.append(f"""
        <div class="exp-entry">
            <div class="exp-head">
                <div class="exp-title-block">
                    <span class="exp-role">{clean_text(exp.position)}</span>
                    <span class="exp-divider">|</span>
                    <span class="exp-company">{company_loc}</span>
                </div>
                <span class="exp-dates">{dates}</span>
            </div>
            {prog_html}
            {desc_html}
            {eng_html}
            {bullets_html}
        </div>
        """)

    matrix_html = ""
    if matrix_pillars:
        cols = []
        for p in matrix_pillars:
            items_html = "".join(
                f"<li>{clean_text(item)}</li>" for item in (p.get("items") or [])
            )
            cols.append(f"""
            <div class="matrix-pillar">
                <div class="matrix-pillar-title">{clean_text(p.get("pillar"))}</div>
                <ul class="matrix-list">{items_html}</ul>
            </div>
            """)
        matrix_html = f"""
        <div class="cv-section">
            <div class="cv-section-title">Executive Competency Matrix</div>
            <div class="matrix-grid">
                {"".join(cols)}
            </div>
        </div>
        """

    edu_blocks = []
    for edu in degrees:
        start_str = format_date(edu.start_date)
        end_str = format_date(edu.end_date) if edu.end_date else ""
        date_str = f"{start_str} – {end_str}".strip(" –") if start_str else ""
        edu_blocks.append(f"""
        <div class="edu-entry">
            <div class="exp-head">
                <div class="exp-title-block">
                    <span class="exp-role" style="font-size: 9.8pt;">{clean_text(edu.degree)}</span>
                    {f'<span class="exp-divider">|</span><span class="exp-company" style="font-size: 9.2pt; color: #475569;">{clean_text(edu.institution)}</span>' if edu.institution else ''}
                </div>
                <span class="exp-dates">{date_str}</span>
            </div>
        </div>
        """)

    cert_html = ""
    if certifications:
        cert_line = " &nbsp;&bull;&nbsp; ".join(clean_text(c) for c in certifications)
        cert_html = f"""
        <div class="cv-section">
            <div class="cv-section-title">Certifications &amp; Executive Credentials</div>
            <div class="cv-summary">{cert_line}</div>
        </div>
        """

    lang_html = ""
    if languages:
        lang_items = " &nbsp;&bull;&nbsp; ".join(
            f"<strong>{clean_text(l.skill_name)}</strong>: {clean_text(l.proficiency or 'Fluent')}"
            for l in languages
        )
        lang_html = f"""
        <div class="cv-section">
            <div class="cv-section-title">Languages</div>
            <div class="cv-summary">{lang_items}</div>
        </div>
        """

    linkedin_display = linkedin.replace("https://", "").replace("http://", "").replace("www.", "")

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>{clean_text(full_name)} - Master CV</title>
<link rel="preconnect" href="https://fonts.googleapis.com">
<link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
<link href="https://fonts.googleapis.com/css2?family=Inter:wght@400;500;600;700;800&display=swap" rel="stylesheet">
<style>
    @page {{
        size: A4;
        margin: 12mm 15mm;
    }}
    * {{
        box-sizing: border-box;
        -webkit-print-color-adjust: exact !important;
        print-color-adjust: exact !important;
    }}
    body {{
        font-family: 'Inter', -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, Helvetica, Arial, sans-serif;
        color: #1e293b;
        background: #fff;
        line-height: 1.48;
        font-size: 9.6pt;
        margin: 0;
        padding: 24px 30px;
    }}
    .no-print-bar {{
        background: #0f172a;
        color: #f8fafc;
        padding: 14px 20px;
        margin-bottom: 24px;
        border-radius: 8px;
        display: flex;
        justify-content: space-between;
        align-items: center;
        box-shadow: 0 4px 6px -1px rgba(0,0,0,0.1);
    }}
    @media print {{
        body {{ padding: 0; }}
        .no-print-bar {{ display: none !important; }}
    }}
    .cv-header {{
        border-bottom: 2.5px solid #0f172a;
        padding-bottom: 10px;
        margin-bottom: 12px;
    }}
    .cv-name {{
        font-size: 21pt;
        font-weight: 800;
        letter-spacing: -0.5px;
        color: #0f172a;
        margin: 0 0 3px 0;
    }}
    .cv-title {{
        font-size: 10.5pt;
        font-weight: 700;
        color: #0284c7;
        margin: 0 0 7px 0;
        text-transform: uppercase;
        letter-spacing: 0.4px;
    }}
    .cv-contacts {{
        display: flex;
        flex-wrap: wrap;
        gap: 14px;
        font-size: 8.8pt;
        color: #475569;
    }}
    .cv-contacts span {{
        display: inline-flex;
        align-items: center;
    }}
    .cv-contacts a {{
        color: inherit;
        text-decoration: none;
    }}
    .cv-section {{
        margin-bottom: 13px;
        page-break-inside: auto;
    }}
    .cv-section-title {{
        font-size: 10pt;
        font-weight: 800;
        text-transform: uppercase;
        letter-spacing: 0.8px;
        color: #0f172a;
        border-bottom: 1px solid #cbd5e1;
        padding-bottom: 3px;
        margin-bottom: 8px;
    }}
    .cv-summary {{
        font-size: 9.2pt;
        color: #334155;
        line-height: 1.5;
        text-align: justify;
    }}
    .matrix-grid {{
        display: grid;
        grid-template-columns: repeat(3, 1fr);
        gap: 10px;
        page-break-inside: avoid;
    }}
    .matrix-pillar {{
        background: #f8fafc;
        border: 1px solid #e2e8f0;
        border-top: 3px solid #0284c7;
        border-radius: 4px;
        padding: 8px 10px;
    }}
    .matrix-pillar-title {{
        font-size: 8.6pt;
        font-weight: 700;
        color: #0f172a;
        text-transform: uppercase;
        letter-spacing: 0.3px;
        margin-bottom: 5px;
        border-bottom: 1px solid #e2e8f0;
        padding-bottom: 3px;
    }}
    .matrix-list {{
        margin: 0;
        padding-left: 14px;
        font-size: 8.4pt;
        color: #334155;
        line-height: 1.42;
    }}
    .matrix-list li {{
        margin-bottom: 2px;
    }}
    .exp-entry {{
        margin-bottom: 11px;
        page-break-inside: avoid;
    }}
    .exp-head {{
        display: flex;
        justify-content: space-between;
        align-items: baseline;
        margin-bottom: 2px;
    }}
    .exp-title-block {{
        display: flex;
        align-items: baseline;
        gap: 6px;
        flex-wrap: wrap;
    }}
    .exp-role {{
        font-size: 9.8pt;
        font-weight: 700;
        color: #0f172a;
    }}
    .exp-divider {{
        color: #94a3b8;
    }}
    .exp-company {{
        font-size: 9.2pt;
        font-weight: 600;
        color: #0284c7;
    }}
    .exp-dates {{
        font-size: 8.4pt;
        color: #64748b;
        font-weight: 600;
        white-space: nowrap;
    }}
    .exp-desc {{
        font-size: 8.7pt;
        color: #475569;
        margin-bottom: 4px;
    }}
    .exp-prog-box {{
        background: #f8fafc;
        border-left: 3px solid #0284c7;
        padding: 4px 10px;
        margin: 4px 0 6px 0;
        border-radius: 3px;
    }}
    .exp-prog-row {{
        display: flex;
        justify-content: space-between;
        align-items: baseline;
        font-size: 8.4pt;
        color: #1e293b;
        padding: 1.5px 0;
    }}
    .exp-prog-badge {{
        font-size: 7.4pt;
        font-weight: 700;
        color: #0284c7;
        background: #e0f2fe;
        border: 1px solid #bae6fd;
        border-radius: 3px;
        padding: 0 5px;
        margin-right: 6px;
        text-transform: uppercase;
    }}
    .exp-prog-dates {{
        font-size: 8pt;
        color: #64748b;
        font-weight: 600;
    }}
    .exp-eng-block {{
        margin: 6px 0 8px 4px;
        padding-left: 10px;
        border-left: 2.5px solid #94a3b8;
    }}
    .exp-eng-head {{
        display: flex;
        justify-content: space-between;
        align-items: baseline;
        font-size: 8.8pt;
        font-weight: 700;
        color: #0f172a;
        margin-bottom: 2px;
    }}
    .exp-eng-role {{
        font-weight: 600;
        color: #0284c7;
    }}
    .exp-eng-dates {{
        font-size: 8pt;
        color: #64748b;
        font-weight: 600;
    }}
    .exp-bullets {{
        margin: 0;
        padding-left: 17px;
        font-size: 8.6pt;
        color: #1e293b;
        line-height: 1.42;
    }}
    .exp-bullets li {{
        margin-bottom: 2px;
    }}
    .edu-entry {{
        margin-bottom: 5px;
        page-break-inside: avoid;
    }}
    .btn-action {{
        background: #0284c7;
        color: #fff;
        border: none;
        padding: 8px 16px;
        font-size: 13px;
        font-weight: 600;
        border-radius: 6px;
        cursor: pointer;
        display: inline-flex;
        align-items: center;
        gap: 6px;
    }}
    .btn-action:hover {{ background: #0369a1; }}
    .btn-secondary {{
        background: #334155;
        color: #f8fafc;
        margin-left: 8px;
    }}
    .btn-secondary:hover {{ background: #475569; }}
</style>
</head>
<body>
    <div class="no-print-bar">
        <div>
            <strong style="font-size: 14px;">Master Career Profile — Executive CV</strong>
            <span style="opacity: 0.8; font-size: 12px; margin-left: 12px;">Executive Competency Matrix &amp; Market-Aligned History.</span>
        </div>
        <div>
            <button class="btn-action" onclick="window.print()">🖨️ Print / Save as PDF</button>
            <button class="btn-action btn-secondary" onclick="window.close()">Close</button>
        </div>
    </div>

    <div class="cv-header">
        <h1 class="cv-name">{clean_text(full_name)}</h1>
        <div class="cv-title">{clean_text(title)}</div>
        <div class="cv-contacts">
            {f"<span>📍 {clean_text(location)}</span>" if location else ""}
            {f"<span>📞 {clean_text(phone)}</span>" if phone else ""}
            {f"<span>✉️ {clean_text(email)}</span>" if email else ""}
            {f"<span>🔗 <a href='{clean_text(linkedin)}' target='_blank'>{clean_text(linkedin_display)}</a></span>" if linkedin else ""}
        </div>
    </div>

    {f'''
    <div class="cv-section">
        <div class="cv-section-title">Executive Summary</div>
        <div class="cv-summary">{clean_text(summary)}</div>
    </div>
    ''' if summary else ""}

    {matrix_html}

    {f'''
    <div class="cv-section">
        <div class="cv-section-title">Professional Experience</div>
        {"".join(exp_blocks)}
    </div>
    ''' if exp_blocks else ""}

    {f'''
    <div class="cv-section">
        <div class="cv-section-title">Education</div>
        {"".join(edu_blocks)}
    </div>
    ''' if edu_blocks else ""}

    {cert_html}

    {lang_html}

</body>
</html>"""
