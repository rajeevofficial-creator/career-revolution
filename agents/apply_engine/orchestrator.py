"""
ApplyOrchestrator — State machine for job application navigation.

Replaces the monolithic _universal_interaction_loop with explicit
named states and clean transitions. Each state knows what to do and
what recovery means when it fails.

State flow:
  NAVIGATE → DISMISS_OVERLAYS → ANALYSE_PAGE →
    ├── JOB_DESCRIPTION  → FIND_APPLY_BUTTON → CLICK_APPLY →
    │                                               ↓
    ├── LOGIN_REQUIRED   → FILL_LOGIN         → ANALYSE_PAGE
    │
    ├── REGISTER         → FILL_REGISTER      → ANALYSE_PAGE
    │
    ├── FORM_STEP        → FILL_FORM_STEP ────→ ANALYSE_PAGE (loop)
    │
    ├── REVIEW           → SUBMIT_APPLICATION →
    │
    ├── SUCCESS          → VERIFY_SUCCESS     → DONE ✓
    │
    └── CAPTCHA/STUCK    → INTERVENTION        → (wait for user)

LLM budget per application (typical):
  - Page analyses:    2–4 × MICRO (DOM-rich pages)
  - Form steps:       2–4 × MICRO (one survey per step)
  - Vision fallback:  0–2 × VISION (only for ambiguous pages)
  Total Gemini Flash cost: ~$0.001 per application
"""

from __future__ import annotations

import asyncio
import json
import logging
import random
from typing import Any, Dict, List, Optional

from agents.core.base_agent import BaseAgent
from agents.core.llm_bridge import LLMTier
from agents.apply_engine.page_analyst import PageAnalyst, PageState, PageAnalysis
from agents.apply_engine.form_filler import FormFiller, _human_delay

logger = logging.getLogger(__name__)


# ─────────────────────────────────────────────────────────────────────────────
# Result
# ─────────────────────────────────────────────────────────────────────────────

def _action_from_user_answer(answer: Optional[str]) -> Optional[Dict[str, Any]]:
    """Read what the user typed into the intervention modal as a verification action.

    A URL is an activation link; a short alphanumeric token is a one-time code.
    Anything else (a CAPTCHA answer, a sentence) is not usable by a fresh
    browser session and returns ``None`` so the normal path runs.
    """
    if not answer:
        return None
    a = answer.strip()
    if a.lower().startswith(("http://", "https://")) and " " not in a:
        return {"found": True, "type": "link", "value": a, "from": "you", "subject": "manual"}
    compact = a.replace(" ", "").replace("-", "")
    if 4 <= len(compact) <= 12 and compact.isalnum():
        return {"found": True, "type": "otp", "value": compact, "from": "you", "subject": "manual"}
    return None


from app.services.portal_answers import (targets_for_question, choose_option, targets_from_options,
                                        is_permit_type_question, choose_permit_option)
from agents.apply_engine.form_filler import pick_from_visible_listbox, _pick_from_locator


def _parse_date_parts(text):
    """'16.12.1976 (...)' / '1976-12-16' / '01.02.2027' -> ('12','16','1976'); None if unparseable."""
    import re as _re
    if not text:
        return None
    m = _re.search(r"(\d{1,2})[./](\d{1,2})[./](\d{4})", str(text))
    if m:
        return m.group(2).zfill(2), m.group(1).zfill(2), m.group(3)
    m = _re.search(r"(\d{4})-(\d{1,2})-(\d{1,2})", str(text))
    if m:
        return m.group(2).zfill(2), m.group(3).zfill(2), m.group(1)
    return None


_RADIO_GROUPS_JS = r"""() => {
    // Group native radios by name; find the QUESTION as the text of the group's
    // shared container that is not one of its options. Brack ("Anrede") and ETH
    // ("Salutation") put the question outside each radio's own label, so reading
    // the nearest label returned an option ("Frau", "Mr.") and nothing matched.
    const byName = {};
    for (const r of document.querySelectorAll('input[type="radio"]')) {
        if (!r.name) continue;
        // Visible if the input, its label, or the wrapper the user clicks is
        // visible: Semantic UI hides the input itself (display:none).
        const wrap = r.closest('.ui.checkbox, .checkbox, .radio, label');
        const vis = r.offsetParent !== null || (r.labels && r.labels[0] && r.labels[0].offsetParent !== null)
            || (wrap && wrap.offsetParent !== null);
        if (!vis) continue;
        (byName[r.name] = byName[r.name] || []).push(r);
    }
    const lca = (els) => {
        let node = els[0];
        while (node && !els.every(e => node.contains(e))) node = node.parentElement;
        return node;
    };
    const out = [];
    for (const [name, radios] of Object.entries(byName)) {
        const opts = radios.map(r => ((r.labels && r.labels[0] && r.labels[0].innerText) || r.closest('label')?.innerText
            || r.closest('.checkbox, .radio, .field, li, div')?.innerText || r.value || '').trim());
        let box = lca(radios) || radios[0].parentElement;
        let q = '';
        for (let up = 0; up < 4 && box && !q; up++) {
            const lg = box.querySelector(':scope > legend, :scope > label, :scope > .label, [role="heading"]');
            let txt = (box.getAttribute('aria-label') || (lg ? lg.innerText : '') || box.innerText || '');
            for (const o of opts) if (o) txt = txt.split(o).join(' ');
            txt = txt.replace(/\s+/g, ' ').trim();
            if (txt.length >= 3) { q = txt; break; }
            const prev = box.previousElementSibling;
            if (prev && (prev.innerText || '').trim().length >= 3) { q = prev.innerText.trim(); break; }
            box = box.parentElement;
        }
        out.push({ name, question: q.slice(0, 300), options: opts, checked: radios.some(r => r.checked) });
    }
    return out;
}"""



_ARIA_RADIO_GROUPS_JS = r"""() => {
    // Custom radios (SAP SuccessFactors .globalRadio, [role=radio]) — not <input type=radio>.
    const items = Array.from(document.querySelectorAll('[role="radio"], .globalRadio'))
        .filter(el => el.offsetParent !== null && el.tagName !== 'INPUT');
    const groups = new Map();
    items.forEach(el => {
        const g = el.closest('[role="radiogroup"], fieldset, .radioGroup, .globalRadioGroup') || el.parentElement;
        if (!groups.has(g)) groups.set(g, []);
        groups.get(g).push(el);
    });
    const out = [];
    let gi = 0;
    for (const [g, els] of groups) {
        let q = '';
        const lb = g.getAttribute && g.getAttribute('aria-labelledby');
        if (lb) q = lb.split(/\s+/).map(id => document.getElementById(id)?.innerText || '').join(' ');
        if (!q) q = (g.getAttribute && g.getAttribute('aria-label')) || '';
        if (!q) q = g.querySelector && g.querySelector('legend') ? g.querySelector('legend').innerText : '';
        if (!q) {
            const box = g.closest('.fieldContainer, .form-group, tr, li') || g.parentElement;
            const l = box && box.querySelector('label');
            q = l ? l.innerText : (box ? (box.innerText || '').slice(0, 200) : '');
        }
        const checked = els.some(e => e.getAttribute('aria-checked') === 'true' || /checked|selected/i.test(e.className || ''));
        const key = 'crg' + (gi++);
        els.forEach((e, i) => e.setAttribute('data-cr-radio', key + '-' + i));
        out.push({ key, question: (q || '').trim().slice(0, 300), options: els.map(e => (e.innerText || e.getAttribute('aria-label') || '').trim()), checked });
    }
    return out;
}"""


_SELECTS_JS = r"""() => Array.from(document.querySelectorAll('select'))
    .filter(s => s.offsetParent !== null && !s.disabled)
    .map((s, i) => {
        s.setAttribute('data-cr-select', String(i));
        let q = s.getAttribute('aria-label') || '';
        if (s.id) { const l = document.querySelector(`label[for="${CSS.escape(s.id)}"]`); if (l) q += ' ' + l.innerText; }
        const box = s.closest('.form-group, fieldset, [data-automation-id*="formField"], .field, td, li');
        if (box) { const l = box.querySelector('label, legend'); if (l) q += ' ' + l.innerText; }
        q += ' ' + (s.name || '');
        const opts = Array.from(s.options).map(o => (o.text || '').trim());
        const cur = s.selectedIndex >= 0 ? (s.options[s.selectedIndex].text || '').trim() : '';
        return { idx: i, question: q.trim().slice(0, 300), options: opts, current: cur };
    })"""


_IS_SITE_CHROME_JS = r"""el => {
    if (el.closest('header, nav, footer, [role="search"], [role="navigation"], [role="banner"]')) return true;
    const f = el.closest('form');
    if (!f) return false;
    const action = (f.getAttribute('action') || '').toLowerCase();
    if (/(search|suche|such|recherche|jobs\?|keyword)/.test(action)) return true;
    const inputs = Array.from(f.querySelectorAll('input, textarea, select')).filter(i => i.type !== 'hidden');
    if (inputs.length <= 2 && inputs.some(i => i.type === 'search' || /^(q|query|keyword|search|suche|s)$/i.test(i.name || ''))) return true;
    return false;
}"""


async def answer_profile_questions(page, app_data, log) -> int:
    """Every form step, any portal: answer the questions the profile answers.

    Salutation, gender, nationality, country, permits, data retention... used to
    be answered only inside portal-specific branches, so on a generic form
    (Brack.Alltron, ETH/Softfactors) a required salutation stayed empty while
    the profile held it. Native <select>s here; radios via answer_radio_groups."""
    from app.services.portal_answers import is_placeholder
    answered = 0
    try:
        selects = await page.evaluate(_SELECTS_JS)
    except Exception:
        selects = []
    for sel in selects or []:
        if is_permit_type_question(sel.get("question", "")):
            # A permit already chosen may be wrong (ETH: 'C EU/EFTA' for a
            # non-EU national); the profile decides, so correct it.
            idx = choose_permit_option(app_data, sel.get("options") or [])
            if idx is None or (sel.get("current") or "") == (sel.get("options") or [""])[idx]:
                continue
        else:
            if sel.get("current") and not is_placeholder(sel["current"]):
                continue  # already answered — never overwrite a chosen value here
            targets = targets_for_question(sel.get("question", ""), app_data)
            if not targets:
                continue
            idx = choose_option(targets, sel.get("options") or [])
            if idx is None:
                continue
        try:
            await page.evaluate(
                "([k, i]) => { const s = document.querySelector(`select[data-cr-select=\"${k}\"]`); if (s) { s.selectedIndex = i; s.dispatchEvent(new Event('input', {bubbles: true})); s.dispatchEvent(new Event('change', {bubbles: true})); } }",
                [str(sel["idx"]), idx],
            )
            log.append(f"Answered '{sel['question'][:45]}' -> '{sel['options'][idx]}' (from profile)")
            answered += 1
        except Exception:
            continue
    answered += await answer_radio_groups(page, app_data, log)
    answered += await answer_button_radios(page, app_data, log)
    answered += await _answer_salary_inputs(page, app_data, log)
    # Repeating sections (work history) reconciled to the stored records.
    try:
        from agents.apply_engine.repeating_groups import reconcile_work_history
        res = await reconcile_work_history(page, app_data, log)
        answered += int(res.get("filled") or 0)
    except Exception as e_rg:
        log.append(f"Work-history reconcile note: {e_rg}")
    return answered


_SALARY_INPUTS_JS = r"""() => Array.from(document.querySelectorAll('input[type="text"], input[type="number"], input:not([type])'))
    .filter(i => i.offsetParent !== null && !i.disabled && !(i.value || '').trim())
    .map((i, k) => {
        i.setAttribute('data-cr-sal', String(k));
        let q = i.getAttribute('aria-label') || i.getAttribute('placeholder') || '';
        if (i.id) { const l = document.querySelector(`label[for="${CSS.escape(i.id)}"]`); if (l) q += ' ' + l.innerText; }
        const box = i.closest('.form-group, fieldset, .field, td, li, div');
        if (box) { const l = box.querySelector('label'); if (l) q += ' ' + l.innerText; }
        // Required by attribute, asterisk, aria or a wrapper class (Brack: <div class="field required">).
        const req = i.required || i.getAttribute('aria-required') === 'true' || /\*/.test(q) || !!i.closest('.required, .is-required, .mandatory');
        return { k: String(k), q: q.trim().slice(0, 200), required: req };
    })"""


async def _answer_salary_inputs(page, app_data, log) -> int:
    """A REQUIRED, empty salary field gets the profile's figure — annual for
    annual wording, monthly for monthly. Optional ones stay blank (policy)."""
    import re as _re
    annual = str(app_data.get("salary_single_chf") or "")
    monthly = str(app_data.get("salary_monthly_chf") or "")
    if not (annual or monthly):
        return 0
    try:
        fields = await page.evaluate(_SALARY_INPUTS_JS)
    except Exception:
        return 0
    n = 0
    for f in fields or []:
        q = (f.get("q") or "").lower()
        if not _re.search(r"(salary|gehalt|lohn|salaire|compensation|vergütung)", q):
            continue
        if not f.get("required"):
            continue
        val = monthly if _re.search(r"(month|monat|mensuel)", q) and monthly else annual
        if not val:
            continue
        try:
            await page.fill(f'[data-cr-sal="{f["k"]}"]', val)
            log.append(f"Filled required salary '{f['q'][:40]}' -> {val} (from profile)")
            n += 1
        except Exception:
            continue
    return n


_RADIO_STATE_JS = """([n, i]) => {
    const rs = Array.from(document.querySelectorAll('input[type="radio"]')).filter(x => x.name === n);
    return !!(rs[i] && rs[i].checked);
}"""


async def _select_native_radio(page, name: str, idx: int) -> bool:
    """Select a radio and VERIFY it took. Brack (Semantic UI) hides the input and
    ignored a scripted label click, so the agent logged 'answered' while the form
    still said 'Bitte eine Anrede auswählen'. Try, in order: a real mouse click
    on the visible label, the framework's own control, then setting the input
    with the events a framework listens for — checking after each."""
    target = await page.evaluate_handle(
        "([n, i]) => Array.from(document.querySelectorAll('input[type=\"radio\"]')).filter(x => x.name === n)[i]", [name, idx])
    el = target.as_element()
    if not el:
        return False
    rid = await el.get_attribute("id")
    # 1. real click on the visible label / wrapper
    for sel in ([f'label[for="{rid}"]'] if rid else []):
        try:
            await page.locator(sel).first.click(timeout=2500)
            if await page.evaluate(_RADIO_STATE_JS, [name, idx]):
                return True
        except Exception:
            pass
    try:
        wrapper = await el.evaluate_handle("r => r.closest('.ui.checkbox, .radio, label') || r.parentElement")
        w = wrapper.as_element()
        if w:
            await w.click(timeout=2500)
            if await page.evaluate(_RADIO_STATE_JS, [name, idx]):
                return True
    except Exception:
        pass
    # 2/3. framework control, then the input itself with input/change/click events
    await el.evaluate("""r => {
        const w = r.closest('.ui.checkbox');
        if (w && window.jQuery && jQuery(w).checkbox) { try { jQuery(w).checkbox('check'); } catch (e) {} }
        if (!r.checked) {
            r.checked = true;
            ['input', 'change', 'click'].forEach(t => r.dispatchEvent(new Event(t, { bubbles: true })));
            if (w) w.classList.add('checked');
        }
    }""")
    return bool(await page.evaluate(_RADIO_STATE_JS, [name, idx]))


_BUTTON_RADIO_JS = r"""() => {
    // Button-style radio groups (Angular UI-Bootstrap uib-btn-radio, Bootstrap
    // .btn-group[data-toggle=buttons]). ETH/Softfactors' Salutation is one:
    // <label class="btn" uib-btn-radio="'mr'">Mr.</label> — no input at all.
    const groups = Array.from(document.querySelectorAll('.btn-group, [data-toggle="buttons"]'))
        .filter(g => g.offsetParent !== null && g.querySelector('[uib-btn-radio], [btn-radio], label.btn, button.btn'));
    return groups.map((g, gi) => {
        const items = Array.from(g.querySelectorAll('[uib-btn-radio], [btn-radio], label.btn, button.btn'));
        items.forEach((e, i) => e.setAttribute('data-cr-btnradio', gi + '-' + i));
        const fg = g.closest('.form-group, fieldset, .field, .row');
        const lab = fg && fg.querySelector('.control-label, legend, label:not(.btn)');
        return { gi, question: (lab ? lab.innerText : '').trim().slice(0, 200),
                 options: items.map(e => (e.innerText || '').trim()),
                 checked: items.some(e => e.classList.contains('active') || e.getAttribute('aria-pressed') === 'true') };
    });
}"""


async def answer_button_radios(page, app_data, log) -> int:
    n = 0
    try:
        groups = await page.evaluate(_BUTTON_RADIO_JS)
    except Exception:
        return 0
    for g in groups or []:
        if g.get("checked"):
            continue
        targets = targets_for_question(g.get("question", ""), app_data)
        if not targets:
            continue
        idx = choose_option(targets, g.get("options") or [])
        if idx is None:
            continue
        sel = f'[data-cr-btnradio="{g["gi"]}-{idx}"]'
        try:
            await page.locator(sel).first.click(timeout=2500)
            active = await page.evaluate(f"""() => {{ const e = document.querySelector('{sel}'); return !!e && (e.classList.contains('active') || e.getAttribute('aria-pressed') === 'true'); }}""")
            if active:
                log.append(f"Answered '{g['question'][:45]}' -> '{g['options'][idx]}' (from profile)")
                n += 1
            else:
                log.append(f"Could not set '{g['question'][:45]}' -> '{g['options'][idx]}' — the page did not accept the choice")
        except Exception:
            continue
    return n


async def answer_radio_groups(page, app_data, log) -> int:
    """Answer each unanswered radio question the profile can answer; leave the rest.

    Replaces two helpers that clicked the first "No" radio on the page whatever
    the question was — which can answer "Are you legally authorised to work?"
    with No (see app/services/portal_answers.py)."""
    answered = 0
    try:
        groups = await page.evaluate(_RADIO_GROUPS_JS)
    except Exception:
        return 0
    for g in groups or []:
        if g.get("checked"):
            continue
        targets = targets_for_question(g.get("question", ""), app_data) or targets_from_options(g.get("options") or [], app_data)
        if not targets:
            continue
        idx = choose_option(targets, g.get("options") or [])
        if idx is None:
            continue
        try:
            ok = await _select_native_radio(page, g["name"], idx)
            if ok:
                log.append(f"Answered radio '{g.get('question', '')[:50]}' -> '{g['options'][idx]}' (from profile)")
                answered += 1
            else:
                log.append(f"Could not set radio '{g.get('question', '')[:50]}' -> '{g['options'][idx]}' — the page did not accept the choice")
            await _human_delay(300, 600)
        except Exception:
            continue
    # Custom radios: EY's "Do you need work permit…" is a SuccessFactors radio,
    # invisible to the <input type=radio> pass above.
    try:
        aria_groups = await page.evaluate(_ARIA_RADIO_GROUPS_JS)
    except Exception:
        aria_groups = []
    for g in aria_groups or []:
        if g.get("checked"):
            continue
        targets = targets_for_question(g.get("question", ""), app_data)
        if not targets:
            continue
        idx = choose_option(targets, g.get("options") or [])
        if idx is None:
            continue
        try:
            el = await page.query_selector(f'[data-cr-radio="{g["key"]}-{idx}"]')
            if el:
                inner = await el.query_selector('input[type="radio"], [role="radio"], label') or el
                await inner.click(force=True)
                log.append(f"Answered radio '{g.get('question', '')[:50]}' -> '{g['options'][idx]}' (from profile)")
                answered += 1
                await _human_delay(300, 600)
        except Exception:
            continue
    return answered


def urlparse_netloc(url: str) -> str:
    from urllib.parse import urlparse as _up
    return _up(url or "").netloc


class ApplyResult:
    def __init__(
        self,
        success: bool,
        intervention: bool,
        message: str,
        log: List[str],
        new_account: Optional[Dict] = None,
        llm_refused: bool = False,
    ):
        # Set by ApplyOrchestrator.run(): a password the portal has ACCEPTED after
        # an automatic reset, and the per-step account/sign-in outcomes.
        self.credential_update: Optional[Dict] = None
        self.portal_events: List[Dict] = []
        self.success = success
        self.intervention = intervention
        self.message = message
        self.log = log
        self.new_account = new_account
        # Structured, so callers (batch_apply_worker) stop on a budget/loop
        # refusal without parsing message text (§0.7).
        self.llm_refused = llm_refused

    def to_dict(self) -> Dict[str, Any]:
        return {
            "success": self.success,
            "intervention": self.intervention,
            "message": self.message,
            "log": self.log,
            "new_account": self.new_account,
            "llm_refused": self.llm_refused,
            "credential_update": self.credential_update,
            "portal_events": self.portal_events,
        }


# ─────────────────────────────────────────────────────────────────────────────
# Overlay dismissal selectors (ordered by priority)
# ─────────────────────────────────────────────────────────────────────────────

_OVERLAY_SELECTORS = [
    '#ppms_cm_agree-to-all',
    '#onetrust-accept-btn-handler',
    '[data-automation-id="legalNoticeAcceptButton"]',
    'button:has-text("Agree to all")',
    'button:has-text("Accept Cookies")',
    'button:has-text("Accept all")',
    'button:has-text("Accept")',
    'button:has-text("Agree")',
    'button:has-text("Akzeptieren")',
    'button:has-text("Tout accepter")',
    'button[aria-label="Dismiss"]',
    'button[aria-label="Close"]',
    'button[aria-label="Close modal"]',
    '.artdeco-modal__dismiss',
    '.modal__close',
    '.privacy-policy-banner__dismiss',
    'button:has-text("Reject all")',
    'button:has-text("Ablehnen")',
    'button:has-text("Maybe later")',
    'button:has-text("Not now")',
    '.artdeco-toast-item__dismiss',
    'button[data-test-modal-close-btn]',
]

# Selectors that are safe to infer as success without text analysis
_SUCCESS_SELECTORS = [
    'h2:has-text("Application submitted")',
    'h3:has-text("Your application was sent")',
    'h2:has-text("applied")',
    '.artdeco-toast-item--success',
    '[data-test-modal-id="post-apply-modal"]',
    'h1:has-text("Thank you")',
    'h2:has-text("Thank you")',
    'p:has-text("application has been submitted")',
    'p:has-text("successfully applied")',
]


#: A submission confirmed in words, in the languages the postings use. ONE table
#: (§5 invariant 12): the generic check and the SuccessFactors path each kept
#: their own list, both English plus one formal German phrase. Stämpfli's
#: "Herzlichen Dank, Deine Daten wurden erfolgreich übermittelt" (informal
#: German, a toast over the form) matched neither, and a submitted application
#: was recorded as needing attention (2026-11-30).
SUBMISSION_CONFIRMED_PHRASES = (
    # en
    "thank you for applying", "thank you for your application", "application has been submitted",
    "your application has been submitted", "your application was submitted", "application submitted",
    "application has been sent", "congratulations, your application", "we have received your application",
    "your application was received", "your application was sent", "successfully applied",
    "you have already applied", "already applied for this job",
    # de (formal and informal)
    "vielen dank für ihre bewerbung", "vielen dank für deine bewerbung", "herzlichen dank für ihre bewerbung",
    "herzlichen dank für deine bewerbung", "danke für deine bewerbung", "danke für ihre bewerbung",
    "ihre bewerbung wurde erfolgreich", "deine bewerbung wurde erfolgreich", "daten wurden erfolgreich übermittelt",
    "bewerbung ist bei uns eingegangen", "bewerbung erfolgreich übermittelt", "bewerbung wurde übermittelt",
    # fr
    "merci pour votre candidature", "votre candidature a été envoyée", "votre candidature a bien été",
    "votre candidature a été transmise", "nous avons bien reçu votre candidature",
    # it
    "grazie per la sua candidatura", "grazie per la tua candidatura", "candidatura è stata inviata",
    "abbiamo ricevuto la sua candidatura",
)


def is_submission_confirmed(text_low: str) -> bool:
    return any(p in (text_low or "") for p in SUBMISSION_CONFIRMED_PHRASES)


# ─────────────────────────────────────────────────────────────────────────────
# ApplyOrchestrator
# ─────────────────────────────────────────────────────────────────────────────

class ApplyOrchestrator(BaseAgent):
    """
    Top-level apply agent. Takes a Playwright page and user profile dict,
    navigates and fills the application to completion or intervention.

    Usage:
        orch = ApplyOrchestrator()
        result = await orch.run(page, app_data)
    """

    MAX_STEPS = 20
    MAX_SAME_STATE_REPEATS = 2
    # Per-application AI budget scales with the form (operator decision
    # 2026-11-29). A fixed 6 stopped every Workday application, which needs about
    # one call per page over 8-15 pages. What protects spend is PROGRESS: at most
    # MAX_LLM_CALLS_WITHOUT_PROGRESS calls may be spent without the form moving
    # to a new page, and MAX_LLM_CALLS_PER_APP is only a hard backstop. The
    # 200-calls/day cap in llm_budget is unchanged and still raises the banner.
    MAX_LLM_CALLS_WITHOUT_PROGRESS = 3
    MAX_LLM_CALLS_PER_APP = 30

    def _llm_calls_so_far(self) -> int:
        return (
            sum(getattr(self, "_calls", {}).values())
            + sum(getattr(self._analyst, "_calls", {}).values())
            + sum(getattr(self._filler, "_calls", {}).values())
        )

    @staticmethod
    def is_new_page(sig, seen: set) -> bool:
        """Record `sig`; True only the first time it is seen in this run."""
        if sig in seen:
            return False
        seen.add(sig)
        return True

    def budget_verdict(self, total_calls: int, calls_at_last_progress: int):
        """None to continue, or the reason to pause. Pure, so a test can pin it."""
        if total_calls >= self.MAX_LLM_CALLS_PER_APP:
            return f"hard per-application limit ({total_calls}/{self.MAX_LLM_CALLS_PER_APP} calls)"
        if total_calls - calls_at_last_progress >= self.MAX_LLM_CALLS_WITHOUT_PROGRESS:
            return (f"{total_calls - calls_at_last_progress} AI calls without the form moving to a new page "
                    f"(limit {self.MAX_LLM_CALLS_WITHOUT_PROGRESS})")
        return None

    def __init__(self, provider: Optional[str] = None):
        super().__init__(provider=provider)
        self._analyst = PageAnalyst(llm=self.llm)
        self._filler  = FormFiller(llm=self.llm)
        # Per-run state also exists from construction: the Prepare-time portal
        # probe calls _handle_auth() without run(), and crashed on the missing
        # attribute (EY #34, 2026-11-30). run() still resets it per application.
        self._reset_run_state()

    def _reset_run_state(self) -> None:
        self._llm_refused = False
        self._credential_update = None
        self._portal_events = []
        self._playbook_attempts = 0

    async def run(self, page, app_data: Dict[str, Any]) -> ApplyResult:
        """Run one application; mark the result if any LLM call was refused."""
        self._reset_run_state()
        result = await self._run(page, app_data)
        if self._llm_refused:
            result.llm_refused = True
        result.credential_update = self._credential_update
        result.portal_events = list(self._portal_events)
        return result

    async def _run(self, page, app_data: Dict[str, Any]) -> ApplyResult:
        """
        Main entry point. Navigates from the job URL to a confirmed
        submitted state (or intervention).
        """
        log: List[str] = []
        url = app_data.get("url", "")

        if not url:
            return ApplyResult(False, True, "No application URL provided.", log)

        log.append(f"ApplyOrchestrator: starting for {url}")

        # ── Navigate to the job page ──────────────────────────────────────────
        try:
            await page.goto(url, wait_until="domcontentloaded", timeout=40000)
            if "myworkdayjobs.com" in page.url:
                try:
                    await page.wait_for_load_state("networkidle", timeout=15000)
                except Exception:
                    pass
            await _human_delay(1500, 3000)
        except Exception as e:
            log.append(f"Navigation error: {e}")
            return ApplyResult(False, True, f"Could not navigate to {url}: {e}", log)

        # ── Handle LinkedIn safety redirect immediately ────────────────────────
        # linkedin.com/safety/go/ is shown when navigating to an external link.
        # Click "Continue" to pass through, then re-navigate if needed.
        await self._handle_linkedin_safety_redirect(page, url, log)

        # ── State machine loop ────────────────────────────────────────────────
        try:
            from app.services.llm_budget import reset_loop_state
            reset_loop_state()
        except Exception:
            pass
        # A portal that rejects a save often shows only "something went wrong"
        # (ETH/Softfactors, 2026-11-30). The failing request is the evidence:
        # record XHR/fetch responses >= 400 so the log names what was refused.
        self._net_failures = []
        self._net_failures_logged = 0

        async def _on_response(resp):
            try:
                if resp.status < 400 or resp.request.resource_type not in ("xhr", "fetch"):
                    return
                if len(self._net_failures) >= 20:
                    return
                body = ""
                try:
                    body = (await resp.text())[:240]
                except Exception:
                    pass
                path = resp.url.split("?")[0][-120:]
                try:
                    hdrs = await resp.request.all_headers()
                    empty = [k for k, v in hdrs.items() if not str(v).strip()]
                    if empty:
                        body = f"[empty request header(s): {', '.join(empty)}] " + body
                except Exception:
                    pass
                self._net_failures.append(f"{resp.request.method} {path} -> {resp.status} {body}".replace(chr(10), ' '))
            except Exception:
                pass
        try:
            page.on("response", _on_response)
        except Exception:
            pass

        prev_state: Optional[PageState] = None
        same_state_count = 0
        calls_at_last_progress = self._llm_calls_so_far()
        # Pages reached in this run. Progress means reaching a page NOT seen
        # before: a portal bouncing between two pages (job page <-> form,
        # login <-> landing) changes page every step, and counting that as
        # progress handed the portal a fresh allowance on every bounce.
        seen_page_sigs: set = set()
        self._new_account: Optional[Dict] = None

        for step in range(self.MAX_STEPS):
            log.append(f"\n── Step {step + 1} ─────────────────────────────")

            # Success is checked FIRST and costs nothing. EY applications #2 and #7
            # reached "Successfully Applied" pages and were still recorded as
            # needing intervention, because the budget guard below fired first.
            if step > 0 and await self._check_success(page):
                log.append("Confirmation page detected — application submitted.")
                return ApplyResult(True, False, "Application submitted successfully.", log, self._new_account)

            # Per-application LLM budget: an external portal must NEVER dictate our token consumption.
            total_llm_calls = self._llm_calls_so_far()
            pause_reason = self.budget_verdict(total_llm_calls, calls_at_last_progress)
            if pause_reason:
                log.append(f"Per-application AI budget reached: {pause_reason} — pausing for manual completion.")
                return ApplyResult(
                    False, True,
                    f"[llm_app_cap] Paused at the per-application AI budget ({pause_reason}) before the form was finished — the portal did not fail. Click Open Portal to complete the remaining pages.",
                    log, self._new_account,
                )

            # ── Tab / Popup management ────────────────────────────────────────
            try:
                if page.is_closed():
                    log.append("Current tab was closed. Switching back to an active tab.")
                    pages = page.context.pages
                    active_pages = [p for p in pages if not p.is_closed() and (p.url.startswith("http") or p.url == "about:blank")]
                    if active_pages:
                        page = active_pages[0]
                        log.append(f"Switched to active tab: {page.url}")
                    else:
                        return ApplyResult(False, True, "All browser tabs were closed.", log, self._new_account)
            except Exception as e:
                log.append(f"Tab check error: {e}")

            try:
                pages = page.context.pages
                if len(pages) > 1:
                    # Close any accidental PDF / privacy-policy popup tabs so we never switch context into a PDF viewer!
                    for p in list(pages):
                        if p != page and not p.is_closed():
                            u_low = p.url.lower()
                            if u_low.endswith(".pdf") or "privacy" in u_low or "policy" in u_low or "terms" in u_low:
                                try:
                                    await p.close()
                                    log.append(f"Closed policy/PDF popup tab: {p.url}")
                                except Exception:
                                    pass
                    active_pages = [p for p in page.context.pages if not p.is_closed() and (p.url.startswith("http") or p.url == "about:blank")]
                    if active_pages and active_pages[-1] != page:
                        new_page = active_pages[-1]
                        log.append(f"Detecting new tab/popup. Switching context to: {new_page.url}")
                        page = new_page
                        await _human_delay(1500, 3000)
            except Exception as e:
                log.append(f"New tab check error: {e}")

            # Quick DOM/text success check BEFORE _dismiss_overlays (so we never close a 'Congratulations / Application Submitted' modal with button[aria-label="Close"]!)
            if await self._check_success(page):
                log.append("Success indicators detected before overlay dismissal.")
                return ApplyResult(True, False, "Application submitted successfully.", log, self._new_account)

            # Always try to clear overlays first (free, no LLM)
            dismissed = await self._dismiss_overlays(page, log)
            if dismissed:
                await _human_delay(800, 1500)

            # Handle LinkedIn safety redirect immediately (free, no LLM)
            current_url = page.url
            if "linkedin.com/safety" in current_url or "safety/go" in current_url:
                await self._handle_linkedin_safety_redirect(page, current_url, log)
                await _human_delay(1000, 2000)
                continue

            # Detect dead-end pages before LLM call (free)
            current_url = page.url
            page_title = await page.title()
            if any(kw in page_title.lower() for kw in ("page not found", "not found", "404", "error")):
                log.append(f"Page not found: '{page_title}' at {current_url}")
                return ApplyResult(
                    False, True,
                    f"The job page could not be found ('{page_title}'). "
                    "The listing may have expired or the URL is incorrect.",
                    log, self._new_account,
                )

            # Quick DOM success check before LLM call
            if await self._check_success(page):
                log.append("Success indicators detected before analysis.")
                return ApplyResult(True, False, "Application submitted successfully.", log, self._new_account)

            # On Workday '/apply' or '/login' routes, ensure the React form container has finished mounting inputs/buttons before analysing
            if "myworkdayjobs.com" in current_url and ("/apply" in current_url or "/login" in current_url):
                try:
                    await page.wait_for_selector(
                        'input[data-automation-id="email"]:visible, input[data-automation-id="password"]:visible, [data-automation-id="bottom-navigation-next-button"]:visible, input:not([type="hidden"]):not([data-automation-id="beecatcher"]):visible, textarea:visible',
                        timeout=10000,
                    )
                except Exception:
                    pass

            # Analyse current page
            try:
                analysis = await self._analyst.analyse(page)
                # If Workday returned LOGIN with 0 password inputs (because the Sign In form is still mounting),
                # wait for input[data-automation-id="password"]:visible and re-analyse so analysis.fields has the inputs!
                if (
                    analysis
                    and analysis.state == PageState.LOGIN
                    and "myworkdayjobs.com" in current_url
                    and not any(f.get("type") == "password" for f in (analysis.fields or []))
                ):
                    try:
                        await page.wait_for_selector('input[data-automation-id="password"]:visible, input[type="password"]:visible', timeout=8000)
                        await _human_delay(600, 1200)
                        analysis = await self._analyst.analyse(page)
                    except Exception:
                        pass
            except Exception as e:
                log.append(f"Page analysis error: {e}")
                analysis = None

            if not analysis:
                log.append("Could not analyse page — requesting intervention.")
                return ApplyResult(False, True, "Page analysis failed. Please complete manually.", log, self._new_account)

            if getattr(analysis, "llm_refused", False):
                reason = analysis._raw.get("error") or "LLM budget/loop guard refused analysis."
                log.append(f"LLM refusal during page analysis: {reason}")
                self._llm_refused = True
                return ApplyResult(False, True, f"Paused by LLM budget guard: {reason}", log, self._new_account)

            log.append(f"Page state: {analysis.state.value} | step='{analysis.step_label}' | conf={analysis.confidence}%")

            # Stuck detection: group LOGIN and REGISTER into a single "auth" bucket so an email-first login wall
            # can NEVER oscillate between LOGIN and REGISTER and bypass stuck detection!
            state_bucket = "auth" if analysis.state in (PageState.LOGIN, PageState.REGISTER) else analysis.state.value
            field_sig = (
                len(analysis.fields or []),
                tuple((f.get("label") or f.get("name") or "")[:25] for f in (analysis.fields or [])[:6]),
            )
            curr_sig = (state_bucket, field_sig)
            if curr_sig == prev_state:
                same_state_count += 1
                if same_state_count >= self.MAX_SAME_STATE_REPEATS:
                    log.append(f"Stuck in state {analysis.state.value} for {same_state_count} iterations.")
                    last_val_err = next((l for l in reversed(log) if "validation message(s):" in l.lower()), "")
                    detail_suffix = f" ({last_val_err})" if last_val_err else ""
                    return ApplyResult(
                        False, True,
                        f"Portal paused on '{analysis.step_label or analysis.state.value}'{detail_suffix}. Click Open Portal to complete manually.",
                        log, self._new_account,
                    )
            else:
                same_state_count = 0
                if self.is_new_page(curr_sig, seen_page_sigs):
                    # Only a never-before-seen page restores the allowance.
                    calls_at_last_progress = self._llm_calls_so_far()
            prev_state = curr_sig

            # ── Dispatch on state ─────────────────────────────────────────────
            result = await self._dispatch(page, analysis, app_data, log)

            if result == "CONTINUE":
                continue
            elif result == "SUCCESS":
                return ApplyResult(True, False, "Application submitted successfully.", log, self._new_account)
            elif result == "INTERVENTION":
                msg = log[-1] if log else "Intervention required."
                return ApplyResult(False, True, msg, log, self._new_account)
            # "LOOP" → just continue the loop

        return ApplyResult(
            False, True,
            "Maximum steps reached without confirmation. Please check and complete manually.",
            log, self._new_account,
        )

    # ── State dispatcher ──────────────────────────────────────────────────────

    async def _dispatch(
        self,
        page,
        analysis: PageAnalysis,
        app_data: Dict[str, Any],
        log: List[str],
    ) -> str:
        """
        Handle the current page state.
        Returns: "CONTINUE" | "SUCCESS" | "INTERVENTION" | "LOOP"
        """
        state = analysis.state

        if state == PageState.LOADING:
            log.append("Page still loading — waiting...")
            await _human_delay(2000, 4000)
            return "CONTINUE"

        if state == PageState.OVERLAY:
            # Extra overlay pass (analyst saw one we may have missed)
            await self._dismiss_overlays(page, log)
            await _human_delay(800, 1500)
            return "CONTINUE"

        if state == PageState.SUCCESS:
            log.append("Success page confirmed by analyst.")
            return "SUCCESS"

        if state == PageState.CAPTCHA:
            log.append("CAPTCHA detected — human intervention required.")
            return "INTERVENTION"

        if state == PageState.EMAIL_VERIFY:
            return await self._handle_email_verify(page, analysis, app_data, log)

        if state in (PageState.LOGIN, PageState.REGISTER):
            return await self._handle_auth(page, analysis, app_data, log)

        if state == PageState.JOB_DESCRIPTION:
            return await self._click_apply_button(page, analysis, app_data, log)

        if state in (PageState.FORM_STEP, PageState.REVIEW):
            return await self._handle_form_step(page, analysis, app_data, log)

        if state == PageState.REDIRECT:
            # Handle safety/redirect pages — try to pass through, don't loop
            current_url = page.url
            log.append(f"Redirect page detected: {current_url}")
            await self._handle_linkedin_safety_redirect(page, current_url, log)
            # After handling, wait for final destination
            try:
                await page.wait_for_load_state("domcontentloaded", timeout=15000)
                await _human_delay(1500, 3000)
            except Exception:
                pass
            # If we're still on a safety/redirect page after handling, give up
            if "safety/go" in page.url or "linkedin.com/safety" in page.url:
                log.append("Still on LinkedIn safety page after bypass attempt.")
                return "INTERVENTION"
            return "CONTINUE"

        # UNKNOWN — check for 404 / page-not-found before attempting form fill
        current_url = page.url
        if any(kw in current_url.lower() for kw in ("safety/go", "404", "not-found", "error")):
            log.append(f"Page appears to be an error/redirect page: {current_url}")
            return "INTERVENTION"

        # If a page has <= 3 extracted fields (just top nav links) and we haven't waited on UNKNOWN yet, treat it as still loading!
        if len(analysis.fields or []) <= 3 and not getattr(self, "_waited_on_sparse_unknown", False):
            self._waited_on_sparse_unknown = True
            log.append(f"Page state unknown with only {len(analysis.fields or [])} nav elements — waiting for form to finish rendering...")
            try:
                await page.wait_for_load_state("networkidle", timeout=8000)
            except Exception:
                pass
            await _human_delay(2500, 4000)
            return "CONTINUE"
        self._waited_on_sparse_unknown = False

        log.append(f"Unknown page state — attempting generic form fill.")
        return await self._handle_form_step(page, analysis, app_data, log)

    # ── Auth & Email Verification handlers ────────────────────────────────────

    def _event(self, app_data, event: str, outcome: str, detail: str = "", platform: str = "", tenant: str = ""):
        ident = app_data.get("ats_identity") or {}
        self._portal_events.append({
            "platform": platform or ident.get("platform") or "unknown",
            "tenant": tenant or ident.get("tenant"),
            "event": event, "outcome": outcome, "detail": (detail or "")[:300],
            "first_attempt": not app_data.get("has_existing_portal_account"),
        })

    async def _auth_via_playbook(self, page, app_data, log):
        """Sign in or create the account through the platform's playbook.
        Returns "CONTINUE" / "INTERVENTION", or None when no playbook applies."""
        from agents.apply_engine.playbooks import playbook_for
        pb = playbook_for(page.url, app_data.get("ats_identity"))
        if pb is None:
            return None
        screen = await pb.screen(page)
        if screen not in ("signin", "register"):
            return None
        self._playbook_attempts += 1
        if self._playbook_attempts > 3:      # one sign-in, one recovery, one retry — never a loop
            log.append(f"[{pb.platform}] account screens reached {self._playbook_attempts} times — stopping.")
            return "INTERVENTION"
        user = app_data.get("portal_username") or app_data.get("email") or ""
        pw = app_data.get("portal_password") or ""

        if app_data.get("has_existing_portal_account"):
            if screen == "register":
                await pb.go_to_sign_in(page)
            out = await pb.sign_in(page, user, pw, log)
            self._event(app_data, "sign_in", out.status, out.message, pb.platform)
            if out.status == "invalid_credentials":
                return await self._recover_password(pb, page, app_data, log, user)
        else:
            if screen == "signin" and not await pb.go_to_register(page):
                log.append(f"[{pb.platform}] no create-account path on this screen — trying the saved credentials.")
                out = await pb.sign_in(page, user, pw, log)
                self._event(app_data, "sign_in", out.status, out.message, pb.platform)
            else:
                out = await pb.register(page, app_data, user, pw, log)
                self._event(app_data, "register", out.status, out.message, pb.platform)
                if out.status in ("ok", "needs_verification"):
                    self._record_account(page, app_data, log, status="registered")
                elif out.status == "account_exists":
                    # The e-mail already has an account on this tenant that we hold no
                    # password for. Recover access by e-mail instead of stopping.
                    log.append(f"[{pb.platform}] an account already exists for {user} — recovering access by e-mail.")
                    return await self._recover_password(pb, page, app_data, log, user)

        if out.status in ("ok", "needs_verification"):
            if out.status == "ok":
                app_data["_login_ok"] = True
            return "CONTINUE"
        if out.status == "captcha":
            log.append(f"[captcha] {pb.platform} requires a human CAPTCHA — automation cannot continue here.")
            return "INTERVENTION"
        if out.status == "locked":
            log.append(f"[account_locked] {pb.platform} reports the account is locked: {out.message[:150]}")
            return "INTERVENTION"
        if out.status in ("error", "not_applicable"):
            return None  # let the generic path try
        log.append(f"[{pb.platform}] {out.status}: {out.message[:200]}")
        return "INTERVENTION"

    async def _recover_password(self, pb, page, app_data, log, user):
        """Rejected password or existing account: reset it through the portal's own
        'Forgot password' e-mail, set a new password, sign in. Fully automatic."""
        from app.services.email_verification import EmailVerificationService
        from agents.auto_apply_agent import _generate_password
        from app.services.portal_links import account_login_url
        email_user = app_data.get("email_username") or app_data.get("email")
        email_pass = app_data.get("email_password")
        if not (email_user and email_pass):
            log.append("[login_failed] Password rejected and the mailbox is not configured, so it cannot be reset automatically.")
            self._event(app_data, "reset", "no_mailbox", platform=pb.platform)
            return "INTERVENTION"
        login_page = page.url
        if not await pb.request_reset(page, user, log):
            self._event(app_data, "reset", "request_failed", platform=pb.platform)
            log.append(f"[login_failed] {pb.platform}: could not start the password reset.")
            return "INTERVENTION"
        svc = EmailVerificationService(email_user, email_pass)
        mail = await svc.poll_for_verification_action(
            company_name=app_data.get("company") or "", platform_domain=urlparse_netloc(login_page),
            max_wait_seconds=120, poll_interval=10, purpose="reset")
        if not mail.get("found"):
            self._event(app_data, "reset", "no_email", platform=pb.platform)
            log.append(f"[login_failed] {pb.platform}: no password-reset e-mail arrived within 2 minutes.")
            return "INTERVENTION"
        new_pw = _generate_password()
        await page.goto(mail["value"], wait_until="domcontentloaded", timeout=40000)
        await page.wait_for_timeout(3000)
        if not await pb.set_new_password(page, new_pw, log):
            self._event(app_data, "reset", "set_failed", platform=pb.platform)
            return "INTERVENTION"
        # Prove the new password before anything stores it.
        target = (app_data.get("ats_identity") or {}).get("login_url") or account_login_url(login_page)
        await page.goto(target or login_page, wait_until="domcontentloaded", timeout=40000)
        await page.wait_for_timeout(3000)
        if await pb.screen(page) == "register":
            await pb.go_to_sign_in(page)
        out = await pb.sign_in(page, user, new_pw, log) if await pb.screen(page) == "signin" else None
        if out is None or out.status != "ok":
            self._event(app_data, "reset", "sign_in_after_reset_failed", platform=pb.platform)
            log.append(f"[login_failed] {pb.platform}: the new password was set but sign-in still failed.")
            return "INTERVENTION"
        ident = app_data.get("ats_identity") or {}
        self._credential_update = {"platform": pb.platform, "tenant": ident.get("tenant"), "username": user,
                                   "password": new_pw, "verified": True,
                                   "platform_url": target or login_page, "company": app_data.get("company")}
        app_data["portal_password"] = new_pw
        app_data["has_existing_portal_account"] = True
        app_data["_login_ok"] = True
        self._event(app_data, "reset", "ok", platform=pb.platform)
        log.append(f"[{pb.platform}] password reset by e-mail and verified by signing in; the new password is saved.")
        # Return to the job so the application continues.
        if app_data.get("url"):
            await page.goto(app_data["url"], wait_until="domcontentloaded", timeout=40000)
        return "CONTINUE"

    def _record_account(self, page, app_data, log, status: str = "registered"):
        from urllib.parse import urlparse as _up
        from app.services.ats_identity import identify
        from app.services.portal_links import account_login_url
        parsed = _up(page.url)
        co_name = (app_data.get("company") or "").strip()
        domain = parsed.netloc or page.url
        here = identify(page.url, fetch=False)
        run_ident = app_data.get("ats_identity") or {}
        self._new_account = {
            "platform_name": (f"{co_name} ({domain})" if co_name else domain)[:250],
            "platform_url": run_ident.get("login_url") or account_login_url(page.url, job_url=app_data.get("url")),
            "ats_platform": here.platform if here.known else run_ident.get("platform"),
            "ats_tenant": here.tenant or run_ident.get("tenant"),
            "username": app_data.get("portal_username") or app_data.get("email") or "",
            "password": app_data.get("portal_password") or "",
            "status": status,
            "notes": f"Created by the {run_ident.get('platform') or 'portal'} playbook for {app_data.get('job_title', 'an application')}",
        }
        app_data["has_existing_portal_account"] = True
        log.append(f"Recorded new portal account ({self._new_account['ats_platform']} / {self._new_account['ats_tenant']}).")

    async def _handle_auth(
        self,
        page,
        analysis: PageAnalysis,
        app_data: Dict[str, Any],
        log: List[str],
    ) -> str:
        from urllib.parse import urlparse
        log.append(f"Auth state: {analysis.state.value}")

        # Structured path first on platforms with a playbook (SuccessFactors,
        # Workday): fixed steps from their real markup, no LLM call, automatic
        # recovery. Anything it cannot handle falls through to the generic path.
        pb_result = await self._auth_via_playbook(page, app_data, log)
        if pb_result is not None:
            return pb_result

        # If we are on a LOGIN screen and we do NOT have a saved portal account for this domain yet,
        # check whether a "Create Account" / "Register" button is present after attempting login or upfront.
        if analysis.state == PageState.LOGIN and not app_data.get("has_existing_portal_account"):
            for create_sel in [
                'button:has-text("Create Account")', 'a:has-text("Create Account")',
                'button:has-text("Create account")', 'a:has-text("Create account")',
                'a:has-text("Create an account")', 'button:has-text("Create an account")',
                'a:has-text("Create one")', 'a:has-text("create an account")',
                'button:has-text("Register")', 'a:has-text("Register")',
                'a:has-text("New User")', 'a:has-text("New user")',
                'a:has-text("Not a registered user")', 'a:has-text("Sign Up")',
                'a:has-text("Sign up")', 'button:has-text("Sign up")',
                'a:has-text("Konto erstellen")', 'button:has-text("Konto erstellen")',
                'a:has-text("Neu registrieren")', '[data-automation-id="createAccountLink"]',
                'a[href*="create" i]', 'a[href*="register" i]', 'a[id*="register" i]',
                'a[id*="createAccount" i]', 'button[id*="createAccount" i]',
            ]:
                try:
                    c_btn = await page.query_selector(create_sel)
                    if c_btn and await c_btn.is_visible():
                        txt = (await c_btn.inner_text()).strip()
                        await c_btn.click(force=True)
                        log.append(f"No saved account for this portal — clicked '{txt or create_sel}' ({create_sel}) to auto-create profile.")
                        await _human_delay(1800, 3200)
                        return "CONTINUE"
                except Exception:
                    continue

        # Symmetric case: if portal opened on REGISTER ('Create Account') tab, but we ALREADY have a saved account for this portal, switch to Sign In!
        # Note: On Workday ('myworkdayjobs.com'), do NOT click signInLink upfront — let Workday's standard Create Account flow run (which either registers or transitions cleanly to Sign In).
        if analysis.state == PageState.REGISTER and app_data.get("has_existing_portal_account") and "myworkdayjobs.com" not in (page.url or "").lower():
            for signin_sel in [
                'button:has-text("Sign In")', 'a:has-text("Sign In")',
                'button:has-text("Sign in")', 'a:has-text("Sign in")',
                'a:has-text("Already have an account")',
            ]:
                try:
                    si_btn = await page.query_selector(signin_sel)
                    if si_btn and await si_btn.is_visible():
                        await si_btn.click(force=True)
                        log.append(f"Existing portal account found — switched from Create Account to Sign In via '{signin_sel}'.")
                        await _human_delay(1800, 2800)
                        break
                except Exception:
                    continue

        # If we are on a LOGIN screen with 0 extracted fields (or no password input), wait for inputs to mount
        # and do NOT call FormFiller.fill_step() on an empty LOGIN DOM (which triggers duplicate vision LLM calls!).
        if analysis.state == PageState.LOGIN and not any(f.get("type") == "password" for f in (analysis.fields or [])):
            try:
                await page.wait_for_selector('input[type="password"]:visible, input[data-automation-id="password"]:visible', timeout=6000)
                analysis.fields = await self.extract_dom_fields(page)
            except Exception:
                pass
            if not any(f.get("type") == "password" for f in (analysis.fields or [])) and "myworkdayjobs.com" not in (page.url or "").lower():
                log.append("Login screen has no mounted password fields yet — waiting before retrying.")
                await _human_delay(1500, 2500)
                return "CONTINUE"

        if "myworkdayjobs.com" in (page.url or "").lower() and not any(f.get("type") == "password" for f in (analysis.fields or [])):
            result = {"filled": 0, "navigated": False}
        else:
            result = await self._filler.fill_step(
                page,
                analysis,
                app_data,
                log,
                skip_navigation=True,
            )

        # Deterministic Workday Auth fallback: if FormFiller filled 0 fields on a Workday auth screen (e.g. because
        # the Sign In form mounted just after PageAnalyst ran), fill email/password directly!
        if result.get("filled", 0) == 0 and "myworkdayjobs.com" in (page.url or "").lower():
            try:
                await page.wait_for_selector('input[data-automation-id="email"], input[data-automation-id="password"]', timeout=6000)
            except Exception:
                pass
            wd_email = await page.query_selector('input[data-automation-id="email"], input[type="email"], input[name*="email" i]')
            wd_pw = await page.query_selector('input[data-automation-id="password"], input[type="password"]')
            wd_vpw = await page.query_selector('input[data-automation-id="verifyPassword"]')
            log.append(f"Auth debug: url={page.url} email={bool(wd_email)} pw={bool(wd_pw)} fields={len(analysis.fields or [])}")
            if wd_email and wd_pw and await wd_email.is_visible() and await wd_pw.is_visible():
                u_val = app_data.get("portal_username") or app_data.get("email") or ""
                p_val = app_data.get("portal_password") or ""
                await wd_email.fill(u_val)
                await asyncio.sleep(0.25)
                await wd_pw.fill(p_val)
                await asyncio.sleep(0.25)
                if wd_vpw and await wd_vpw.is_visible():
                    await wd_vpw.fill(p_val)
                    await asyncio.sleep(0.25)
                log.append(f"Auth: filled Workday credentials for '{u_val}' via deterministic fallback.")

        # In SAP SuccessFactors & Workday registration, ensure all required fields (like Country of Residence)
        # and the Terms/Data Privacy popup modal (validateAndOpenDpcsDialog) are completed BEFORE clicking Create Account!
        if analysis.state == PageState.REGISTER:
            # 1. Deterministic fallback for SuccessFactors Country of Residence (`select#fbclc_country`) if still empty
            try:
                sf_country = await page.query_selector("select#fbclc_country")
                if sf_country:
                    filled_c = await page.evaluate(
                        """(el) => {
                            if (!el || (el.value && el.value !== '' && !el.value.includes('Select'))) return null;
                            for (const opt of Array.from(el.options)) {
                                const txt = (opt.text || '').trim().toLowerCase();
                                if (txt === 'switzerland' || txt === 'schweiz') {
                                    el.value = opt.value;
                                    el.dispatchEvent(new Event('change', { bubbles: true }));
                                    return opt.text;
                                }
                            }
                            return null;
                        }""",
                        sf_country,
                    )
                    if filled_c:
                        log.append(f"Auto-selected Country of Residence: '{filled_c}'")
                        await _human_delay(600, 1200)
            except Exception:
                pass

            # 1b. Deterministic fallback for SuccessFactors 'Make My Profile Visible to' / notification radio buttons on Registration
            try:
                vis_radio = await page. evaluate(
                    """() => {
                        const groups = new Map();
                        for (const r of document.querySelectorAll('input[type="radio"]')) {
                            if (r.offsetParent === null) continue;
                            const name = r.name || r.id || 'default';
                            if (!groups.has(name)) groups.set(name, []);
                            groups.get(name).push(r);
                        }
                        const clicked = [];
                        for (const [name, radios] of groups.entries()) {
                            if (radios.some(r => r.checked)) continue;
                            const target = radios[0];
                            if (target) {
                                const lbl = document.querySelector(`label[for="${target.id}"]`) || target;
                                lbl.click();
                                clicked.push((lbl.innerText || target.value || name).trim().slice(0, 40));
                            }
                        }
                        return clicked;
                    }"""
                )
                if vis_radio:
                    log.append(f"Auto-selected registration radio option(s): {', '.join(vis_radio)}")
                    await _human_delay(400, 800)
            except Exception:
                pass

            # 2. Check any required terms/privacy checkboxes or trigger the Data Privacy Consent modal (`a#dataPrivacyId`)
            accepted_privacy = False
            for terms_sel in [
                'a#dataPrivacyId', 'a[id*="privacy" i]', 'a:has-text("Read and acknowledge")', 'a:has-text("Read and accept")',
                '[data-automation-id="createAccountCheckbox"]',
                'input[type="checkbox"][name*="terms" i]', 'input[type="checkbox"][id*="terms" i]',
                'input[type="checkbox"][id*="privacy" i]', 'input[type="checkbox"][id*="consent" i]',
            ]:
                if accepted_privacy:
                    break
                try:
                    el = await page.query_selector(terms_sel)
                    if el and await el.is_visible():
                        tag = await el.evaluate("e => e.tagName.toLowerCase()")
                        if tag == "input":
                            if not await el.is_checked():
                                await el.check(force=True)
                                log.append(f"Checked required registration consent box: '{terms_sel}'")
                        else:
                            await el.click(force=True)
                            log.append(f"Opened registration Data Privacy modal via '{terms_sel}'")
                            await _human_delay(1500, 2500)
                            # Click 'Acknowledge/Consent' / 'Accept' inside the modal dialog (e.g. button[id^="dlgButton_"].globalPrimaryButton)
                            for modal_btn_sel in [
                                'button[id^="dlgButton_"]:has-text("Acknowledge")',
                                'button[id^="dlgButton_"]:has-text("Consent")',
                                'button[id^="dlgButton_"]:has-text("Accept")',
                                'button:has-text("Acknowledge/Consent")',
                                'button:has-text("Acknowledge")',
                                'button.globalPrimaryButton[id^="dlgButton_"]',
                                'button#dlgButton_accept', 'button[id*="accept" i]', 'input[id*="accept" i]',
                                '.modal-dialog button:has-text("Accept")', '.modal-dialog button:has-text("Acknowledge")',
                                '.modal-dialog button:has-text("Agree")', '.ui-dialog-buttonset button:first-child',
                                'button:has-text("Accept")', 'button:has-text("I Accept")', 'button:has-text("Agree")',
                            ]:
                                mb = await page.query_selector(modal_btn_sel)
                                if mb and await mb.is_visible():
                                    await mb.click(force=True)
                                    log.append(f"Accepted registration Data Privacy statement via '{modal_btn_sel}'")
                                    accepted_privacy = True
                                    await _human_delay(1000, 1800)
                                    break
                except Exception:
                    continue

        # Always ensure we click the actual Create Account / Sign In Submit button on Auth screens
        # (Put explicit ATS submit selectors FIRST so we never click Workday's top-right utilityButtonSignIn header button!)
        for sel in [
            '[data-automation-id="click_filter"]',
            '[data-automation-id="createAccountSubmitButton"]',
            '[data-automation-id="signInSubmitButton"]',
            'button#fbclc_createAccountButton',
            'button#fbclc_loginButton',
            'button[id*="loginButton" i]',
            'input[id*="loginButton" i]',
            'button[id*="createAccount" i]',
            'input[id*="createAccount" i]',
            'button:has-text("Create Account")',
            'button:has-text("Create account")',
            'button:has-text("Register")',
            'button:has-text("Sign up")',
            'button[type="submit"]:has-text("Sign in")',
            'button[type="submit"]:has-text("Sign In")',
            'button:has-text("Sign In"):not([data-automation-id="utilityButtonSignIn"])',
            'button:has-text("Sign in"):not([data-automation-id="utilityButtonSignIn"])',
            'button:has-text("Log in")',
            'button:has-text("Log In")',
            'button:has-text("Konto erstellen")',
            'button:has-text("Anmelden")',
            'button[type="submit"]',
            'input[type="submit"]',
        ]:
            try:
                btn = await page.query_selector(sel)
                if btn and await btn.is_visible():
                    cf = await page.query_selector('[data-automation-id="click_filter"]')
                    if cf and await cf.is_visible():
                        await cf.click(force=True)
                        log.append("Auth: clicked Workday click_filter submit overlay")
                        break
                    await btn.click(force=True)
                    log.append(f"Auth: clicked submit button: {sel}")
                    break
            except Exception:
                continue

        if "myworkdayjobs.com" in page.url or "successfactors" in page.url:
            try:
                await page.wait_for_load_state("networkidle", timeout=12000)
            except Exception:
                pass
            await _human_delay(2500, 4000)

        #Capture any visible validation or error messages on the page so we can log why a form didn't advance
        has_reg_err = False
        try:
            err_texts = await page.evaluate(
                """() => {
                    const selectors = [
                        '.error', '.errorMessage', '.field-validation-error', '.invalid-feedback',
                        '[role="alert"]', '[aria-live="assertive"]', '.fbclc_error', '.rcmError',
                        '.msgBox', '.errorMsg', '.alert-danger', '.fd-message-strip--error',
                        '[id*="error" i]', '[class*="error" i]', '[data-automation-id*="error" i]'
                    ];
                    const found = new Set();
                    for (const sel of selectors) {
                        for (const el of document.querySelectorAll(sel)) {
                            if (el.offsetParent !== null) {
                                const t = (el.innerText || '').trim();
                                if (t && t.length > 2 && t.length < 300) found.add(t);
                            }
                        }
                    }
                    const bodyLow = (document.body?.innerText || '').slice(0, 3000);
                    if (/invalid email address or password/i.test(bodyLow)) {
                        found.add('Invalid email address or password. Please re-enter your login info.');
                    }
                    return Array.from(found).slice(0, 5);
                }"""
            )
            if err_texts:
                err_joined = " | ".join(err_texts)
                log.append(f"Portal validation message(s): {err_joined}")
                if any(k in err_joined.lower() for k in ("please complete all required", "require a valid input", "is required", "invalid email", "passwords do not match", "confirm that you are not a robot")):
                    has_reg_err = True
        except Exception:
            pass

        # 1-TRY ONLY FOR CAPTCHA OR REJECTED LOGIN:
        # Never retry a CAPTCHA ("confirm that you are not a robot") or a rejected password 3 times!
        if has_reg_err:
            err_low = " | ".join(err_texts).lower() if err_texts else ""
            if "confirm that you are not a robot" in err_low or "confirm you are not a robot" in err_low or "captcha" in err_low:
                log.append("[captcha_or_mfa] Portal registration/login requires human CAPTCHA ('Confirm you are not a robot') — stopping immediately after 1 attempt.")
                return "INTERVENTION"

        # If we were on LOGIN with `has_existing_portal_account=True` and the portal returned "Invalid email address or password"
        # (e.g. because a prior registration attempt on this tenant never finished), and a "Create an account" link is present,
        # clear `has_existing_portal_account` and click "Create an account" ONCE to register properly!
        if analysis.state == PageState.LOGIN and has_reg_err and app_data.get("has_existing_portal_account") and not getattr(self, "_switched_login_to_create", False):
            for create_sel in ['a:has-text("Create an account")', 'button:has-text("Create Account")', 'a:has-text("Create Account")', '[data-automation-id="createAccountLink"]']:
                try:
                    c_btn = await page.query_selector(create_sel)
                    if c_btn and await c_btn.is_visible():
                        await c_btn.click(force=True)
                        app_data["has_existing_portal_account"] = False
                        self._switched_login_to_create = True
                        log.append(f"Login rejected for uncreated/unverified account — clicked '{create_sel}' once to register account.")
                        await _human_delay(1800, 3000)
                        return "CONTINUE"
                except Exception:
                    continue

        if has_reg_err and analysis.state == PageState.LOGIN:
            # First check if a pending email verification link is waiting in IMAP (e.g. newly created Workday account)
            if not getattr(self, "_checked_imap_on_login_err", False):
                self._checked_imap_on_login_err = True
                ev_res = await self._handle_email_verify(page, analysis, app_data, log)
                if ev_res == "CONTINUE":
                    return "CONTINUE"
            log.append(f"[login_failed] Portal rejected login credentials after 1 attempt ({' | '.join(err_texts) if err_texts else 'Invalid credentials'}) — use Fix Login.")
            return "INTERVENTION"

        # Only record a new account when we actually submitted a REGISTER form WITH a password field AND there were no registration validation errors!
        from app.services.consolidator_resolver import is_consolidator_url
        has_pw_field = any(f.get("type") == "password" for f in (analysis.fields or []))
        if analysis.state == PageState.REGISTER and not has_reg_err and has_pw_field and not is_consolidator_url(page.url):
            parsed = urlparse(page.url)
            domain = parsed.netloc or page.url
            co_name = (app_data.get("company") or "").strip()
            plat_label = f"{co_name} ({domain})" if co_name else domain
            # A sign-in URL the user can open — never the bare host, which is a
            # 404 on SuccessFactors and a 406 on Workday (app/services/portal_links.py).
            from app.services.portal_links import account_login_url
            try:
                page_html = await page.content()
            except Exception:
                page_html = None
            login_url = account_login_url(page.url, page_html, job_url=app_data.get("url"))
            from app.services.ats_identity import identify
            here = identify(page.url, html=page_html, fetch=False)
            run_ident = app_data.get("ats_identity") or {}
            self._new_account = {
                "platform_name": plat_label[:250],
                "platform_url": login_url,
                "ats_platform": here.platform if here.known else run_ident.get("platform"),
                "ats_tenant": here.tenant or run_ident.get("tenant"),
                "username": app_data.get("portal_username") or app_data.get("email") or "",
                "password": app_data.get("portal_password") or "",
                "notes": f"Auto-created for {app_data.get('job_title', 'Application')}",
            }
            app_data["has_existing_portal_account"] = True
            log.append(f"Recorded new portal account for {plat_label} (user: {self._new_account['username']}).")
        current = page.url.lower()
        body_snippet = ""
        try:
            body_snippet = (await page.inner_text("body"))[:1500].lower()
        except Exception:
            pass

        if any(kw in current or kw in body_snippet for kw in (
            "verify your email", "check your email", "verification email",
            "verification code", "activate your account", "bestätigen sie ihre e-mail",
            "bestätigungscode", "passcode",
        )):
            log.append("Portal requested email verification/passcode after auth — polling IMAP inbox automatically...")
            return await self._handle_email_verify(page, analysis, app_data, log)

        if any(kw in current for kw in ("checkpoint", "challenge", "two-step")):
            log.append("Login requires 2FA/checkpoint verification.")
            return "INTERVENTION"

        return "CONTINUE"

    async def _handle_email_verify(
        self,
        page,
        analysis: PageAnalysis,
        app_data: Dict[str, Any],
        log: List[str],
    ) -> str:
        """
        Automatically poll the user's configured IMAP inbox (`email_username` / `email_password`)
        for a portal activation link or OTP verification code and complete verification hands-free.
        """
        from urllib.parse import urlparse
        from app.services.email_verification import EmailVerificationService

        # AA-RESUME-1: a code or link the user typed into the intervention
        # modal wins over polling the inbox. Consumed once — popped, so a
        # second verification screen in the same run polls as normal rather
        # than re-entering a code the portal has already rejected.
        action = _action_from_user_answer(app_data.pop("user_intervention_answer", None))
        if action:
            log.append(f"Using the verification {action['type']} you provided.")
        else:
            email_user = app_data.get("email_username") or app_data.get("email")
            email_pass = app_data.get("email_password")
            if not email_user or not email_pass:
                log.append(
                    "Email verification required by portal, but IMAP email password is not "
                    "configured. Paste the code or link from the email and click Resume."
                )
                return "INTERVENTION"

            parsed = urlparse(page.url)
            domain = parsed.netloc or ""
            company = app_data.get("company") or ""

            log.append(f"Polling IMAP inbox ({email_user}) for verification link or OTP from '{company or domain}' (up to 45s)...")
            svc = EmailVerificationService(email_user, email_pass)
            action = await svc.poll_for_verification_action(
                company_name=company,
                platform_domain=domain,
                max_wait_seconds=45,
                poll_interval=7,
            )

        if not action.get("found"):
            log.append("No verification email arrived within 45s. Please verify your email and click Resume.")
            return "INTERVENTION"

        v_type = action.get("type")
        v_val = action.get("value") or ""
        log.append(f"Email verification found ({v_type}): from='{action.get('from')}' subject='{action.get('subject')}'")

        if v_type == "link" and v_val.startswith("http"):
            log.append(f"Opening activation link in browser: {v_val[:80]}...")
            try:
                verify_page = await page.context.new_page()
                await verify_page.goto(v_val, wait_until="domcontentloaded", timeout=25000)
                await _human_delay(2500, 4000)
                # Click any "Confirm" / "Verify" / "Continue" button on the activation landing page
                for btn_sel in [
                    'button:has-text("Verify")', 'button:has-text("Confirm")',
                    'button:has-text("Continue")', 'a:has-text("Continue")',
                    'a:has-text("Sign In")', 'button:has-text("Bestätigen")',
                ]:
                    b = await verify_page.query_selector(btn_sel)
                    if b and await b.is_visible():
                        await b.click()
                        await _human_delay(1500, 2500)
                        break
                await verify_page.close()
                log.append("Account activation link visited successfully! Refreshing portal page to continue...")
                await page.reload(wait_until="domcontentloaded", timeout=20000)
                await _human_delay(2000, 3500)
                return "CONTINUE"
            except Exception as e:
                log.append(f"Error visiting activation link ({e}) — trying direct navigation on main tab.")
                try:
                    await page.goto(v_val, wait_until="domcontentloaded", timeout=25000)
                    await _human_delay(2000, 3500)
                    return "CONTINUE"
                except Exception as e2:
                    log.append(f"Direct activation link navigation failed: {e2}")
                    return "INTERVENTION"

        if v_type == "otp" and v_val:
            log.append(f"Entering OTP verification code '{v_val}' into portal...")
            otp_selectors = [
                'input[aria-label*="passcode" i]', 'input[id*="passcode" i]', 'input[name*="passcode" i]',
                'input[name*="code" i]', 'input[id*="code" i]',
                'input[name*="otp" i]', 'input[id*="otp" i]',
                'input[name*="pin" i]', 'input[id*="pin" i]',
                'input[name*="token" i]', 'input[placeholder*="code" i]',
                'input[type="tel"]', 'input[type="number"]', 'input[type="text"]', 'input[type="password"]',
            ]
            filled_otp = False
            for sel in otp_selectors:
                inp = await page.query_selector(sel)
                if inp and await inp.is_visible():
                    await inp.fill(v_val)
                    log.append(f"Filled OTP code into '{sel}'.")
                    filled_otp = True
                    break

            if filled_otp:
                for sub_sel in [
                    'button[type="submit"]', 'button:has-text("Next")', 'button:has-text("Verify")',
                    'button:has-text("Submit")', 'button:has-text("Continue")',
                    'button:has-text("Confirm")', 'button:has-text("Bestätigen")',
                    'input[type="submit"]',
                ]:
                    btn = await page.query_selector(sub_sel)
                    if btn and await btn.is_visible():
                        await btn.click()
                        log.append(f"Submitted OTP code via '{sub_sel}'.")
                        await _human_delay(2000, 4000)
                        return "CONTINUE"
                return "CONTINUE"

        log.append("Could not automatically apply email verification — requesting user intervention.")
        return "INTERVENTION"

    # ── Apply button handler ──────────────────────────────────────────────────

    async def _click_apply_button(
        self,
        page,
        analysis: PageAnalysis,
        app_data: Dict[str, Any],
        log: List[str],
    ) -> str:
        """Click the Apply / Easy Apply button on a job description page, including SuccessFactors/Workday dropdown sub-menus."""

        async def _follow_apply_submenu_if_present() -> bool:
            """If clicking Apply opened a dropdown or sub-menu (e.g. SuccessFactors 'Apply Now' manual option or Workday 'Apply Manually'), click the sub-option."""
            sub_selectors = [
                'button.start[aria-label*="Start the apply process" i]',
                '#applyOption-top-manual',
                '#applyOption-bottom-manual',
                'a.applyOption[id*="manual" i]',
                'a[role="menuitem"][aria-label*="Apply Now" i]',
                '[data-automation-id="applyManually"]',
                'a:has-text("Apply Manually")',
                'button:has-text("Apply Manually")',
            ]
            for sel in sub_selectors:
                try:
                    sub = await page.query_selector(sel)
                    if sub and await sub.is_visible():
                        await sub.click(force=True)
                        log.append(f"Clicked apply sub-menu option: '{sel}'")
                        await _human_delay(1200, 2000)
                        # Wait for SSO / navigation to finish if it triggered a redirect
                        try:
                            await page.wait_for_load_state("domcontentloaded", timeout=15000)
                            await _human_delay(2000, 3500)
                        except Exception:
                            pass
                        # In SAP SuccessFactors RMK, clicking #applyOption-top-manual reveals a "Start" button
                        start_btn = await page.query_selector('button.start[aria-label*="Start the apply process" i], button.start:has-text("Start")')
                        if start_btn and await start_btn.is_visible():
                            await start_btn.click(force=True)
                            log.append("Clicked SuccessFactors 'Start' apply button after selecting manual option.")
                            await _human_delay(2000, 3500)
                        return True
                except Exception:
                    continue
            return False

        # First check if a sub-menu is already open from a previous click
        if await _follow_apply_submenu_if_present():
            return "CONTINUE"

        async def _click_or_follow_external_apply(btn, label_str: str):
            """If the apply button is a cross-domain <a target='_blank'> link (e.g. novartis.com -> myworkdayjobs.com), navigate on current tab; if same-domain (e.g. already on Workday), click in-page so SPA modals open properly."""
            from urllib.parse import urlparse
            href = (await btn.get_attribute("href") or "").strip()
            target_attr = (await btn.get_attribute("target") or "").strip().lower()
            url_before = page.url
            is_cross_domain = (
                href.startswith("http")
                and urlparse(href).netloc.lower() != urlparse(url_before).netloc.lower()
            )
            if href.startswith("http") and (target_attr == "_blank" or is_cross_domain):
                log.append(f"Following external apply link '{label_str}' -> {href}")
                await page.goto(href, wait_until="domcontentloaded", timeout=35000)
                if "myworkdayjobs.com" in page.url:
                    try:
                        await page.wait_for_load_state("networkidle", timeout=15000)
                    except Exception:
                        pass
                await _human_delay(2000, 3500)
                await self._dismiss_overlays(page, log)
                # If we landed on a Workday job description page with [data-automation-id="adventureButton"], click it in-page + follow sub-menu!
                wd_apply = await page.query_selector('[data-automation-id="adventureButton"]')
                if wd_apply and await wd_apply.is_visible():
                    await wd_apply.click(force=True)
                    log.append("Clicked Workday 'Apply' (adventureButton) after external redirect")
                    await _human_delay(1500, 2500)
                    await _follow_apply_submenu_if_present()
                return

            try:
                await btn.scroll_into_view_if_needed()
                await btn.click(force=True)
            except Exception:
                await page.evaluate("el => el.click()", btn)
            await _human_delay(1500, 2500)
            await _follow_apply_submenu_if_present()

        # Use analyst's identified button ID first
        apply_id = analysis.apply_button_id
        if apply_id:
            btn = await page.query_selector(f'[data-cr-id="{apply_id}"]')
            if btn and await btn.is_visible():
                txt = (await btn.inner_text() or "").strip()
                txt_low = txt.lower()
                # Guard against false-positive category tags or jobs.ch 'Optimise my CV / Tailor it to this job before you apply' upsell buttons!
                if not any(bad in txt_low for bad in ("optimise my cv", "optimize my cv", "tailor it to this job", "job alert")):
                    if any(k in txt_low for k in ("apply", "bewerben", "postuler", "candidat")) or not txt:
                        log.append(f"Clicking apply button [{apply_id}] '{txt}' (analyst identified)")
                        await _click_or_follow_external_apply(btn, txt or f"[{apply_id}]")
                        return "CONTINUE"

        # Fallback: broad selector search (includes Workday adventureButton, Novartis link_button, Swiss Re dialogApplyBtn, and <a> links)
        candidates = await page.query_selector_all(
            '[data-automation-id="adventureButton"], '
            'a.link_button:has-text("Apply"), a:has-text("Apply to Job"), '
            'a.dialogApplyBtn, a.apply, button.apply, '
            'button.jobs-apply-button, a.jobs-apply-button, '
            'button[aria-label*="apply" i], a[aria-label*="apply" i], '
            'button:has-text("Easy Apply"), button:has-text("Apply"), '
            'a:has-text("Apply now"), a:has-text("Apply for this job"), a:has-text("Apply"), '
            'a:has-text("Jetzt bewerben"), a:has-text("Postuler"), a[data-cy="apply-button"]'
        )
        for btn in candidates:
            if await btn.is_visible():
                aria = (await btn.get_attribute("aria-label") or "").lower()
                text = (await btn.inner_text()).strip()
                comb_low = (text + " " + aria).lower()
                if any(bad in comb_low for bad in ("optimise my cv", "optimize my cv", "tailor it to this job", "job alert")):
                    continue
                # Skip category pills that happen to have class="apply" but don't mention Apply in text/aria
                if text and not any(k in comb_low for k in ("apply", "bewerben", "postuler", "candidat", "easy")):
                    continue
                log.append(f"Apply candidate: aria='{aria}' text='{text}'")
                try:
                    await _click_or_follow_external_apply(btn, text)
                    log.append(f"Clicked apply button: '{text}'")
                    return "CONTINUE"
                except Exception as e:
                    log.append(f"Click failed: {e}")
                    continue

        log.append("No Apply button found — page may have expired or changed.")
        return "INTERVENTION"

    # ── Form step handler ─────────────────────────────────────────────────────

    async def _handle_form_step(
        self,
        page,
        analysis: PageAnalysis,
        app_data: Dict[str, Any],
        log: List[str],
    ) -> str:
        # Profile-answered questions first, deterministically and for free —
        # before the model is asked anything about this page.
        try:
            await answer_profile_questions(page, app_data, log)
        except Exception as e_pq:
            log.append(f"Profile question pass note: {e_pq}")

        # 0. Guard: if PageAnalyst classified a Workday intermediate Sign-In / Create-Account screen as FORM_STEP, route to _handle_auth!
        if "myworkdayjobs.com" in (page.url or "").lower():
            if await page.locator('input[data-automation-id="password"]:visible, [data-automation-id="signInSubmitButton"]:visible, [data-automation-id="createAccountSubmitButton"]:visible, [data-automation-id="signInLink"]:visible').count() > 0:
                log.append("Detected Workday auth controls inside form_step — routing to _handle_auth.")
                return await self._handle_auth(page, analysis, app_data, log)
            if len(analysis.fields or []) <= 9 and await page.locator('[data-automation-id="click_filter"]:visible').count() > 0:
                log.append("Detected Workday intermediate click_filter auth gate inside form_step — routing to _handle_auth.")
                return await self._handle_auth(page, analysis, app_data, log)

        # 1. If the form has collapsed accordion sections (e.g. SAP SuccessFactors "Expand all sections"),
        # expand them once so all hidden fields and file-upload triggers become visible!
        if not getattr(self, "_expanded_accordions", False):
            for exp_sel in [
                'a:has-text("Expand all sections")',
                'button:has-text("Expand all sections")',
                '[id$="_expandAllSections"]',
                'a:has-text("Alle Abschnitte erweitern")',
            ]:
                try:
                    eb = await page.query_selector(exp_sel)
                    if eb and await eb.is_visible():
                        await eb.click(force=True)
                        self._expanded_accordions = True
                        log.append(f"Expanded all form accordion sections via '{exp_sel}'")
                        await _human_delay(1800, 2800)
                        break
                except Exception:
                    continue

        # 2. If there is a SAP SuccessFactors attachment trigger (`span[id$="_attachIcon"].addAttachments`) and we haven't uploaded yet,
        # first remove any stale pre-attached CV from a previous application on this portal, then upload the freshly tailored CV!
        cv_path = app_data.get("cv_path", "")
        if cv_path and not getattr(self, "_uploaded_cv_once", False):
            import os as _os
            abs_cv = _os.path.abspath(cv_path) if not _os.path.isabs(cv_path) else cv_path
            if _os.path.exists(abs_cv):
                try:
                    # On Workday, if a returning candidate profile already has an older resume attached, delete it first so the freshly tailored CV replaces it
                    if "myworkdayjobs.com" in (page.url or "").lower():
                        old_del_btns = await page.query_selector_all('[data-automation-id="file-upload-item-delete-button"], button[aria-label*="Delete" i][data-automation-id*="delete" i]')
                        for d_btn in old_del_btns:
                            if await d_btn.is_visible():
                                await d_btn.click(force=True)
                                log.append("Portal Sync: removed older pre-saved resume from Workday profile before uploading latest Tailored CV.")
                                await _human_delay(800, 1400)
                    att_icons = await page.query_selector_all('span[id$="_attachIcon"], .addAttachments')
                    if att_icons:
                        first_att = att_icons[0]
                        if await first_att.is_visible():
                            await first_att.click(force=True)
                            await _human_delay(1200, 2200)
                            f_inp = await page.query_selector('input[type="file"]')
                            if f_inp:
                                await f_inp.set_input_files(abs_cv)
                                self._uploaded_cv_once = True
                                log.append(f"Uploaded tailored CV via SuccessFactors attachment widget: {_os.path.basename(abs_cv)}")
                                await _human_delay(3000, 4500)
                                for up_btn_sel in ['button:has-text("Upload")', 'input[value="Upload" i]', 'button[id*="upload" i]']:
                                    ub = await page.query_selector(up_btn_sel)
                                    if ub and await ub.is_visible():
                                        await ub.click(force=True)
                                        await _human_delay(1500, 2500)
                                        break
                    else:
                        # Direct <input type="file"> on Workday / Greenhouse / Lever / SmartRecruiters
                        direct_f_inp = await page.query_selector('[data-automation-id="file-upload-input-ref"], input[type="file"]')
                        if direct_f_inp:
                            await direct_f_inp.set_input_files(abs_cv)
                            self._uploaded_cv_once = True
                            log.append(f"Uploaded tailored CV via direct file input: {_os.path.basename(abs_cv)}")
                            await _human_delay(2500, 4000)
                except Exception as e:
                    log.append(f"Direct attachment trigger warning: {e}")

        # Always extract fresh DOM fields right before FormFiller runs so data-cr-id attributes match current live DOM
        analysis.fields = await self.extract_dom_fields(page)
        log.append(f"Extracted {len(analysis.fields)} live interactive fields for FormFiller.")

        # 3. Deterministic SAP SuccessFactors / Workday Job-Specific Question Handler:
        # Ensure bottom required questions (Workday Personal Info, Gender, Work Permit, Salary Expectation, Notice Period) are populated!
        try:
            # 0. Workday Personal Information deterministic helpers ('How Did You Hear About Us?', 'Previously Worked?', 'Phone Device Type')
            if "myworkdayjobs.com" in page.url:
                # a) Workday radio questions — each group answered from the profile, or left alone.
                await answer_radio_groups(page, app_data, log)

                # b) Workday 'Select One' listbox buttons (e.g. 'Canton', 'Phone Device Type', 'How Did You Hear About Us?')
                try:
                    listbox_btns = await page.query_selector_all('button[aria-haspopup="listbox"]')
                    for pb in listbox_btns:
                        if not await pb.is_visible():
                            continue
                        pb_txt = (await pb.inner_text() or "").strip().lower()
                        if "select one" not in pb_txt:
                            continue
                        q_lbl = await page.evaluate(
                            """(el) => {
                                const box = el.closest('[data-automation-id*="formField"]') || el.parentElement?.parentElement?.parentElement;
                                return (box?.querySelector('label, legend')?.innerText || box?.innerText || '').toLowerCase();
                            }""",
                            pb,
                        )
                        lb_targets = targets_for_question(q_lbl, app_data)
                        if not lb_targets:
                            continue  # not a question the profile answers — leave it for the form step / the user
                        await page.evaluate("el => el.scrollIntoView({block: 'center'})", pb)
                        await pb.click(force=True)
                        await _human_delay(600, 1000)
                        picked_lb = await pick_from_visible_listbox(page, lb_targets)
                        if picked_lb:
                            log.append(f"Auto-selected Workday listbox '{q_lbl[:40]}': '{picked_lb}' (from profile)")
                            await _human_delay(500, 900)
                        else:
                            await page.keyboard.press("Escape")
                except Exception as e_lb:
                    log.append(f"Workday listbox helper note: {e_lb}")

                # c) Workday selectinputs ('How Did You Hear About Us?', 'Canton' / 'CountrySubdivision', 'Country Phone Code')
                try:
                    all_sel_inps = await page.query_selector_all('input[data-uxi-widget-type="selectinput"]')
                    for src_inp in all_sel_inps:
                        if not await src_inp.is_visible():
                            continue
                        field_info = await page.evaluate(
                            """(el) => {
                                const fieldBox = el.closest('[data-automation-id*="formField"]') || el.parentElement?.parentElement?.parentElement?.parentElement?.parentElement;
                                const multiBox = el.closest('[data-uxi-widget-type="multiselect"]') || fieldBox;
                                const lbl = fieldBox ? (fieldBox.querySelector('label')?.innerText || fieldBox.getAttribute('data-automation-id') || '') : '';
                                const pills = multiBox ? multiBox.querySelectorAll('[data-automation-id="selectedItem"]').length : 0;
                                return { label: lbl.toLowerCase(), pills };
                            }""",
                            src_inp,
                        )
                        if field_info["pills"] > 0:
                            continue
                        lbl_low = field_info["label"]
                        si_targets = targets_for_question(lbl_low, app_data)
                        if not si_targets:
                            continue
                        await page.evaluate("el => el.scrollIntoView({block: 'center'})", src_inp)
                        await src_inp.click(force=True)
                        await _human_delay(400, 700)
                        await src_inp.fill(str(si_targets[0]))
                        await page.keyboard.press("Enter")
                        await _human_delay(900, 1400)
                        prompt_loc = page.locator('[data-automation-id="activeListContainer"] [data-automation-id="promptOption"]:visible, [role="listbox"] [data-automation-id="promptOption"]:visible, [data-automation-id="menuItem"]:visible')
                        picked_txt = await _pick_from_locator(prompt_loc, si_targets)
                        if picked_txt:
                            log.append(f"Auto-selected Workday selectinput ({lbl_low[:25]}): '{picked_txt}' (from profile)")
                            await _human_delay(700, 1100)
                        await page.keyboard.press("Escape")
                        await _human_delay(300, 500)
                except Exception as e_src:
                    log.append(f"Workday source selectinput note: {e_src}")

                # d) Workday Date Spinbuttons (MM / DD / YYYY — only fill if not already populated, so we NEVER yank scroll position back to top!)
                try:
                    month_inps = await page.query_selector_all('[data-automation-id="dateSectionMonth-input"]')
                    for m_inp in month_inps:
                        curr_m = (await m_inp.get_attribute("value") or await m_inp.input_value() or "").strip().lower()
                        if curr_m and curr_m not in ("mm", "0", "00"):
                            continue
                        date_meta = await page.evaluate(
                            """(el) => {
                                const box = el.closest('[data-automation-id*="formField"]') || el.parentElement?.parentElement?.parentElement?.parentElement;
                                const lbl = box ? (box.querySelector('label')?.innerText || box.getAttribute('data-automation-id') || '') : '';
                                return lbl.toLowerCase();
                            }""",
                            m_inp,
                        )
                        is_dob = any(k in date_meta for k in ("birth", "dob", "geburt"))
                        parts = _parse_date_parts(app_data.get("dob") if is_dob else app_data.get("earliest_start_date"))
                        if not parts:
                            continue  # the profile does not hold this date — never invent one
                        mm, dd, yyyy = parts
                        wrapper = await m_inp.evaluate_handle("el => el.closest('[data-automation-id*=\"dateInputWrapper\"], [data-automation-id*=\"formField\"]') || el.parentElement.parentElement")
                        d_inp = await wrapper.query_selector('[data-automation-id="dateSectionDay-input"]')
                        y_inp = await wrapper.query_selector('[data-automation-id="dateSectionYear-input"]')
                        for seg_el, seg_val in [(m_inp, mm), (d_inp, dd), (y_inp, yyyy)]:
                            if seg_el:
                                await page.evaluate(
                                    """(el) => {
                                        el.scrollIntoView({block: 'center'});
                                        el.focus();
                                        if (el.select) el.select();
                                    }""",
                                    seg_el,
                                )
                                await _human_delay(120, 220)
                                await page.keyboard.type(seg_val, delay=45)
                                await _human_delay(120, 220)
                        await page.evaluate("el => el.blur()", y_inp or m_inp)
                        log.append(f"Auto-filled Workday date widget ({'DOB' if is_dob else 'Start Date'}): {mm}/{dd}/{yyyy}")
                except Exception as e_dt:
                    log.append(f"Workday date helper note: {e_dt}")

                # e) Scroll down on tall Workday steps (e.g. Application Questions) to fill bottom 'Select One' listboxes & required acknowledgement checkboxes
                try:
                    await page.evaluate("window.scrollBy(0, 750)")
                    await _human_delay(400, 700)
                    bottom_lbs = await page.query_selector_all('button[aria-haspopup="listbox"]')
                    for pb in bottom_lbs:
                        if not await pb.is_visible():
                            continue
                        pb_txt = (await pb.inner_text() or "").strip().lower()
                        if "select one" not in pb_txt:
                            continue
                        q_lbl = await page.evaluate(
                            """(el) => {
                                const box = el.closest('[data-automation-id*="formField"]') || el.parentElement?.parentElement?.parentElement;
                                return (box?.querySelector('label, legend')?.innerText || box?.innerText || '').toLowerCase();
                            }""",
                            pb,
                        )
                        blb_targets = targets_for_question(q_lbl, app_data)
                        if not blb_targets:
                            continue
                        await page.evaluate("el => el.scrollIntoView({block: 'center'})", pb)
                        await pb.click(force=True)
                        await _human_delay(600, 900)
                        picked_blb = await pick_from_visible_listbox(page, blb_targets)
                        if picked_blb:
                            log.append(f"Auto-selected bottom Workday listbox button: '{picked_blb}'")
                            await _human_delay(500, 800)
                        else:
                            await page.keyboard.press("Escape")

                    # Check only actual acknowledgement/consent/terms checkboxes on Workday (NEVER check multi-select source checkboxes like 'How did you hear about us'!)
                    chk_count = await page.evaluate(
                        """() => {
                            let c = 0;
                            for (const cb of document.querySelectorAll('input[type="checkbox"]')) {
                                if (cb.offsetParent !== null && !cb.checked) {
                                    const box = cb.closest('[data-automation-id*="formField"], fieldset') || cb.parentElement?.parentElement?.parentElement;
                                    const txt = ((document.querySelector(`label[for="${cb.id}"]`)?.innerText || '') + ' ' + (box?.innerText || '')).toLowerCase();
                                    if (/acknowledge|confirm|consent|privacy|terms|agree|certify|understand|read and|accurate|true and complete/i.test(txt)) {
                                        cb.click();
                                        c++;
                                    }
                                }
                            }
                            return c;
                        }"""
                    )
                    if chk_count:
                        log.append(f"Auto-checked {chk_count} Workday acknowledgement checkbox(es).")
                        await _human_delay(400, 700)
                except Exception as e_bot:
                    log.append(f"Workday bottom section helper note: {e_bot}")

            # Softfactors / Refline / Swiss Academic ATS (`softfactors.com`, `refline.ch`):
            # Handle radio/select Salutation (`Mr.` / `Herr`) and autocomplete Nationalities (`India`)
            if "softfactors.com" in (page.url or "").lower() or "refline.ch" in (page.url or "").lower():
                try:
                    sf_sal = await page.evaluate(
                        """(prefSal) => {
                            const targets = (prefSal || 'mr').toLowerCase().startsWith('ms')
                                ? ['ms.', 'ms', 'mrs.', 'frau']
                                : ['mr.', 'mr', 'herr'];
                            for (const r of document.querySelectorAll('input[type="radio"]')) {
                                const lbl = document.querySelector(`label[for="${r.id}"]`) || r.closest('label') || r.parentElement;
                                const txt = (lbl?.innerText || r.value || '').trim().toLowerCase();
                                if (targets.includes(txt)) {
                                    (lbl || r).click();
                                    return txt;
                                }
                            }
                            for (const s of document.querySelectorAll('select')) {
                                for (const opt of Array.from(s.options)) {
                                    const txt = (opt.text || '').trim().toLowerCase();
                                    if (targets.includes(txt)) {
                                        s.value = opt.value;
                                        s.dispatchEvent(new Event('change', {bubbles: true}));
                                        return opt.text;
                                    }
                                }
                            }
                            return null;
                        }""",
                        app_data.get("salutation") or "",
                    ) if app_data.get("salutation") else None
                    if sf_sal:
                        log.append(f"Auto-selected Softfactors/Refline Salutation: '{sf_sal}'")
                        await _human_delay(300, 600)
                except Exception:
                    pass

            # Gender combobox (e.g. input[aria-label*="gender" i])
            g_inp = await page.query_selector('input[aria-label*="gender" i]')
            if g_inp and await g_inp.is_visible():
                g_val = (await g_inp.get_attribute("value") or "").strip()
                if not g_val or "select" in g_val.lower():
                    await g_inp.scroll_into_view_if_needed()
                    await g_inp.click()
                    await _human_delay(600, 1000)
                    g_targets = targets_for_question("gender", app_data)
                    clicked_g = None
                    if g_targets:
                        clicked_g = await _pick_from_locator(
                            page.locator('li.sf-list-item:visible, li.globalMenuItem:visible, .fd-list__item:visible, [role="option"]:visible'),
                            g_targets,
                        )
                    if not clicked_g:
                        await page.keyboard.press("Escape")
                    if clicked_g:
                        log.append(f"Auto-selected Gender combobox: '{clicked_g}'")
                        await _human_delay(500, 900)

            # Radio questions (work permit, sponsorship, ...) — answered from the profile only.
            # Blank work-history titles and dates are NOT filled here: an invented
            # title or start date on an employer's form is a false claim (§0.9).
            # The LLM form step sees the profile and can fill them truthfully.
            await answer_radio_groups(page, app_data, log)

            # 3. Universal SAP SuccessFactors comboboxes (Salutation, Country, Language, Gender, Degree, Major, German proficiency, Location preference, Source)
            async def _fill_all_sf_comboboxes():
                all_sf_cbs = await page.query_selector_all("input.rcmpaginatedselectinput")
                for cb in all_sf_cbs:
                    if not await cb.is_visible():
                        continue
                    v = (await cb.get_attribute("value") or await cb.input_value() or "").strip()
                    lbl_meta = await page.evaluate(
                        """(el) => {
                            const aria = el.getAttribute('aria-label') || el.getAttribute('title') || el.name || '';
                            const lbl = (el.id && document.querySelector(`label[for="${el.id}"]`)?.innerText) || '';
                            return (aria + ' ' + lbl).toLowerCase();
                        }""",
                        cb,
                    )
                    sf_targets = targets_for_question(lbl_meta, app_data)
                    if not sf_targets:
                        continue  # not answerable from the profile — the LLM form step sees the whole profile
                    label_name = lbl_meta.strip()[:40]
                    filter_txt = str(sf_targets[0])
                    if v and "select" not in v.lower() and v.lower() != "no selection":
                        if choose_option(sf_targets, [v]) is not None:
                            continue
                        log.append(f"Portal Sync: pre-filled {label_name} ('{v}') differs from the profile ({filter_txt}).")
                    try:
                        await page.evaluate("el => el.scrollIntoView({block: 'center'})", cb)
                        await cb.click(force=True)
                        await _human_delay(500, 800)
                        sf_opts = page.locator("li.sf-list-item:visible, li.globalMenuItem:visible, [role='option']:visible")
                        # 1) Read the list as it opens. Short lists (levels, yes/no,
                        #    referral sources) are complete here, and their wording
                        #    ("Fluent", "Social Media") is reached through aliases —
                        #    typing the profile's word ("professional") as a filter
                        #    hid every option and left the field empty.
                        picked_txt = await _pick_from_locator(sf_opts, sf_targets)
                        # 2) Long paginated lists (countries) only show page one:
                        #    filter by typing, then choose again.
                        if not picked_txt and filter_txt:
                            await cb.fill("")
                            await cb.type(filter_txt, delay=40)
                            await _human_delay(700, 1100)
                            picked_txt = await _pick_from_locator(sf_opts, sf_targets)
                        if picked_txt:
                            log.append(f"Auto-selected {label_name} combobox: '{picked_txt}' (from profile)")
                            await _human_delay(400, 750)
                        else:
                            await page.keyboard.press("Escape")
                            log.append(f"No {label_name} option matches the profile ({filter_txt}) — left for review.")
                    except Exception:
                        continue

            await _fill_all_sf_comboboxes()

            # 4. Universal Data Privacy / Terms Consent Modal Handler (SAP SuccessFactors DPCS dialog triggers only — never click external footer PDF links!)
            async def _accept_form_data_privacy():
                if getattr(self, "_accepted_form_privacy", False):
                    return
                for terms_sel in [
                    'a#dataPrivacyId', 'a[onclick*="dpcs" i]', 'a[onclick*="DataPrivacy" i]',
                    'a:has-text("Read and acknowledge")', 'a:has-text("Read and accept")',
                    'a:has-text("open the data privacy agreement")',
                ]:
                    try:
                        el = await page.query_selector(terms_sel)
                        if el and await el.is_visible():
                            await page.evaluate("e => e.scrollIntoView({block: 'center'})", el)
                            await el.click(force=True)
                            log.append(f"Opened form Data Privacy modal via '{terms_sel}'")
                            await _human_delay(1500, 2500)
                            for modal_btn_sel in [
                                'button[id^="dlgButton_"]:has-text("Acknowledge")',
                                'button[id^="dlgButton_"]:has-text("Consent")',
                                'button[id^="dlgButton_"]:has-text("Accept")',
                                'button:has-text("Acknowledge/Consent")',
                                'button:has-text("Acknowledge")',
                                'button.globalPrimaryButton[id^="dlgButton_"]',
                                'button#dlgButton_accept', 'button[id*="accept" i]', 'input[id*="accept" i]',
                                '.modal-dialog button:has-text("Accept")', '.ui-dialog-buttonset button:first-child',
                                'button:has-text("Accept")', 'button:has-text("I Accept")', 'button:has-text("Agree")',
                            ]:
                                mb = await page.query_selector(modal_btn_sel)
                                if mb and await mb.is_visible():
                                    await mb.click(force=True)
                                    self._accepted_form_privacy = True
                                    log.append(f"Accepted form Data Privacy statement via '{modal_btn_sel}'")
                                    await _human_delay(1000, 1800)
                                    return
                    except Exception:
                        continue

            await _accept_form_data_privacy()

            # Salary Expectation & Notice Period textareas (follow user's Standard Portal Questionnaire Defaults: leave optional salary blank!)
            p_defs = app_data.get("portal_defaults") or {}
            notice_txt = p_defs.get("notice_period_text") or app_data.get("notice_period") or "2 months (can be mutually decided)"
            sal_stmt = p_defs.get("salary_statement") or app_data.get("salary_statement") or "Aligned to market as per the role"
            sal_range = p_defs.get("salary_range_chf") or app_data.get("salary_range_chf") or "200,000 - 250,000"
            for ta_sel, default_txt, label_name, only_if_req in [
                ('textarea[aria-label*="notice period" i], textarea[aria-label*="availability" i], input[aria-label*="notice period" i]', notice_txt, "Notice Period", False),
                ('textarea[aria-label*="salary" i], input[aria-label*="salary" i]', sal_stmt, "Salary Expectation", True),
            ]:
                ta = await page.query_selector(ta_sel)
                if ta and await ta.is_visible():
                    curr_v = (await ta.input_value() or "").strip()
                    if not curr_v:
                        is_req = await page.evaluate(
                            """(el) => {
                                if (el.required || el.getAttribute('aria-required') === 'true') return true;
                                const box = el.closest('[data-automation-id*="formField"], .form-group, .rcmFormSection') || el.parentElement?.parentElement;
                                const lblTxt = (box?.querySelector('label')?.innerText || el.getAttribute('aria-label') || '');
                                return lblTxt.includes('*');
                            }""",
                            ta,
                        )
                        if only_if_req and not is_req:
                            continue
                        val_to_fill = default_txt
                        if label_name == "Salary Expectation":
                            lbl_hint = await page.evaluate(
                                """(el) => {
                                    const box = el.closest('[data-automation-id*="formField"], .form-group') || el.parentElement?.parentElement;
                                    return ((box?.innerText || '') + ' ' + (el.getAttribute('aria-label') || '') + ' ' + (el.placeholder || '')).toLowerCase();
                                }""",
                                ta,
                            )
                            if any(k in lbl_hint for k in ("000", "range", "number", "amount", "chf", "eur", "usd")):
                                val_to_fill = f"{sal_stmt} (CHF {sal_range})"
                        await ta.scroll_into_view_if_needed()
                        await ta.click()
                        await ta.fill(val_to_fill)
                        await page.evaluate("el => { el.dispatchEvent(new Event('change', {bubbles:true})); el.dispatchEvent(new Event('blur', {bubbles:true})); }", ta)
                        log.append(f"Auto-filled {label_name}: '{val_to_fill}'")
                        await _human_delay(400, 800)
        except Exception as e:
            log.append(f"Job-specific question helper note: {e}")

        # Re-extract live DOM fields so FormFiller sees what is already filled and fills any remaining profile-backed fields!
        analysis.fields = await self.extract_dom_fields(page)

        sf_submit_btn = await page.query_selector('span[id$="_submitBtn"], span.rcmSaveButton:has-text("Apply")')
        if sf_submit_btn and await sf_submit_btn.is_visible():
            # Run AI FormFiller first (with skip_navigation=True) so ALL profile-backed fields & screening questions are filled before clicking Apply!
            sf_fill_res = await self._filler.fill_step(page, analysis, app_data, log, skip_navigation=True)
            if sf_fill_res.get("llm_refused"):
                log.append(f"LLM refusal during form survey: {sf_fill_res.get('error')}")
                self._llm_refused = True
                return "INTERVENTION"
            await _human_delay(800, 1400)
            # Re-verify SF comboboxes (in case FormFiller touched one) and Data Privacy consent right before clicking Apply!
            try:
                await _fill_all_sf_comboboxes()
                await _accept_form_data_privacy()
            except Exception:
                pass

            sf_submit_btn = await page.query_selector('span[id$="_submitBtn"], span.rcmSaveButton:has-text("Apply")')
            if sf_submit_btn and await sf_submit_btn.is_visible():
                log.append("SAP SuccessFactors application form filled — clicking 'Apply' (span[id$='_submitBtn'])!")
            await sf_submit_btn.scroll_into_view_if_needed()
            await page.evaluate(
                """(el) => {
                    const inner = el.querySelector('button, a, input') || el;
                    inner.click();
                }""",
                sf_submit_btn,
            )
            await _human_delay(4500, 6500)
            if await self._check_success(page):
                return "SUCCESS"
            # Check if a confirmation text or modal appeared on the page
            try:
                # One phrase table (is_submission_confirmed), read by _check_success
                # above — this block used to carry its own, drifted copy.
                # Log any remaining validation error on the page so we know why Apply didn't submit
                errs = await page.evaluate(
                    """() => {
                        const out = new Set();
                        for (const el of document.querySelectorAll('.error, .errorMessage, [role="alert"], .rcmError, [class*="error" i]')) {
                            if (el.offsetParent !== null) {
                                const t = (el.innerText || '').trim();
                                if (t && t.length > 2 && t.length < 200) out.add(t);
                            }
                        }
                        return Array.from(out).slice(0, 5);
                    }"""
                )
                if errs:
                    log.append(f"Post-Apply validation message(s): {' | '.join(errs)}")
            except Exception:
                pass
            return "CONTINUE"

        url_before_fill = page.url
        result = await self._filler.fill_step(page, analysis, app_data, log)
        if result.get("llm_refused"):
            log.append(f"LLM refusal during form survey: {result.get('error')}")
            self._llm_refused = True
            return "INTERVENTION"

        # Log any portal form validation errors after filling/clicking
        try:
            err_texts = await page.evaluate(
                """() => {
                    const selectors = [
                        '.error', '.errorMessage', '.field-validation-error', '.invalid-feedback',
                        '[role="alert"]', '[aria-live="assertive"]', '.fbclc_error', '.rcmError',
                        '[id*="error" i]', '[class*="error" i]'
                    ];
                    const found = new Set();
                    for (const sel of selectors) {
                        for (const el of document.querySelectorAll(sel)) {
                            if (el.offsetParent !== null) {
                                const t = (el.innerText || '').trim();
                                if (t && t.length > 2 && t.length < 300) found.add(t);
                            }
                        }
                    }
                    return Array.from(found).slice(0, 5);
                }"""
            )
            if err_texts:
                log.append(f"Form validation message(s): {' | '.join(err_texts)}")
        except Exception:
            pass
        try:
            fails = getattr(self, "_net_failures", [])
            new = fails[getattr(self, "_net_failures_logged", 0):]
            if new:
                await _human_delay(300, 600)
                new = fails[self._net_failures_logged:]
                self._net_failures_logged = len(fails)
                log.append("Portal rejected request(s): " + " | ".join(new[:4]))
        except Exception:
            pass

        if result.get("navigated"):
            await _human_delay(2000, 3500)
            # Check for immediate success
            if await self._check_success(page):
                return "SUCCESS"
            return "CONTINUE"

        # Navigation button was not found — try fallback selectors
        log.append("FormFiller did not navigate — trying fallback navigation.")
        for sel in [
            '[data-automation-id="bottom-navigation-next-button"]:has-text("Submit")',
            'span[id$="_submitBtn"]',
            'span.rcmSaveButton:has-text("Apply")',
            'button:has-text("Submit application")',
            'button:has-text("Submit")',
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
            'button:has-text("Review")',
            '[data-automation-id="bottom-navigation-next-button"]',
            'button:has-text("Next")',
            'button:has-text("Continue")',
            'button:has-text("Weiter")',
            'button:has-text("Suivant")',
            'button[type="submit"]',
            'input[type="submit"]',
        ]:
            btn = await page.query_selector(sel)
            if btn and await btn.is_visible():
                # Never the site's own search or navigation: on Bertschi the
                # generic 'button[type=submit]' was the header search, and the
                # agent left the application for a search results page.
                try:
                    if await btn.evaluate(_IS_SITE_CHROME_JS):
                        continue
                except Exception:
                    pass
                disabled = await btn.get_attribute("disabled")
                if disabled is not None:
                    log.append(f"Next/Submit button disabled — may have unfilled required fields.")
                    return "INTERVENTION"
                btn_label_low = ((await btn.inner_text() or "") + " " + sel).lower()
                is_submit_click = "submit" in btn_label_low or "_submitbtn" in btn_label_low
                log.append(f"Fallback nav: clicking '{sel}'")
                try:
                    await btn.click(force=True)
                except Exception:
                    await page.evaluate("el => el.click()", btn)
                await _human_delay(3500 if is_submit_click else 1500, 5000 if is_submit_click else 2500)
                if await self._check_success(page):
                    return "SUCCESS"
                # If we clicked 'Submit' on a Workday '/apply' wizard URL and it redirected out of '/apply', submission succeeded!
                if is_submit_click and "/apply" in url_before_fill.lower() and "/apply" not in page.url.lower():
                    log.append("Workday '/apply' wizard redirected after clicking Submit — application submitted!")
                    return "SUCCESS"
                return "CONTINUE"

        # Nothing worked
        log.append("Could not advance form — no enabled navigation button found.")
        return "INTERVENTION"

    # ── Helpers ───────────────────────────────────────────────────────────────

    async def _handle_linkedin_safety_redirect(self, page, original_url: str, log: List[str]):
        """
        LinkedIn intercepts external links with a safety/warning page at:
          linkedin.com/safety/go/?_l=...
        This page has a 'Continue' or 'Proceed' button that must be clicked
        to reach the actual destination. If we're on this page, click through.
        """
        current_url = page.url
        if "linkedin.com/safety" not in current_url and "safety/go" not in current_url:
            return  # Not a safety page, nothing to do

        log.append(f"LinkedIn safety redirect detected: {current_url}")

        # Try clicking the continue button
        for sel in [
            'a:has-text("Continue")',
            'a:has-text("Proceed")',
            'button:has-text("Continue")',
            'a[href*="safety"]',
            '.main-content a',
            'a[class*="proceed"]',
            'a[class*="continue"]',
        ]:
            try:
                el = await page.query_selector(sel)
                if el and await el.is_visible():
                    href = await el.get_attribute("href") or ""
                    text = (await el.inner_text()).strip()
                    log.append(f"Safety page: clicking '{text}' ({sel}) → {href[:80]}")
                    await el.click()
                    await _human_delay(1500, 2500)
                    try:
                        await page.wait_for_load_state("domcontentloaded", timeout=10000)
                    except Exception:
                        pass
                    log.append(f"After safety bypass: {page.url}")
                    return
            except Exception:
                continue

        log.append("Safety page: no 'Continue' button found — page may require manual action.")

    async def _dismiss_overlays(self, page, log: List[str]) -> bool:
        dismissed = False
        is_workday = "myworkdayjobs.com" in (page.url or "").lower()
        for sel in _OVERLAY_SELECTORS:
            # On Workday, button[aria-label="Close"] is the 'X' close button of the Application / Sign-In modal itself — NEVER click it!
            if is_workday and any(k in sel.lower() for k in ("close", "dismiss")):
                continue
            try:
                el = await page.query_selector(sel)
                if el and await el.is_visible():
                    await el.click(timeout=2000)
                    log.append(f"Dismissed overlay: {sel}")
                    dismissed = True
                    await asyncio.sleep(0.5)
            except Exception:
                pass
        return dismissed

    async def _check_success(self, page) -> bool:
        """DOM + body text success check — zero LLM cost."""
        for sel in _SUCCESS_SELECTORS:
            try:
                el = await page.query_selector(sel)
                if el and await el.is_visible():
                    return True
            except Exception:
                pass
        try:
            # SuccessFactors puts the verdict in the title ("Career Opportunities:
            # Successfully Applied to ...") on a page whose body says little.
            title_low = ((await page.title()) or "").lower()
            if "successfully applied" in title_low or "application submitted" in title_low:
                return True
        except Exception:
            pass
        try:
            # The whole body: a confirmation toast is often the LAST element in
            # the DOM, laid over the still-visible form (Stämpfli CVdropper).
            body_low = (await page.inner_text("body"))[:30000].lower()
            if is_submission_confirmed(body_low):
                return True
        except Exception:
            pass
        return False
