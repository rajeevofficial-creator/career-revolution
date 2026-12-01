"""
LinkedIn Browser Service — authenticated Playwright session.

Design principles:
- One session per user (cookies stored encrypted in DB).
- Human-like pacing: random delays, natural scroll before click.
- Login only when cookies are missing or expired; reuse otherwise.
- Never run multiple concurrent requests within the same session.
"""

import asyncio
import json
import os
import logging
import random
import re
from datetime import datetime, timedelta

from playwright_stealth import Stealth

_stealth = Stealth()
from typing import Any, Dict, List, Optional, Tuple

from sqlalchemy.orm import Session

from app.models.database import LinkedInSession, LinkedInJob
from app.services.linkedin_capture import CaptureStats, assess_capture_health, resolve_card_fields
from app.utils.security import encrypt_value, decrypt_value

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Stealth browser configuration
# ---------------------------------------------------------------------------
_STEALTH_ARGS = [
    "--disable-blink-features=AutomationControlled",
    "--no-sandbox",
    "--disable-dev-shm-usage",
    "--disable-infobars",
    "--disable-extensions",
    "--disable-gpu",
    "--window-size=1280,900",
    "--lang=en-US,en",
    # Prevent navigator.plugins from being empty (common bot signal)
    "--use-fake-ui-for-media-stream",
    # Match a real Chrome install more closely
    "--disable-features=IsolateOrigins,site-per-process",
]

_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/124.0.0.0 Safari/537.36"
)

# JS injected into every page to mask automation fingerprints
_STEALTH_INIT_SCRIPT = """
// Hide webdriver
Object.defineProperty(navigator, 'webdriver', {get: () => undefined});

// Fake plugin list (headless Chrome has 0 plugins — a strong bot signal)
Object.defineProperty(navigator, 'plugins', {
    get: () => [
        {name:'Chrome PDF Plugin', filename:'internal-pdf-viewer', description:'Portable Document Format'},
        {name:'Chrome PDF Viewer', filename:'mhjfbmdgcfjbbpaeojofohoefgiehjai', description:''},
        {name:'Native Client', filename:'internal-nacl-plugin', description:''},
    ]
});

// Non-zero language list
Object.defineProperty(navigator, 'languages', {get: () => ['en-US', 'en', 'de']});

// Chrome object present in real browsers
window.chrome = window.chrome || {runtime: {}};

// Prevent iframe contentWindow detection
const origQuery = window.navigator.permissions.query;
window.navigator.permissions.query = (params) =>
    (params.name === 'notifications')
        ? Promise.resolve({state: Notification.permission})
        : origQuery(params);
"""

# Cookies are considered stale after 25 days (LinkedIn sessions ~30 days)
SESSION_TTL_DAYS = 25

# Minimum gap between fetch calls — don't hammer LinkedIn
_MIN_FETCH_INTERVAL_MINUTES = 30

#: LinkedIn runs on its own like every other source (found 2026-12-01: it ran
#: only when a button was clicked, and had produced nothing for 18 days).
LINKEDIN_FETCH_EVERY_HOURS = 24
#: No successful fetch for this long is a banner condition.
LINKEDIN_STALE_AFTER_DAYS = 3
#: After a failed sign-in, wait this long before the scheduler tries again —
#: repeated failed logins are how an account gets locked.
LINKEDIN_RETRY_AFTER_FAILED_LOGIN_HOURS = 24


#: The one browser identity under which LinkedIn session cookies may be used.
#: A session cookie presented by a browser with another fingerprint is treated
#: as hijacked and revoked: on 2026-12-01 the portal probe (other user agent, no
#: stealth) and a diagnostic each presented the session, and LinkedIn ended it —
#: /feed/ redirected to /login and deleted li_at. The apply run used a random
#: user agent for LinkedIn jobs. Everything that injects LinkedIn cookies uses
#: these options and the init script below.
LINKEDIN_CONTEXT_OPTIONS = {
    "user_agent": _USER_AGENT,
    "locale": "en-US",
    "timezone_id": "Europe/Zurich",
}


async def apply_linkedin_identity(context, cookies) -> None:
    """Make a Playwright context present LinkedIn cookies as the LinkedIn service
    does: same init script, then the cookies. The context must have been created
    with LINKEDIN_CONTEXT_OPTIONS."""
    await context.add_init_script(_STEALTH_INIT_SCRIPT)
    if cookies:
        await context.add_cookies(cookies)

def scheduled_fetch_verdict(row, now) -> Tuple[bool, bool]:
    """(fetch now?, stale?) for one stored session. Pure, so a test can pin it."""
    if row is None or not (row.cookies_enc or (row.linkedin_email_enc and row.linkedin_pw_enc)):
        return False, False
    last = row.last_fetch_at
    stale = last is None or (now - last) > timedelta(days=LINKEDIN_STALE_AFTER_DAYS)
    due = last is None or (now - last) >= timedelta(hours=LINKEDIN_FETCH_EVERY_HOURS)
    if due and credentials_rejected(row.session_message or ""):
        due = False   # never retried until the user saves new credentials
    if due and row.session_state == "login_failed" and row.session_checked_at and \
            (now - row.session_checked_at) < timedelta(hours=LINKEDIN_RETRY_AFTER_FAILED_LOGIN_HOURS):
        due = False
    return due, stale

# LinkedIn geoId per country. Deliberately sparse: a wrong geoId returns
# another country's jobs with no error, so only ids confirmed against live
# LinkedIn belong here. Countries not listed fall back to the `location=`
# query parameter, which LinkedIn resolves from the country name.
LINKEDIN_GEO_IDS = {
    "Switzerland": "106693272",
}


async def _human_delay(lo: float = 1.2, hi: float = 3.0):
    await asyncio.sleep(random.uniform(lo, hi))


async def _human_scroll(page, rounds: int = 3, px: int = 700):
    """Scroll with slight randomness, like a person reading down the page."""
    for _ in range(rounds):
        delta = px + random.randint(-150, 150)
        await page.mouse.wheel(0, delta)
        await _human_delay(0.8, 1.8)


async def _human_click_more(page):
    """Try to find and click 'Show more' button to expand job description."""
    show_more_selectors = [
        "button.jobs-description__footer-button",
        "button.show-more-less-html__button",
        ".jobs-description__content button.artdeco-button--muted",
        "button[aria-label='Show more description']",
        "button[data-testid='expandable-text-button']"
    ]
    for selector in show_more_selectors:
        try:
            btn = await page.query_selector(selector)
            if btn and await btn.is_visible():
                # Move mouse to button first
                box = await btn.bounding_box()
                if box:
                    await page.mouse.move(
                        box["x"] + box["width"] / 2 + random.uniform(-5, 5),
                        box["y"] + box["height"] / 2 + random.uniform(-5, 5)
                    )
                    await asyncio.sleep(random.uniform(0.3, 0.8))
                
                await btn.click()
                logger.info(f"[LinkedIn] Clicked 'Show more' button ({selector})")
                await asyncio.sleep(random.uniform(1.0, 2.0))
                return True
        except Exception:
            continue
    return False


async def _slow_type(page, selector: str, text: str):
    """Type into a field character-by-character with human-like timing."""
    await page.click(selector)
    for ch in text:
        await page.keyboard.type(ch)
        await asyncio.sleep(random.uniform(0.05, 0.18))



#: Where a signed-in session lands. Data, not branches.
_SIGNED_IN_PATHS = ("/feed", "/mynetwork", "/jobs", "/in/", "/messaging", "/notifications")


def _is_signed_in_url(url: str) -> bool:
    from urllib.parse import urlparse
    path = urlparse(url or "").path or ""
    return any(path.startswith(p) or p in path for p in _SIGNED_IN_PATHS)


async def _has_session_cookie(ctx) -> bool:
    """True when LinkedIn has issued its authenticated-session cookie (li_at)."""
    try:
        return any(c.get("name") == "li_at" and c.get("value") for c in await ctx.cookies("https://www.linkedin.com"))
    except Exception:
        return False


async def _settled_url(page, timeout_s: float = 12.0) -> str:
    """The URL once LinkedIn has finished redirecting: wait for the document to
    load and for the transient login-submit step to pass."""
    deadline = asyncio.get_event_loop().time() + timeout_s
    url = page.url
    while asyncio.get_event_loop().time() < deadline:
        try:
            await page.wait_for_load_state("domcontentloaded", timeout=4000)
        except Exception:
            pass
        url = page.url
        if "login-submit" not in url:
            return url
        await asyncio.sleep(0.8)
    return url


async def _first_present(page, selectors):
    """First selector present on the page; a page navigating mid-read is
    'not found', never a crash."""
    for sel in selectors:
        try:
            el = await page.query_selector(sel)
            if el:
                return el
        except Exception:
            return None
    return None


#: Card lines that are LinkedIn metadata, never a company or a location.
#: Multilingual, as data (§0.1).
_CARD_META = re.compile(
    r"(?i)^(promoted|gesponsert|sponsorisé|sponsorizzato|easy apply|einfach bewerben|candidature simplifiée|"
    r"viewed|angesehen|vu|applied|beworben|actively recruiting|aktiv auf der suche|be an early applicant|"
    r"\d+\s*(applicants?|bewerbungen|candidatures)|.*\b(ago|vor)\b.*|\d+\s*(min|h|d|w|mo)\b.*|"
    r"(with|mit) verification|.*\bverified\b.*|your profile matches.*|.*school alum.*|.*connections? work here.*|"
    r"\d+\s*(alumni|connection).*|reposted.*|neu veröffentlicht.*|response insights.*|top applicant.*|"
    r"on-site|hybrid|remote|vor ort|homeoffice|teletravail|télétravail)$")


#: Words that make a whole card line metadata wherever they appear in it.
#: Live 2026-12-01: "Promoted by hirer · No response insights available yet" was
#: stored as a job's location, because only a bare "Promoted" line was matched.
_CARD_META_WORDS = re.compile(
    r"(?i)(?<![a-zäöüéèàç])(promoted|gesponsert|sponsoris\w*|response insights|responses managed|"
    r"applicants?|bewerbungen|candidatures|easy apply|einfach bewerben|viewed|angesehen|alumni|"
    r"connections?|kontakte|verification|verifiziert|actively recruiting|aktiv|top applicant|"
    r"managed off linkedin|reposted|neu veröffentlicht)(?![a-zäöüéèàç])")


def looks_like_card_metadata(line: str) -> bool:
    line = " ".join(str(line or "").split())
    return bool(line) and (bool(_CARD_META.match(line)) or bool(_CARD_META_WORDS.search(line)))


def company_and_location_from_card_lines(lines, title: str):
    """
    (company, location) from a job card's visible text, in reading order:
    title, company, location, then metadata.

    LinkedIn changed its card markup in November 2026; every job captured since
    stored company "Unknown" because no class selector matched. Reading order is
    the one thing every layout shares. A line repeating the title (LinkedIn
    renders it twice, once for screen readers) or a metadata phrase is skipped.
    Returns ("", "") rather than guessing.
    """
    t = (title or "").strip().lower()
    cleaned = []
    for raw in lines or []:
        line = " ".join(str(raw).split())
        low = line.lower()
        if not line or len(line) > 120:
            continue
        if t and (low == t or low.startswith(t) or t.startswith(low)):
            continue
        if looks_like_card_metadata(line):
            continue
        if cleaned and cleaned[-1].lower() == low:
            continue
        cleaned.append(line)
    company = cleaned[0] if cleaned else ""
    location = cleaned[1] if len(cleaned) > 1 else ""
    return company, location


def _evidence_path(user_id: int, name: str) -> str:
    """Private, per-user location for login evidence (§0.11/§0.12). It used to be
    the git-tracked scratch/ folder: a picture of a sign-in page, in the repo."""
    folder = os.path.join("uploads", str(user_id), "linkedin")
    os.makedirs(folder, exist_ok=True)
    return os.path.join(folder, name)


async def _capture_login_evidence(page, user_id: int) -> str:
    """Screenshot plus the page's message; best-effort. A known rejection phrase
    anywhere on the page outranks the opening text, which is only the header —
    LinkedIn's "Falsche E-Mail-Adresse oder falsches Passwort" sits below the
    form and matched none of the error selectors (2026-12-01)."""
    try:
        await page.screenshot(path=_evidence_path(user_id, "login_unexpected.png"), full_page=True)
    except Exception:
        pass
    try:
        text = " ".join((await page.inner_text("body")).split())
    except Exception:
        return ""
    low = text.lower()
    for phrase in CREDENTIAL_REJECTED_PHRASES:
        i = low.find(phrase)
        if i >= 0:
            return text[i:i + 120]
    return text[:240]


#: Wrong-credential messages, in the languages LinkedIn serves. Data, not logic.
CREDENTIAL_REJECTED_PHRASES = (
    "falsche e-mail-adresse oder falsches passwort", "falsches passwort", "wrong email or password",
    "that's not the right password", "wrong password", "incorrect password", "couldn't find a linkedin account",
    "adresse e-mail ou mot de passe incorrect", "mot de passe incorrect", "password errata", "e-mail o password errat",
)


def credentials_rejected(message: str) -> bool:
    low = (message or "").lower()
    return any(p in low for p in CREDENTIAL_REJECTED_PHRASES) or "rejected the stored e-mail or password" in low


class LinkedInBrowserService:
    """
    Manages a Playwright browser session for one LinkedIn user account.
    All public methods are async; call them one at a time (no parallel use).
    """

    # ------------------------------------------------------------------
    # Session management
    # ------------------------------------------------------------------

    def _record_session_state(self, db: Session, user_id: int,
                              state: str, message: str) -> None:
        """Persist the observed session state so the UI can surface it."""
        row = db.query(LinkedInSession).filter(LinkedInSession.user_id == user_id).first()
        if not row:
            return
        row.session_state = state
        row.session_message = (message or "")[:500]
        row.session_checked_at = datetime.utcnow()
        # A session LinkedIn will not accept is not a valid session, whatever
        # its age. Marking it invalid is what drives the reconnect banner.
        if state not in ("authenticated", "checking"):
            row.is_valid = False
        db.commit()
        if state == "checking":
            return
        # The banner, not only the log (§0.8). CLAUDE.md listed "LinkedIn session
        # invalid" as a banner condition; nothing raised it, and LinkedIn
        # produced no jobs for 18 days without a word (found 2026-12-01).
        try:
            from app.services.system_issues import raise_issue, resolve_issue
            if state == "authenticated":
                resolve_issue(db, "linkedin_session")
            else:
                raise_issue(db, "linkedin_session", "LinkedIn is not fetching jobs",
                            f"{message[:300]} Reconnect under LinkedIn > Session, or update the stored "
                            "LinkedIn credentials.", severity="warning")
            db.commit()
        except Exception:
            pass

    async def verify_login(self, db: Session, user_id: int) -> Tuple[bool, str]:
        """
        Sign in once and record the outcome, for the page to show within seconds.

        Marks the session "checking" first, so a poller can tell "not finished"
        from the previous result. A rejected password is recorded in the words
        `credentials_rejected()` recognises, which pauses automatic retries.
        """
        self._record_session_state(db, user_id, "checking", "Checking the LinkedIn sign-in…")
        try:
            ok, msg = await self.login(db, user_id)
        except Exception as e:
            ok, msg = False, f"Browser error: {e}"
        if not ok:
            self._record_session_state(db, user_id, "login_failed", msg)
        return ok, msg

    def _report_capture_health(self, db: Session, row) -> None:
        """Measure this fetch's capture and put a degradation on the banner (§0.8).
        A diagnostic never breaks the fetch it describes."""
        stats = getattr(self, "_capture_stats", None)
        if stats is None:
            return
        try:
            from app.services.system_issues import raise_issue, resolve_issue
            to_raise, to_resolve = assess_capture_health(stats)
            for code, severity, title, detail in to_raise:
                raise_issue(db, code, title, detail[:480], severity=severity)
            for code in to_resolve:
                resolve_issue(db, code)
            row.capture_health = json.dumps({**stats.as_dict(), "checked_at": datetime.utcnow().isoformat(),
                                             "issues": [c for c, *_ in to_raise]})
            db.commit()
        except Exception as e:
            logger.warning(f"[LinkedIn] capture health not recorded: {e}")

    def session_status(self, db: Session, user_id: int) -> Dict:
        """
        Return connection status for the frontend.

        `degraded` is the important one: credentials are stored and login may
        even have succeeded once, but the last real use showed LinkedIn serving
        the logged-out page. Results in that state are generic — no personalised
        recommendations, Easy Apply flags or network overlap — so the UI must
        say so rather than showing a reassuring green "Connected".
        """
        row = db.query(LinkedInSession).filter(LinkedInSession.user_id == user_id).first()
        has_credentials = (
            row is not None
            and row.linkedin_email_enc is not None
            and row.linkedin_pw_enc is not None
        )

        try:
            capture_health = json.loads(row.capture_health) if row and getattr(row, "capture_health", None) else None
        except Exception:
            capture_health = None
        base = {
            "capture_health": capture_health,
            "has_credentials": has_credentials,
            "session_state": getattr(row, "session_state", None) if row else None,
            "session_message": getattr(row, "session_message", None) if row else None,
            "session_checked_at": (
                row.session_checked_at.isoformat()
                if row and getattr(row, "session_checked_at", None) else None
            ),
        }

        if not row or not row.is_valid:
            return {
                **base,
                "connected": False,
                "stale": False,
                "degraded": bool(row and row.session_state in ("public", "wall", "login_failed")),
                "profile_name": row.profile_name if row else None,
                "last_fetch": row.last_fetch_at.isoformat() if row and row.last_fetch_at else None,
            }

        stale = (
            not row.last_login_at
            or datetime.utcnow() - row.last_login_at > timedelta(days=SESSION_TTL_DAYS)
        )
        degraded = row.session_state in ("public", "wall", "login_failed")
        return {
            **base,
            "connected": not stale and not degraded,
            "stale": stale,
            "degraded": degraded,
            "profile_name": row.profile_name,
            "profile_url": row.profile_url,
            "last_login": row.last_login_at.isoformat() if row.last_login_at else None,
            "last_fetch": row.last_fetch_at.isoformat() if row.last_fetch_at else None,
        }

    def save_credentials(self, db: Session, user_id: int, email: str, password: str):
        """Encrypt and persist LinkedIn credentials (does NOT log in yet) and sync to AutoApplyCredential."""
        from app.models.database import AutoApplyCredential
        row = db.query(LinkedInSession).filter(LinkedInSession.user_id == user_id).first()
        if not row:
            row = LinkedInSession(user_id=user_id)
            db.add(row)
        # Invalidate the session only when the credentials actually changed.
        # Every settings save used to set is_valid=False while session_state
        # still read "authenticated" — the UI said connected, the next fetch had
        # to sign in again. Compared in memory; nothing is logged.
        def _same(enc, plain):
            try:
                return bool(enc) and decrypt_value(enc) == plain
            except Exception:
                return False
        changed = not (_same(row.linkedin_email_enc, email) and _same(row.linkedin_pw_enc, password))
        row.linkedin_email_enc = encrypt_value(email)
        row.linkedin_pw_enc = encrypt_value(password)
        if changed:
            row.is_valid = False
            row.session_state = "credentials_changed"
            row.session_message = "New LinkedIn credentials saved; the next fetch signs in with them."

        # Keep AutoApplyCredential in sync so Auto-Apply & LinkedIn share one credential set
        aa_creds = db.query(AutoApplyCredential).filter(AutoApplyCredential.user_id == user_id).first()
        if not aa_creds:
            aa_creds = AutoApplyCredential(user_id=user_id)
            db.add(aa_creds)
        if email:
            aa_creds.linkedin_username = email
        if password:
            aa_creds.linkedin_password_enc = encrypt_value(password)
        aa_creds.updated_at = datetime.utcnow()

        db.commit()

    def disconnect(self, db: Session, user_id: int):
        """Clear session — user will need to reconnect."""
        row = db.query(LinkedInSession).filter(LinkedInSession.user_id == user_id).first()
        if row:
            row.cookies_enc = None
            row.is_valid = False
            row.profile_name = None
            db.commit()

    def import_cookie_session(self, db: Session, user_id: int, li_at_cookie: str, email: str = "") -> Tuple[bool, str]:
        """Import a valid li_at cookie directly into LinkedInSession for instant 2FA bypass."""
        li_at_cookie = (li_at_cookie or "").strip().strip('"').strip("'")
        if (
            not li_at_cookie
            or len(li_at_cookie) < 25
            or "TEST_" in li_at_cookie.upper()
            or "SAMPLE" in li_at_cookie.upper()
        ):
            return False, "Invalid li_at cookie value. Please enter your real LinkedIn session cookie."
        
        cookies = [
            {
                "name": "li_at",
                "value": li_at_cookie,
                "domain": ".linkedin.com",
                "path": "/",
                "secure": True,
                "httpOnly": True,
                "sameSite": "None"
            }
        ]
        
        row = db.query(LinkedInSession).filter(LinkedInSession.user_id == user_id).first()
        if not row:
            row = LinkedInSession(user_id=user_id)
            db.add(row)
        
        if email:
            row.linkedin_email_enc = encrypt_value(email)
        
        row.cookies_enc = encrypt_value(json.dumps(cookies))
        row.is_valid = True
        row.last_login_at = datetime.utcnow()
        row.last_error = None
        db.commit()
        return True, "LinkedIn session cookie imported successfully! Account is now connected."

    # ------------------------------------------------------------------
    # Login
    # ------------------------------------------------------------------

    async def login(self, db: Session, user_id: int) -> Tuple[bool, str]:
        """
        Open LinkedIn, log in with stored credentials, save cookies.
        Returns (success, message).
        """
        row = db.query(LinkedInSession).filter(LinkedInSession.user_id == user_id).first()
        if not row or not row.linkedin_email_enc:
            return False, "No credentials stored. Please connect first."

        email = decrypt_value(row.linkedin_email_enc)
        password = decrypt_value(row.linkedin_pw_enc)
        if not email or not password:
            return False, "Could not decrypt credentials."

        try:
            from playwright.async_api import async_playwright
            async with async_playwright() as pw:
                browser = await pw.chromium.launch(
                    headless=True, args=_STEALTH_ARGS
                )
                ctx = await browser.new_context(
                    user_agent=_USER_AGENT,
                    viewport={"width": 1280, "height": 900},
                    locale="en-US",
                    timezone_id="Europe/Zurich",
                )
                await ctx.add_init_script(_STEALTH_INIT_SCRIPT)
                page = await ctx.new_page()
                await _stealth.apply_stealth_async(page)

                try:
                    logger.info(f"[LinkedIn] Navigating to login page for user {user_id}")
                    await page.goto("https://www.linkedin.com/login", wait_until="domcontentloaded", timeout=20000)
                    await _human_delay(2.0, 3.0)

                    # Target visible inputs by type and visibility (resilient to React 18 dynamic IDs like :r3: and translations)
                    email_input = page.locator("input[type='email']:visible")
                    pw_input = page.locator("input[type='password']:visible")

                    await email_input.wait_for(state="visible", timeout=10000)
                    await email_input.fill(email)
                    await _human_delay(0.5, 1.0)
                    await pw_input.fill(password)
                    await _human_delay(0.8, 1.5)

                    # Debug: Save screenshot before clicking submit
                    try:
                        await page.screenshot(path=_evidence_path(user_id, "login_before_submit.png"))
                        logger.info(f"[LinkedIn] Saved pre-submit screenshot (private). Page title: {await page.title()}, URL: {page.url}")
                    except Exception as sse:
                        logger.error(f"[LinkedIn] Failed to save pre-submit screenshot: {sse}")

                    # "Sign in" button — try modern text locators, standard selectors, and fallback to Enter
                    submit_clicked = False
                    try:
                        import re
                        modern_btn = page.locator("button:visible").filter(has_text=re.compile(r"^\s*(Einloggen|Sign in|Log in)\s*$", re.I)).first
                        if await modern_btn.is_visible():
                            await modern_btn.click(timeout=5000)
                            submit_clicked = True
                            logger.info("[LinkedIn] Clicked submit button via text match (Einloggen / Sign in)")
                    except Exception as b_ex:
                        logger.debug(f"[LinkedIn] Text match button click failed: {b_ex}")

                    if not submit_clicked:
                        for selector in [
                            "button[type='submit']",
                            "button[data-litms-control-id*='submit']",
                            "button.btn__primary--large",
                            "button[aria-label*='Sign']",
                            "button[aria-label*='Einloggen']",
                            ".login__form_action_container button"
                        ]:
                            try:
                                btn = page.locator(selector).first
                                if await btn.is_visible():
                                    await btn.click(timeout=5000)
                                    submit_clicked = True
                                    logger.info(f"[LinkedIn] Clicked submit button using selector: {selector}")
                                    break
                            except Exception:
                                continue

                    if not submit_clicked:
                        logger.info("[LinkedIn] Fallback: Pressing Enter on password input field...")
                        await pw_input.press("Enter")

                    # Wait for the outcome rather than a fixed 4-6 s: the submit goes
                    # through an intermediate URL and is often slower than that, and
                    # a slow redirect then read as "still on the login page".
                    try:
                        await page.wait_for_function(
                            """() => !/\\/login\\/?(\\?|$)/.test(location.pathname + location.search)
                                     || !!document.querySelector("[role='alert'], #error-for-password, #error-for-username, .form__label--error, iframe[src*='captcha'], iframe[title*='challenge' i]")""",
                            timeout=20000,
                        )
                    except Exception:
                        pass
                    await _human_delay(1.5, 2.5)

                    # Judge the SETTLED page. A successful sign-in passes through
                    # /checkpoint/lg/login-submit on its way to /feed: read mid-
                    # redirect it looked like a 2FA challenge, and reading the page
                    # for errors during the redirect crashed ("Execution context was
                    # destroyed") — a working sign-in reported as failed, and its
                    # cookies discarded (2026-12-01).
                    current_url = await _settled_url(page)
                    # The session cookie is the evidence, not the address bar:
                    # LinkedIn's login page renders the feed in place and the URL
                    # still read /login/ on a working sign-in (2026-12-01, twice).
                    signed_in = await _has_session_cookie(ctx) or _is_signed_in_url(current_url)
                    if signed_in:
                        current_url = current_url if _is_signed_in_url(current_url) else "https://www.linkedin.com/feed/"
                    elif "checkpoint/challenge" in current_url or "/challenge" in current_url or \
                            ("checkpoint" in current_url and "login-submit" not in current_url):
                        await browser.close()
                        return False, "LinkedIn requires verification (2FA/security check). Please complete it manually in your browser once, then try reconnecting."

                    if not _is_signed_in_url(current_url):
                        # Still on login — try to read error text from page
                        error_el = await _first_present(page, [
                            "[role='alert']", ".alert", "#error-for-password", "#error-for-username",
                            ".form__label--error", "form .error",
                        ])
                        error_msg = (await error_el.inner_text()).strip() if error_el else f"Unexpected page: {current_url}"
                        # Evidence before teardown (§0.12): what LinkedIn actually
                        # showed. "Unexpected page" alone cannot tell a rejected
                        # password from a challenge or an unchanged form.
                        if not error_el:
                            evidence = await _capture_login_evidence(page, user_id)
                            if evidence:
                                error_msg += f" — page said: {evidence}"
                        await browser.close()
                        # A rejected password is its own state: retrying it is how
                        # an account gets locked, so nothing retries until the
                        # credentials change (scheduled_fetch_verdict).
                        if credentials_rejected(error_msg):
                            return False, ("LinkedIn rejected the stored e-mail or password. Update the LinkedIn "
                                           "credentials in Auto-Application Settings; automatic sign-in is paused until then.")
                        return False, f"Login failed: {error_msg}"

                    # Grab profile name from nav
                    profile_name = None
                    profile_url = None
                    try:
                        await page.goto("https://www.linkedin.com/in/me", wait_until="domcontentloaded", timeout=15000)
                        await _human_delay(1.5, 2.5)
                        profile_url = page.url
                        title = await page.title()
                        # Title is usually "Name | LinkedIn"
                        # "(34) Rajeev Sharma | LinkedIn": the leading count is unread notifications.
                        profile_name = re.sub(r"^\(\d+\)\s*", "", title.split("|")[0].strip()) if "|" in title else None
                    except Exception:
                        pass

                    # Save cookies
                    cookies = await ctx.cookies()
                    await browser.close()

                    row.cookies_enc = encrypt_value(json.dumps(cookies))
                    row.is_valid = True
                    row.last_login_at = datetime.utcnow()
                    row.profile_name = profile_name
                    row.profile_url = profile_url
                    db.commit()
                    # Record success the moment it happens: it used to be recorded
                    # only after a full job fetch, so the banner said "failed" for
                    # minutes after a working sign-in, and the page could not tell.
                    self._record_session_state(db, user_id, "authenticated",
                                               f"Signed in as {profile_name or 'your LinkedIn account'}.")

                    logger.info(f"[LinkedIn] Login successful for user {user_id} ({profile_name})")
                    return True, f"Connected as {profile_name or email}"
                except Exception as inner_e:
                    import os
                    try:
                        await page.screenshot(path=_evidence_path(user_id, "login_error.png"))
                        logger.info("Saved LinkedIn login error screenshot (private evidence folder)")
                    except Exception as ss_e:
                        logger.error(f"Failed to capture screenshot inside try: {ss_e}")
                    raise inner_e

        except Exception as e:
            logger.error(f"[LinkedIn] Login error for user {user_id}: {e}")
            try:
                if 'page' in locals() and page:
                    import os
                    await page.screenshot(path=_evidence_path(user_id, "login_error.png"))
                    logger.info("Saved LinkedIn login error screenshot (private evidence folder)")
            except Exception as se:
                logger.error(f"Failed to save error screenshot: {se}")
            return False, f"Browser error: {e}"

    # ------------------------------------------------------------------
    # Job fetching
    # ------------------------------------------------------------------

    async def fetch_jobs(
        self,
        db: Session,
        user_id: int,
        keyword: str = "",
        max_jobs: int = 50,
        fetch_source: str = "jobs_for_you",
        time_window: str = "r604800",
    ) -> Tuple[bool, str, int]:
        """
        Fetch LinkedIn jobs for the user.
        fetch_source: "jobs_for_you" | "search"
        time_window: "r86400" (Past 24h Fast-Lane) | "r604800" (Past 7 Days)
        Returns (success, message, new_jobs_count).
        """
        self._current_user_id = user_id   # for evidence written during extraction
        self._capture_stats = CaptureStats()
        row = db.query(LinkedInSession).filter(LinkedInSession.user_id == user_id).first()

        has_credentials = bool(row and row.linkedin_email_enc and row.linkedin_pw_enc)
        has_cookies = bool(row and row.cookies_enc)
        if not row or (not has_credentials and not has_cookies):
            return False, "Not connected. Please connect to LinkedIn or import a session cookie first.", 0

        # Throttle: don't hit LinkedIn more often than once per 30 min (unless Fast-Lane <24h or explicit keyword search)
        if row.last_fetch_at and time_window != "r86400" and fetch_source == "jobs_for_you":
            mins_since = (datetime.utcnow() - row.last_fetch_at).total_seconds() / 60
            if mins_since < _MIN_FETCH_INTERVAL_MINUTES:
                wait = int(_MIN_FETCH_INTERVAL_MINUTES - mins_since)
                return False, f"Please wait {wait} more minute(s) before fetching again (or use 'Fast-Lane <24h').", 0

        # Self-heal rather than lock the user out. An invalidated session with
        # stored credentials is a recoverable state: refusing to run here meant
        # the one action that could repair the session (a re-login) could never
        # happen, so a single bad session check locked the tab permanently.
        stale = (
            row.last_login_at
            and datetime.utcnow() - row.last_login_at > timedelta(days=SESSION_TTL_DAYS)
        )
        if (not row.is_valid or not row.cookies_enc or stale) and has_credentials:
            reason = ("no stored session" if not row.cookies_enc
                      else "session expired" if stale else "session marked invalid")
            logger.info(f"[LinkedIn] Re-login for user {user_id} ({reason})")
            ok, msg = await self.login(db, user_id)
            if not ok:
                self._record_session_state(db, user_id, "login_failed", msg)
                return False, (
                    f"LinkedIn re-login failed ({reason}): {msg}"
                ), 0
            row = db.query(LinkedInSession).filter(LinkedInSession.user_id == user_id).first()
        elif not row.cookies_enc:
            return False, "No active session cookies found. Please connect or import your li_at cookie.", 0

        try:
            cookies = json.loads(decrypt_value(row.cookies_enc))
        except Exception:
            return False, "Could not load session cookies.", 0

        try:
            from playwright.async_api import async_playwright
            async with async_playwright() as pw:
                browser = await pw.chromium.launch(headless=True, args=_STEALTH_ARGS)
                ctx = await browser.new_context(
                    user_agent=_USER_AGENT,
                    viewport={"width": 1280, "height": 900},
                    locale="en-US",
                    timezone_id="Europe/Zurich",
                )
                await ctx.add_init_script(_STEALTH_INIT_SCRIPT)
                await ctx.add_cookies(cookies)
                page = await ctx.new_page()
                await _stealth.apply_stealth_async(page)

                jobs_data = []

                # Verify the session by USING it, before spending minutes
                # scraping. Freshness was previously judged by cookie age, so a
                # revoked session looked healthy and quietly produced public
                # (unpersonalised) results. LinkedIn only surfaces the user's
                # own recommendations, Easy Apply flags and network overlap
                # when it accepts their identity — that is the whole reason we
                # hold their credentials.
                await page.goto("https://www.linkedin.com/feed/",
                                wait_until="domcontentloaded", timeout=25000)
                await _human_delay(1.5, 2.5)
                state = await self._detect_auth_state(page)

                if state != "authenticated":
                    logger.warning(
                        f"[LinkedIn] Stored session not accepted (state={state}) "
                        f"for user {user_id} — attempting re-login."
                    )
                    await browser.close()

                    ok, msg = await self.login(db, user_id)
                    if not ok:
                        self._record_session_state(
                            db, user_id, "login_failed",
                            f"Stored session was rejected and automatic re-login failed: {msg}",
                        )
                        return False, (
                            f"LinkedIn no longer accepts your saved session and "
                            f"re-login failed: {msg}"
                        ), 0

                    # Re-open with the freshly minted cookies and continue.
                    row = db.query(LinkedInSession).filter(
                        LinkedInSession.user_id == user_id
                    ).first()
                    cookies = json.loads(decrypt_value(row.cookies_enc))

                    browser = await pw.chromium.launch(headless=True, args=_STEALTH_ARGS)
                    ctx = await browser.new_context(
                        user_agent=_USER_AGENT,
                        viewport={"width": 1280, "height": 900},
                        locale="en-US",
                        timezone_id="Europe/Zurich",
                    )
                    await ctx.add_init_script(_STEALTH_INIT_SCRIPT)
                    await ctx.add_cookies(cookies)
                    page = await ctx.new_page()
                    await _stealth.apply_stealth_async(page)

                    await page.goto("https://www.linkedin.com/feed/",
                                    wait_until="domcontentloaded", timeout=25000)
                    await _human_delay(1.5, 2.5)
                    state = await self._detect_auth_state(page)
                    logger.info(f"[LinkedIn] Post-relogin session state: {state}")

                self._record_session_state(
                    db, user_id, state,
                    "Session accepted by LinkedIn." if state == "authenticated" else
                    "LinkedIn is serving the logged-out page — results will be "
                    "generic rather than personalised.",
                )

                if fetch_source == "jobs_for_you":
                    jobs_data = await self._scrape_jobs_for_you(
                        page, max_jobs, db=db, user_id=user_id, time_window=time_window
                    )
                else:
                    # A manual keyword search still honours the profile's
                    # seniority and country — only the keyword is overridden.
                    _, f_e_code, country = self._search_parameters(db, user_id)
                    jobs_data = await self._scrape_job_search(
                        page, keyword, max_jobs, f_e=f_e_code, country=country, time_window=time_window
                    )

                await browser.close()

            # Record the state observed during the ACTUAL job searches. The
            # pre-flight check on /feed/ only proves the cookie is accepted
            # there; what matters is whether the jobs pages rendered the
            # personalised layout, and that is what the banner should report.
            scrape_state = getattr(self, "_last_auth_state", None) or state
            self._record_session_state(
                db, user_id, scrape_state,
                "Session accepted by LinkedIn — personalised results."
                if scrape_state == "authenticated" else
                "LinkedIn served the logged-out page — results are generic, "
                "without Easy Apply or network signals.",
            )

            # Persist results
            new_count = self._save_jobs(db, user_id, jobs_data, fetch_source)
            row.last_fetch_at = datetime.utcnow()
            db.commit()
            self._report_capture_health(db, row)

            # Align the fetched jobs to the user's profile. Fetching without
            # scoring left the LinkedIn tab as an unranked arrival-order list.
            try:
                align = self.align_jobs(db, user_id)
                logger.info(
                    f"[LinkedIn] Aligned {align['scored']} jobs "
                    f"({align['eligible']} eligible) for user {user_id}"
                )
            except Exception as e:
                # Scoring must never lose a successful fetch.
                logger.error(f"[LinkedIn] Alignment failed for user {user_id}: {e}")

            logger.info(f"[LinkedIn] Fetched {len(jobs_data)} raw, saved {new_count} new jobs for user {user_id}")

            # Never report a bare "0 jobs" — say why, and what to do about it.
            state = getattr(self, "_last_auth_state", None)
            if not jobs_data:
                if state == "wall":
                    return False, (
                        "LinkedIn redirected to a login/security checkpoint. "
                        "Please reconnect your LinkedIn account."
                    ), 0
                if state == "public":
                    return False, (
                        "LinkedIn served the logged-out page — your saved session is no "
                        "longer being accepted. Click Disconnect, then Connect again to "
                        "refresh it."
                    ), 0
                return False, (
                    "No jobs found. LinkedIn returned a page with no recognisable job "
                    "cards — the page layout may have changed."
                ), 0

            msg = f"Fetched {len(jobs_data)} jobs, {new_count} new."
            if state == "public":
                msg += (
                    " Note: your LinkedIn session was not accepted, so these came from "
                    "the public listing — reconnect for richer results (Easy Apply, "
                    "network overlap)."
                )
            return True, msg, new_count

        except Exception as e:
            logger.error(f"[LinkedIn] Fetch error for user {user_id}: {e}")
            return False, f"Fetch error: {e}", 0

    # ------------------------------------------------------------------
    # Scrapers
    # ------------------------------------------------------------------

    async def _scrape_jobs_for_you(
        self, page, max_jobs: int, db: Session = None, user_id: int = None, time_window: str = "r604800"
    ) -> List[Dict]:
        """Scrape LinkedIn job search using keywords & seniority levels dynamically derived from ProfileGovernanceService."""
        logger.info(f"[LinkedIn] Fetching Swiss jobs dynamically from ProfileGovernanceService (window={time_window})")
        jobs: List[Dict] = []
        
        keywords_list, f_e_code, country = self._search_parameters(db, user_id)
        logger.info(
            f"[LinkedIn] Target keywords: {keywords_list} | "
            f"Seniority: {f_e_code} | Country: {country} | Window: {time_window}"
        )

        for kw in keywords_list:
            if len(jobs) >= max_jobs:
                break
            batch = await self._scrape_job_search(
                page, kw, max_jobs - len(jobs), f_e=f_e_code, country=country, time_window=time_window
            )
            # NB: _extract_job_cards emits "linkedin_job_id". This loop used to
            # read "jobId" — a key that never exists on the returned dicts — so
            # every extracted card was silently discarded and the fetch always
            # reported zero, however well the scrape had worked.
            seen = {j["linkedin_job_id"] for j in jobs}
            for b in batch:
                jid = b.get("linkedin_job_id")
                if jid and jid not in seen:
                    seen.add(jid)
                    jobs.append(b)

        return jobs

    def _search_parameters(self, db: Session, user_id: int) -> Tuple[List[str], str, str]:
        """
        Derive (keywords, seniority codes, country) from the user's profile.

        Shared by both the "Jobs for You" and keyword-search paths so a manual
        search is filtered by the same seniority and country as an automatic
        one — previously only the automatic path consulted governance.
        """
        keywords_list: List[str] = []
        f_e_code = "4,5,6"
        country = "Switzerland"

        if db and user_id:
            try:
                from app.services.profile_governance import ProfileGovernanceService
                from app.services.country_resolver import resolve_country
                from app.models.database import UserProfile

                gov = ProfileGovernanceService.get_user_governance(db, user_id)
                # Tier 1 is job titles. Tier 2 holds industry/sector labels
                # ("Technology", "IT Management") which are poor job-search
                # queries, so they are no longer used as LinkedIn keywords —
                # they still contribute to ranking via the scorer.
                keywords_list = [k for k in gov.get("tier1_keywords", []) if k]

                f_e_code = gov.get("linkedin_seniority_codes", "4,5,6")

                profile = db.query(UserProfile).filter(
                    UserProfile.user_id == user_id
                ).first()
                country = resolve_country(profile)
            except Exception as e:
                logger.warning(f"[LinkedIn] Could not derive search parameters: {e}")

        if not keywords_list:
            # No target title in the profile. Searching someone else's titles
            # would fill this user's matches with irrelevant jobs; say so instead.
            logger.warning("[LinkedIn] No target job title in the profile; nothing to search for.")
            try:
                from app.services.system_issues import raise_issue
                if db:
                    raise_issue(db, "linkedin_no_target_title", "LinkedIn search skipped: no target job title",
                                "Set a target job title under Dashboard > Job Preferences so LinkedIn knows what to search for.")
            except Exception:
                pass

        return keywords_list, f_e_code, country

    async def _scrape_job_search(
        self, page, keyword: str, max_jobs: int,
        f_e: str = "4,5,6", country: str = "Switzerland",
        time_window: str = "r604800",
    ) -> List[Dict]:
        """
        Scrape LinkedIn job search results for a keyword in `country`
        (Seniority f_E, time_window r86400=24h or r604800=7d, Date Descending).

        Country was previously pinned to the Switzerland geoId regardless of
        the user's profile, so a non-Swiss user got Swiss results.
        """
        from urllib.parse import quote_plus
        kw = keyword or "IT Director"
        tpr = time_window if time_window in ("r86400", "r604800", "r2592000") else "r604800"

        # geoId is more precise than a location string, but a wrong id
        # silently returns the wrong country's jobs. Only ids verified against
        # live LinkedIn are used; everything else falls back to the location
        # parameter, which LinkedIn resolves from the country name.
        geo_id = LINKEDIN_GEO_IDS.get(country)
        location_param = (
            f"&geoId={geo_id}" if geo_id
            else f"&location={quote_plus(country)}"
        )

        url = (
            f"https://www.linkedin.com/jobs/search/"
            f"?keywords={quote_plus(kw)}"
            f"{location_param}"
            f"{'&f_E=' + f_e if f_e else ''}"  # Seniority filter from the profile's target level; none if unknown
            f"&f_TPR={tpr}"       # Time Posted Range (r86400 = Past 24h Fast-Lane, r604800 = Past 7 Days)
            f"&sortBy=DD"         # Date Descending (newest active openings first)
        )
        logger.info(f"[LinkedIn] Searching jobs: {url}")
        await page.goto(url, wait_until="domcontentloaded", timeout=25000)
        try:
            await page.wait_for_selector("[data-occludable-job-id], .job-card-container, .jobs-search-results-list, a[href*='/jobs/view/']", timeout=12000)
        except Exception:
            logger.warning("[LinkedIn] Timed out waiting for job cards on search page")
        await _human_delay(2.0, 3.0)

        self._last_auth_state = await self._detect_auth_state(page)
        if self._last_auth_state != "authenticated":
            logger.warning(
                f"[LinkedIn] Serving the {self._last_auth_state} layout — "
                f"session cookie not honoured. Falling back to public extraction."
            )

        return await self._extract_job_cards(page, max_jobs)

    async def _detect_auth_state(self, page) -> str:
        """
        Return "authenticated" | "public" | "wall".

        LinkedIn serves the logged-out page under the same URL with no auth
        wall when it declines the session cookie. The only observable
        difference is that authenticated card selectors match nothing — so a
        stale session silently produced zero jobs rather than an error.
        """
        try:
            return await page.evaluate(
                """() => {
                    const url = location.href.toLowerCase();
                    if (/\\/login|\\/checkpoint|\\/authwall|\\/uas\\//.test(url)) return 'wall';

                    // Markers that only render for a signed-in member.
                    // The feed and the jobs search page use DIFFERENT layouts:
                    // the jobs page carries .global-nav*, the feed does not,
                    // so checking only jobs-page selectors reported a healthy
                    // feed as logged-out and forced a needless re-login on
                    // every fetch. These cover both.
                    if (document.querySelector(
                        // jobs / classic layout
                        '.global-nav__me, .global-nav__primary-items, #global-nav, ' +
                        '.global-nav, img.global-nav__me-photo, ' +
                        '[data-occludable-job-id], .job-card-container, ' +
                        'div[data-job-id], .scaffold-layout__list, ' +
                        // feed / newer layout
                        "a[href*='/mynetwork'], button[aria-label*='notification' i]"
                    )) return 'authenticated';

                    // Public pages always offer a way in.
                    if (document.querySelector(
                        "a[href*='/login'], a[href*='signup'], a[href*='/uas/login']"
                    )) return 'public';

                    const t = (document.body.innerText || '').toLowerCase();
                    if (t.includes('join now') || t.includes('sign in')) return 'public';
                    return 'public';
                }"""
            )
        except Exception:
            return "unknown"

    async def _extract_job_cards(self, page, max_jobs: int) -> List[Dict]:
        """
        Scroll the job list panel and extract all card data via a single JS call per pass.
        Multi-selector fallback for all LinkedIn job card layouts with active application check.
        """
        import re
        seen_ids: set = set()
        jobs: List[Dict] = []
        missing_samples: List[str] = []

        # On the public (logged-out) layout the result list is a fixed page of
        # ~10 jobs and scrolling triggers LinkedIn's "sign in to see more"
        # gate, which replaces the list — so harvest first, scroll after, and
        # do not scroll at all on the public layout. Extracting only after a
        # scroll is why a page containing 10 visible jobs yielded zero.
        is_public = getattr(self, "_last_auth_state", None) in ("public", "wall")
        rounds = 1 if is_public else 8

        for scroll_round in range(rounds):
            if scroll_round > 0:
                # Human-like mouse wheel scroll — not a JS inject
                await _human_scroll(page, rounds=2, px=700)
                await _human_delay(1.5, 2.5)

            # Extract all card data in one JS round-trip (fast + reliable).
            #
            # Two layouts must be handled. LinkedIn serves the AUTHENTICATED
            # layout when it honours the session cookie, and the PUBLIC
            # (logged-out) layout when it does not — the URL looks identical and
            # there is no auth wall, so the only symptom is that every
            # authenticated selector matches zero elements. Supporting only the
            # first layout meant a degraded session produced "Fetched 0 jobs"
            # with no indication anything was wrong.
            raw_cards = await page.evaluate(
                """() => {
                    let elements = Array.from(document.querySelectorAll(
                        '[data-occludable-job-id], .job-card-container, .job-card-list__entity-lockup, div[data-job-id]'
                    ));

                    // Public layout fallback: cards are plain <li> in the
                    // results list, or at minimum bare /jobs/view/ anchors.
                    if (elements.length === 0) {
                        elements = Array.from(document.querySelectorAll(
                            'ul.jobs-search__results-list > li, li.jobs-search-results__list-item, div.base-search-card'
                        ));
                    }
                    if (elements.length === 0) {
                        const seen = new Set();
                        elements = Array.from(
                            document.querySelectorAll("a[href*='/jobs/view/']")
                        ).filter(a => {
                            const m = a.href.match(/\\/jobs\\/view\\/(?:[^/?]*-)?(\\d+)/);
                            if (!m || seen.has(m[1])) return false;
                            seen.add(m[1]);
                            return true;
                        }).map(a => {
                            // The card is the LARGEST ancestor that still holds only
                            // this one job. LinkedIn's 2026 layout has no <li> or data
                            // attributes (obfuscated classes only); the link's parent
                            // was just the title paragraph, so the company was lost.
                            const idOf = el => { const m = (el.href || '').match(/\\/jobs\\/view\\/(?:[^/?]*-)?(\\d+)/); return m ? m[1] : null; };
                            const mine = idOf(a);
                            let card = a.closest('li') || a;
                            if (!a.closest('li')) {
                                let node = a.parentElement, depth = 0;
                                while (node && node !== document.body && depth++ < 6) {
                                    const ids = new Set(Array.from(node.querySelectorAll("a[href*='/jobs/view/']")).map(idOf).filter(Boolean));
                                    if (ids.size > 1 || (ids.size === 1 && !ids.has(mine))) break;
                                    card = node;
                                    node = node.parentElement;
                                }
                            }
                            return card;
                        });
                    }

                    return elements.map(card => {
                        const fullText = (card.innerText || '').toLowerCase();
                        // Match the specific phrases LinkedIn uses. A bare
                        // 'closed' substring also matches "closed-loop",
                        // "closed beta" and similar, discarding live jobs.
                        const isClosed =
                            fullText.includes('no longer accepting applications') ||
                            fullText.includes('this job is no longer available') ||
                            fullText.includes('applications are closed');

                        let jobId = card.getAttribute('data-occludable-job-id') || card.getAttribute('data-job-id') || '';
                        const titleEl = card.querySelector(
                            '.job-card-list__title, .job-card-container__link, ' +
                            '.base-search-card__title, h3.base-search-card__title, ' +
                            'a[href*="/jobs/view/"]');
                        const companyEl = card.querySelector(
                            '.artdeco-entity-lockup__subtitle, .job-card-container__company-name, ' +
                            '.base-search-card__subtitle, h4.base-search-card__subtitle');
                        const locationEl = card.querySelector(
                            '.job-card-container__metadata-item, .job-search-card__location');
                        const linkEl = card.matches("a[href*='/jobs/view/']")
                            ? card
                            : card.querySelector("a[href*='/jobs/view/']");
                        const insightEl = card.querySelector(
                            '[class*="insight"], [class*="connections"]');
                        const easyApplyEl = card.querySelector(
                            '[aria-label*="Easy Apply"], [class*="easy-apply"], '  +
                            '.job-card-container__apply-method');
                        const timeEl = card.querySelector('time');

                        // Public-layout URLs carry a slug before the id:
                        //   /jobs/view/it-infrastructure-director-at-michael-page-4446380533
                        // Authenticated URLs are /jobs/view/4446380533 — one
                        // pattern covers both.
                        let slugTitle = '', slugCompany = '';
                        if (linkEl && linkEl.href) {
                            // The id is the LAST number in the path segment.
                            // Without the trailing anchor, a slug such as
                            // "...-quebec-3-9-2015-at-x-4446857340" yielded the
                            // job id "3".
                            const m = linkEl.href.match(/\\/jobs\\/view\\/(?:([^/?#]*?)-)?(\\d+)(?=[/?#]|$)/);
                            if (m) {
                                if (!jobId) jobId = m[2];
                                if (m[1]) {
                                    const parts = m[1].split('-at-');
                                    const titlePart = parts[0] || '';
                                    const coPart = parts.length > 1 ? parts[1] : '';
                                    const deSlug = s => s.replace(/-/g, ' ').trim()
                                        .replace(/\\b\\w/g, c => c.toUpperCase());
                                    slugTitle = deSlug(titlePart);
                                    slugCompany = deSlug(coPart);
                                }
                            }
                        }

                        const domTitle = titleEl
                            ? titleEl.innerText.trim().split('\\n')[0].trim() : '';
                        const domCompany = companyEl
                            ? companyEl.innerText.trim().split('\\n')[0].trim() : '';

                        return {
                            jobId,
                            isClosed,
                            // Prefer rendered text; fall back to the URL slug,
                            // which is present on both layouts.
                            title: domTitle || slugTitle,
                            company: domCompany || slugCompany,
                            // Each tier's own answer, so the caller can record
                            // which one supplied the field (capture provenance).
                            companySel: domCompany,
                            companySlug: slugCompany,
                            titleSel: domTitle,
                            matchedKnownCard: !!card.matches && card.matches('[data-occludable-job-id], .job-card-container, .job-card-list__entity-lockup, div[data-job-id], ul.jobs-search__results-list > li, li.jobs-search-results__list-item, div.base-search-card'),
                            location: locationEl
                                ? locationEl.innerText.trim().split('\\n')[0].trim()
                                : '',
                            jobUrl: linkEl ? linkEl.href : '',
                            easyApply: !!easyApplyEl,
                            network: insightEl
                                ? insightEl.innerText.trim().substring(0, 120)
                                : '',
                            posted: timeEl ? timeEl.innerText.trim() : '',
                            // Reading-order text of the card: title, company,
                            // location, metadata. Used when no selector matches.
                            lines: (card.innerText || '').split('\\n')
                                .map(x => x.trim()).filter(Boolean).slice(0, 14),
                            html: (card.outerHTML || '').slice(0, 4000),
                        };
                    });
                }"""
            )

            try:
                links_now = await page.evaluate('() => document.querySelectorAll(\'a[href*="/jobs/view/"]\').length')
                stats = getattr(self, "_capture_stats", None)
                if stats is not None:
                    stats.links_seen = max(stats.links_seen, int(links_now or 0))
            except Exception:
                pass

            for rc in raw_cards:
                if len(jobs) >= max_jobs:
                    break
                job_id = rc.get("jobId", "").strip()
                # Also try extracting ID from URL if attribute missing
                if not job_id and rc.get("jobUrl"):
                    m = re.search(r"/jobs/view/(\d+)", rc["jobUrl"])
                    job_id = m.group(1) if m else ""
                if not job_id or not rc.get("title") or job_id in seen_ids or rc.get("isClosed"):
                    continue
                seen_ids.add(job_id)
                # Tiered capture (app/services/linkedin_capture.py): each field
                # from the first tier that yields it, and the tier recorded.
                company, location, provenance = resolve_card_fields(
                    rc, company_and_location_from_card_lines, looks_like_card_metadata)
                stats = getattr(self, "_capture_stats", None)
                if stats is not None:
                    stats.record(provenance)
                    if rc.get("matchedKnownCard"):
                        stats.known_layout_cards += 1
                if not company and len(missing_samples) < 3:
                    missing_samples.append(rc.get("html") or "")
                jobs.append({
                    "linkedin_job_id": job_id,
                    "title": rc["title"][:500],
                    # No employer found is empty, never a placeholder like "Unknown" (§5 invariant 6).
                    "company": company[:255],     # "" when unread; the column is NOT NULL
                    "location": location[:255],
                    "provenance": provenance,
                    "job_url": f"https://www.linkedin.com/jobs/view/{job_id}/",
                    "easy_apply": rc.get("easyApply", False),
                    "posted_at_text": rc.get("posted", "")[:100],
                    "network_overlap": rc.get("network", "")[:100],
                })

            if len(jobs) >= max_jobs:
                break

        if missing_samples:
            # Evidence for the next markup change: a few raw cards whose company
            # could not be read, in the user's private folder (§0.12).
            try:
                uid = getattr(self, "_current_user_id", None) or 0
                ev_path = _evidence_path(uid, "cards_without_company.html")
                with open(ev_path, "w", encoding="utf-8") as fh:
                    fh.write("<hr>".join(missing_samples))
                stats = getattr(self, "_capture_stats", None)
                if stats is not None:
                    stats.evidence = "uploads/<user>/linkedin/cards_without_company.html"
            except Exception:
                pass
        logger.info(f"[LinkedIn] Extracted {len(jobs)} job cards")
        return jobs

    # ------------------------------------------------------------------
    # Persist
    # ------------------------------------------------------------------

    def _inspect_guest_posting_fast(self, job_id: str) -> Dict[str, Any]:
        """
        Fast HTTP inspection of LinkedIn's guest job posting API (0 Playwright overhead).
        Returns {"is_live": bool, "closed_reason": Optional[str], "description": Optional[str]}.
        Detects closed/expired LinkedIn postings ("No longer accepting applications", HTTP 404/410,
        or `.closed-job` banner) BEFORE they pollute the user's feed.
        """
        if not job_id:
            return {"is_live": True, "closed_reason": None, "description": None}
        try:
            import requests
            from bs4 import BeautifulSoup
            from app.services.job_liveness import JobLivenessService

            guest_url = f"https://www.linkedin.com/jobs-guest/jobs/api/jobPosting/{job_id}"
            headers = {
                "User-Agent": _USER_AGENT,
                "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            }
            r = requests.get(guest_url, headers=headers, timeout=6)
            if r.status_code == 429:
                return {"is_live": True, "closed_reason": None, "description": None, "rate_limited": True}
            if r.status_code in (404, 410, 451):
                return {
                    "is_live": False,
                    "closed_reason": f"LinkedIn guest posting returned HTTP {r.status_code} (removed/expired)",
                    "description": None,
                }
            if r.status_code == 200 and len(r.text) > 200:
                html_lower = r.text.lower()
                # Check explicit LinkedIn closed-job DOM markers and closure phrases
                closed_markers = (
                    "no longer accepting applications",
                    "not currently accepting applications",
                    "applications are closed",
                    "this job is no longer available",
                    "closed-job__flavor",
                    "topcard__flavor--closed",
                    "bewerbungen werden nicht mehr",
                    "nicht mehr verfügbar",
                    "n'accepte plus de candidatures",
                )
                for marker in closed_markers:
                    if marker in html_lower:
                        return {
                            "is_live": False,
                            "closed_reason": f"LinkedIn states: '{marker}'",
                            "description": None,
                        }
                phrase = JobLivenessService._closure_phrase(r.text)
                if phrase:
                    return {
                        "is_live": False,
                        "closed_reason": f"Posting states: '{phrase}'",
                        "description": None,
                    }

                soup = BeautifulSoup(r.text, "html.parser")
                desc_el = (
                    soup.find("div", class_="show-more-less-html__markup")
                    or soup.find("section", class_="description")
                    or soup.find("div", class_="jobs-description__content")
                )
                desc_text = (
                    desc_el.get_text(separator="\n").strip()
                    if desc_el
                    else soup.get_text(separator="\n").strip()
                )
                # The same response names the employer (§0.5: capture at the source).
                org_el = (soup.select_one("a.topcard__org-name-link")
                          or soup.select_one(".topcard__flavor a")
                          or soup.select_one("span.topcard__flavor"))
                return {
                    "is_live": True,
                    "closed_reason": None,
                    "description": desc_text[:8000] if (desc_text and len(desc_text) > 150) else None,
                    "company": (org_el.get_text(" ", strip=True)[:255] if org_el else None),
                }
        except Exception as e:
            logger.debug(f"[LinkedIn] Fast Guest JD inspection skipped for {job_id}: {e}")
        return {"is_live": True, "closed_reason": None, "description": None}

    def _fetch_guest_jd_fast(self, job_id: str) -> Optional[str]:
        """Fast HTTP fetch of LinkedIn's guest job posting API (0 Playwright overhead)."""
        info = self._inspect_guest_posting_fast(job_id)
        return info.get("description") if info.get("is_live", True) else None

    def validate_linkedin_liveness(self, db: Session, user_id: int, limit: int = 100) -> Dict[str, Any]:
        """
        Sweep stored live LinkedIn jobs for `user_id` against LinkedIn's Guest Job API
        and retire any job that is closed ("No longer accepting applications" or 404).
        Also syncs `is_live=False` to the linked `JobOpportunity` row.
        """
        from concurrent.futures import ThreadPoolExecutor, as_completed
        from app.models.database import JobOpportunity

        rows = (
            db.query(LinkedInJob)
            .filter(LinkedInJob.user_id == user_id, LinkedInJob.is_live == True)
            .order_by(LinkedInJob.alignment_score.desc().nullslast())
            .limit(limit)
            .all()
        )
        if not rows:
            return {"checked": 0, "alive": 0, "retired": 0, "enriched": 0, "retired_titles": []}

        results_by_id: Dict[int, Dict[str, Any]] = {}
        with ThreadPoolExecutor(max_workers=8) as pool:
            fut_map = {
                pool.submit(self._inspect_guest_posting_fast, r.linkedin_job_id): r
                for r in rows if r.linkedin_job_id
            }
            for fut in as_completed(fut_map):
                row = fut_map[fut]
                try:
                    results_by_id[row.id] = fut.result()
                except Exception:
                    results_by_id[row.id] = {"is_live": True, "closed_reason": None, "description": None}

        retired = 0
        alive = 0
        enriched = 0
        retired_titles: List[str] = []
        now = datetime.utcnow()

        for r in rows:
            info = results_by_id.get(r.id) or {"is_live": True, "closed_reason": None, "description": None}
            opp = db.query(JobOpportunity).filter(JobOpportunity.application_url == r.job_url).first() if r.job_url else None
            if not info.get("is_live", True):
                r.is_live = False
                retired += 1
                retired_titles.append(f"{r.title} ({r.company})")
                if opp:
                    opp.is_live = False
                    opp.closed_reason = info.get("closed_reason") or "linkedin_closed"
                    opp.closed_at = now
                    opp.liveness_checked_at = now
            else:
                alive += 1
                desc = info.get("description")
                if desc and (not r.description_snippet or len(r.description_snippet) < 150):
                    r.description_snippet = desc
                    enriched += 1
                if opp:
                    opp.is_live = True
                    opp.liveness_checked_at = now
                    if desc and (not opp.description or len(opp.description) < 150):
                        opp.description = desc

        db.commit()
        logger.info(
            f"[LinkedIn] Liveness sweep for user {user_id}: checked={len(rows)}, "
            f"alive={alive}, retired={retired}, enriched={enriched}"
        )
        return {
            "checked": len(rows),
            "alive": alive,
            "retired": retired,
            "enriched": enriched,
            "retired_titles": retired_titles[:15],
        }

    def _save_jobs(self, db: Session, user_id: int, jobs: List[Dict], fetch_source: str) -> int:
        """
        Upsert LinkedIn jobs into both `linkedin_jobs` AND the main `job_opportunities`
        catalogue (with fast Guest API description enrichment and Stage 1c refinement)
        so Market Intelligence, 3-Tier Ontology Discovery, and Job Finder see them.
        """
        from app.models.database import JobOpportunity, JobSource
        from app.services.job_refinement import refine as refine_job_posting

        # Ensure a canonical JobSource exists for LinkedIn Personal Feed
        li_source = db.query(JobSource).filter(JobSource.name == "LinkedIn Personal Feed").first()
        if not li_source:
            li_source = JobSource(
                name="LinkedIn Personal Feed",
                url="https://www.linkedin.com/jobs/",
                source_type="job_board",
                country="Switzerland",
                is_active=True,
                maturity_level="validated",
            )
            db.add(li_source)
            db.flush()

        new_count = 0
        retired_during_save = 0
        now = datetime.utcnow()
        for idx, j in enumerate(jobs):
            jid = j.get("linkedin_job_id")
            title = j.get("title")
            if not jid or not title:
                continue

            job_url = j.get("job_url") or f"https://www.linkedin.com/jobs/view/{jid}/"
            # Never a placeholder employer or a hardcoded country (§0.1, §5 invariant 6).
            company = (j.get("company") or "").strip()
            location = (j.get("location") or "").strip()

            existing = db.query(LinkedInJob).filter(
                LinkedInJob.user_id == user_id,
                LinkedInJob.linkedin_job_id == jid,
            ).first()

            desc_snippet = (existing.description_snippet if existing else None) or j.get("description_snippet")
            is_live_verified = True
            closed_reason = None

            # Inspect up to 40 jobs per fetch via fast Guest API to vet liveness AND enrich full JD text.
            # Tier 4 of capture: stops for the rest of the run once LinkedIn rate-limits it.
            stats = getattr(self, "_capture_stats", None)
            limited = bool(stats and stats.guest_rate_limited)
            if idx < 40 and not limited:
                info = self._inspect_guest_posting_fast(jid)
                if info.get("rate_limited") and stats is not None:
                    stats.guest_rate_limited = True
                is_live_verified = info.get("is_live", True)
                closed_reason = info.get("closed_reason")
                if info.get("description") and (not desc_snippet or len(desc_snippet) < 150):
                    desc_snippet = info["description"]
                if not company and info.get("company"):
                    company = info["company"]
                    j.setdefault("provenance", {})["company"] = "guest_page"
                    if stats is not None:
                        stats.filled_later("company")

            if not is_live_verified:
                retired_during_save += 1
                if existing:
                    existing.is_live = False
                opp_dead = db.query(JobOpportunity).filter(JobOpportunity.application_url == job_url).first()
                if opp_dead:
                    opp_dead.is_live = False
                    opp_dead.closed_reason = closed_reason or "linkedin_closed"
                    opp_dead.closed_at = now
                    opp_dead.liveness_checked_at = now
                continue

            if existing:
                existing.is_live = True
                # Fill an employer that an earlier layout change left unread.
                if company and (not existing.company or existing.company.strip().lower() == "unknown"):
                    existing.company = company
                if location and (not (existing.location or "").strip()
                                 or looks_like_card_metadata(existing.location)):
                    existing.location = location
                existing.easy_apply = j.get("easy_apply", False)
                existing.network_overlap = j.get("network_overlap", "")
                if j.get("posted_at_text"):
                    existing.posted_at_text = j.get("posted_at_text", "")
                if desc_snippet and (not existing.description_snippet or len(existing.description_snippet) < 150):
                    existing.description_snippet = desc_snippet
            else:
                db.add(LinkedInJob(
                    user_id=user_id,
                    linkedin_job_id=jid,
                    title=title,
                    company=company,
                    location=location,
                    job_url=job_url,
                    description_snippet=desc_snippet,
                    easy_apply=j.get("easy_apply", False),
                    network_overlap=j.get("network_overlap", ""),
                    posted_at_text=j.get("posted_at_text", ""),
                    fetch_source=fetch_source,
                    is_live=True,
                    capture_provenance=json.dumps(j.get("provenance") or {}),
                ))
                new_count += 1

            # Sync into main JobOpportunity catalogue so Market Intelligence & 3-Tier Ontology see LinkedIn jobs
            opp = db.query(JobOpportunity).filter(JobOpportunity.application_url == job_url).first()
            if not opp:
                opp = JobOpportunity(
                    source_id=li_source.id,
                    title=title,
                    company=company,
                    location=location,
                    description=desc_snippet,
                    application_url=job_url,
                    is_live=True,
                    liveness_checked_at=now,
                )
                if desc_snippet and len(desc_snippet) >= 150:
                    try:
                        ref = refine_job_posting(title, desc_snippet, location)
                        opp.job_type = ref.job_type
                        opp.work_mode = ref.work_mode
                        opp.experience_level = ref.experience_level
                        opp.city = ref.city
                        if ref.keywords:
                            opp.decision_keywords = json.dumps(ref.keywords)
                    except Exception:
                        pass
                db.add(opp)
            else:
                opp.is_live = True
                opp.liveness_checked_at = now
                if desc_snippet and (not opp.description or len(opp.description) < 150):
                    opp.description = desc_snippet
                # The catalogue copy gets the employer once it is known too.
                if company and (not opp.company or opp.company.strip().lower() == "unknown"):
                    opp.company = company

        if retired_during_save:
            logger.info(f"[LinkedIn] Filtered out {retired_during_save} closed/expired postings during _save_jobs")
        db.commit()
        return new_count

    def align_jobs(self, db: Session, user_id: int) -> Dict[str, int]:
        """
        Score stored LinkedIn jobs against the user's profile and also sync
        JobMatch rows for the main JobOpportunity catalogue.

        Reuses the Job Finder's Stage 3 (eligibility) and Stage 4 (alignment)
        so a LinkedIn job and a scraped job are judged by identical rules — the
        two surfaces should never disagree about how well a role fits.

        **Alignment fetches nothing.** This method used to call LinkedIn's guest
        API for up to 20 rows per run, retire any job that answered 404, and
        `continue` past the scoring — while still returning
        `{"scored": len(rows)}`. Three defects in one branch (REG-1):

        * a job counted as scored with `alignment_score = NULL`;
        * a *scoring* stage retiring jobs on one HTTP response, bypassing every
          guard Stage 2 has (§5 "Retirement is inference, so it is guarded");
        * up to 20 blocking HTTP requests inside what callers treat as a fast
          re-rank — run after every profile edit by `request_realign()`.

        Liveness and description backfill already happen where they belong: at
        capture in `_save_jobs`, and in `validate_linkedin_liveness`. A test
        exposed it by accident — its fake job ids 404 on the real API, so both
        jobs were retired mid-alignment and the suite went red.
        """
        from app.models.database import UserProfile, JobOpportunity, JobMatch
        from agents.job_search_agent.job_finder_agent import JobFinderAgent

        profile = db.query(UserProfile).filter(UserProfile.user_id == user_id).first()
        if not profile:
            logger.warning(f"[LinkedIn] No profile for user {user_id}; skipping alignment")
            return {"scored": 0, "eligible": 0}

        agent = JobFinderAgent(db)
        gov = agent._get_governance(user_id)

        rows = (
            db.query(LinkedInJob)
            .filter(LinkedInJob.user_id == user_id, LinkedInJob.is_live == True)
            .all()
        )

        # Pre-load the catalogue rows and this user's matches once (§0.4) —
        # this was two queries per LinkedIn job.
        urls = [r.job_url for r in rows if r.job_url]
        opp_by_url = {}
        if urls:
            for opp in db.query(JobOpportunity).filter(JobOpportunity.application_url.in_(urls)):
                opp_by_url.setdefault(opp.application_url, opp)
        match_by_opp = {}
        if opp_by_url:
            opp_ids = [o.id for o in opp_by_url.values()]
            for jm in db.query(JobMatch).filter(
                JobMatch.user_id == user_id, JobMatch.job_opportunity_id.in_(opp_ids)
            ):
                match_by_opp[jm.job_opportunity_id] = jm

        scored = 0
        eligible = 0
        for r in rows:
            text = r.description_snippet or ""
            ok, reason = agent._evaluate_eligibility(r.title, text, profile, gov)
            r.is_eligible = ok
            r.eligibility_reason = reason
            # Always scored. Invariant 14: LinkedIn shares the finder's brain,
            # so it must also share the rule that alignment and eligibility are
            # separate dimensions.
            r.alignment_score = agent._calculate_alignment_score(
                r.title, text, profile, gov
            )
            if r.alignment_score is not None:
                scored += 1
            if ok:
                eligible += 1

            # Also keep JobOpportunity + JobMatch in sync
            opp = opp_by_url.get(r.job_url) if r.job_url else None
            if opp:
                if text and (not opp.description or len(opp.description) < 150):
                    opp.description = text
                jm = match_by_opp.get(opp.id)
                if not jm:
                    jm = JobMatch(
                        user_id=user_id,
                        job_opportunity_id=opp.id,
                        alignment_score=r.alignment_score,
                        is_eligible=ok,
                        eligibility_reason=reason,
                    )
                    db.add(jm)
                    match_by_opp[opp.id] = jm
                else:
                    jm.alignment_score = r.alignment_score
                    jm.is_eligible = ok
                    jm.eligibility_reason = reason

        db.commit()
        # `scored` is what was actually scored, never `len(rows)`. A count that
        # can exceed the number of non-NULL scores is how REG-1 hid.
        return {"scored": scored, "eligible": eligible}

    def get_jobs(self, db: Session, user_id: int, page: int = 1, size: int = 20) -> Dict:
        """Return paginated LinkedIn jobs for a user, best match first, with Seniority calibration."""
        from app.services.job_refinement import calibrate_seniority_tier
        q = (
            db.query(LinkedInJob)
            .filter(LinkedInJob.user_id == user_id, LinkedInJob.is_live == True)
            .order_by(
                LinkedInJob.alignment_score.desc().nullslast(),
                LinkedInJob.first_seen_at.desc(),
            )
        )
        total = q.count()
        rows = q.offset((page - 1) * size).limit(size).all()
        from app.models.database import JobOpportunity, JobApplication
        urls = [r.job_url for r in rows if r.job_url]
        opp_by_url = {}
        if urls:
            for o in db.query(JobOpportunity).filter(JobOpportunity.application_url.in_(urls)).all():
                opp_by_url[o.application_url] = o.id

        app_by_opp_id = {}
        app_by_url = {}
        for ua in db.query(JobApplication).filter(JobApplication.user_id == user_id).all():
            info = {"id": ua.id, "status": ua.status}
            if ua.job_opportunity_id:
                app_by_opp_id[ua.job_opportunity_id] = info
            if ua.application_url:
                app_by_url[ua.application_url] = info

        jobs_out = []
        for r in rows:
            sen = calibrate_seniority_tier(r.title or "", r.description_snippet or "", None)
            opp_id = opp_by_url.get(r.job_url)
            app_info = (app_by_opp_id.get(opp_id) if opp_id else None) or app_by_url.get(r.job_url)
            jobs_out.append({
                "id": r.id,
                "job_opportunity_id": opp_id,
                "application_id": app_info["id"] if app_info else None,
                "application_status": app_info["status"] if app_info else None,
                "title": r.title,
                "company": r.company,
                "location": r.location,
                "job_url": r.job_url,
                "easy_apply": r.easy_apply,
                "network_overlap": r.network_overlap,
                "posted_at_text": r.posted_at_text,
                "alignment_score": r.alignment_score,
                "is_eligible": True if r.is_eligible is None else r.is_eligible,
                "eligibility_reason": r.eligibility_reason,
                "seniority_code": sen.get("seniority_tier") or sen.get("seniority_code"),
                "seniority_label": sen.get("seniority_label"),
                "seniority_score": sen.get("seniority_score"),
                "has_full_jd": bool(r.description_snippet and len(r.description_snippet) >= 150),
                "fetch_source": r.fetch_source,
                "first_seen_at": r.first_seen_at.isoformat(),
            })
        return {
            "jobs": jobs_out,
            "total": total,
            "page": page,
            "pages": max(1, (total + size - 1) // size),
        }

    async def fetch_job_description(self, db: Session, user_id: int, job_url: str) -> Optional[str]:
        """
        Fetch the full job description for a specific LinkedIn job URL.
        First tries LinkedIn's guest job posting API for instant, zero-auth retrieval.
        Falls back to Playwright browser session if guest API fails.
        """
        import re
        import requests
        from bs4 import BeautifulSoup

        # Extract numeric job_id
        m = re.search(r'/jobs/view/(\d+)', job_url)
        if not m:
            m = re.search(r'[?&]currentJobId=(\d+)', job_url)
        job_id = m.group(1) if m else None

        if job_id:
            try:
                guest_url = f"https://www.linkedin.com/jobs-guest/jobs/api/jobPosting/{job_id}"
                headers = {
                    "User-Agent": _USER_AGENT,
                    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8"
                }
                r = requests.get(guest_url, headers=headers, timeout=10)
                if r.status_code == 200 and len(r.text) > 500:
                    soup = BeautifulSoup(r.text, "html.parser")
                    desc_el = (
                        soup.find("div", class_="show-more-less-html__markup") or 
                        soup.find("section", class_="description") or
                        soup.find("div", class_="jobs-description__content")
                    )
                    desc_text = desc_el.get_text(separator="\n").strip() if desc_el else soup.get_text(separator="\n").strip()
                    if desc_text and len(desc_text) > 150:
                        logger.info(f"[LinkedIn] Successfully fetched full JD via Guest API ({len(desc_text)} chars) for job_id {job_id}")
                        return desc_text
            except Exception as e:
                logger.warning(f"[LinkedIn] Guest API retrieval failed for {job_id}: {e}")

        row = db.query(LinkedInSession).filter(LinkedInSession.user_id == user_id).first()
        if not row or not row.is_valid or not row.cookies_enc:
            logger.warning(f"[LinkedIn] No valid session for user {user_id} to fetch JD via Playwright")
            return None

        try:
            cookies = json.loads(decrypt_value(row.cookies_enc))
        except Exception:
            return None

        try:
            from playwright.async_api import async_playwright
            async with async_playwright() as pw:
                browser = await pw.chromium.launch(headless=True, args=_STEALTH_ARGS)
                ctx = await browser.new_context(
                    user_agent=_USER_AGENT,
                    viewport={"width": 1280, "height": 900},
                    locale="en-US",
                    timezone_id="Europe/Zurich",
                )
                await ctx.add_init_script(_STEALTH_INIT_SCRIPT)
                await ctx.add_cookies(cookies)
                page = await ctx.new_page()
                await _stealth.apply_stealth_async(page)

                logger.info(f"[LinkedIn] Fetching JD for user {user_id} from {job_url}")
                try:
                    await page.goto(job_url, wait_until="domcontentloaded", timeout=45000)
                    logger.info(f"[LinkedIn] Page loaded: {page.url}")
                except Exception as e:
                    logger.error(f"[LinkedIn] Navigation timeout/error: {e}")
                    await browser.close()
                    return None
                
                # Human-like pacing
                await _human_delay(3.0, 6.0)
                await _human_scroll(page, rounds=2, px=500)
                await _human_click_more(page)
                await _human_delay(1.0, 2.0)

                # Log all H2s to see if we are on the right page
                try:
                    h2s = await page.query_selector_all("h2")
                    h2_texts = [await h2.inner_text() for h2 in h2s]
                    logger.info(f"[LinkedIn] Found H2s: {h2_texts}")
                except Exception:
                    pass

                # Try several common selectors for the job description, 
                # prioritizing the most robust ones first.
                selectors = [
                    "[data-testid='expandable-text-box']",
                    "[data-sdui-component*='aboutTheJob']",
                    "article",
                    ".jobs-description__content",
                    ".jobs-box__html-content",
                    ".jobs-description-content__text",
                    ".show-more-less-html__markup",
                    ".jobs-description",
                    "section.jobs-description",
                    ".description__text"
                ]
                
                content = None
                for selector in selectors:
                    try:
                        elements = await page.query_selector_all(selector)
                        logger.info(f"[LinkedIn] Selector '{selector}' found {len(elements)} elements")
                        for el in elements:
                            text = await el.inner_text()
                            if text and len(text.strip()) > 200:
                                content = text.strip()
                                logger.info(f"[LinkedIn] Extracted content using selector: {selector} ({len(content)} chars)")
                                break
                        if content: break
                    except Exception as e:
                        logger.warning(f"[LinkedIn] Error with selector '{selector}': {e}")
                        continue
                
                # Fallback 1: Search for "About the job" heading if selectors fail
                if not content:
                    logger.info("[LinkedIn] No content found via selectors, trying text search fallback...")
                    try:
                        h2s = await page.query_selector_all("h2")
                        for h2 in h2s:
                            h2_text = await h2.inner_text()
                            if "About the job" in h2_text or "About the Job" in h2_text:
                                parent = await h2.query_selector("xpath=..")
                                if parent:
                                    parent_text = await parent.inner_text()
                                    if len(parent_text) > 200:
                                        content = parent_text
                                        logger.info("[LinkedIn] Extracted via 'About the job' text search fallback")
                                        break
                    except Exception as e:
                        logger.error(f"[LinkedIn] Fallback search error: {e}")

                # Fallback 2: Full page body text — strip short nav lines, keep substance
                if not content:
                    logger.info("[LinkedIn] Trying full-page body text fallback...")
                    try:
                        body_text = await page.inner_text("body")
                        if body_text and len(body_text.strip()) > 500:
                            lines = [l.strip() for l in body_text.split('\n') if len(l.strip()) > 30]
                            candidate = '\n'.join(lines)
                            if len(candidate) > 300:
                                content = candidate[:5000]
                                logger.info(f"[LinkedIn] Extracted via body text fallback ({len(content)} chars)")
                    except Exception as e:
                        logger.error(f"[LinkedIn] Body text fallback error: {e}")

                await browser.close()
                
                if content:
                    content = content.strip()
                    logger.info(f"[LinkedIn] Successfully fetched JD ({len(content)} chars)")
                    return content
                
                logger.warning(f"[LinkedIn] Failed to extract JD text from {job_url}")
                return None

        except Exception as e:
            logger.error(f"[LinkedIn] Error fetching JD for user {user_id}: {e}")
            return None

    async def publish_post(
        self,
        db: Session,
        user_id: int,
        text: str,
        title: str = "",
        hashtags: Optional[List[str]] = None,
    ) -> Tuple[bool, str, Optional[str]]:
        """
        Publish a LinkedIn feed post (or formatted long-form post) using the user's
        authenticated Playwright session (`LinkedInSession`).
        If the session is not currently valid, attempts an automatic `login()` first.

        Returns:
            (success: bool, message: str, published_url: Optional[str])
        """
        row = db.query(LinkedInSession).filter(LinkedInSession.user_id == user_id).first()
        if not row:
            return False, "No LinkedIn session configured. Connect your LinkedIn account first.", None

        # Auto-login if cookies are missing or marked invalid
        if (not row.is_valid or not row.cookies_enc) and row.linkedin_email_enc and row.linkedin_pw_enc:
            ok, msg = await self.login(db, user_id)
            if not ok:
                return False, f"LinkedIn login required before auto-posting: {msg}", None
            db.refresh(row)

        if not row.cookies_enc:
            return False, "No active LinkedIn session cookies available. Please reconnect LinkedIn.", None

        try:
            cookies = json.loads(decrypt_value(row.cookies_enc))
        except Exception as e:
            return False, f"Could not decrypt LinkedIn session cookies: {e}", None

        # Assemble final post text (Title + Body + Hashtags) within LinkedIn's 3,000-char limit
        tag_str = " ".join(
            f"#{t.strip().lstrip('#')}" for t in (hashtags or []) if t and str(t).strip()
        )
        clean_body = (text or "").strip()
        clean_title = (title or "").strip()
        parts = []
        if clean_title and not clean_body.startswith(clean_title):
            parts.append(clean_title)
        if clean_body:
            parts.append(clean_body)
        if tag_str and tag_str not in clean_body:
            parts.append(tag_str)
        full_post_text = "\n\n".join(parts).strip()
        if len(full_post_text) > 2950:
            full_post_text = full_post_text[:2900].rsplit(" ", 1)[0] + "…"
            if tag_str:
                full_post_text = f"{full_post_text}\n\n{tag_str}"[:2990]

        try:
            from playwright.async_api import async_playwright
            async with async_playwright() as pw:
                browser = await pw.chromium.launch(headless=True, args=_STEALTH_ARGS)
                ctx = await browser.new_context(
                    user_agent=_USER_AGENT,
                    viewport={"width": 1280, "height": 900},
                    locale="en-US",
                    timezone_id="Europe/Zurich",
                )
                await ctx.add_init_script(_STEALTH_INIT_SCRIPT)
                await ctx.add_cookies(cookies)
                page = await ctx.new_page()
                await _stealth.apply_stealth_async(page)

                logger.info(f"[LinkedIn Auto-Post] Opening feed for user {user_id}")
                await page.goto("https://www.linkedin.com/feed/", wait_until="domcontentloaded", timeout=45000)
                await _human_delay(2.5, 4.5)

                if any(k in page.url for k in ("login", "authwall", "checkpoint", "uas/login")):
                    await browser.close()
                    self._record_session_state(db, user_id, "wall", "Redirected to login wall during auto-post")
                    return False, "LinkedIn session expired or hit verification wall. Please click Reconnect in the LinkedIn tab.", None

                # Click 'Start a post' trigger button
                start_post_selectors = [
                    "button.share-box-feed-entry__trigger",
                    "button:has-text('Start a post')",
                    "button:has-text('Beitrag beginnen')",
                    "button:has-text('Commencer un post')",
                    "[data-view-name='share-box-feed-entry-trigger']",
                    ".share-box-feed-entry__top-bar button",
                ]
                clicked_trigger = False
                for sel in start_post_selectors:
                    try:
                        btn = await page.query_selector(sel)
                        if btn and await btn.is_visible():
                            await btn.click()
                            clicked_trigger = True
                            break
                    except Exception:
                        continue

                if not clicked_trigger:
                    await browser.close()
                    return False, "Could not locate LinkedIn 'Start a post' composer on the feed.", None

                await _human_delay(1.5, 2.8)

                # Fill the Quill / contenteditable post editor
                editor_selectors = [
                    "div.ql-editor[contenteditable='true']",
                    "div[role='textbox'][contenteditable='true']",
                    ".share-creation-state__text-editor div[contenteditable='true']",
                ]
                editor_el = None
                for sel in editor_selectors:
                    try:
                        el = await page.wait_for_selector(sel, timeout=6000)
                        if el and await el.is_visible():
                            editor_el = el
                            break
                    except Exception:
                        continue

                if not editor_el:
                    await browser.close()
                    return False, "LinkedIn post composer modal opened, but text editor was not found.", None

                await editor_el.click()
                await _human_delay(0.4, 0.9)
                await page.keyboard.insert_text(full_post_text)
                await _human_delay(1.2, 2.2)

                # Click primary 'Post' submit button inside the modal
                submit_selectors = [
                    "button.share-actions__primary-action:not([disabled])",
                    "div.share-box_actions button.artdeco-button--primary:not([disabled])",
                    "button:has-text('Post'):not([disabled])",
                    "button:has-text('Posten'):not([disabled])",
                    "button:has-text('Publier'):not([disabled])",
                ]
                submitted = False
                for sel in submit_selectors:
                    try:
                        sub_btn = await page.query_selector(sel)
                        if sub_btn and await sub_btn.is_visible():
                            await sub_btn.click()
                            submitted = True
                            break
                    except Exception:
                        continue

                if not submitted:
                    await browser.close()
                    return False, "Filled post content, but the LinkedIn 'Post' submit button was disabled or not found.", None

                await _human_delay(3.0, 5.0)

                # Try to capture the 'View post' toast link if LinkedIn displays it
                published_url = row.profile_url or "https://www.linkedin.com/feed/"
                try:
                    toast_link = await page.query_selector("a.artdeco-toast-item__cta, a[href*='/feed/update/urn:li:activity']")
                    if toast_link:
                        href = await toast_link.get_attribute("href")
                        if href:
                            published_url = href if href.startswith("http") else f"https://www.linkedin.com{href}"
                except Exception:
                    pass

                # Refresh stored cookies
                try:
                    fresh_cookies = await ctx.cookies()
                    row.cookies_enc = encrypt_value(json.dumps(fresh_cookies))
                    row.session_state = "authenticated"
                    row.session_checked_at = datetime.utcnow()
                    db.commit()
                except Exception:
                    pass

                await browser.close()
                logger.info(f"[LinkedIn Auto-Post] Successfully published post for user {user_id}: {published_url}")
                return True, "Successfully published to LinkedIn!", published_url

        except Exception as e:
            logger.error(f"[LinkedIn Auto-Post] Error for user {user_id}: {e}")
            return False, f"Browser automation error while posting to LinkedIn: {e}", None




#: Apply buttons that leave LinkedIn, and the Easy Apply button that does not.
#: Multilingual, as data (§0.1).
_OFFSITE_APPLY_LABEL = re.compile(
    r"(?i)(company website|unternehmenswebsite|website des unternehmens|site (web )?de l.entreprise|sito (web )?dell.azienda)")
_EASY_APPLY_LABEL = re.compile(r"(?i)(easy apply|einfach bewerben|candidature simplifi|candidatura semplificata)")


async def resolve_offsite_apply_url(db, user_id: int, job_url: str) -> Dict[str, Any]:
    """
    Where LinkedIn's "Apply on company website" actually leads.

    Live 2026-12-01: the button opens a "Share your profile?" dialog whose
    Continue link is linkedin.com/safety/go/?url=<employer page> (Bavarian Nordic
    -> a Workday tenant). Tiers, first that yields wins:
      1. new_tab   — the click opened the employer page directly
      2. dialog    — the share-profile dialog's Continue link (no click needed)
      3. network   — an externalApply / redir / safety request the page made
    Returns {"url", "method", "easy_apply", "note"}. Runs under LinkedIn's own
    browser identity only (a foreign fingerprint gets the session revoked).
    """
    from agents.auto_apply_agent import linkedin_offsite_destination
    out: Dict[str, Any] = {"url": None, "method": None, "easy_apply": False, "note": ""}
    row = db.query(LinkedInSession).filter(LinkedInSession.user_id == user_id).first()
    try:
        cookies = json.loads(decrypt_value(row.cookies_enc)) if row and row.cookies_enc else None
    except Exception:
        cookies = None
    if not cookies:
        out["note"] = "no LinkedIn session"
        return out
    from playwright.async_api import async_playwright
    async with async_playwright() as pw:
        browser = await pw.chromium.launch(headless=True, args=_STEALTH_ARGS)
        try:
            ctx = await browser.new_context(viewport={"width": 1280, "height": 900}, **LINKEDIN_CONTEXT_OPTIONS)
            await apply_linkedin_identity(ctx, cookies)
            seen: List[str] = []
            ctx.on("request", lambda r: seen.append(r.url))
            page = await ctx.new_page()
            await _stealth.apply_stealth_async(page)
            await page.goto(job_url, wait_until="domcontentloaded", timeout=40000)
            await page.wait_for_timeout(4000)
            labels = await page.evaluate(
                "() => Array.from(document.querySelectorAll('button, a')).filter(e => e.offsetParent !== null)"
                ".map(e => ((e.getAttribute('aria-label') || '') + ' ' + (e.innerText || '')).trim()).slice(0, 400)")
            if any(_EASY_APPLY_LABEL.search(l or "") for l in labels):
                out.update(easy_apply=True, note="Easy Apply on LinkedIn")
                return out
            button = None
            for loc in (page.locator("button[aria-label], a[aria-label]"),):
                for i in range(min(await loc.count(), 60)):
                    el = loc.nth(i)
                    if _OFFSITE_APPLY_LABEL.search((await el.get_attribute("aria-label")) or ""):
                        button = el
                        break
            if button is None:
                out["note"] = "no 'Apply on company website' button (signed out, or the posting changed)"
                return out
            # Tier 1: the click opens the employer page itself.
            try:
                async with ctx.expect_page(timeout=6000) as pinfo:
                    await button.click()
                newp = await pinfo.value
                await newp.wait_for_load_state("domcontentloaded", timeout=15000)
                dest = linkedin_offsite_destination(newp.url) or (newp.url if "linkedin.com" not in newp.url else None)
                if dest:
                    out.update(url=dest, method="new_tab")
                    return out
            except Exception:
                pass
            await page.wait_for_timeout(1500)
            # Tier 2: the share-profile dialog's Continue link.
            hrefs = await page.evaluate(
                "() => Array.from(document.querySelectorAll('a[href]')).map(a => a.href)"
                ".filter(h => /safety\\/go|externalApply|\\/redir/i.test(h))")
            for h in hrefs:
                dest = linkedin_offsite_destination(h)
                if dest:
                    out.update(url=dest, method="dialog")
                    return out
            # Tier 3: any redirect the page requested.
            for u in seen:
                dest = linkedin_offsite_destination(u)
                if dest:
                    out.update(url=dest, method="network")
                    return out
            out["note"] = "the employer link was not exposed by any tier"
            return out
        finally:
            await browser.close()


def resolve_offsite_apply_url_sync(user_id: int, job_url: str, timeout_s: int = 120) -> Dict[str, Any]:
    """The resolver from synchronous code: its own thread, loop and DB session."""
    import concurrent.futures
    import sys as _sys
    from app.models.database import SessionLocal

    def _target():
        loop = asyncio.ProactorEventLoop() if _sys.platform == "win32" else asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        db = SessionLocal()
        try:
            return loop.run_until_complete(resolve_offsite_apply_url(db, user_id, job_url))
        finally:
            db.close()
            loop.close()

    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as ex:
        try:
            return ex.submit(_target).result(timeout=timeout_s)
        except Exception as e:
            return {"url": None, "method": None, "easy_apply": False, "note": f"resolver failed: {e}"}

async def run_linkedin_isolated(work):
    """LinkedIn browser work off the server loop (see app/services/isolated.py)."""
    from app.services.isolated import run_isolated
    return await run_isolated(work)
