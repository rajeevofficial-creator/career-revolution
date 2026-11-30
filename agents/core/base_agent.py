"""
BaseAgent — shared foundation for all Career Revolution agents.

Every specialist agent (PageAnalyst, FormFiller, JobSearchAgent, etc.)
inherits from this class and gets:
  - A configured LLMBridge (provider-agnostic)
  - A structured logger
  - A lightweight cost/call counter for the session
  - Helper: dom_context_from_page(page) — free DOM extraction, no LLM call

Design goal: keep this class thin. Domain logic belongs in subclasses.
"""

import asyncio
import json
import logging
from typing import Any, Dict, List, Optional

from agents.core.llm_bridge import LLMBridge, LLMTier, build_bridge_from_settings


# ─────────────────────────────────────────────────────────────────────────────
# JS: extract ALL interactive elements with semantic labels (free, no LLM)
# ─────────────────────────────────────────────────────────────────────────────

_DOM_EXTRACT_JS = """
() => {
    const sel = [
        'input:not([type="hidden"]):not([type="submit"]):not([type="button"])',
        'input[type="file"]',
        'select',
        'textarea',
        '[role="combobox"]',
        '[role="radio"]',
        '[role="checkbox"]',
        '[contenteditable="true"]',
        'button:not([data-cr-nav])',
        'a[role="button"]',
        'a[href*="apply" i]',
        'a[id*="apply" i]',
        'span.rcmSaveButton',
        'span[id$="_submitBtn"]',
        'span[id$="_attachIcon"]',
        '.addAttachments',
        'input[type="submit"]',
        'input[type="button"]',
    ].join(', ');

    const getLabel = (el) => {
        // 1. Explicit label[for]
        if (el.id) {
            const lbl = document.querySelector('label[for="' + el.id + '"]');
            if (lbl) return lbl.textContent.trim();
        }
        // 2. aria-label
        const aria = el.getAttribute('aria-label');
        if (aria) return aria.trim();
        // 3. aria-labelledby
        const lblId = el.getAttribute('aria-labelledby');
        if (lblId) {
            const lblEl = document.getElementById(lblId);
            if (lblEl) return lblEl.textContent.trim();
        }
        // 4. Nearest ancestor label or Workday/ATS formField container label
        let p = el.parentElement;
        for (let i = 0; i < 4 && p; i++, p = p.parentElement) {
            if (p.tagName === 'LABEL') return p.textContent.replace(el.textContent, '').trim();
        }
        const ff = el.closest('[data-automation-id^="formField"], .form-group, .rcmFormSection');
        if (ff) {
            const ffLbl = ff.querySelector('label');
            if (ffLbl) return ffLbl.textContent.trim();
        }
        // 5. A label sitting right after a (styled) checkbox/radio: <input class="hidden"><label>..</label>
        const sib = el.nextElementSibling;
        if (sib && sib.tagName === 'LABEL' && !sib.getAttribute('for')) return sib.textContent.replace(/\\s+/g, ' ').trim();
        // 6. The question in a preceding row/block (umantis/prospective: the label is
        //    in the previous <tr>; many forms put it in a sibling block above).
        const q = precedingQuestion(el);
        if (q) return q;
        // 7. Placeholder / name
        return el.placeholder || el.name || '';
    };

    const precedingQuestion = (el) => {
        let node = el;
        for (let depth = 0; depth < 7 && node && node !== document.body; depth++, node = node.parentElement) {
            let sib = node.previousElementSibling;
            for (let k = 0; k < 2 && sib; k++, sib = sib.previousElementSibling) {
                if (sib.querySelector('input:not([type="hidden"]), select, textarea')) return '';
                const l = sib.matches('label, legend, h3, h4, h5, h6, .titlelabel') ? sib
                        : sib.querySelector('label, legend, .titlelabel, h3, h4, h5, h6');
                const t = l ? (l.textContent || '').replace(/\\s+/g, ' ').trim() : '';
                if (t) return t.slice(0, 240);
            }
        }
        return '';
    };

    // A native select/checkbox/radio hidden behind a styled widget (Semantic UI
    // '.ui.dropdown' / '.ui.checkbox', custom-control...) is still the field the
    // form validates. It is kept when its widget is visible.
    const visibleProxy = (el) => {
        if (!(el.tagName === 'SELECT' || (el.tagName === 'INPUT' && (el.type === 'checkbox' || el.type === 'radio')))) return null;
        const w = el.closest('.ui.dropdown, .ui.checkbox, .ui.radio, .custom-control, .custom-select, .checkbox, .radio') || el.parentElement;
        if (!w) return null;
        const r = w.getBoundingClientRect();
        return (r.width > 0 && r.height > 0) ? w : null;
    };

    const fields = [];
    let count = 0;
    document.querySelectorAll('[data-cr-id]').forEach(el => el.removeAttribute('data-cr-id'));
    const ignoreDaids = new Set([
        'utilityMenuButton', 'utilityButtonSignIn', 'hammyMenuIcon',
        'backToJobPosting', 'accessibilitySkipToMainContent', 'logoLink',
        'legalNoticeDeclineButton', 'beecatcher', 'LINKED_IN_charm',
        'FACEBOOK_charm', 'TWITTER_charm', 'INSTAGRAM_charm', 'YOUTUBE_charm'
    ]);
    document.querySelectorAll(sel).forEach(el => {
        const daid = el.getAttribute('data-automation-id') || '';
        if (ignoreDaids.has(daid) || daid.startsWith('navigationItem-')) return;
        const rect = el.getBoundingClientRect();
        const isFile = el.tagName === 'INPUT' && el.type === 'file';
        const proxied = !isFile && (rect.width === 0 || rect.height === 0) && Boolean(visibleProxy(el));
        if (!isFile && !proxied && (rect.width === 0 || rect.height === 0)) return;
        // Include elements across the entire document regardless of current scroll position
        if (!isFile && (rect.top < -4500 || rect.top > 4500)) return;

        count++;
        el.setAttribute('data-cr-id', count);

        let rawVal = '';
        if (el.tagName === 'SELECT') {
            const selOpt = el.options && el.selectedIndex >= 0 ? el.options[el.selectedIndex] : null;
            rawVal = (selOpt && selOpt.text ? selOpt.text : el.value) || '';
        } else if (el.type === 'password') {
            rawVal = el.value ? '(filled)' : '';
        } else {
            rawVal = el.value || '';
        }

        fields.push({
            id:          count,
            tag:         el.tagName.toLowerCase(),
            type:        el.type || el.getAttribute('role') || el.tagName.toLowerCase(),
            label:       getLabel(el),
            placeholder: el.placeholder || '',
            name:        el.name || '',
            value:       rawVal.trim().slice(0, 80),
            required:    el.required || el.getAttribute('aria-required') === 'true',
            text:        (el.innerText || el.textContent || '').trim().slice(0, 80),
            proxied:     proxied,
            // The model must choose FROM the options; without them it invents
            // text no option matches (Brack screening questions, 2026-11-30).
            options:     el.tagName === 'SELECT'
                           ? Array.from(el.options).map(o => (o.text || '').trim()).filter(Boolean).slice(0, 15).map(t => t.slice(0, 70))
                           : undefined,
        });
    });
    return JSON.stringify(fields);
}
"""

# Companion: inject coloured overlays for vision-assisted recovery
_LABEL_OVERLAY_JS = """
() => {
    document.querySelectorAll('.cr-vision-label').forEach(e => e.remove());
    let shown = 0;
    document.querySelectorAll('[data-cr-id]').forEach(el => {
        const rect = el.getBoundingClientRect();
        if (rect.width === 0 || rect.height === 0) return;
        const id = el.getAttribute('data-cr-id');
        const div = document.createElement('div');
        div.className = 'cr-vision-label';
        div.innerText = '[' + id + ']';
        div.style.cssText = [
            'position:fixed',
            'top:' + rect.top + 'px',
            'left:' + rect.left + 'px',
            'background:rgba(220,38,38,0.85)',
            'color:#fff',
            'padding:1px 4px',
            'font-size:11px',
            'font-weight:700',
            'z-index:2147483647',
            'pointer-events:none',
            'border-radius:3px',
            'line-height:1.4',
        ].join(';');
        document.body.appendChild(div);
        shown++;
    });
    return shown;
}
"""

_REMOVE_OVERLAY_JS = "document.querySelectorAll('.cr-vision-label').forEach(e => e.remove())"


# ─────────────────────────────────────────────────────────────────────────────
# BaseAgent
# ─────────────────────────────────────────────────────────────────────────────

class BaseAgent:
    """
    Inherit from this to build a specialist agent.
    Subclasses typically override only their core logic methods.

    Pass `provider="claude"` to override the system default for a specific run.
    """

    def __init__(self, llm: Optional[LLMBridge] = None, provider: Optional[str] = None):
        if llm:
            self.llm = llm
        else:
            # `provider` is accepted for call-site compatibility but ignored:
            # routing is fixed (DeepSeek for text, Gemini for vision) so that
            # spend is attributable. Honouring it would reintroduce the
            # per-call provider choice the policy exists to remove.
            if provider:
                logging.getLogger(__name__).debug(
                    f"BaseAgent: ignoring provider={provider!r}; routing is fixed "
                    f"(DeepSeek text / Gemini vision)."
                )
            self.llm = build_bridge_from_settings()
        self.logger = logging.getLogger(self.__class__.__name__)
        # Lightweight session counters for cost awareness
        self._calls: Dict[LLMTier, int] = {t: 0 for t in LLMTier}

    # ── LLM call wrappers (increment counters) ────────────────────────────────

    async def llm_text(self, prompt: str, tier: LLMTier = LLMTier.MICRO) -> Dict[str, Any]:
        self._calls[tier] += 1
        return await self.llm.text(prompt, tier)

    async def llm_vision(
        self,
        prompt: str,
        image_bytes: bytes,
        tier: LLMTier = LLMTier.VISION,
        dom_context: str = "",
    ) -> Dict[str, Any]:
        self._calls[tier] += 1
        return await self.llm.vision(prompt, image_bytes, tier, dom_context)

    def call_summary(self) -> Dict[str, int]:
        """Return LLM call counts by tier for this agent's session."""
        return {tier.value: count for tier, count in self._calls.items() if count > 0}

    # ── DOM helpers ───────────────────────────────────────────────────────────

    async def extract_dom_fields(self, page) -> List[Dict[str, Any]]:
        """
        Extract all interactive elements from the page DOM.
        Labels each element with data-cr-id so vision can reference them.
        Returns a list of field dicts. Zero LLM calls.
        """
        try:
            raw = await page.evaluate(_DOM_EXTRACT_JS)
            fields = json.loads(raw)
            self.logger.debug(f"DOM extract: {len(fields)} interactive elements found")
            return fields
        except Exception as e:
            self.logger.warning(f"DOM extract failed: {e}")
            return []

    async def label_page_for_vision(self, page) -> int:
        """
        Inject coloured [N] overlays on every data-cr-id element.
        Returns count of overlays shown. Call extract_dom_fields first.
        """
        try:
            count = await page.evaluate(_LABEL_OVERLAY_JS)
            await asyncio.sleep(0.3)
            return count
        except Exception as e:
            self.logger.warning(f"Label overlay failed: {e}")
            return 0

    async def remove_labels(self, page):
        """Clean up vision overlay labels."""
        try:
            await page.evaluate(_REMOVE_OVERLAY_JS)
        except Exception:
            pass

    def fields_to_context_string(self, fields: List[Dict[str, Any]]) -> str:
        """
        Render DOM fields as a compact text block for LLM prompts.
        Example line: [3] input/text  "First name"  placeholder="First name"  required
        """
        lines = []
        for f in fields:
            req = " required" if f.get("required") else ""
            raw_v = f.get("value") or ""
            val = f"  current_value=\"{raw_v}\"" if raw_v else ""
            lbl_or_txt = f.get("label") or f.get("text") or f.get("placeholder") or f.get("name") or ""
            txt_hint = "" if f.get("options") else (f"  text=\"{f.get('text')}\"" if (f.get("text") and f.get("text") != lbl_or_txt) else "")
            opts = f"  options=[{' | '.join(f['options'])}]" if f.get("options") else ""
            lines.append(
                f"[{f['id']}] {f['tag']}/{f['type']}  \"{lbl_or_txt}\""
                f"{txt_hint}  placeholder=\"{f['placeholder']}\"{req}{val}{opts}"
            )
        return "\n".join(lines) if lines else "(no interactive elements found)"

    # ── Screenshot helper ─────────────────────────────────────────────────────

    async def screenshot(self, page) -> bytes:
        """Take a viewport screenshot. Auto-removes labels first."""
        await self.remove_labels(page)
        return await page.screenshot(type="png", full_page=False)
