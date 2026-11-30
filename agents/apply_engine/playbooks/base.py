"""Shared playbook machinery: outcomes, portal-message classification, honeypots."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import List, Optional

#: What a portal's own message means. Ordered: the first matching class wins.
#: Data, not logic (§0.1) — EN/DE/FR wording.
MESSAGE_CLASSES = [
    ("captcha", ["not a robot", "captcha", "recaptcha", "kein roboter", "pas un robot"]),
    ("locked", ["account is locked", "account has been locked", "temporarily locked", "too many attempts",
                "too many failed", "konto gesperrt", "compte bloqué"]),
    ("account_exists", ["already exists", "already registered", "already in use", "already have an account",
                        "account with this email", "bereits registriert", "existiert bereits", "bereits vergeben",
                        "déjà utilisé", "existe déjà"]),
    ("invalid_credentials", ["invalid email address or password", "invalid username or password",
                             "incorrect password", "wrong password", "email address or password",
                             "credentials are incorrect", "sign in failed", "login failed",
                             "falsches passwort", "ungültige", "mot de passe incorrect"]),
    ("password_policy", ["password must", "password should", "password does not meet", "passwort muss",
                         "le mot de passe doit"]),
    ("needs_verification", ["verify your email", "verification email", "confirm your email", "activate your account",
                            "check your email", "bestätigen sie ihre", "e-mail bestätigen", "vérifiez votre"]),
]


def classify_messages(texts: List[str]) -> Optional[str]:
    blob = " ".join(t for t in texts if t).lower()
    for cls, words in MESSAGE_CLASSES:
        if any(w in blob for w in words):
            return cls
    return None


#: Bot traps. Workday renders `data-automation-id="beecatcher"` on its account
#: screens: a field no human sees. Filling it marks the session as a bot and the
#: registration is silently rejected.
HONEYPOT_RE = re.compile(r"(beecatcher|honeypot|hpot|^hp_|_hp$|leave.?this.?empty|do.?not.?fill)", re.I)


def is_honeypot(*attrs: Optional[str]) -> bool:
    return any(a and HONEYPOT_RE.search(a) for a in attrs)


@dataclass
class AuthOutcome:
    # ok | needs_verification | account_exists | invalid_credentials | captcha |
    # locked | password_policy | error | not_applicable
    status: str
    message: str = ""


_MESSAGE_SELECTORS = (
    '[role="alert"], [aria-live="assertive"], .fbclc_error, .rcmError, .errorMessage, '
    '[data-automation-id="errorMessage"], [data-automation-id="alertMessage"], .error, .alert-danger'
)


class AuthPlaybook:
    """Override the selectors / steps per platform."""

    platform = "generic"

    async def screen(self, page) -> str:            # "signin" | "register" | "other"
        return "other"

    async def go_to_register(self, page) -> bool:
        return False

    async def go_to_sign_in(self, page) -> bool:
        return False

    async def sign_in(self, page, username: str, password: str, log: List[str]) -> AuthOutcome:
        return AuthOutcome("not_applicable")

    async def register(self, page, app_data: dict, username: str, password: str, log: List[str]) -> AuthOutcome:
        return AuthOutcome("not_applicable")

    async def request_reset(self, page, username: str, log: List[str]) -> bool:
        return False

    async def set_new_password(self, page, new_password: str, log: List[str]) -> bool:
        """On the page a reset e-mail's link opens: fill every visible password
        field and submit. Generic — reset pages are simple on every platform."""
        try:
            fields = page.locator('input[type="password"]:visible')
            n = await fields.count()
            if n == 0:
                return False
            for i in range(n):
                await fields.nth(i).fill(new_password)
            for sel in ('button[type="submit"]:visible', 'input[type="submit"]:visible',
                        'button:has-text("Submit"):visible', 'button:has-text("Save"):visible',
                        'button:has-text("Reset"):visible', 'button:has-text("Change"):visible',
                        '[data-automation-id="click_filter"]'):
                btn = page.locator(sel).first
                if await btn.count():
                    await btn.click()
                    break
            await page.wait_for_timeout(3500)
            msgs = await self.messages(page)
            if classify_messages(msgs) == "password_policy":
                log.append(f"[{self.platform}] new password refused by policy: {' | '.join(msgs)[:150]}")
                return False
            return True
        except Exception as e:
            log.append(f"[{self.platform}] could not set the new password: {e}")
            return False

    async def messages(self, page) -> List[str]:
        try:
            return await page.evaluate(
                "(sel) => Array.from(document.querySelectorAll(sel)).filter(e => e.offsetParent !== null)"
                ".map(e => (e.innerText || '').trim()).filter(t => t && t.length < 400).slice(0, 8)",
                _MESSAGE_SELECTORS,
            )
        except Exception:
            return []

    # -- helpers ------------------------------------------------------------
    @staticmethod
    async def _fill(page, selector: str, value: str) -> bool:
        if value is None:
            return False
        loc = page.locator(selector).first
        try:
            if await loc.count() and await loc.is_visible():
                attrs = await loc.evaluate("e => [e.name, e.id, e.getAttribute('data-automation-id')]")
                if is_honeypot(*attrs):
                    return False
                await loc.fill(str(value))
                return True
        except Exception:
            return False
        return False

    @staticmethod
    async def _click_first(page, selectors) -> bool:
        for sel in selectors:
            loc = page.locator(sel).first
            try:
                if await loc.count() and await loc.is_visible():
                    await loc.click()
                    return True
            except Exception:
                continue
        return False
