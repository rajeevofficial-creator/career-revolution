"""
Workday account screens — identical on every tenant (Novartis, Lonza, Julius
Baer ...). Selectors recorded from the live Lonza tenant on 2026-11-30, all by
`data-automation-id`:

  Sign in        email  password  signInSubmitButton  createAccountLink  forgotPasswordLink
  Create account email  password  verifyPassword  createAccountCheckbox (some tenants)
                 createAccountSubmitButton  signInLink
  Both           click_filter — an overlay covering the submit button; clicking it submits
                 beecatcher  — a HONEYPOT. Never filled: a value there marks the session a bot.
"""

from __future__ import annotations

from typing import List

from agents.apply_engine.playbooks.base import AuthOutcome, AuthPlaybook, classify_messages

_D = '[data-automation-id="{}"]'


def d(name: str) -> str:
    return _D.format(name)


class WorkdayPlaybook(AuthPlaybook):
    platform = "workday"

    async def screen(self, page) -> str:
        try:
            if await page.locator(d("createAccountSubmitButton") + ":visible").count():
                return "register"
            if await page.locator(d("signInSubmitButton") + ":visible").count():
                return "signin"
        except Exception:
            pass
        return "other"

    async def go_to_register(self, page) -> bool:
        ok = await self._click_first(page, [d("createAccountLink")])
        if ok:
            await page.wait_for_timeout(2500)
        return ok and await self.screen(page) == "register"

    async def go_to_sign_in(self, page) -> bool:
        ok = await self._click_first(page, [d("signInLink"), d("utilityButtonSignIn")])
        if ok:
            await page.wait_for_timeout(2500)
        return ok and await self.screen(page) == "signin"

    async def _submit(self, page, button: str) -> None:
        # The visible button sits under a click_filter overlay; the overlay is the target.
        overlay = page.locator(d("click_filter") + ":visible")
        if await overlay.count():
            await overlay.last.click()
        else:
            await self._click_first(page, [d(button)])

    async def sign_in(self, page, username: str, password: str, log: List[str]) -> AuthOutcome:
        if not (await self._fill(page, d("email"), username) and await self._fill(page, d("password"), password)):
            return AuthOutcome("error", "sign-in fields not found")
        await self._submit(page, "signInSubmitButton")
        await page.wait_for_timeout(5000)
        msgs = await self.messages(page)
        cls = classify_messages(msgs)
        if await self.screen(page) == "signin":
            log.append(f"[workday] sign-in rejected: {' | '.join(msgs)[:200] or 'still on the sign-in panel'}")
            return AuthOutcome(cls or "invalid_credentials", " | ".join(msgs)[:300])
        if cls == "needs_verification":
            return AuthOutcome("needs_verification", " | ".join(msgs)[:300])
        log.append("[workday] signed in")
        return AuthOutcome("ok")

    async def register(self, page, app_data: dict, username: str, password: str, log: List[str]) -> AuthOutcome:
        ok = all([
            await self._fill(page, d("email"), username),
            await self._fill(page, d("password"), password),
            await self._fill(page, d("verifyPassword"), password),
        ])
        if not ok:
            return AuthOutcome("error", "create-account fields not found")
        try:
            cb = page.locator(d("createAccountCheckbox")).first
            if await cb.count() and not await cb.is_checked():
                await cb.check()
        except Exception:
            pass
        await self._submit(page, "createAccountSubmitButton")
        await page.wait_for_timeout(6000)
        msgs = await self.messages(page)
        cls = classify_messages(msgs)
        if await self.screen(page) == "register":
            log.append(f"[workday] create account refused: {' | '.join(msgs)[:220]}")
            return AuthOutcome(cls or "error", " | ".join(msgs)[:300])
        log.append("[workday] account created")
        return AuthOutcome("needs_verification" if cls == "needs_verification" else "ok", " | ".join(msgs)[:300])

    async def request_reset(self, page, username: str, log: List[str]) -> bool:
        if await self.screen(page) != "signin" and not await self.go_to_sign_in(page):
            return False
        if not await self._click_first(page, [d("forgotPasswordLink")]):
            return False
        await page.wait_for_timeout(2500)
        if not await self._fill(page, d("email"), username):
            return False
        overlay = page.locator(d("click_filter") + ":visible")
        if await overlay.count():
            await overlay.last.click()
        else:
            await self._click_first(page, [d("resetPasswordSubmitButton"), 'button:has-text("Reset")',
                                           'button:has-text("Submit")'])
        await page.wait_for_timeout(3500)
        log.append("[workday] password reset requested")
        return True
