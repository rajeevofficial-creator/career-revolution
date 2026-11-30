"""
Tests for Live Portal Profile Sync (updating outdated pre-filled candidate
profile values on returning company portals when the user's Master Profile
or Standard Portal Questionnaire Defaults have changed, e.g. Permit C -> Swiss Citizen).
"""
import asyncio
import json
import pytest
from unittest.mock import AsyncMock, patch

from agents.core.base_agent import BaseAgent
from agents.apply_engine.form_filler import FormFiller
from agents.apply_engine.page_analyst import PageAnalysis


def test_fields_to_context_string_exposes_actual_prefilled_values():
    """
    Returning company portals pre-populate saved candidate fields (e.g. an old
    work permit 'Permit B' or old address). `fields_to_context_string()` MUST
    expose `current_value="Permit B"` (rather than masking every non-empty
    field as `(already filled)`), so FormFiller can detect when a pre-filled
    portal value differs from the user's latest Master Profile.
    """
    agent = BaseAgent()
    fields = [
        {
            "id": 1,
            "tag": "input",
            "type": "text",
            "label": "Work Permit / Citizenship Status",
            "placeholder": "",
            "name": "work_permit",
            "value": "Permit B",
            "required": True,
            "text": "",
        },
        {
            "id": 2,
            "tag": "input",
            "type": "text",
            "label": "Notice Period",
            "placeholder": "",
            "name": "notice_period",
            "value": "3 months",
            "required": True,
            "text": "",
        },
    ]
    ctx = agent.fields_to_context_string(fields)
    assert 'current_value="Permit B"' in ctx
    assert 'current_value="3 months"' in ctx
    assert "(already filled)" not in ctx


@pytest.mark.asyncio
async def test_returning_portal_overwrites_stale_prefilled_permit_and_combobox():
    """
    Simulate a returning candidate portal (Workday / SAP SuccessFactors) where:
      - A text input is pre-filled with an older status ('Permit B')
      - A SuccessFactors combobox (`rcmpaginatedselectinput`) is pre-filled with
        an older status ('Permit C')
      - The user's Master Profile has now been updated to 'Swiss Citizen'.
    Verify that FormFiller overwrites both stale pre-filled fields rather than
    skipping them!
    """
    from playwright.async_api import async_playwright

    html = """
    <!DOCTYPE html>
    <html>
    <body>
      <form id="portalForm">
        <div class="form-group">
          <label for="permit_txt">Work Authorization / Citizenship*</label>
          <input id="permit_txt" name="permit_txt" type="text" value="Permit B" required />
        </div>
        <div class="form-group">
          <label for="notice_txt">Notice Period*</label>
          <input id="notice_txt" name="notice_txt" type="text" value="3 months" required />
        </div>
        <div class="form-group">
          <label for="sf_permit">Residence Permit / Status*</label>
          <input id="sf_permit" class="rcmpaginatedselectinput" type="text" value="Permit C" required />
          <ul role="listbox">
            <li class="sf-list-item" role="option" onclick="document.getElementById('sf_permit').value='Permit C'">Permit C</li>
            <li class="sf-list-item" role="option" onclick="document.getElementById('sf_permit').value='Swiss Citizen'">Swiss Citizen</li>
          </ul>
        </div>
      </form>
    </body>
    </html>
    """

    async with async_playwright() as pw:
        browser = await pw.chromium.launch(headless=True)
        page = await browser.new_page()
        await page.set_content(html)

        filler = FormFiller()
        fields = await filler.extract_dom_fields(page)

        # 1. Verify _DOM_EXTRACT_JS extracted the actual pre-filled values from the live DOM
        by_label = {f["label"]: f for f in fields}
        assert by_label["Work Authorization / Citizenship*"]["value"] == "Permit B"
        assert by_label["Notice Period*"]["value"] == "3 months"
        assert by_label["Residence Permit / Status*"]["value"] == "Permit C"

        # 2. Simulate the user's updated Master Profile (Permit changed to 'Swiss Citizen', Notice Period '2 months (can be mutually decided)')
        updated_profile = {
            "work_authorization": "Swiss Citizen",
            "notice_period": "2 months (can be mutually decided)",
        }

        # Mock _survey returning actions to overwrite the 3 outdated pre-filled fields
        planned_actions = {
            "step_summary": "Update stale pre-filled portal profile fields to match latest Master Profile",
            "actions": [
                {
                    "element_id": str(by_label["Work Authorization / Citizenship*"]["id"]),
                    "action": "TYPE",
                    "value": "Swiss Citizen",
                    "reason": "Overwrite outdated pre-filled Permit B with Swiss Citizen",
                },
                {
                    "element_id": str(by_label["Notice Period*"]["id"]),
                    "action": "TYPE",
                    "value": "2 months (can be mutually decided)",
                    "reason": "Overwrite outdated pre-filled 3 months notice period",
                },
                {
                    "element_id": str(by_label["Residence Permit / Status*"]["id"]),
                    "action": "TYPE",
                    "value": "Swiss Citizen",
                    "reason": "Overwrite outdated SF combobox Permit C with Swiss Citizen",
                },
            ],
            "navigation_action": {"element_id": None, "button_text": None},
            "confidence": 95,
        }

        analysis = PageAnalysis(
            {"state": "form_step", "confidence": 95, "step_label": "Candidate Profile"},
            fields,
        )
        log = []
        with patch.object(filler, "_survey", new=AsyncMock(return_value=planned_actions)):
            res = await filler.fill_step(page, analysis, updated_profile, log, skip_navigation=True)

        assert res["filled"] == 3
        assert await page.input_value("#permit_txt") == "Swiss Citizen"
        assert await page.input_value("#notice_txt") == "2 months (can be mutually decided)"
        assert await page.input_value("#sf_permit") == "Swiss Citizen"
        assert any("Portal Sync: updating outdated SF combobox 'Permit C' -> 'Swiss Citizen'" in l for l in log)

        await browser.close()


async def test_salutation_radios_with_the_question_outside_their_labels():
    """Brack.Alltron ('Anrede' + Frau/Herr/Divers) and ETH ('Salutation' + Mr./Ms.)
    keep the question outside each radio's label; the finder read 'Frau' as the
    question, recognised nothing, and the required salutation stayed empty."""
    from playwright.async_api import async_playwright
    from agents.apply_engine.orchestrator import answer_profile_questions
    html = """
    <html><body><form>
      <div class="field"><span class="title">Anrede *</span>
        <div class="opts">
          <label><input type="radio" name="sal" value="f"> Frau</label>
          <label><input type="radio" name="sal" value="m"> Herr</label>
          <label><input type="radio" name="sal" value="d"> Divers</label>
        </div></div>
      <div class="field"><label>Salutation</label>
        <input type="radio" id="s1" name="eth"><label for="s1">Mr.</label>
        <input type="radio" id="s2" name="eth"><label for="s2">Ms.</label>
      </div>
      <div class="field"><label for="sal">Deine Lohnvorstellung (Jahresgehalt 100 %) *</label>
        <input type="text" id="sal" required></div>
    </form></body></html>"""
    async with async_playwright() as pw:
        browser = await pw.chromium.launch(headless=True)
        page = await browser.new_page()
        await page.set_content(html)
        log = []
        await answer_profile_questions(page, {"salutation": "Mr", "salary_single_chf": "180000"}, log)
        brack = await page.evaluate("document.querySelector('input[name=sal]:checked')?.value")
        eth = await page.evaluate("document.querySelector('input[name=eth]:checked')?.id")
        salary = await page.input_value("#sal")
        await browser.close()
    assert brack == "m", log
    assert eth == "s1", log
    assert salary == "180000", log


async def test_hidden_semantic_ui_radios_are_verified_and_button_radios_answered():
    """Live markup, 2026-11-29. Brack (Semantic UI): the radio input is display:none
    and a scripted label click left it unchecked while the agent logged
    'answered'. ETH (Angular uib-btn-radio): Salutation is <label class="btn">,
    no input at all. Data-release radios carry no labels."""
    from playwright.async_api import async_playwright
    from agents.apply_engine.orchestrator import answer_profile_questions
    html = """
    <html><head><style>.hidden{display:none}</style></head><body>
    <div class="field required"><label class="titlelabel radiolabel">Anrede</label>
      <div class="radioGroup">
        <div class="ui radio checkbox"><input type="radio" id="F" name="salutation" class="hidden"><label for="F">Frau</label></div>
        <div class="ui radio checkbox"><input type="radio" id="M" name="salutation" class="hidden"><label for="M">Herr</label></div>
      </div></div>
    <div class="field required"><label class="titlelabel">Datenfreigabe</label>
      <div class="ui radio checkbox"><input type="radio" name="data_release_agreed" class="hidden"><label>Ich bin damit einverstanden, dass meine Daten auch über eine konkrete Stellenbesetzung hinaus gespeichert werden.</label></div>
      <div class="ui radio checkbox"><input type="radio" name="data_release_agreed" class="hidden"><label>Ich möchte, dass meine Daten nach dem aktuellen Bewerbungsverfahren gelöscht werden.</label></div>
    </div>
    <div class="form-group"><label class="control-label">Salutation</label>
      <div class="btn-group">
        <label class="btn" uib-btn-radio="'mr'" onclick="this.classList.add('active')">Mr.</label>
        <label class="btn" uib-btn-radio="'ms'" onclick="this.classList.add('active')">Ms.</label>
      </div></div>
    </body></html>"""
    async with async_playwright() as pw:
        browser = await pw.chromium.launch(headless=True)
        page = await browser.new_page()
        await page.set_content(html)
        log = []
        await answer_profile_questions(page, {"salutation": "Mr", "data_retention": "delete"}, log)
        state = await page.evaluate("""() => ({
            herr: document.getElementById('M').checked,
            release: Array.from(document.querySelectorAll('input[name=data_release_agreed]')).map(r => r.checked),
            mr: document.querySelector('.btn-group label.btn').classList.contains('active')})""")
        await browser.close()
    assert state["herr"] is True, log
    assert state["release"] == [False, True], log
    assert state["mr"] is True, log
