"""
Experience Structure Service — Executive Promotion Timeline & Consulting Client Engagements.

Solves two critical executive CV presentation & editing challenges:
  1. Internal Career Progression / Promotions within the Same Organization
     (e.g., Dufry AG (Avolta): promoted from Project Manager ERP Rollouts [2012–2014]
      → IT Service Manager & PMI PMO [2014–2016] → Head of Global IT Governance & Financial Control [2016–2019]).
  2. Consulting & Multi-Client Engagement Grouping
     (e.g., Infosys Consulting AG: grouping achievements under distinct client engagements
      like MSC Cruises [2024-02 – 2024-08], British American Tobacco [2022-02 – 2023-10],
      and Infosys M&A Practice [2023-11 – 2024-01] instead of repeating client names in every bullet).
"""

import json
import re
from typing import Any, Dict, List, Optional, Tuple


def _parse_json_list(val: Any) -> List[Dict[str, Any]]:
    if isinstance(val, list):
        return [x for x in val if isinstance(x, dict)]
    if isinstance(val, str) and val.strip():
        try:
            parsed = json.loads(val)
            if isinstance(parsed, list):
                return [x for x in parsed if isinstance(x, dict)]
        except Exception:
            pass
    return []


def parse_promotions_from_description(description: str) -> Tuple[str, List[Dict[str, str]]]:
    """
    Detect inline parenthetical promotion / positions-held notes at the start of `description`:
      e.g. "(Progressive promotions: Project Manager ERP Rollouts, 2012-01 – 2014-01;
             IT Service Manager & Post-Merger Integration PMO, 2014-01 – 2016-01;
             Head of Global IT Governance & Financial Control, 2016-01 – 2019-01)"
    Returns `(cleaned_description, parsed_promotions)` ordered newest-first.
    """
    if not description:
        return "", []

    pattern = re.compile(
        r"^\s*\(\s*(?:Progressive\s+promotions|Promotions|Positions\s+held|Career\s+progression)\s*:\s*([^)]+)\)\s*",
        re.IGNORECASE,
    )
    m = pattern.search(description)
    if not m:
        return description.strip(), []

    raw_inside = m.group(1).strip()
    cleaned_desc = description[m.end():].strip()

    segments = [s.strip() for s in raw_inside.split(";") if s.strip()]
    promotions: List[Dict[str, str]] = []

    date_re = re.compile(
        r",\s*(\d{4}(?:-\d{2})?\s*[–\-—]\s*(?:\d{4}(?:-\d{2})?|Present|Current))\s*$",
        re.IGNORECASE,
    )
    for seg in segments:
        dm = date_re.search(seg)
        if dm:
            dates_str = dm.group(1).strip()
            title_part = seg[:dm.start()].strip()
        else:
            dates_str = ""
            title_part = seg.strip()

        # Check if "Role at Client" is present (e.g. "Engineering Manager at Johnson Controls")
        client_part = ""
        if " at " in title_part:
            parts = title_part.split(" at ", 1)
            title_part = parts[0].strip()
            client_part = parts[1].strip()

        if title_part:
            promotions.append({
                "title": title_part,
                "dates": dates_str,
                "client": client_part,
            })

    # Order newest-first if chronological (e.g., 2012 -> 2014 -> 2016 becomes 2016 -> 2014 -> 2012)
    if len(promotions) >= 2:
        first_yr = re.search(r"(19|20)\d{2}", promotions[0].get("dates", ""))
        last_yr = re.search(r"(19|20)\d{2}", promotions[-1].get("dates", ""))
        if first_yr and last_yr and int(first_yr.group(0)) < int(last_yr.group(0)):
            promotions.reverse()

    return cleaned_desc, promotions


def parse_client_engagements_from_bullets(
    bullets: List[str],
    company_name: str = "",
) -> Tuple[List[Dict[str, Any]], List[str]]:
    """
    Detect bullets tagged with a client/engagement in the leading bold/topic phrase:
      e.g. "Enterprise ERP & SAP S/4HANA PMO (MSC Cruises, 2024-02 – 2024-08): Designed and stood up..."
           "Application Portfolio Rationalization (MSC Cruises): Authored an enterprise..."
           "Global Platform Product Ownership & GenAI (British American Tobacco, 2022-02 – 2023-10): Served as..."

    If 2+ bullets carry client tags (or a consulting firm is detected), groups them into
    ordered `client_engagements`:
      `[{"client": "MSC Cruises", "dates": "2024-02 – 2024-08", "role": "", "bullets": [...]}]`
    and returns `(engagements, remaining_general_bullets)`.
    """
    if not bullets:
        return [], []

    # Match "Topic Title (Client Name[, Date Range]): Rest of bullet"
    tag_re = re.compile(
        r"^([^:()]{3,75}?)\s*\(([^()]{2,65})\)\s*:\s*(.+)$"
    )
    date_only_re = re.compile(
        r"^\s*\d{4}(?:-\d{2})?\s*[–\-—]\s*(?:\d{4}(?:-\d{2})?|Present|Current)\s*$",
        re.IGNORECASE,
    )
    trailing_date_re = re.compile(
        r"^(.+?),\s*(\d{4}(?:-\d{2})?\s*[–\-—]\s*(?:\d{4}(?:-\d{2})?|Present|Current))\s*$",
        re.IGNORECASE,
    )

    # Known non-client acronyms that appear in parentheses inside bullet headers
    non_client_acronyms = {
        "tom", "capex/opex, tco & roi", "capex/opex", "tco & roi", "itsm, itom, itbm, grc",
        "servicenow & salesforce", "iso 27001", "nis2", "dora", "gdpr", "finma", "itil",
        "grc", "pmo", "erp", "sap", "s/4hana", "rag", "llmops", "finops",
    }

    parsed_rows = []
    client_hit_count = 0

    for raw_b in bullets:
        b = raw_b.strip().lstrip("•-* ").strip()
        if not b:
            continue
        m = tag_re.match(b)
        if m:
            topic = m.group(1).strip()
            paren_txt = m.group(2).strip()
            body = m.group(3).strip()

            # Check if parenthesis is purely a date range (like "(2012-01 – 2014-01)")
            if date_only_re.match(paren_txt):
                parsed_rows.append({
                    "type": "general",
                    "bullet": f"{topic} ({paren_txt}): {body}",
                })
                continue

            if paren_txt.lower() in non_client_acronyms:
                parsed_rows.append({
                    "type": "general",
                    "bullet": b,
                })
                continue

            dm = trailing_date_re.match(paren_txt)
            if dm:
                client_name = dm.group(1).strip()
                client_dates = dm.group(2).strip()
            else:
                client_name = paren_txt
                client_dates = ""

            client_hit_count += 1
            parsed_rows.append({
                "type": "client",
                "client": client_name,
                "dates": client_dates,
                "cleaned_bullet": f"{topic}: {body}",
                "original_bullet": b,
            })
        else:
            parsed_rows.append({
                "type": "general",
                "bullet": b,
            })

    if client_hit_count < 2:
        return [], [r.get("original_bullet") or r.get("bullet") for r in parsed_rows]

    engagements_by_key: Dict[str, Dict[str, Any]] = {}
    engagement_order: List[str] = []
    general_bullets: List[str] = []

    for r in parsed_rows:
        if r["type"] == "client":
            c_name = r["client"]
            # Normalize key (e.g. "Johnson Controls, UK & USA" vs "Johnson Controls")
            base_key = c_name.split(",")[0].strip().lower()
            if base_key not in engagements_by_key:
                engagements_by_key[base_key] = {
                    "client": c_name,
                    "dates": r["dates"],
                    "role": "Internal Practice Leadership" if (
                        company_name and base_key in company_name.lower()
                    ) else "Client Engagement",
                    "bullets": [],
                }
                engagement_order.append(base_key)
            else:
                # Prefer longer client label (e.g., with location) and non-empty dates
                if len(c_name) > len(engagements_by_key[base_key]["client"]):
                    engagements_by_key[base_key]["client"] = c_name
                if r["dates"] and not engagements_by_key[base_key]["dates"]:
                    engagements_by_key[base_key]["dates"] = r["dates"]

            engagements_by_key[base_key]["bullets"].append(r["cleaned_bullet"])
        else:
            general_bullets.append(r["bullet"])

    engagements = [engagements_by_key[k] for k in engagement_order]
    return engagements, general_bullets


def enrich_experience_structure(exp_obj_or_dict: Any) -> Dict[str, Any]:
    """
    Given a `UserExperience` ORM instance or a dictionary, return structured:
      - `clean_description`: description with inline `(Progressive promotions: ...)` stripped
      - `role_progression`: list of `{title, dates, client}` dicts
      - `client_engagements`: list of `{client, dates, role, bullets}` dicts
      - `general_bullets`: remaining bullets not inside a client engagement block
    """
    is_dict = isinstance(exp_obj_or_dict, dict)
    get_val = (lambda k, d=None: exp_obj_or_dict.get(k, d)) if is_dict else (lambda k, d=None: getattr(exp_obj_or_dict, k, d))

    company = str(get_val("company") or "")
    description = str(get_val("description") or "")
    raw_achiev = get_val("achievements") or ""
    raw_bullets = get_val("bullets")

    if isinstance(raw_bullets, list) and raw_bullets:
        bullets = [str(b).strip().lstrip("•-* ").strip() for b in raw_bullets if str(b).strip()]
    elif isinstance(raw_achiev, str) and raw_achiev.strip():
        bullets = [b.strip().lstrip("•-* ").strip() for b in raw_achiev.split("\n") if b.strip()]
    else:
        bullets = []

    stored_prog = _parse_json_list(get_val("role_progression"))
    stored_eng = _parse_json_list(get_val("client_engagements"))

    clean_desc, auto_prog = parse_promotions_from_description(description)

    # If the inline description actually held client assignments ("Engineering Manager at Johnson Controls..."),
    # and the bullets also group by those clients, keep `role_progression` only for true internal promotions
    # or enrich the client engagements with those role titles!
    client_role_map: Dict[str, str] = {}
    true_promotions: List[Dict[str, Any]] = []
    for p in auto_prog:
        if p.get("client"):
            c_key = p["client"].split(",")[0].strip().lower()
            client_role_map[c_key] = p["title"]
        else:
            true_promotions.append(p)

    role_progression = stored_prog if stored_prog else true_promotions

    if stored_eng:
        client_engagements = stored_eng
        # Filter out bullets that already belong to stored_eng if raw achievements were flat
        eng_bullet_set = {
            b.strip().lower()
            for eng in client_engagements
            for b in (eng.get("bullets") or [])
            if isinstance(b, str)
        }
        general_bullets = [b for b in bullets if b.lower() not in eng_bullet_set]
        # Also run auto-parser if all bullets were still raw-tagged
        if len(general_bullets) == len(bullets) and bullets:
            _, general_bullets = parse_client_engagements_from_bullets(bullets, company)
    else:
        client_engagements, general_bullets = parse_client_engagements_from_bullets(bullets, company)

    # Enrich client engagements with role titles from `(Positions held: <Role> at <Client>)` if present
    for eng in client_engagements:
        c_key = str(eng.get("client") or "").split(",")[0].strip().lower()
        if c_key in client_role_map and eng.get("role") in ("", "Client Engagement", None):
            eng["role"] = client_role_map[c_key]

    return {
        "clean_description": clean_desc,
        "role_progression": role_progression,
        "client_engagements": client_engagements,
        "general_bullets": general_bullets,
    }
