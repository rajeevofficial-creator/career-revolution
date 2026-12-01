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


# Stämpfli CVdropper, captured 2026-11-30: three radios, each inside its own
# <label>, no legend and no question text anywhere in the group.
CVDROPPER_GENDER = """
<label class="mt-female"><input type="radio" id="CVdropperSexID-F" name="CVdropperSexID" value="1"> weiblich</label>
<label class="mt-male"><input type="radio" id="CVdropperSexID-M" name="CVdropperSexID" value="2"> männlich</label>
<label class="mt-divers"><input type="radio" id="CVdropperSexID-D" name="CVdropperSexID" value="0"> divers</label>
"""


@pytest.mark.parametrize("profile_gender,expected", [("Male", "CVdropperSexID-M"), ("Female", "CVdropperSexID-F")])
async def test_a_gender_group_without_a_question_follows_the_profile(profile_gender, expected):
    """The model ticked index 2 ('weiblich') while its reason said 'männlich';
    the group had no question text, so the profile guard never ran. The
    application was submitted that way."""
    from playwright.async_api import async_playwright
    async with async_playwright() as pw:
        browser = await pw.chromium.launch(headless=True)
        page = await browser.new_page()
        await page.set_content(CVDROPPER_GENDER)
        fields = json.loads(await page.evaluate(_DOM_EXTRACT_JS))
        wrong = next(f for f in fields if f.get("label", "").strip() == ("weiblich" if profile_gender == "Male" else "männlich"))
        log = []
        await FormFiller(llm=None)._execute_action(
            page, {"action": "CHECK", "element_id": str(wrong["id"]), "value": "", "reason": "Gender: male (männlich)"},
            {"gender": profile_gender}, log)
        checked = await page.evaluate("() => (document.querySelector('input[name=CVdropperSexID]:checked') || {}).id || null")
        await browser.close()
    assert checked == expected, f"profile {profile_gender} but ticked {checked}: {log}"


async def test_a_gender_group_is_left_empty_when_the_profile_has_no_gender():
    """§0.13: a personal fact is never defaulted — not even to the model's pick."""
    from playwright.async_api import async_playwright
    async with async_playwright() as pw:
        browser = await pw.chromium.launch(headless=True)
        page = await browser.new_page()
        await page.set_content(CVDROPPER_GENDER)
        fields = json.loads(await page.evaluate(_DOM_EXTRACT_JS))
        log = []
        await FormFiller(llm=None)._execute_action(
            page, {"action": "CHECK", "element_id": str(fields[0]["id"]), "value": "", "reason": "model guess"}, {}, log)
        checked = await page.evaluate("() => (document.querySelector('input[name=CVdropperSexID]:checked') || {}).id || null")
        await browser.close()
    assert checked is None, log


def test_options_identify_the_question():
    from app.services.portal_answers import question_implied_by_options
    assert question_implied_by_options(["weiblich", "männlich", "divers"]) == "gender"
    assert question_implied_by_options(["Herr", "Frau"]) == "salutation"
    assert question_implied_by_options(["Ja", "Nein"]) is None
    assert question_implied_by_options(["Zürich", "Bern"]) is None


async def test_a_confirmation_toast_over_the_form_is_success():
    """Stämpfli #37: 'Herzlichen Dank, Deine Daten wurden erfolgreich
    übermittelt' appeared as a toast over the still-visible form; the run
    re-read the form and recorded a submitted application as needing attention."""
    from playwright.async_api import async_playwright
    from agents.apply_engine.orchestrator import ApplyOrchestrator
    filler = "".join(f"<p>Feld {i}: Beschreibung des Formulars und der Stelle.</p>" for i in range(200))
    html = (f"<form>{CVDROPPER_GENDER}{filler}<button disabled>Jetzt bewerben</button></form>"
            "<div class='toast'>Herzlichen Dank, Deine Daten wurden erfolgreich übermittelt. "
            "Du kannst diese Seite nun schliessen.</div>")
    async with async_playwright() as pw:
        browser = await pw.chromium.launch(headless=True)
        page = await browser.new_page()
        await page.set_content(html)
        ok = await ApplyOrchestrator.__new__(ApplyOrchestrator)._check_success(page)
        await browser.close()
    assert ok


def test_submission_confirmed_in_each_language():
    from agents.apply_engine.orchestrator import is_submission_confirmed
    for t in ("merci pour votre candidature", "vielen dank für deine bewerbung",
              "grazie per la sua candidatura", "thank you for your application"):
        assert is_submission_confirmed(t), t
    assert not is_submission_confirmed("bitte füllen sie alle pflichtfelder aus")


EDU_OPTS = ["Please select", "High School Diploma/GED (±11 years)", "Associate Degree (±14 years)",
            "Bachelor's Degree (±16 years)", "Master's Degree (±18 years)", "Doctorate (±21 years)"]
EDUCATION = [{"degree": "Digital Excellence Diploma", "institution": "IMD Lausanne"},
             {"degree": "MBA", "institution": "Copenhagen Business School"},
             {"degree": "Bachelors of Engineering", "institution": "Pune University, India"}]


def _edu_row(n, school):
    opts = "".join(f"<option>{o}</option>" for o in EDU_OPTS)
    return (f'<div class="row"><div class="form-group"><label for="s{n}">School / University</label>'
            f'<input id="s{n}" value="{school}"></div><div class="form-group"><label for="d{n}">Degree</label>'
            f'<select id="d{n}">{opts}</select></div></div>')


async def test_each_education_row_states_its_own_degree_level():
    """EY #34 (submitted 2026-11-30): three education rows went out as
    'High School Diploma/GED' for a Bachelor of Engineering and an MBA."""
    from playwright.async_api import async_playwright
    async with async_playwright() as pw:
        browser = await pw.chromium.launch(headless=True)
        page = await browser.new_page()
        await page.set_content(_edu_row(1, "Copenhagen Business School") + _edu_row(2, "Pune University"))
        fields = json.loads(await page.evaluate(_DOM_EXTRACT_JS))
        log = []
        for sel in ("d1", "d2"):
            fid = await page.evaluate(f"() => document.getElementById('{sel}').getAttribute('data-cr-id')")
            await FormFiller(llm=None)._execute_action(
                page, {"action": "SELECT", "element_id": str(fid), "value": "High School Diploma/GED (±11 years)",
                       "reason": "closest existing selection"}, {"education": EDUCATION}, log)
        got = await page.evaluate("() => ['d1','d2'].map(i => { const s = document.getElementById(i); return s.options[s.selectedIndex].text; })")
        await browser.close()
    assert got == ["Master's Degree (±18 years)", "Bachelor's Degree (±16 years)"], (got, log)


def test_an_education_level_is_never_guessed_across_degrees():
    from app.services.portal_answers import education_target_level
    assert education_target_level(EDUCATION, "High School Diploma/GED") is None
    assert education_target_level(EDUCATION, "MBA") == 7
    assert education_target_level([{"degree": "BSc Computer Science"}], "High School") == 6
