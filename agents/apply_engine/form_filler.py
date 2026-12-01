"""
FormFiller — Survey-then-Execute batch form filler.

Instead of one LLM call per field (expensive and slow), this agent:

  1. SURVEY  — One LLM call analyses all visible fields and returns a
               complete action plan for the whole page step.
  2. EXECUTE — Plays back the plan with Playwright (zero LLM calls).
  3. VERIFY  — Lightweight DOM re-check confirms required fields are filled.

Cost: 1 MICRO text call per form step when DOM is well-labeled.
      1 VISION call per step when DOM is ambiguous.

The user profile dict passed in MUST contain the keys built by
AutoApplyAgent._get_app_data().
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import random
from typing import Any, Dict, List, Optional, Tuple

from agents.core.base_agent import BaseAgent
from agents.core.llm_bridge import LLMTier
from agents.apply_engine.page_analyst import PageAnalysis
from app.services.portal_answers import (
    choose_option, choose_permit_option, history_field_kind, history_value_supported, is_personal_question,
    is_permit_type_question, question_implied_by_options, targets_for_question, to_iso_date,
    ISCED_CANONICAL, education_target_level, is_education_level_question, isced_level,
)


_QUESTION_LABEL_JS = """el => {
    let q = el.getAttribute('aria-label') || '';
    let own = '';
    if (el.id) {
        const l = document.querySelector(`label[for="${CSS.escape(el.id)}"]`);
        if (l) { own = (l.innerText || '').trim(); q += ' ' + own; }
    }
    if (!own && el.closest('label')) own = (el.closest('label').innerText || '').trim();
    const box = el.closest('fieldset, [role="radiogroup"], [data-automation-id*="formField"], .form-group');
    if (box) {
        const lg = box.querySelector('legend, label');
        if (lg) q += ' ' + (lg.innerText || '');
    }
    q += ' ' + (el.name || '') + ' ' + (el.getAttribute('placeholder') || '');
    // The labels of every option in this radio group: a group with no question
    // text is still identifiable by its options (weiblich / männlich / divers).
    const group = [];
    if (el.type === 'radio' && el.name) {
        for (const r of document.querySelectorAll(`input[type="radio"][name="${CSS.escape(el.name)}"]`)) {
            let t = '';
            if (r.id) { const l = document.querySelector(`label[for="${CSS.escape(r.id)}"]`); if (l) t = l.innerText; }
            if (!t && r.closest('label')) t = r.closest('label').innerText;
            group.push([(t || '').trim().slice(0, 60), r.getAttribute('data-cr-id') || '']);
        }
    }
    return [q.slice(0, 400), own.slice(0, 120), group];
}"""


#: The institution named in the same repeating row as this field: the nearest
#: ancestor holding a field labelled school / university / institution. Lets an
#: education-level answer follow the degree that row is about.
_ROW_INSTITUTION_JS = r"""el => {
    const rx = /school|institution|university|universit|hochschule|schule|college|école|ecole|istituto/i;
    let node = el.parentElement;
    for (let depth = 0; node && depth < 8; depth++, node = node.parentElement) {
        const hits = [];
        for (const f of node.querySelectorAll('input, textarea')) {
            if (f === el) continue;
            let lab = f.getAttribute('aria-label') || f.getAttribute('title') || f.name || '';
            if (f.id) { const l = document.querySelector(`label[for="${CSS.escape(f.id)}"]`); if (l) lab += ' ' + l.innerText; }
            const box = f.closest('.RCMFormField, .form-group, .field');
            if (box) { const l = box.querySelector('label'); if (l) lab += ' ' + l.innerText; }
            const v = (f.value || f.getAttribute('value') || '').trim();
            if (rx.test(lab) && v) hits.push(v);
        }
        if (hits.length === 1) return hits[0].slice(0, 120);
        if (hits.length > 1) return '';
    }
    return '';
}"""


#: The visible widget standing in for a hidden native select/checkbox/radio
#: (Semantic UI '.ui.dropdown' / '.ui.checkbox', custom-control...). Mirrors
#: visibleProxy in base_agent._DOM_EXTRACT_JS.
_PROXY_JS = """el => {
    if (!(el.tagName === 'SELECT' || (el.tagName === 'INPUT' && (el.type === 'checkbox' || el.type === 'radio')))) return false;
    const w = el.closest('.ui.dropdown, .ui.checkbox, .ui.radio, .custom-control, .custom-select, .checkbox, .radio') || el.parentElement;
    if (!w) return false;
    const r = w.getBoundingClientRect();
    if (!(r.width > 0 && r.height > 0)) return false;
    w.setAttribute('data-cr-proxy', '1');
    return true;
}"""


async def _commit_proxied_select(page, element, idx: int) -> bool:
    """Choose option `idx` of a hidden native <select> through its visible widget,
    the way a user would; fall back to setting it directly. True only when the
    native select — what the form validates and submits — holds that option."""
    opt_value = await element.evaluate("(el, i) => el.options[i].value", idx)
    try:
        wrapper = page.locator('[data-cr-proxy="1"]').filter(has=page.locator(f'select[data-cr-id="{await element.get_attribute("data-cr-id")}"]')).first
        if await wrapper.count():
            await wrapper.scroll_into_view_if_needed(timeout=2000)
            await wrapper.click(timeout=2500)
            await _human_delay(250, 450)
            item = wrapper.locator(f'.menu .item[data-value="{opt_value}"]').first
            if await item.count() and await item.is_visible():
                await item.click(timeout=2500)
                await _human_delay(200, 400)
    except Exception:
        pass
    if await element.evaluate("(el, i) => el.selectedIndex === i", idx):
        return True
    await element.evaluate(
        "(el, i) => { el.selectedIndex = i; el.dispatchEvent(new Event('input', {bubbles: true})); el.dispatchEvent(new Event('change', {bubbles: true})); }",
        idx)
    return bool(await element.evaluate("(el, i) => el.selectedIndex === i", idx))


async def _set_proxied_check(page, element, want: bool) -> bool:
    """Tick/untick a hidden checkbox/radio by clicking its visible label or
    widget (at the left edge, so a link inside the label is not followed);
    fall back to a direct click. True only when the native state is `want`."""
    if await element.is_checked() == want:
        return True
    try:
        target = await element.evaluate_handle(
            "el => (el.nextElementSibling && el.nextElementSibling.tagName === 'LABEL') ? el.nextElementSibling"
            " : (el.id && document.querySelector(`label[for=\"${CSS.escape(el.id)}\"]`)) || el.closest('[data-cr-proxy]') || el.parentElement")
        t_el = target.as_element()
        if t_el:
            await t_el.scroll_into_view_if_needed(timeout=2000)
            await t_el.click(position={"x": 4, "y": 6}, timeout=2500)
            await _human_delay(200, 400)
    except Exception:
        pass
    if await element.is_checked() == want:
        return True
    await element.evaluate("el => el.click()")
    return (await element.is_checked()) == want


async def _pick_from_locator(loc, targets, limit: int = 80) -> Optional[str]:
    """Click the option in `loc` that answers `targets`; None if none does.

    Never clicks an option because it is first (app/services/portal_answers.py)."""
    try:
        cnt = min(await loc.count(), limit)
        texts = [((await loc.nth(i).inner_text()) or "").strip() for i in range(cnt)]
    except Exception:
        return None
    idx = choose_option(targets, texts)
    if idx is None:
        return None
    await loc.nth(idx).click(force=True)
    return texts[idx]


_VISIBLE_LISTBOX_OPTIONS_JS = """() => {
    const lbs = Array.from(document.querySelectorAll('[role="listbox"], ul[role="listbox"]'))
        .filter(lb => {
            const daid = (lb.getAttribute('data-automation-id') || '').toLowerCase();
            return !daid.includes('selecteditem') && lb.offsetParent !== null && lb.getBoundingClientRect().height > 0;
        });
    const out = [];
    for (const lb of lbs) {
        for (const o of lb.querySelectorAll('[role="option"], li')) {
            if (o.offsetParent !== null && o.getBoundingClientRect().height > 0) out.push(o);
        }
    }
    window.__crListboxOpts = out;
    return out.map(o => (o.innerText || '').trim());
}"""


async def pick_from_visible_listbox(page, targets) -> Optional[str]:
    """Choose from the open [role=listbox] by profile targets; None if no option answers."""
    try:
        texts = await page.evaluate(_VISIBLE_LISTBOX_OPTIONS_JS)
    except Exception:
        return None
    idx = choose_option(targets, texts or [])
    if idx is None:
        return None
    await page.evaluate("i => window.__crListboxOpts && window.__crListboxOpts[i] && window.__crListboxOpts[i].click()", idx)
    return texts[idx]


logger = logging.getLogger(__name__)


# ─────────────────────────────────────────────────────────────────────────────
# Survey prompt
# ─────────────────────────────────────────────────────────────────────────────

_SURVEY_PROMPT = """
You are an expert job application assistant. Your task is to fill all visible
form fields on this page step using the user's profile data.

USER PROFILE:
{profile_json}

VISIBLE FORM FIELDS (id / type / label / placeholder / required / current_value):
{dom_context}

PAGE STEP: {step_label}
URL: {url}

INSTRUCTIONS:
- Map each unfilled required field (and any optional field you have data for)
  to the correct value from the user profile.
- For SELECT fields, pick the option value that best matches.
- For file UPLOAD fields, mark action as "UPLOAD".
- For checkboxes/radios, use action "CHECK" or "UNCHECK".
- For CLICK targets (Next/Submit/Review buttons), use action "CLICK".
- Prefer to fill fields in top-to-bottom order (ascending id).
- NEVER invent data not present in the user profile. Leave field blank if unknown.
- For portal registration or login password fields (including 'Confirm Password' or 'Verify Password'), use `portal_password` from the user profile.
- For portal username/email fields, use `portal_username` or `email` from the user profile.
- If a dropdown asks about work authorization, choose the most appropriate
  "Yes" / authorised option.
- If a dropdown/radio asks about requiring visa sponsorship, prior employment at the company, relatives at the company, government official status, or conflicts of interest, choose "No".
- For Notice Period / Availability: use `notice_period_dropdown` (e.g. "2 Months") for dropdowns, or `notice_period` (e.g. "2 months (can be mutually decided)") for free-text fields.
- For Salary Expectations: if the field is NOT required (`required=False`), SKIP it (leave blank!). If the salary field IS required (`required=True`): use `salary_statement` ("Aligned to market as per the role") if free-text statements are accepted; use `salary_range_chf` ("200,000 - 250,000") if a numeric range is requested; or use `salary_single_chf` ("220000") if a single number is required.
- For Gender / Salutation: use `gender` ("Male") and `salutation` ("Mr").
- For "How did you hear about us?" / Referral Source: use `referral_source` ("LinkedIn").
- If a field asks years of experience, compute from the profile's experience list.
- PORTAL PROFILE SYNC RULE: Returning company portals often pre-fill saved candidate profile fields from an older application (e.g., old work permit/citizenship status, old city/address, old phone, or old notice period). Inspect `current_value` on every pre-filled field: if `current_value` already matches the user's current profile, SKIP it; if `current_value` is outdated or contradicts the user's current profile (for example, `work_authorization`, `nationality`, `location`, `phone`, `notice_period`, `desired_job_title`), OVERWRITE it with the latest value from USER PROFILE!

Return ONLY valid JSON:
{{
  "step_summary": "one-line description of this form step",
  "actions": [
    {{
      "element_id": "string (data-cr-id number)",
      "action": "TYPE | SELECT | CHECK | UNCHECK | UPLOAD | CLICK | SKIP",
      "value": "string value or null for CLICK/UPLOAD/SKIP",
      "reason": "field label or short why"
    }}
  ],
  "navigation_action": {{
    "element_id": "id of the Next/Review/Submit button, or null",
    "button_text": "Next | Review | Submit application | null"
  }},
  "confidence": 0-100
}}
"""


# ─────────────────────────────────────────────────────────────────────────────
# Execution helpers
# ─────────────────────────────────────────────────────────────────────────────

async def _human_delay(min_ms: int = 300, max_ms: int = 1200):
    await asyncio.sleep(random.uniform(min_ms / 1000, max_ms / 1000))


async def _type_human(page, element, text: str):
    """Type text reliably without hanging on Workday sticky footers or floating menu popups."""
    try:
        await page.evaluate("el => el.scrollIntoView({block: 'center', inline: 'nearest'})", element)
    except Exception:
        pass
    # Dismiss any leftover Workday floating selectinput popup before clicking the next input
    try:
        open_menu = await page.query_selector('[data-automation-id="menuItem"], [data-automation-id="promptOption"]')
        if open_menu and await open_menu.is_visible():
            await page.keyboard.press("Escape")
            await asyncio.sleep(0.2)
    except Exception:
        pass
    role_attr = (await element.get_attribute("role") or "").lower()
    daid_attr = (await element.get_attribute("data-automation-id") or "").lower()
    if role_attr == "spinbutton" or "datesection" in daid_attr:
        # Workday date spinbuttons (MM / DD / YYYY) already filled deterministically or via JS focus — never call ElementHandle.click() or .fill("")!
        val_clean = str(text).strip()
        if val_clean.isdigit():
            await page.evaluate("el => { el.scrollIntoView({block: 'center'}); el.focus(); if (el.select) el.select(); }", element)
            await asyncio.sleep(0.12)
            await page.keyboard.type(val_clean.zfill(2) if len(val_clean) == 1 else val_clean, delay=45)
        return
    try:
        await element.click(force=True, timeout=3000)
    except Exception:
        await page.evaluate("el => el.focus()", element)
    await asyncio.sleep(random.uniform(0.1, 0.25))
    try:
        await element.fill("")
        await element.type(text, delay=random.randint(35, 85))
    except Exception:
        await page.evaluate("([el, val]) => { el.value = val; el.dispatchEvent(new Event('input', {bubbles:true})); el.dispatchEvent(new Event('change', {bubbles:true})); }", [element, text])


# ─────────────────────────────────────────────────────────────────────────────
# FormFiller
# ─────────────────────────────────────────────────────────────────────────────

class FormFiller(BaseAgent):
    """
    Fills one page step of a job application form.

    Usage:
        filler = FormFiller()
        result = await filler.fill_step(page, analysis, user_profile, log)
        # result: {"filled": int, "navigated": bool, "needs_vision": bool}
    """

    async def fill_step(
        self,
        page,
        analysis: PageAnalysis,
        user_profile: Dict[str, Any],
        log: List[str],
        force_vision: bool = False,
        skip_navigation: bool = False,
    ) -> Dict[str, Any]:
        """
        Survey this form step and execute all field assignments.
        Returns a summary dict.
        """
        fields = analysis.fields
        dom_ctx = self.fields_to_context_string(fields)
        url = page.url

        # ── 1. Survey (plan all actions for this step) ────────────────────────
        plan = await self._survey(page, analysis, user_profile, dom_ctx, url, force_vision)
        # Model output is validated, never trusted for shape: a bare JSON list
        # crashed the whole run ("'list' object has no attribute 'get'", EY #5).
        if isinstance(plan, list):
            plan = {"actions": [a for a in plan if isinstance(a, dict)], "confidence": 50}
        elif not isinstance(plan, dict):
            plan = {"error": f"unusable survey output ({type(plan).__name__})"}
        if "error" in plan:
            log.append(f"Survey failed: {plan['error']}")
            return {
                "filled": 0,
                "navigated": False,
                "needs_vision": not bool(plan.get("llm_refused")),
                "llm_refused": bool(plan.get("llm_refused")),
                "error": plan.get("error"),
            }

        log.append(f"Form survey: {plan.get('step_summary', '?')} — {len(plan.get('actions', []))} actions planned (confidence {plan.get('confidence', 0)}%)")

        # ── 2. Execute planned actions ────────────────────────────────────────
        filled = 0
        for action_item in plan.get("actions", []):
            executed = await self._execute_action(page, action_item, user_profile, log)
            if executed:
                filled += 1
            await _human_delay(200, 600)

        # ── 3. Handle navigation button ───────────────────────────────────────
        navigated = False
        if not skip_navigation:
            nav = plan.get("navigation_action", {})
            if nav and nav.get("element_id"):
                navigated = await self._click_navigation(page, nav, log)

        log.append(f"Fill step complete: {filled} fields filled, navigated={navigated}")
        return {
            "filled": filled,
            "navigated": navigated,
            "needs_vision": plan.get("confidence", 100) < 60,
            "step_summary": plan.get("step_summary", ""),
        }

    # ── Survey ────────────────────────────────────────────────────────────────

    async def _survey(
        self,
        page,
        analysis: PageAnalysis,
        user_profile: Dict[str, Any],
        dom_ctx: str,
        url: str,
        force_vision: bool,
    ) -> Dict[str, Any]:
        # Strip sensitive fields before sending to LLM
        safe_profile = {k: v for k, v in user_profile.items()
                        if k not in ("linkedin_password", "email_password")}
        profile_json = json.dumps(safe_profile, indent=2, default=str)

        prompt = _SURVEY_PROMPT.format(
            profile_json=profile_json[:3000],
            dom_context=dom_ctx[:6500],
            step_label=analysis.step_label or "Form Step",
            url=url,
        )

        # Use MICRO (text) if DOM is well labeled, else VISION
        use_vision = force_vision or len(analysis.fields) < 2

        if use_vision:
            await self.label_page_for_vision(page)
            screenshot = await self.screenshot(page)
            result = await self.llm_vision(prompt, screenshot, LLMTier.VISION, dom_context=dom_ctx[:2000])
        else:
            result = await self.llm_text(prompt, LLMTier.MICRO)

        return result

    # ── Execute single action ─────────────────────────────────────────────────

    async def _execute_action(
        self,
        page,
        action_item: Dict[str, Any],
        user_profile: Dict[str, Any],
        log: List[str],
    ) -> bool:
        action = action_item.get("action", "").upper()
        el_id = str(action_item.get("element_id", ""))
        value = action_item.get("value") or ""
        reason = action_item.get("reason", "")

        if action == "SKIP" or not el_id:
            return False

        element = await page.query_selector(f'[data-cr-id="{el_id}"]')
        if not element and not el_id.isdigit():
            # Fallback if LLM returned a semantic field name/id (e.g. "email", "password", "verifyPassword") instead of numeric data-cr-id
            for fb_sel in [
                f'input[data-automation-id="{el_id}"]:visible',
                f'input[name="{el_id}"]:visible',
                f'input#{el_id}:visible',
                f'[data-automation-id="{el_id}"]:visible',
            ]:
                try:
                    element = await page.query_selector(fb_sel)
                    if element:
                        break
                except Exception:
                    continue
        if not element:
            log.append(f"  [{el_id}] not found on page ({reason})")
            return False

        try:
            visible = await element.is_visible()
            proxied = False
            if not visible:
                # A native control hidden behind a styled widget is still the
                # field the form validates (Brack/umantis: Semantic UI).
                proxied = bool(await element.evaluate(_PROXY_JS))
                if not proxied or action not in ("SELECT", "CHECK", "UNCHECK"):
                    return False

            # Bot traps are never filled (Workday's 'beecatcher'): a value there
            # silently marks the session as a bot.
            try:
                from agents.apply_engine.playbooks.base import is_honeypot
                hp_attrs = await element.evaluate("e => [e.name, e.id, e.getAttribute('data-automation-id'), e.getAttribute('autocomplete')]")
                if is_honeypot(*hp_attrs):
                    log.append(f"  [{el_id}] skipped a honeypot field ({hp_attrs[2] or hp_attrs[0] or hp_attrs[1]})")
                    return False
            except Exception:
                pass

            # ── Profile authority over the model (§0.13) ─────────────────────
            # The LLM sees the profile but can still infer ("Mr, so Male").
            # For personal-fact questions the profile decides, in code.
            # Read defensively: a short or failed read must never blank the
            # question, because a blank question switches the guards below off.
            try:
                got = list(await element.evaluate(_QUESTION_LABEL_JS) or [])
            except Exception:
                got = []
            q_label = got[0] if len(got) > 0 else ""
            own_label = got[1] if len(got) > 1 else ""
            radio_group = got[2] if len(got) > 2 and isinstance(got[2], list) else []
            # No question text, but the options name the question (§0.13).
            if not is_personal_question(q_label) and radio_group:
                implied = question_implied_by_options([lbl for lbl, _ in radio_group])
                if implied:
                    q_label = f"{implied} {q_label}".strip()
            # Permit category: the profile's permit + nationality decide, in code.
            if action == "SELECT" and is_permit_type_question(q_label):
                opt_texts_p = await element.evaluate("el => el.options ? Array.from(el.options).map(o => (o.text || '').trim()) : null")
                if opt_texts_p:
                    p_idx = choose_permit_option(user_profile, opt_texts_p)
                    if p_idx is None:
                        log.append(f"  [{el_id}] refused model answer '{str(value)[:30]}' for the permit question — the profile's permit/nationality does not select exactly one option")
                        return False
                    await element.evaluate(
                        "(el, i) => { el.selectedIndex = i; el.dispatchEvent(new Event('input', {bubbles: true})); el.dispatchEvent(new Event('change', {bubbles: true})); }",
                        p_idx)
                    log.append(f"  [{el_id}] selected permit '{opt_texts_p[p_idx]}' (from profile: permit + nationality)")
                    return True

            if is_personal_question(q_label):
                prof_targets = targets_for_question(q_label, user_profile)
                if not prof_targets:
                    log.append(f"  [{el_id}] refused model answer '{str(value)[:30]}' for a personal question the profile does not answer ({q_label.strip()[:60]}) — left for you")
                    return False
                if action == "SELECT":
                    value = prof_targets[0]
                elif action == "CHECK" and own_label and choose_option(prof_targets, [own_label]) is None:
                    # The model pointed at the wrong option of a group the profile
                    # answers: tick the option the profile names, not nothing.
                    labels = [lbl for lbl, _ in radio_group]
                    pick = choose_option(prof_targets, labels) if labels else None
                    if pick is None:
                        log.append(f"  [{el_id}] refused to tick '{own_label[:30]}': profile says {prof_targets[0]!r}")
                        return False
                    right_id = radio_group[pick][1]
                    right = await page.query_selector(f'[data-cr-id="{right_id}"]') if right_id else None
                    if right is None:
                        log.append(f"  [{el_id}] refused to tick '{own_label[:30]}': profile says {prof_targets[0]!r}")
                        return False
                    log.append(f"  [{el_id}] model chose '{own_label[:30]}' — ticking '{labels[pick][:30]}' [{right_id}] instead (profile: {prof_targets[0]!r})")
                    element, el_id, own_label = right, right_id, labels[pick]

            # Work-history rows: only the profile's own employers, titles and years.
            hist_kind = history_field_kind(q_label)
            if hist_kind and action in ("TYPE", "SELECT") and value and \
                    not history_value_supported(hist_kind, str(value), user_profile.get("work_history")):
                log.append(f"  [{el_id}] refused '{str(value)[:40]}' for work-history {hist_kind} — not in the profile's work history ({q_label.strip()[:50]})")
                return False

            # Education level: a level the profile holds, on the ISCED scale (§0.13).
            if is_education_level_question(q_label) and action in ("TYPE", "SELECT"):
                try:
                    row_inst = await element.evaluate(_ROW_INSTITUTION_JS)
                except Exception:
                    row_inst = ""
                target = education_target_level(user_profile.get("education") or [], str(value), row_inst or "")
                if target is None:
                    log.append(f"  [{el_id}] refused '{str(value)[:40]}' for the education level — the profile does not "
                               f"say which degree this row is ({q_label.strip()[:50]})")
                    return False
                if isced_level(str(value)) != target:
                    log.append(f"  [{el_id}] education level '{str(value)[:40]}' -> '{ISCED_CANONICAL[target]}' "
                               f"(profile degree, ISCED {target}{'; row: ' + row_inst[:30] if row_inst else ''})")
                    value = ISCED_CANONICAL[target]

            if proxied:
                if action in ("CHECK", "UNCHECK"):
                    ok = await _set_proxied_check(page, element, action == "CHECK")
                    log.append(f"  [{el_id}] {'checked' if action == 'CHECK' else 'unchecked'} via its widget{'' if ok else ' — NOT confirmed'} ({reason})")
                    return ok
                val_str = str(value or "").strip()
                if not val_str:
                    return False
                opts = await element.evaluate("el => Array.from(el.options).map(o => [(o.value || ''), (o.text || '').trim()])")
                idx = next((i for i, (v, _t) in enumerate(opts) if v and v == val_str), None)
                if idx is None:
                    idx = choose_option([val_str], [t for _v, t in opts])
                if idx is None:
                    log.append(f"  [{el_id}] no option matches '{val_str[:40]}' — left unselected ({reason})")
                    return False
                ok = await _commit_proxied_select(page, element, idx)
                log.append(f"  [{el_id}] selected '{opts[idx][1][:50]}' via its widget{'' if ok else ' — NOT confirmed'} ({reason})")
                return ok

            if action == "TYPE":
                if not value:
                    return False
                val_str = str(value).strip()
                cls_attr = (await element.get_attribute("class") or "").lower()
                uxi_type = (await element.get_attribute("data-uxi-widget-type") or "").lower()
                if uxi_type == "selectinput":
                    # Workday searchable multiselect input (e.g. 'How Did You Hear About Us?', 'Country Phone Code', 'Type to Add Skills')
                    # For single-select fields (like Country Phone Code), skip if already populated; for multi-tag 'skills' fields, allow up to 6 tags!
                    pill_count = await page.evaluate(
                        """(el) => {
                            const container = el.closest('[data-uxi-widget-type="multiselect"]') || el.closest('[data-automation-id*="formField"]') || el.parentElement?.parentElement?.parentElement;
                            return container ? container.querySelectorAll('[data-automation-id="selectedItem"]').length : 0;
                        }""",
                        element,
                    )
                    is_multi_skill = "skill" in reason.lower()
                    if (not is_multi_skill and pill_count > 0) or (is_multi_skill and pill_count >= 6):
                        log.append(f"  [{el_id}] Workday selectinput already has {pill_count} selection(s) — keeping it ({reason})")
                        return True
                    await page.evaluate("el => el.scrollIntoView({block: 'center'})", element)
                    await element.click(force=True, timeout=3000)
                    await _human_delay(300, 600)
                    await element.fill(val_str)
                    await page.keyboard.press("Enter")
                    await _human_delay(800, 1300)
                    prompt_loc = page.locator('[data-automation-id="activeListContainer"] [data-automation-id="promptOption"]:visible, [role="listbox"] [data-automation-id="promptOption"]:visible, [data-automation-id="menuItem"]:visible')
                    picked = await _pick_from_locator(prompt_loc, [val_str])
                    await _human_delay(300, 500)
                    await page.keyboard.press("Escape")
                    if not picked:
                        log.append(f"  [{el_id}] no Workday option matches '{val_str}' — left unselected ({reason})")
                        return False
                    log.append(f"  [{el_id}] selected Workday selectinput: '{picked}' ({reason})")
                    return True
                if "rcmpaginatedselectinput" in cls_attr:
                    curr_sf = (await element.get_attribute("value") or await element.input_value() or "").strip()
                    clean_t = val_str.rstrip(".").strip()
                    if curr_sf and "select" not in curr_sf.lower() and curr_sf.lower() != "no selection":
                        if choose_option([val_str], [curr_sf]) is not None:
                            log.append(f"  [{el_id}] SF combobox already matches '{curr_sf}' — keeping it ({reason})")
                            return True
                        log.append(f"  [{el_id}] Portal Sync: updating outdated SF combobox '{curr_sf}' -> '{val_str}' ({reason})")
                    # SAP SuccessFactors paginated autocomplete combobox: type target (without trailing '.') to filter paginated list, then click visible li.sf-list-item
                    await page.evaluate("el => el.scrollIntoView({block: 'center'})", element)
                    await element.click(force=True, timeout=3000)
                    await _human_delay(300, 500)
                    await element.fill("")
                    await element.type(clean_t, delay=40)
                    await _human_delay(700, 1100)
                    sf_opts = page.locator('li.sf-list-item:visible, li.globalMenuItem:visible, .fd-list__item:visible, [role="option"]:visible')
                    picked_sf = await _pick_from_locator(sf_opts, [val_str])
                    await _human_delay(300, 500)
                    if not picked_sf:
                        await page.keyboard.press("Escape")
                        log.append(f"  [{el_id}] no SF option matches '{val_str}' — left unselected ({reason})")
                        return False
                    log.append(f"  [{el_id}] selected SF paginated combobox: '{picked_sf}' ({reason})")
                    return True

                # Native date inputs: keystrokes in a locale-formatted field garble the
                # value (Bertschi: an ISO date typed key by key came out with a 5-digit year). Set ISO directly.
                in_type = ((await element.get_attribute("type")) or "").lower()
                if in_type in ("date", "datetime-local"):
                    iso = to_iso_date(str(value))
                    if not iso:
                        log.append(f"  [{el_id}] not a date the field can take: '{str(value)[:20]}' ({reason})")
                        return False
                    await element.fill(iso)
                    log.append(f"  [{el_id}] set date: '{iso}' ({reason})")
                    return True
                await _type_human(page, element, str(value))
                # If the input is an autocomplete / tag-picker (e.g. Softfactors 'Nationalities' or select2/ui-select),
                # click any matching dropdown option or press ArrowDown+Enter so the selection commits!
                try:
                    # .select-dropdown-optgroup-option: Angular oi-select (ETH/Softfactors 'Nationalities')
                    ac_opt = page.locator('.ui-select-choices-row:visible, .select2-results__option:visible, .autocomplete-suggestion:visible, ul.dropdown-menu li a:visible, [role="option"]:visible, .select-dropdown-optgroup-option:visible, .select-dropdown li:visible')
                    if await ac_opt.count() > 0:
                        if not await _pick_from_locator(ac_opt, [str(value)], limit=15):
                            log.append(f"  [{el_id}] no suggestion matches '{str(value)[:40]}' — not committing a guess")
                        await _human_delay(250, 450)
                except Exception:
                    pass
                try:
                    is_secret = (await element.get_attribute("type") or "").lower() == "password"
                except Exception:
                    is_secret = False
                shown = "••••••" if is_secret or "password" in (reason or "").lower() else str(value)[:40]
                log.append(f"  [{el_id}] typed: '{shown}' ({reason})")
                return True

            elif action == "SELECT":
                if not value:
                    return False
                val_str = str(value).strip()
                try:
                    await element.select_option(value=val_str, timeout=2500)
                    log.append(f"  [{el_id}] selected by value: '{val_str}' ({reason})")
                    return True
                except Exception:
                    try:
                        await element.select_option(label=val_str, timeout=2500)
                        log.append(f"  [{el_id}] selected by label: '{val_str}' ({reason})")
                        return True
                    except Exception:
                        # Profile-driven match on <select> options (exact -> alias -> whole token).
                        try:
                            opt_texts = await element.evaluate("el => el.options ? Array.from(el.options).map(o => (o.text || o.value || '').trim()) : null")
                            if opt_texts:
                                m_idx = choose_option([val_str], opt_texts)
                                if m_idx is not None:
                                    await element.evaluate(
                                        "(el, i) => { el.selectedIndex = i; el.dispatchEvent(new Event('change', { bubbles: true })); }",
                                        m_idx,
                                    )
                                    log.append(f"  [{el_id}] selected via match: '{opt_texts[m_idx]}' for '{val_str}' ({reason})")
                                    return True
                        except Exception as e:
                            log.append(f"  [{el_id}] SELECT match error: {e}")
                        log.append(f"  [{el_id}] SELECT fallback failed for '{val_str}'")
                        # Check if it's a custom combobox input or Workday button[aria-haspopup="listbox"] / selectinput that LLM targeted with SELECT
                        cls_attr = (await element.get_attribute("class") or "").lower()
                        uxi_type = (await element.get_attribute("data-uxi-widget-type") or "").lower()
                        tag_name = await element.evaluate("e => e.tagName.toLowerCase()")
                        aria_popup = (await element.get_attribute("aria-haspopup") or "").lower()
                        if uxi_type == "selectinput" or aria_popup == "listbox" or tag_name == "button" or "rcmpaginatedselectinput" in cls_attr or tag_name == "input":
                            if "rcmpaginatedselectinput" in cls_attr:
                                curr_sf = (await element.get_attribute("value") or await element.input_value() or "").strip()
                                clean_t_chk = val_str.rstrip(".").strip().lower()
                                if curr_sf and "select" not in curr_sf.lower() and curr_sf.lower() != "no selection":
                                    if choose_option([val_str], [curr_sf]) is not None:
                                        log.append(f"  [{el_id}] SF combobox already matches '{curr_sf}' — keeping it ({reason})")
                                        return True
                                    log.append(f"  [{el_id}] Portal Sync: updating outdated SF combobox '{curr_sf}' -> '{val_str}' ({reason})")
                            clean_t = val_str.rstrip(".").strip()
                            await page.evaluate("el => el.scrollIntoView({block: 'center'})", element)
                            await element.click(force=True, timeout=3000)
                            await _human_delay(400, 700)
                            if "rcmpaginatedselectinput" in cls_attr:
                                try:
                                    await element.fill("")
                                    await element.type(clean_t, delay=40)
                                    await _human_delay(700, 1100)
                                except Exception:
                                    pass
                            elif uxi_type == "selectinput":
                                try:
                                    await element.fill(val_str)
                                    await page.keyboard.press("Enter")
                                    await _human_delay(700, 1100)
                                except Exception:
                                    pass
                            if uxi_type == "selectinput":
                                # Only inspect options inside the floating popup menu (never [data-automation-id="selectedItem"] pills!)
                                opt_loc = page.locator('[data-automation-id="activeListContainer"] [data-automation-id="promptOption"]:visible, [role="listbox"] [data-automation-id="promptOption"]:visible, [data-automation-id="menuItem"]:visible')
                            elif "rcmpaginatedselectinput" in cls_attr:
                                opt_loc = page.locator('li.sf-list-item:visible, li.globalMenuItem:visible, .fd-list__item:visible, [role="option"]:visible')
                            else:
                                # Standard Workday/ATS listbox button (button[aria-haspopup="listbox"]): ONLY inspect options inside a VISIBLE [role="listbox"] that is NOT selectedItemList!
                                clicked_lb_opt = await pick_from_visible_listbox(page, [clean_t])
                                await _human_delay(300, 500)
                                if not clicked_lb_opt:
                                    await page.keyboard.press("Escape")
                                    log.append(f"  [{el_id}] no listbox option matches '{val_str}' — left unselected ({reason})")
                                    return False
                                log.append(f"  [{el_id}] selected custom combobox/listbox: '{clicked_lb_opt}' ({reason})")
                                return True
                            clicked_opt = await _pick_from_locator(opt_loc, [clean_t])
                            await _human_delay(300, 500)
                            if uxi_type == "selectinput":
                                try:
                                    await page.keyboard.press("Escape")
                                except Exception:
                                    pass
                            if not clicked_opt:
                                try:
                                    await page.keyboard.press("Escape")
                                except Exception:
                                    pass
                                log.append(f"  [{el_id}] no option matches '{val_str}' — left unselected ({reason})")
                                return False
                            log.append(f"  [{el_id}] selected custom combobox/listbox: '{clicked_opt}' ({reason})")
                            return True
                        return False

            elif action == "CHECK":
                checked = await element.is_checked()
                if not checked:
                    await element.check()
                log.append(f"  [{el_id}] checked ({reason})")
                return True

            elif action == "UNCHECK":
                checked = await element.is_checked()
                if checked:
                    await element.uncheck()
                log.append(f"  [{el_id}] unchecked ({reason})")
                return True

            elif action == "UPLOAD":
                cv_path = user_profile.get("cv_path", "")
                if not cv_path:
                    log.append(f"  [{el_id}] UPLOAD skipped — no cv_path in profile")
                    return False
                if not os.path.isabs(cv_path):
                    cv_path = os.path.abspath(cv_path)
                if not os.path.exists(cv_path):
                    log.append(f"  [{el_id}] UPLOAD skipped — file not found: {cv_path}")
                    return False
                tag = await element.evaluate("e => e.tagName.toLowerCase()")
                el_type = (await element.get_attribute("type") or "").lower()
                if tag != "input" or el_type != "file":
                    # Clicked a trigger span/button (e.g. SuccessFactors _attachIcon): click it to reveal input[type="file"]
                    await element.click(force=True)
                    await _human_delay(1200, 2200)
                    file_inp = await page.query_selector('input[type="file"]')
                    if file_inp:
                        await file_inp.set_input_files(cv_path)
                        await _human_delay(1500, 2500)
                        for up_btn_sel in ['button:has-text("Upload")', 'input[value="Upload" i]', 'button[id*="upload" i]']:
                            ub = await page.query_selector(up_btn_sel)
                            if ub and await ub.is_visible():
                                await ub.click(force=True)
                                await _human_delay(1200, 2000)
                                break
                        log.append(f"  [{el_id}] uploaded CV via attachment trigger: {os.path.basename(cv_path)}")
                        return True
                    return False
                await element.set_input_files(cv_path)
                await _human_delay(1500, 2500)
                log.append(f"  [{el_id}] uploaded CV: {os.path.basename(cv_path)}")
                return True

            elif action == "CLICK":
                # Navigation clicks handled separately; skip here
                return False

        except Exception as e:
            log.append(f"  [{el_id}] action {action} error: {e}")
            return False

        return False

    # ── Navigation ────────────────────────────────────────────────────────────

    async def _click_navigation(
        self,
        page,
        nav: Dict[str, Any],
        log: List[str],
    ) -> bool:
        el_id = str(nav.get("element_id", ""))
        btn_text = nav.get("button_text", "?")

        element = await page.query_selector(f'[data-cr-id="{el_id}"]') if el_id else None
        if element and btn_text and btn_text != "?":
            # Verify the element isn't a close/cancel/back button, while allowing German/French/English submit buttons when LLM maps btn_text to 'Submit application' | 'Next' | 'Review'!
            el_txt = ((await element.inner_text() or "") + " " + (await element.get_attribute("aria-label") or "") + " " + (await element.get_attribute("value") or "")).strip().lower()
            if any(bad in el_txt for bad in ("cancel", "abbrechen", "close", "schliessen", "back", "zurück", "delete", "löschen")):
                element = None

        if not element:
            # Find by explicit Workday/ATS navigation selector or button text
            element = await self._find_nav_button_by_text(page, btn_text)

        if not element:
            log.append(f"Navigation button [{el_id}] '{btn_text}' not found.")
            return False

        # Check if disabled
        disabled = await element.get_attribute("disabled")
        aria_disabled = await element.get_attribute("aria-disabled")
        if disabled is not None or aria_disabled == "true":
            log.append(f"Navigation button [{el_id}] '{btn_text}' is disabled — required fields may be missing.")
            return False

        log.append(f"Clicking navigation: '{btn_text}' [{el_id}]")
        try:
            await element.click(force=True, timeout=6000)
        except Exception:
            try:
                await page.evaluate("el => el.click()", element)
            except Exception:
                # Execution context destroyed means the click already triggered a full-page navigation!
                pass

        try:
            await page.wait_for_load_state("domcontentloaded", timeout=10000)
        except Exception:
            pass
        await _human_delay(1500, 2500)
        return True

    async def _find_nav_button_by_text(self, page, btn_text: str):
        """Last-resort: find a navigation button by text matching (language-agnostic set)."""
        patterns = {
            "Submit application": [
                '[data-automation-id="bottom-navigation-next-button"]:has-text("Submit")',
                'button:has-text("Submit application")',
                'button[aria-label*="Submit application"]',
                'button:has-text("Submit")',
                'span[id$="_submitBtn"]',
                'span.rcmSaveButton:has-text("Apply")',
                'button:has-text("Apply")',
                'button:has-text("Bewerbung absenden")',
                'button:has-text("Bewerbung abschicken")',
                'button:has-text("Bewerbung senden")',
                'button:has-text("Jetzt bewerben")',
                'button:has-text("Bewerben")',
                'button:has-text("Absenden")',
                'button:has-text("Senden")',
                'input[type="submit"][value*="Bewerb" i]',
                'input[type="submit"][value*="Send" i]',
                'input[type="submit"][value*="Submit" i]',
                'button[type="submit"]',
                'input[type="submit"]',
            ],
            "Review": [
                '[data-automation-id="bottom-navigation-next-button"]:has-text("Review")',
                'button:has-text("Review")',
                'button[aria-label*="Review"]',
            ],
            "Next": [
                '[data-automation-id="bottom-navigation-next-button"]',
                'button:has-text("Save and Continue")',
                'button:has-text("Next")',
                'button:has-text("Continue")',
                'button:has-text("Weiter")',        # German
                'button:has-text("Suivant")',        # French
                'button:has-text("Avanti")',         # Italian
                'button[aria-label*="Continue to next step"]',
            ],
        }
        search_order = ["Submit application", "Review", "Next"]
        # If we have a hint, try that first
        if btn_text:
            for key in search_order:
                if key.lower() in btn_text.lower():
                    search_order.insert(0, search_order.pop(search_order.index(key)))
                    break

        for key in search_order:
            for sel in patterns.get(key, []):
                el = await page.query_selector(sel)
                if el and await el.is_visible():
                    return el
        return None
