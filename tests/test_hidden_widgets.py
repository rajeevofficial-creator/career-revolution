"""
Native form controls hidden behind styled widgets, questions whose label sits
in an earlier row, and the residence-permit category — modelled on the live
forms captured 2026-11-30.

Brack.Alltron (umantis / prospective.ch, Semantic UI): four required screening
<select>s and the privacy-consent checkbox are `class="hidden"` behind
'.ui.dropdown' / '.ui.checkbox' widgets, so they had zero size and were never
extracted — the model was never told they existed. The free-text questions put
their label in the PREVIOUS <tr>, so the model saw them only as
'qa.1830.answer.freetext' and left them empty. Every run ended on "Bitte alle
Pflichtfelder ausfüllen" until the per-application budget stopped it.

ETH (Softfactors): the model chose 'C EU/EFTA' for an Indian national holding a
C permit — a false declaration of EU/EFTA status.
"""

import json

import pytest

from agents.apply_engine.form_filler import FormFiller
from agents.core.base_agent import _DOM_EXTRACT_JS
from app.services.portal_answers import choose_permit_option, is_permit_type_question, permit_status

ETH_PERMITS = ["--", "No permit", "Swiss citizen", "B EU/EFTA", "C EU/EFTA", "Ci EU/EFTA", "G EU/EFTA",
               "L EU/EFTA", "B", "C", "Ci", "G", "L", "F", "N", "S"]


def _pick(work_auth, nationality, options=ETH_PERMITS):
    i = choose_permit_option({"work_authorization": work_auth, "nationality": nationality}, options)
    return None if i is None else options[i]


def test_a_non_eu_national_is_never_given_an_eu_efta_permit():
    assert _pick("Permit C (Swiss C-permit)", "India") == "C"


def test_an_eu_national_gets_the_eu_efta_variant():
    assert _pick("C permit", "Germany") == "C EU/EFTA"
    assert _pick("B", "German") == "B EU/EFTA"


def test_unstated_nationality_does_not_choose_between_variants():
    """Either variant would assert a nationality the profile does not hold."""
    assert _pick("Permit C", "") is None
    assert _pick("Permit C", "", ["--", "B", "C"]) == "C"


def test_unknown_permit_selects_nothing():
    assert _pick("", "India") is None
    assert permit_status("Niederlassungsbewilligung") == "C"
    assert permit_status("Swiss citizen") == "citizen"


def test_permit_category_is_not_the_yes_no_question():
    assert is_permit_type_question("Work permit")
    assert is_permit_type_question("Arbeitsbewilligung")
    assert not is_permit_type_question("Do you need a work permit?")
    assert not is_permit_type_question("Benötigen Sie eine Arbeitsbewilligung?")


BRACK = """
<html><body><form>
<table><tbody>
 <tr><td><div class="field required"><label class="titlelabel">Wie viele Engineering-Teams hast du geführt?</label></div></td></tr>
 <tr><td><div class="field required">
   <div class="ui selection dropdown" tabindex="0" style="display:block;position:relative;width:300px;height:30px">
     <select name="qa.1826.answer.single" id="qa.1826" class="noselection" style="display:none">
       <option value="">Bitte wählen</option>
       <option value="answer-1">Keine Führungserfahrung</option>
       <option value="answer-2">1 – 2 Teams / &lt;10 Personen</option>
       <option value="answer-4">5+ Teams / &gt;20 Personen</option>
     </select>
     <div class="text">Bitte wählen</div>
     <div class="menu" style="display:none;position:absolute;top:30px;left:0;z-index:10;background:#fff">
       <div class="item" data-value="answer-1">Keine Führungserfahrung</div>
       <div class="item" data-value="answer-2">1 – 2 Teams / &lt;10 Personen</div>
       <div class="item" data-value="answer-4">5+ Teams / &gt;20 Personen</div>
     </div>
   </div></div></td></tr>
 <tr><td><div class="field required"><label class="titlelabel">Wie gehst du konkret vor, um Team Leads zu entwickeln?</label></div></td></tr>
 <tr><td><div class="field required"><div class="ui input">
   <textarea id="qa.1830.answer.freetext" name="qa.1830.answer.freetext" rows="4" cols="50"></textarea></div></div></td></tr>
</tbody></table>
<div class="field"><div class="ui checkbox" style="display:block;width:300px;height:20px">
  <input type="checkbox" id="applicant_data_protection" name="data_protection_accepted" class="hidden" style="display:none"><label>Ich bin mit der
  <a target="_blank" href="https://example.invalid/datenschutz" id="dsg">Datenschutzerklärung</a> einverstanden</label>
</div></div>
</form>
<script>
  // Minimal Semantic UI behaviour: the widget opens a menu; an item sets the
  // hidden native select; a label click toggles the hidden checkbox.
  const dd = document.querySelector('.ui.dropdown');
  dd.addEventListener('click', () => { dd.querySelector('.menu').style.display = 'block'; });
  dd.querySelectorAll('.item').forEach(it => it.addEventListener('click', ev => {
    ev.stopPropagation();
    const s = dd.querySelector('select'); s.value = it.dataset.value; s.dispatchEvent(new Event('change', {bubbles: true}));
    dd.querySelector('.text').textContent = it.textContent; dd.querySelector('.menu').style.display = 'none';
  }));
  const cbw = document.querySelector('.ui.checkbox');
  cbw.querySelector('label').addEventListener('click', ev => {
    if (ev.target.tagName === 'A') return;
    const c = cbw.querySelector('input'); c.checked = !c.checked; c.dispatchEvent(new Event('change', {bubbles: true}));
  });
  window.__followedLink = false;
  document.getElementById('dsg').addEventListener('click', ev => { ev.preventDefault(); window.__followedLink = true; });
</script>
</body></html>"""


@pytest.fixture
async def brack_page():
    from playwright.async_api import async_playwright
    async with async_playwright() as pw:
        browser = await pw.chromium.launch(headless=True)
        page = await browser.new_page()
        await page.set_content(BRACK)
        yield page
        await browser.close()


async def _fields(page):
    return json.loads(await page.evaluate(_DOM_EXTRACT_JS))


async def test_hidden_select_and_checkbox_behind_widgets_are_extracted(brack_page):
    fields = await _fields(brack_page)
    names = {f["name"]: f for f in fields}
    assert "qa.1826.answer.single" in names, "a required select hidden behind a styled dropdown was invisible to the model"
    assert "data_protection_accepted" in names, "the privacy-consent checkbox hidden behind its widget was invisible to the model"
    assert names["qa.1826.answer.single"]["proxied"] is True
    assert "Datenschutzerklärung" in names["data_protection_accepted"]["label"]


async def test_question_in_the_previous_row_labels_the_field(brack_page):
    fields = await _fields(brack_page)
    names = {f["name"]: f for f in fields}
    assert "Team Leads" in names["qa.1830.answer.freetext"]["label"], (
        "a free-text question was presented to the model by its field name only")
    assert "Engineering-Teams" in names["qa.1826.answer.single"]["label"]


async def test_filler_selects_and_ticks_through_the_widget(brack_page):
    fields = await _fields(brack_page)
    ids = {f["name"]: str(f["id"]) for f in fields}
    filler = FormFiller(llm=None)
    log = []
    ok_sel = await filler._execute_action(brack_page, {"action": "SELECT", "element_id": ids["qa.1826.answer.single"],
                                                       "value": "5+ Teams / >20 Personen", "reason": "t"}, {}, log)
    ok_chk = await filler._execute_action(brack_page, {"action": "CHECK", "element_id": ids["data_protection_accepted"],
                                                       "value": "", "reason": "t"}, {}, log)
    state = await brack_page.evaluate("""() => ({sel: document.getElementById('qa.1826').value,
        shown: document.querySelector('.ui.dropdown .text').textContent,
        chk: document.getElementById('applicant_data_protection').checked, link: window.__followedLink})""")
    assert ok_sel and state["sel"] == "answer-4", log
    assert state["shown"].startswith("5+"), f"the native select changed but the widget the user sees did not: {log}"
    assert ok_chk and state["chk"] is True, log
    assert state["link"] is False, "ticking the consent box followed the privacy-policy link inside its label"


async def test_model_permit_choice_is_overridden_by_the_profile():
    from playwright.async_api import async_playwright
    opts = "".join(f"<option>{o}</option>" for o in ETH_PERMITS)
    async with async_playwright() as pw:
        browser = await pw.chromium.launch(headless=True)
        page = await browser.new_page()
        await page.set_content(f'<label for="workPermit">Work permit</label><select id="workPermit" name="workPermit">{opts}</select>')
        fields = json.loads(await page.evaluate(_DOM_EXTRACT_JS))
        log = []
        await FormFiller(llm=None)._execute_action(
            page, {"action": "SELECT", "element_id": str(fields[0]["id"]), "value": "C EU/EFTA", "reason": "model"},
            {"work_authorization": "Permit C (Swiss C-permit)", "nationality": "India"}, log)
        chosen = await page.evaluate("() => { const s = document.getElementById('workPermit'); return s.options[s.selectedIndex].text; }")
        await browser.close()
    assert chosen == "C", f"an Indian national was declared EU/EFTA: {log}"


async def test_the_model_is_shown_a_selects_options(brack_page):
    """Without its options the model answered Brack's screening selects with
    text no option matched ('Mehr als 10 Teams / 50+ Mitarbeitende') and every
    one stayed 'Bitte wählen'."""
    from agents.core.base_agent import BaseAgent
    fields = await _fields(brack_page)
    ctx = BaseAgent.fields_to_context_string(None, fields)
    line = next(l for l in ctx.splitlines() if "Engineering-Teams" in l)
    assert "options=[" in line and "5+ Teams / >20 Personen" in line, line
