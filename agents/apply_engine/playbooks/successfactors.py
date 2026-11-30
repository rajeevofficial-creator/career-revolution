"""
SAP SuccessFactors account screens — same on every tenant (EY, Swiss Re,
Clariant, Endress+Hauser, Nestlé ...). Selectors recorded from the live EY
tenant on 2026-11-30:

  Sign in        #username  #password  form button "Sign In"
                 "Forgot your password?"  "Create an account"
  Create account #fbclc_userName  #fbclc_emailConf  #fbclc_pwd  #fbclc_pwdConf
                 #fbclc_fName  #fbclc_lName  #fbclc_ituCode  #fbclc_phoneNumber
                 #fbclc_country  a#dataPrivacyId (modal)  #fbclc_createAccountButton
"""

from __future__ import annotations

import re
from typing import List

from agents.apply_engine.playbooks.base import AuthOutcome, AuthPlaybook, classify_messages


def split_phone(phone: str):
    """'+41 79 928 86 70' -> ('41', '79 928 86 70'). Country code only when explicit."""
    p = (phone or "").strip()
    m = re.match(r"^\+(\d{1,3})[\s\-/]*(.*)$", p)
    if m:
        return m.group(1), m.group(2).strip()
    m = re.match(r"^00(\d{1,3})[\s\-/]*(.*)$", p)
    if m:
        return m.group(1), m.group(2).strip()
    return None, p


class SuccessFactorsPlaybook(AuthPlaybook):
    platform = "successfactors"

    async def screen(self, page) -> str:
        try:
            if await page.locator("#fbclc_userName:visible, #fbclc_createAccountButton:visible").count():
                return "register"
            if await page.locator("#username:visible").count() and await page.locator("#password:visible").count():
                return "signin"
        except Exception:
            pass
        return "other"

    async def go_to_register(self, page) -> bool:
        ok = await self._click_first(page, ['a:has-text("Create an account")', 'a:has-text("Create Account")',
                                            'a:has-text("Konto erstellen")', 'a:has-text("Créer un compte")'])
        if ok:
            await page.wait_for_timeout(3500)
        return ok and await self.screen(page) == "register"

    async def go_to_sign_in(self, page) -> bool:
        ok = await self._click_first(page, ['a:has-text("Please sign in")', 'a:has-text("Sign in")', 'a:has-text("Sign In")',
                                            'a:has-text("Anmelden")', 'a:has-text("Connexion")'])
        if ok:
            await page.wait_for_timeout(3500)
        return ok and await self.screen(page) == "signin"

    async def sign_in(self, page, username: str, password: str, log: List[str]) -> AuthOutcome:
        if not (await self._fill(page, "#username", username) and await self._fill(page, "#password", password)):
            return AuthOutcome("error", "sign-in fields not found")
        clicked = await self._click_first(page, ['form:has(#password) button[type="submit"]',
                                                 'form:has(#password) input[type="submit"]',
                                                 'button:has-text("Sign In"):not([id^="cookie"])'])
        if not clicked:
            await page.locator("#password").press("Enter")
        await page.wait_for_timeout(5000)
        msgs = await self.messages(page)
        cls = classify_messages(msgs)
        if await self.screen(page) == "signin":
            log.append(f"[successfactors] sign-in rejected: {' | '.join(msgs)[:200] or 'still on the sign-in page'}")
            return AuthOutcome(cls or "invalid_credentials", " | ".join(msgs)[:300])
        if cls == "needs_verification":
            return AuthOutcome("needs_verification", " | ".join(msgs)[:300])
        log.append("[successfactors] signed in")
        return AuthOutcome("ok")

    async def register(self, page, app_data: dict, username: str, password: str, log: List[str]) -> AuthOutcome:
        from app.services.portal_answers import choose_option, _country_of

        first, last = app_data.get("first_name") or "", app_data.get("last_name") or ""
        filled = [
            await self._fill(page, "#fbclc_userName", username),
            await self._fill(page, "#fbclc_emailConf", username),
            await self._fill(page, "#fbclc_pwd", password),
            await self._fill(page, "#fbclc_pwdConf", password),
            await self._fill(page, "#fbclc_fName", first),
            await self._fill(page, "#fbclc_lName", last),
        ]
        if not all(filled[:4]):
            return AuthOutcome("error", "create-account fields not found")
        code, national = split_phone(app_data.get("phone") or "")
        if code:
            await self._select_by(page, "#fbclc_ituCode", lambda opts: next(
                (i for i, o in enumerate(opts) if f"(+{code})" in o), None))
        if national:
            await self._fill(page, "#fbclc_phoneNumber", national)
        country = _country_of(app_data.get("location")) or _country_of(app_data.get("desired_location"))
        if country:
            await self._select_by(page, "#fbclc_country", lambda opts: choose_option([country], opts))

        # Tenant-specific extra questions (e.g. Nestlé's "Geographical Location")
        # are answered by the same profile pass every form step uses.
        try:
            from agents.apply_engine.orchestrator import answer_profile_questions
            await answer_profile_questions(page, app_data, log)
        except Exception:
            pass

        await self._acknowledge_privacy(page, log)
        if not await self._click_first(page, ["#fbclc_createAccountButton", 'button:has-text("Create Account")']):
            return AuthOutcome("error", "Create Account button not found")
        await page.wait_for_timeout(6000)
        msgs = await self.messages(page)
        cls = classify_messages(msgs)
        if await self.screen(page) == "register":
            log.append(f"[successfactors] create account refused: {' | '.join(msgs)[:220]}")
            return AuthOutcome(cls or "error", " | ".join(msgs)[:300])
        log.append("[successfactors] account created")
        return AuthOutcome("needs_verification" if cls == "needs_verification" else "ok", " | ".join(msgs)[:300])

    async def request_reset(self, page, username: str, log: List[str]) -> bool:
        if await self.screen(page) != "signin" and not await self.go_to_sign_in(page):
            return False
        if not await self._click_first(page, ['a:has-text("Forgot your password")', 'a:has-text("Passwort vergessen")',
                                              'a:has-text("Mot de passe oublié")']):
            return False
        await page.wait_for_timeout(3500)
        ok = await self._fill(page, 'input[type="email"]:visible, #username:visible, input[name*="mail" i]:visible, input[type="text"]:visible', username)
        if not ok:
            return False
        await self._click_first(page, ['button[type="submit"]:not([id^="cookie"])', 'input[type="submit"]',
                                       'button:has-text("Submit")', 'button:has-text("Reset")', 'button:has-text("Send")'])
        await page.wait_for_timeout(3500)
        log.append("[successfactors] password reset requested")
        return True

    # -- internals ----------------------------------------------------------
    @staticmethod
    async def _select_by(page, selector: str, chooser) -> bool:
        loc = page.locator(selector).first
        try:
            if not await loc.count():
                return False
            opts = await loc.evaluate("s => Array.from(s.options).map(o => (o.text || '').trim())")
            idx = chooser(opts)
            if idx is None:
                return False
            await loc.select_option(index=idx)
            return True
        except Exception:
            return False

    async def _acknowledge_privacy(self, page, log: List[str]) -> None:
        try:
            link = page.locator("a#dataPrivacyId").first
            if await link.count() and await link.is_visible():
                await link.click()
                await page.wait_for_timeout(1500)
                if await self._click_first(page, ['button[id^="dlgButton_"]:has-text("Acknowledge")',
                                                  'button[id^="dlgButton_"]:has-text("Accept")',
                                                  'button[id^="dlgButton_"]:has-text("Agree")',
                                                  '[role="dialog"] button:has-text("Acknowledge")',
                                                  '[role="dialog"] button:has-text("Accept")',
                                                  '[role="dialog"] button:has-text("I agree")']):
                    log.append("[successfactors] data privacy statement acknowledged")
                    await page.wait_for_timeout(800)
        except Exception:
            pass
