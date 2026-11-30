"""
Work-history rows reconciled to the stored records — modelled on the live Swiss
Re (SuccessFactors) form captured 2026-11-30: 13 rows parsed from the CV, CV
headings as employers, 'UNSPECIFIED' employers, required Start Date in an SAP
UI5 shadow-DOM date picker (format-pattern dd/MM/yyyy), a 'Delete Row' per row.
"""

import pytest

from agents.apply_engine.repeating_groups import _desired_rows, _to_pattern, reconcile_work_history

UI5 = """
<script>
class Ui5DatePicker extends HTMLElement {
  constructor() { super(); const r = this.attachShadow({mode: 'open'});
    r.innerHTML = '<input type="text">';
    r.querySelector('input').addEventListener('change', e => { this.value = e.target.value; this.setAttribute('value', e.target.value); }); }
}
customElements.define('ui5-date-picker-xweb-calendar-widget', Ui5DatePicker);
</script>"""


def _row(i, employer, title):
    return f"""
<div class="row" id="r{i}">
  <div class="RCMFormField"><label>* Start Date</label>
    <ui5-date-picker-xweb-calendar-widget ui5-date-picker accessible-name="Start Date" title="Start Date" format-pattern="dd/MM/yyyy" style="display:inline-block;width:120px;height:20px"></ui5-date-picker-xweb-calendar-widget></div>
  <div class="RCMFormField"><label>End Date</label>
    <ui5-date-picker-xweb-calendar-widget ui5-date-picker accessible-name="End Date" title="End Date" format-pattern="dd/MM/yyyy" style="display:inline-block;width:120px;height:20px"></ui5-date-picker-xweb-calendar-widget></div>
  <div class="RCMFormField"><label for="e{i}">* Employer</label><input id="e{i}" type="text" value="{employer}"></div>
  <div class="RCMFormField"><label for="t{i}">* Job/Functional Title</label><input id="t{i}" type="text" value="{title}"></div>
  <div style="display: none"><div role="button" title="Delete Row" tabindex="0" onclick="document.getElementById('r{i}').remove()">x</div></div>
</div>"""


HTML = "<html><head>" + UI5 + "</head><body><h3>Work Experience</h3><div id='list'>" + \
    _row(0, "Enterprise Risk &amp; Compliance", "EXECUTIVE IT LEADERSHIP &amp; GOVERNANCE") + \
    _row(1, "Kennmi", "Founder") + _row(2, "UNSPECIFIED", "") + _row(3, "Integration PMO", "") + \
    "</div><div class='RCMFormField'><label for='x'>Earliest start date</label><input id='x' type='text'></div></body></html>"

WH = [
    {"title": "Founder & Head of Product & AI Architecture", "company": "Kennmi", "start": "2024-09", "end": "present"},
    {"title": "Principal Consultant & Senior Engagement Director", "company": "Infosys Consulting AG", "start": "2022-01", "end": "2024-08"},
    {"title": "IT Service Manager & Post-Merger Integration PMO", "company": "Dufry AG (Avolta)", "dates": "2014-01 - 2016-01",
     "sub_role_of": "Head of Global IT Governance"},
]


def test_dates_follow_the_fields_pattern():
    assert _to_pattern("2022-01", "dd/MM/yyyy") == "01/01/2022"
    assert _to_pattern("2022-01", "MM/dd/yyyy") == "01/01/2022"
    assert _to_pattern("2024-09", "DD.MM.YYYY") == "01.09.2024"
    assert _to_pattern("2024-09", "yyyy-MM-dd") == "2024-09-01"


def test_sub_roles_stay_inside_their_role():
    assert [e["company"] for e in _desired_rows(WH)] == ["Kennmi", "Infosys Consulting AG"]


async def test_rows_become_the_stored_roles_and_invented_rows_are_removed():
    from playwright.async_api import async_playwright
    async with async_playwright() as pw:
        browser = await pw.chromium.launch(headless=True)
        page = await browser.new_page()
        await page.set_content(HTML)
        log = []
        res = await reconcile_work_history(page, {"work_history": WH}, log)
        state = await page.evaluate("""() => Array.from(document.querySelectorAll('#list .row')).map(r => ({
            employer: r.querySelector('input[id^=e]').value, title: r.querySelector('input[id^=t]').value,
            start: r.querySelectorAll('ui5-date-picker-xweb-calendar-widget')[0].getAttribute('value'),
            end: r.querySelectorAll('ui5-date-picker-xweb-calendar-widget')[1].getAttribute('value')}))""")
        untouched = await page.input_value("#x")
        await browser.close()
    assert state == [
        {"employer": "Kennmi", "title": "Founder & Head of Product & AI Architecture", "start": "01/09/2024", "end": None},
        {"employer": "Infosys Consulting AG", "title": "Principal Consultant & Senior Engagement Director", "start": "01/01/2022", "end": "01/08/2024"},
    ], log
    assert res["removed"] == 2
    assert untouched == "", "an availability date was treated as work history"


async def test_a_section_that_already_matches_is_left_alone():
    from playwright.async_api import async_playwright
    html = "<html><head>" + UI5 + "</head><body><div id='list'>" + _row(0, "Kennmi", "Founder & Head of Product & AI Architecture") + \
        _row(1, "Infosys Consulting AG", "Principal Consultant & Senior Engagement Director") + "</div></body></html>"
    async with async_playwright() as pw:
        browser = await pw.chromium.launch(headless=True)
        page = await browser.new_page()
        await page.set_content(html)
        res = await reconcile_work_history(page, {"work_history": WH}, [])
        await browser.close()
    assert res.get("changed") == 0
