"""
Repeating groups — form sections made of the same fields repeated once per
entry, reconciled to the candidate's records. Work history first.

Production symptom (Swiss Re / SuccessFactors, 2026-11-30): the portal parsed
the uploaded CV into 13 work-experience rows. Most were wrong — CV section
headings as employers ("Enterprise Risk & Compliance" / "EXECUTIVE IT LEADERSHIP
& GOVERNANCE"), "UNSPECIFIED" employers, one job split across two rows, a client
listed as an employer — and every row required a Start Date in an SAP UI5
shadow-DOM date picker. The agent saw ~65 loose fields with no notion of rows,
the model guessed titles the guard rightly refused, and the dates were never set.

The rule is not "fill the blanks". The section must say what the candidate's
records say: one row per stored role, most recent first, with the stored
employer, title and dates. Rows the portal invented are removed.

Generic by construction: rows are found by their field LABELS (employer, title,
start, end — EN/DE/FR, via portal_answers.history_field_kind) and grouped by
DOM containment, so the same code serves SuccessFactors, Workday or a custom
form. Dates are set through whichever widget the page uses and read back.
"""

from __future__ import annotations

import re
from typing import Dict, List, Optional

from app.services.portal_answers import history_field_kind

#: Collects every visible field with its label, tags it, and groups fields into
#: rows: a row is the largest ancestor of an employer field that contains no
#: OTHER employer field. Labels are classified in Python (one rule, one place).
_SCAN_JS = r"""() => {
  const vis = e => { const r = e.getBoundingClientRect(); return r.width > 0 && r.height > 0; };
  const labelOf = (el) => {
    let t = el.getAttribute('accessible-name') || el.getAttribute('aria-label') || el.getAttribute('title') || '';
    if (el.id) { const l = document.querySelector(`label[for="${CSS.escape(el.id)}"]`); if (l) t = l.innerText + ' ' + t; }
    const f = el.closest('.RCMFormField, .form-group, [data-automation-id*="formField"], .field');
    if (f) { const l = f.querySelector('label'); if (l) t = l.innerText + ' ' + t; }
    return t.replace(/\s+/g, ' ').trim();
  };
  const sel = 'input[type="text"], input[type="date"], input:not([type]), textarea, [ui5-date-picker], ui5-date-picker, [data-automation-id="dateSectionMonth-input"]';
  const out = [];
  let k = 0;
  for (const el of document.querySelectorAll(sel)) {
    if (!vis(el)) continue;
    if (el.closest('[ui5-date-picker], ui5-date-picker') && el.closest('[ui5-date-picker], ui5-date-picker') !== el) continue;
    const key = 'h' + (k++);
    el.setAttribute('data-cr-hist', key);
    const isDate = el.matches('[ui5-date-picker], ui5-date-picker') || el.type === 'date';
    out.push({ key, label: labelOf(el).slice(0, 160), value: (el.value || el.getAttribute('value') || '').trim(),
               widget: el.matches('[ui5-date-picker], ui5-date-picker') ? 'ui5' : (el.type === 'date' ? 'native' : 'text'),
               pattern: el.getAttribute('format-pattern') || el.getAttribute('placeholder') || '' });
  }
  return out;
}"""

_GROUP_JS = r"""(employerKeys) => {
  const emps = employerKeys.map(k => document.querySelector(`[data-cr-hist="${k}"]`)).filter(Boolean);
  const rows = [];
  emps.forEach((e, i) => {
    let box = e;
    while (box.parentElement) {
      const p = box.parentElement;
      if (emps.some((o, j) => j !== i && p.contains(o))) break;
      box = p;
    }
    const keys = Array.from(box.querySelectorAll('[data-cr-hist]')).map(x => x.getAttribute('data-cr-hist'));
    const del = Array.from(box.querySelectorAll('button, a, [role="button"]')).find(b =>
      /delete|remove|löschen|entfernen|supprimer/i.test((b.getAttribute('aria-label') || '') + ' ' + (b.getAttribute('title') || '') + ' ' + (b.innerText || '')));
    let delKey = null;
    if (del) { delKey = 'd' + i; del.setAttribute('data-cr-del', delKey); }
    rows.push({ keys, delKey });
  });
  return rows;
}"""


def _to_pattern(iso_ym: str, pattern: str) -> Optional[str]:
    """'2024-09' + 'dd/MM/yyyy' -> '01/09/2024'. The day is the stored record's
    (start dates are stored as the first of the month)."""
    m = re.match(r"(\d{4})-(\d{2})(?:-(\d{2}))?", iso_ym or "")
    if not m:
        return None
    y, mo, d = m.group(1), m.group(2), m.group(3) or "01"
    p = (pattern or "dd/MM/yyyy")
    if re.search(r"(?i)yyyy-mm-dd", p):
        return f"{y}-{mo}-{d}"
    if re.search(r"(?i)mm/dd/yyyy", p):
        return f"{mo}/{d}/{y}"
    if not re.search(r"(?i)d", p) and re.search(r"(?i)mm[/.]yyyy", p):   # month-year only — no day part
        sep = "." if "." in p else "/"
        return f"{mo}{sep}{y}"
    sep = "." if "." in p else ("-" if "-" in p else "/")
    return f"{d}{sep}{mo}{sep}{y}"


async def _set_value(page, key: str, widget: str, value: str) -> bool:
    loc = page.locator(f'[data-cr-hist="{key}"]').first
    try:
        if widget == "ui5":
            # Playwright CSS pierces open shadow roots: the picker's own input.
            inner = page.locator(f'[data-cr-hist="{key}"] input').first
            await inner.click()
            await inner.fill(value)
            await inner.press("Enter")
            await inner.press("Tab")
            await page.wait_for_timeout(300)
            got = await loc.evaluate(
                "e => [e.value || '', e.getAttribute('value') || '', (e.shadowRoot && e.shadowRoot.querySelector('input') || {}).value || '']")
            # The picker may store its own formatting ("1/9/2024"); the date is
            # what has to match, so compare the numbers.
            want = [int(x) for x in re.findall(r"\d+", value)]
            return any([int(x) for x in re.findall(r"\d+", g or "")] == want for g in got)
        await loc.fill(value)
        await loc.dispatch_event("change")
        await loc.evaluate("e => e.blur && e.blur()")
        got = await loc.input_value()
        return (got or "").strip() == value
    except Exception:
        return False


def _desired_rows(work_history: List[dict]) -> List[dict]:
    """Top-level roles, most recent first. Sub-roles at the same employer stay
    inside their role rather than becoming separate employment rows."""
    rows = [e for e in (work_history or []) if not e.get("sub_role_of") and e.get("company") and e.get("title")]
    return sorted(rows, key=lambda e: e.get("start") or "", reverse=True)


async def scan_history_rows(page) -> List[Dict]:
    fields = await page.evaluate(_SCAN_JS)
    by_key = {f["key"]: f for f in fields}
    employer_keys = [f["key"] for f in fields if history_field_kind(f["label"]) == "employer"]
    if not employer_keys:
        return []
    groups = await page.evaluate(_GROUP_JS, employer_keys)
    rows = []
    for g in groups:
        row = {"delKey": g.get("delKey")}
        for k in g["keys"]:
            f = by_key.get(k)
            if not f:
                continue
            kind = history_field_kind(f["label"])
            if kind == "date":
                slot = "end" if re.search(r"(?i)\b(end|to|bis|fin)\b", f["label"]) else "start"
                row.setdefault(slot, f)
            elif kind in ("employer", "title"):
                row.setdefault(kind, f)
        if row.get("employer"):
            rows.append(row)
    return rows


async def reconcile_work_history(page, app_data: dict, log: List[str]) -> Dict:
    """Make the page's work-history rows equal the stored roles. Idempotent:
    a section that already matches is left alone."""
    desired = _desired_rows(app_data.get("work_history") or [])
    if not desired:
        return {"rows": 0}
    rows = await scan_history_rows(page)
    if not rows:
        return {"rows": 0}
    current = [(r["employer"]["value"], (r.get("title") or {}).get("value", "")) for r in rows]
    wanted = [(e["company"], e["title"]) for e in desired]
    if len(rows) == len(desired) and all(c[0].strip().lower() == w[0].strip().lower() and c[1].strip().lower() == w[1].strip().lower()
                                          for c, w in zip(current, wanted)):
        return {"rows": len(rows), "changed": 0}

    log.append(f"Work history on the form has {len(rows)} row(s); the profile has {len(desired)} role(s) — reconciling.")
    filled = 0
    for i, entry in enumerate(desired[:len(rows)]):
        r = rows[i]
        ok_e = await _set_value(page, r["employer"]["key"], "text", entry["company"])
        ok_t = await _set_value(page, r["title"]["key"], "text", entry["title"]) if r.get("title") else False
        ok_s = ok_d = True
        if r.get("start") and entry.get("start"):
            v = _to_pattern(entry["start"], r["start"]["pattern"])
            ok_s = bool(v) and await _set_value(page, r["start"]["key"], r["start"]["widget"], v)
        if r.get("end") and entry.get("end") and entry["end"] != "present":
            v = _to_pattern(entry["end"], r["end"]["pattern"])
            ok_d = bool(v) and await _set_value(page, r["end"]["key"], r["end"]["widget"], v)
        failed = [n for n, ok in (("employer", ok_e), ("title", ok_t), ("start", ok_s), ("end", ok_d)) if not ok]
        status = "ok" if not failed else f"partial (not confirmed: {', '.join(failed)})"
        filled += not failed
        log.append(f"  row {i + 1}: {entry['title'][:45]} @ {entry['company'][:30]} ({entry.get('start')}–{entry.get('end')}) — {status}")

    # Rows the portal invented beyond the stored roles: remove, last first.
    extra = rows[len(desired):]
    removed = 0
    for r in reversed(extra):
        if not r.get("delKey"):
            continue
        try:
            page.once("dialog", lambda d: d.accept())
            ctl = page.locator(f'[data-cr-del="{r["delKey"]}"]').first
            # SuccessFactors keeps 'Delete Row' inside a display:none container
            # (shown on hover); a user-style click cannot reach it, so trigger
            # its handler directly when it is not visible.
            if await ctl.is_visible():
                await ctl.click()
            else:
                await ctl.evaluate("e => e.click()")
            await page.wait_for_timeout(700)
            # SuccessFactors / custom confirm dialogs
            for sel in ('[role="dialog"] button:has-text("Yes")', '[role="dialog"] button:has-text("OK")',
                        '[role="dialog"] button:has-text("Delete")', '[role="dialog"] button:has-text("Ja")'):
                b = page.locator(sel).first
                if await b.count() and await b.is_visible():
                    await b.click()
                    await page.wait_for_timeout(400)
                    break
            removed += 1
        except Exception:
            continue
    if extra:
        log.append(f"  removed {removed} of {len(extra)} row(s) that match no stored role")
    if len(rows) < len(desired):
        log.append(f"  the form has fewer rows ({len(rows)}) than stored roles ({len(desired)}); the most recent were filled")
    return {"rows": len(rows), "filled": filled, "removed": removed}
