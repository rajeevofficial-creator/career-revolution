"""
AutoApplyAgent — Human-like browser automation for job applications.

Supports:
  - LinkedIn Easy Apply
  - "Sign in with LinkedIn" portals
  - Common ATS platforms: Workday, Greenhouse, Lever, SuccessFactors, SmartRecruiters
  - Generic form-filler fallback

Key behaviours:
  - Human-like delays, randomized typing speed
  - Stealth headers to avoid bot detection
  - Feedback loop: sets JobApplication.status = 'requires_intervention'
    and populates intervention_message when it gets stuck
  - Tracks new accounts created during automation in AutoApplyAccount
  - Email verification: pauses & notifies user (manual verification)
  - Resumes after user provides intervention data via API
"""

import asyncio
import concurrent.futures
import json
import logging
import random
import re
import string
import os
import sys
from datetime import datetime
from typing import Optional

from sqlalchemy.orm import Session

from app.models.database import (
    JobApplication,
    JobOpportunity,
    User,
    UserProfile,
    UserEducation,
    AutoApplyCredential,
    AutoApplyAccount,
    LinkedInSession,
)
from app.utils.security import decrypt_value, is_encrypted_at_rest
from app.services.llm_analysis import LLMAnalysisService
from app.services.email_verification import EmailVerificationService

logger = logging.getLogger(__name__)


# ─────────────────────────────────────────────────────────────────────────────
# Human-like helpers
# ─────────────────────────────────────────────────────────────────────────────

async def _human_delay(min_ms: int = 500, max_ms: int = 2500):
    """Random sleep between min and max milliseconds."""
    delay = random.uniform(min_ms / 1000, max_ms / 1000)
    await asyncio.sleep(delay)


async def _type_like_human(page, selector: str, text: str):
    """
    Click a field and type character-by-character with random delays
    to mimic human typing speed (60–120 WPM ≈ 40–100ms per char).
    """
    await page.click(selector)
    await _human_delay(100, 400)
    for char in text:
        await page.keyboard.type(char)
        await asyncio.sleep(random.uniform(0.04, 0.12))


def _stealth_headers() -> dict:
    """Return realistic browser-like headers without overriding Referer (which breaks Workday / SuccessFactors CORS API calls)."""
    user_agents = [
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36",
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/121.0.0.0 Safari/537.36",
    ]
    return {
        "User-Agent": random.choice(user_agents),
        "Accept-Language": "en-US,en;q=0.9",
        "DNT": "1",
    }


def _random_viewport() -> dict:
    """Return a realistic browser viewport size."""
    viewports = [
        {"width": 1920, "height": 1080},
        {"width": 1440, "height": 900},
        {"width": 1366, "height": 768},
        {"width": 1280, "height": 800},
    ]
    return random.choice(viewports)


def _generate_password(length: int = 16) -> str:
    """
    A fresh random password for each new portal account.

    This used to return ONE fixed string, committed to the repository: every
    account the agent created — at every employer, for every user — shared a
    password anyone with the source could read. Generated with `secrets`, and
    shaped to pass strict ATS policies (Workday, SuccessFactors, Taleo): upper,
    lower, digits and a special character, no character three times in a row.
    """
    import secrets
    import string
    specials = "!@#$"
    alphabet = string.ascii_letters + string.digits + specials
    while True:
        chars = [secrets.choice(string.ascii_uppercase) for _ in range(2)]             + [secrets.choice(string.ascii_lowercase) for _ in range(4)]             + [secrets.choice(string.digits) for _ in range(2)]             + [secrets.choice(specials)]             + [secrets.choice(alphabet) for _ in range(max(0, length - 9))]
        secrets.SystemRandom().shuffle(chars)
        pw = "".join(chars)
        if not any(pw[i] == pw[i + 1] == pw[i + 2] for i in range(len(pw) - 2)):
            return pw

# ─────────────────────────────────────────────────────────────────────────────
# ATS Platform Detectors
# ─────────────────────────────────────────────────────────────────────────────

#: ATS platforms by registered host. Matched on the host, never as a substring
#: of the whole URL: `"jobs.ch" in url` also fired on `ictjobs.ch` (seen in the
#: job-room sample) and would on any tracking parameter that names a portal —
#: job-room hands out jobup.ch links carrying `utm_source=job-room.ch`.
_ATS_HOSTS = (
    ("linkedin.com", "linkedin"),
    ("myworkdayjobs.com", "workday"),
    ("workday.com", "workday"),
    ("greenhouse.io", "greenhouse"),
    ("lever.co", "lever"),
    ("successfactors.com", "successfactors"),
    ("successfactors.eu", "successfactors"),
    ("smartrecruiters.com", "smartrecruiters"),
    ("taleo.net", "taleo"),
    ("icims.com", "icims"),
    ("jobs.ch", "jobsch"),
    # job-room.ch is a listing that points elsewhere; see app/services/job_room.py.
    ("job-room.ch", "jobroom"),
    ("work.swiss", "jobroom"),
)


def _detect_ats(url: str) -> str:
    """Detect which ATS platform a URL belongs to, by its host."""
    from urllib.parse import urlparse

    if not url:
        return "generic"
    u = url if "://" in url else "https://" + url
    host = (urlparse(u).netloc or "").lower().split(":")[0]
    for domain, ats in _ATS_HOSTS:
        if host == domain or host.endswith("." + domain):
            return ats
    # SuccessFactors tenants sometimes live on customer domains with the
    # product name in a subdomain (e.g. career5.successfactors.eu is covered
    # above; jobs.sap-successfactors... is not), so keep that one heuristic.
    if "successfactors" in host:
        return "successfactors"
    return "generic"


# ─────────────────────────────────────────────────────────────────────────────
# Platform-Specific Strategies
# ─────────────────────────────────────────────────────────────────────────────

def _extract_linkedin_job_id(url: str) -> str | None:
    """Extract a LinkedIn job ID from any LinkedIn URL variant."""
    # /jobs/view/1234567890/
    m = re.search(r'/jobs/view/(\d+)', url)
    if m:
        return m.group(1)
    # ?currentJobId=1234567890
    m = re.search(r'[?&]currentJobId=(\d+)', url)
    if m:
        return m.group(1)
    # /jobs/search/?...&currentJobId= or easy-apply collections
    return None


def _normalize_linkedin_url(url: str) -> str:
    """
    Convert any LinkedIn job URL variant to a canonical /jobs/view/{id}/ URL.
    Supported variants:
      - /jobs/collections/recommended/?currentJobId=XXXXX
      - /jobs/collections/easy-apply/?currentJobId=XXXXX
      - /jobs/search/?currentJobId=XXXXX
      - /jobs/view/XXXXX/
    """
    job_id = _extract_linkedin_job_id(url)
    if job_id:
        return f"https://www.linkedin.com/jobs/view/{job_id}/"
    return url  # Already canonical or unknown format


_LABEL_ELEMENTS_JS = """
(function() {
    // Remove existing labels if any
    const existing = document.querySelectorAll('.cr-vision-label');
    existing.forEach(e => e.remove());

    const elements = document.querySelectorAll('button, a, input[type="submit"], input[type="button"]');
    let count = 0;
    
    elements.forEach(el => {
        const rect = el.getBoundingClientRect();
        if (rect.width > 0 && rect.height > 0 && rect.top >= 0 && rect.top <= window.innerHeight) {
            count++;
            el.setAttribute('data-cr-id', count);
            
            const label = document.createElement('div');
            label.className = 'cr-vision-label';
            label.innerText = '[' + count + ']';
            label.style.position = 'absolute';
            label.style.top = (rect.top + window.scrollY) + 'px';
            label.style.left = (rect.left + window.scrollX) + 'px';
            label.style.backgroundColor = 'rgba(255, 0, 0, 0.8)';
            label.style.color = 'white';
            label.style.padding = '2px 5px';
            label.style.fontSize = '12px';
            label.style.fontWeight = 'bold';
            label.style.zIndex = '1000000';
            label.style.pointerEvents = 'none';
            label.style.borderRadius = '3px';
            document.body.appendChild(label);
        }
    });
    return count;
})();
"""

async def _identify_with_vision(page, goal: str, log: list) -> Optional[str]:
    """
    Use Gemini Vision to find an element when selectors fail.
    Returns the data-cr-id string or None.
    """
    try:
        log.append(f"Vision-Assisted Recovery: Identifying target for '{goal}'...")
        # 1. Label elements
        labeled_count = await page.evaluate(_LABEL_ELEMENTS_JS)
        log.append(f"Labeled {labeled_count} interactive elements.")
        await asyncio.sleep(0.5)
        
        # 2. Capture screenshot
        screenshot = await page.screenshot(type="png", full_page=False)
        
        # 3. Call LLM
        llm = LLMAnalysisService()
        result = await llm.identify_ui_element(screenshot, goal)
        
        # 4. Clean up labels
        await page.evaluate("document.querySelectorAll('.cr-vision-label').forEach(e => e.remove())")
        
        if result.get("element_id"):
            id_val = str(result["element_id"]).strip("[] ")
            log.append(f"Vision identified element [{id_val}]: {result.get('reasoning', '')}")
            return id_val
    except Exception as e:
        log.append(f"Vision recovery failed: {str(e)}")
    return None


async def _apply_linkedin(page, app_data: dict, creds: dict) -> dict:
    """
    LinkedIn apply flow supporting all URL variants and both Easy Apply
    and external-redirect Apply buttons.
    Returns {success, intervention, message, log}.
    """
    log = []
    try:
        # --- Step 1: Normalize URL to direct job view ---
        raw_url = app_data["url"]
        canonical_url = _normalize_linkedin_url(raw_url)
        if canonical_url != raw_url:
            log.append(f"Normalizing LinkedIn URL to: {canonical_url}")

        # --- Step 2: ALWAYS log in first before navigating to job ---
        # LinkedIn shows different buttons (Easy Apply vs Apply) depending on
        # login state. A fresh automation browser has no session cookies, so
        # we must authenticate before reaching the job page.
        if creds.get("linkedin_username") and creds.get("linkedin_password"):
            log.append("Logging into LinkedIn before navigating to job...")
            login_ok = await _linkedin_login(page, creds, log)
            if not login_ok:
                return {
                    "success": False,
                    "intervention": True,
                    "message": "LinkedIn login requires additional verification (2FA or checkpoint). Reconnect LinkedIn from the dashboard (or paste the code LinkedIn emailed you), then click 'Resume Automation'.",
                    "log": log,
                }
        else:
            return {
                "success": False,
                "intervention": True,
                "message": "LinkedIn credentials are not configured. Please add your LinkedIn email and password in Auto-Application Settings.",
                "log": log,
            }

        # --- Step 3: Navigate to the job page (now authenticated) ---
        log.append(f"Navigating to job: {canonical_url}")
        await page.goto(canonical_url, wait_until="domcontentloaded", timeout=30000)

        # LinkedIn is a SPA — wait for JS to render the apply button before querying
        try:
            await page.wait_for_selector(
                'button[aria-label*="Apply"], .jobs-apply-button, button:has-text("Apply")',
                state="visible", timeout=12000
            )
        except Exception:
            log.append("Warning: Apply button did not appear within 12s, trying anyway...")
        await _human_delay(1500, 2500)

        # Check for cookie banner or "Sign in" prompt on the job page
        for overlay_sel in [
            'button:has-text("Accept")', # Cookie banner
            '.artdeco-modal__dismiss',   # Generic modal close
            'button[aria-label="Dismiss"]',
            'button[aria-label="Close"]',
            '.modal__overlay--visible button[class*="close"]'
        ]:
            overlay = await page.query_selector(overlay_sel)
            if overlay and await overlay.is_visible():
                log.append(f"Dismissing blocking overlay: {overlay_sel}")
                try: await overlay.click()
                except Exception: pass
                await _human_delay(500, 1000)

        # Verify we're still logged in - look for the 'Me' icon or global nav
        nav = await page.query_selector('.global-nav__me, [data-test-id="global-nav"]')
        if not nav:
            log.append("User session not detected on job page. Likely encountered a login wall.")
            # One more attempt to dismiss a sign-in modal if it's there
            signin_modal = await page.query_selector('.modal__overlay--visible, [data-test-id="auth-wall"]')
            if signin_modal:
                log.append("Sign-in wall detected. Automation cannot proceed without active session.")
                return {
                    "success": False, "intervention": True,
                    "message": "LinkedIn session was lost or blocked. Please log in manually and reconnect.",
                    "log": log
                }

        # --- Step 4: Identify button type using aria-label (most reliable on LinkedIn) ---
        # LinkedIn's Easy Apply button: aria-label="Easy Apply to [Title] at [Company]"
        # LinkedIn's external Apply button: aria-label="Apply to [Title] at [Company]"
        # We read the aria-label of every visible apply button and classify it.

        log.append(f"Searching for apply buttons with broad selectors...")
        all_apply_btns = await page.query_selector_all(
            'button.jobs-apply-button, a.jobs-apply-button, '
            'button[aria-label*="Apply"], a[aria-label*="Apply"], '
            'button:has-text("Apply"), a:has-text("Apply"), '
            'button:has-text("interested"), a:has-text("interested"), '
            'button:has-text("Easy Apply"), a:has-text("Easy Apply")'
        )
        log.append(f"Found {len(all_apply_btns)} potential candidates.")

        easy_apply_btn = None
        external_apply_btn = None

        for i, btn in enumerate(all_apply_btns):
            try:
                visible = await btn.is_visible()
                aria = (await btn.get_attribute("aria-label") or "").lower()
                text = (await btn.inner_text()).strip().lower()
                log.append(f"Candidate {i} (Visible={visible}): aria='{aria}' text='{text}'")
                
                if not visible:
                    continue

                if "easy apply" in aria or "easy apply" in text or "interested" in aria or "interested" in text:
                    easy_apply_btn = btn
                    log.append(f"Classified as EASY APPLY: Candidate {i}")
                    break
                elif "apply" in aria or "apply" in text:
                    if external_apply_btn is None:
                        external_apply_btn = btn
                        log.append(f"Classified as EXTERNAL APPLY: Candidate {i}")
            except Exception as e:
                log.append(f"Error checking candidate {i}: {str(e)}")
                continue

        if not easy_apply_btn and not external_apply_btn:
            log.append("No candidates matched keywords. TRIGGERING VISION...")
            vision_id = await _identify_with_vision(page, "Find the 'Apply', 'Easy Apply', or 'Interested' button/link to start the application.", log)
            if vision_id and vision_id != "null":
                target = await page.query_selector(f'[data-cr-id="{vision_id}"]')
                if target:
                    aria = (await target.get_attribute("aria-label") or "").lower()
                    text = (await target.inner_text()).strip().lower()
                    log.append(f"Vision target {vision_id} info: aria='{aria}' text='{text}'")
                    if "easy apply" in aria or "easy apply" in text or "interested" in aria or "interested" in text:
                        easy_apply_btn = target
                        log.append(f"Vision recovery matched: EASY APPLY (via ID {vision_id})")
                    else:
                        external_apply_btn = target
                        log.append(f"Vision recovery matched: EXTERNAL APPLY (via ID {vision_id})")
            else:
                log.append("Vision returned no target ID.")

        # --- Step 5: Act on button type ---
        if easy_apply_btn:
            log.append("Clicking Easy Apply button...")
            try:
                await easy_apply_btn.scroll_into_view_if_needed()
                await _human_delay(500, 1000)
                # Force click via JS for maximum reliability on SPA anchors
                await page.evaluate("el => el.click()", easy_apply_btn)
            except Exception as ce:
                log.append(f"Standard click failed ({ce}), trying force click...")
                await easy_apply_btn.click(force=True)

            # Wait for the Easy Apply modal to open before filling
            try:
                await page.wait_for_selector(
                    '.jobs-easy-apply-modal, [data-test-modal-id="easy-apply-modal"], '
                    '.artdeco-modal[role="dialog"], .top-level-modal-container, '
                    '.modal__overlay--visible',
                    state="visible", timeout=8000
                )
                log.append("Easy Apply modal confirmed open.")
            except Exception:
                log.append("Warning: modal not confirmed within 8s, proceeding anyway...")
            await _human_delay(800, 1500)
            result = await _fill_linkedin_easy_apply_form(page, app_data, log)
            return result

        if external_apply_btn:
            log.append("Clicking external Apply button and watching for navigation...")
            url_before = page.url
            try:
                async with page.expect_navigation(timeout=8000):
                    await external_apply_btn.click()
                external_url = page.url
            except Exception:
                external_url = page.url

            # If a modal appeared instead of a navigation, it's actually Easy Apply
            modal = await page.query_selector(
                '.jobs-easy-apply-modal, [data-test-modal-id="easy-apply-modal"], '
                '.artdeco-modal[role="dialog"], .top-level-modal-container'
            )
            if modal or external_url == url_before:
                log.append("Apply button opened a modal — treating as Easy Apply form.")
                result = await _fill_linkedin_easy_apply_form(page, app_data, log)
                return result

            if external_url and "linkedin.com" not in external_url.lower():
                redirected_ats = _detect_ats(external_url)
                log.append(f"Redirected to external portal: {redirected_ats.upper()} — {external_url}")
                redirect_data = dict(app_data)
                redirect_data["url"] = external_url
                if redirected_ats == "workday":
                    return await _apply_workday(page, redirect_data, creds, creds.get("linkedin_username", ""))
                elif redirected_ats == "greenhouse":
                    return await _apply_greenhouse(page, redirect_data, redirect_data.get("email", ""))
                elif redirected_ats == "lever":
                    return await _apply_lever(page, redirect_data, redirect_data.get("email", ""))
                else:
                    return await _fill_generic_form(page, redirect_data, log)

            return {
                "success": False,
                "intervention": True,
                "message": f"This job requires applying on the company website. Please complete manually at: {external_url or canonical_url}",
                "log": log,
            }

        return {
            "success": False,
            "intervention": True,
            "message": "Could not find the Apply button. The posting may have expired or LinkedIn layout changed.",
            "log": log,
        }

    except Exception as e:
        logger.exception("LinkedIn apply error")
        return {"success": False, "intervention": False, "message": f"Error: {str(e)}", "log": log}


async def _linkedin_login(page, creds: dict, log: list) -> bool:
    """
    Log into LinkedIn with stored credentials.
    Returns True on success, False if checkpoint/2FA/error/timeout detected.

    LinkedIn's login page is JS-rendered: DOMContentLoaded fires before the
    form fields are injected.  We wait explicitly for a known field to appear
    rather than relying on page-load events alone.
    """
    log.append("Navigating to LinkedIn login page...")
    try:
        await page.goto("https://www.linkedin.com/login", wait_until="domcontentloaded", timeout=20000)
    except Exception as e:
        log.append(f"Could not navigate to LinkedIn login: {e}")
        return False

    # Wait for the email field to appear — the form is hydrated by JS after load.
    # We accept either the legacy #username id or the newer session_key name attr.
    EMAIL_SELECTOR = '#username, input[name="session_key"], input[autocomplete="username"]'
    PW_SELECTOR    = '#password, input[name="session_password"], input[type="password"]'
    try:
        await page.wait_for_selector(EMAIL_SELECTOR, state="visible", timeout=15000)
    except Exception:
        log.append("LinkedIn login form did not appear within 15 s. Page may be showing CAPTCHA or 2FA.")
        return False

    log.append("Login form ready — entering credentials...")

    # ── Strategy 1: label-based (most robust against DOM changes) ─────────────
    filled = False
    try:
        email_input = page.get_by_label("Email or phone").last
        pw_input    = page.get_by_label("Password").last
        await email_input.wait_for(state="visible", timeout=5000)
        await email_input.click()
        await _human_delay(100, 300)
        for ch in creds["linkedin_username"]:
            await page.keyboard.type(ch)
            await asyncio.sleep(random.uniform(0.04, 0.12))
        await _human_delay(200, 500)
        await pw_input.click()
        await _human_delay(100, 300)
        for ch in creds["linkedin_password"]:
            await page.keyboard.type(ch)
            await asyncio.sleep(random.uniform(0.04, 0.12))
        filled = True
    except Exception as e:
        log.append(f"Label-based fill failed ({type(e).__name__}), trying selector fallback...")

    # ── Strategy 2: CSS selector fallback ─────────────────────────────────────
    if not filled:
        try:
            await page.fill(EMAIL_SELECTOR, creds["linkedin_username"], timeout=8000)
            await page.fill(PW_SELECTOR,    creds["linkedin_password"], timeout=8000)
            filled = True
        except Exception as e:
            log.append(f"Selector-based fill also failed: {e}")
            return False

    # Submit
    await _human_delay(400, 800)
    try:
        # Prefer the exact "Sign in" button; fall back to any submit button
        submitted = False
        for btn_sel in [
            'button:has-text("Sign in")',
            'button[type="submit"]',
            'input[type="submit"]',
        ]:
            try:
                btn = await page.query_selector(btn_sel)
                if btn and await btn.is_visible():
                    await btn.click()
                    submitted = True
                    break
            except Exception:
                continue
        if not submitted:
            log.append("Could not find submit button on login form.")
            return False
    except Exception as e:
        log.append(f"Submit click failed: {e}")
        return False

    # Wait for navigation after submit
    try:
        await page.wait_for_load_state("domcontentloaded", timeout=20000)
    except Exception:
        pass
    await _human_delay(2000, 4000)

    current_url = page.url.lower()
    if "checkpoint" in current_url or "challenge" in current_url or "verify" in current_url:
        log.append("LinkedIn login requires additional verification (2FA/checkpoint). Please complete it manually.")
        return False
    if "login" in current_url:
        # Still on the login page — wrong credentials or error
        err_el = await page.query_selector('[data-test-id="alert-too-many-attempts"], .alert--error, .form__error')
        if err_el:
            err_text = (await err_el.inner_text()).strip()
            log.append(f"LinkedIn login failed: {err_text}")
        else:
            log.append("LinkedIn login failed — still on login page after submit.")
        return False

    log.append(f"LinkedIn login successful (landed on {page.url}).")
    return True


async def _ensure_linkedin_session(page, app_data: dict, log: list) -> bool:
    """
    Warm up the LinkedIn session before navigating to a job URL.

    Strategy:
      1. Navigate to /feed/ to test whether the injected cookies are still valid.
      2. If LinkedIn redirects to login/signup, fall back to credential login.
      3. Return True only when we can confirm the user is logged in.

    This prevents the /signup/cold-join redirect that occurs when cookies are stale
    and the agent goes straight to a job URL without an established session.
    """
    log.append("Warming up LinkedIn session...")
    try:
        await page.goto("https://www.linkedin.com/feed/", wait_until="domcontentloaded", timeout=20000)
        await _human_delay(1500, 2500)
    except Exception as e:
        log.append(f"LinkedIn feed navigation failed: {e}")
        return False

    current_url = page.url.lower()
    logged_in_indicators = ("linkedin.com/feed", "linkedin.com/home", "linkedin.com/mynetwork", "linkedin.com/jobs")
    if any(ind in current_url for ind in logged_in_indicators):
        log.append("LinkedIn session active — proceeding to job URL.")
        return True

    # Redirected to login or signup — cookies are stale or absent.
    # Prefer AutoApply settings credentials; fall back to LinkedIn Connection credentials.
    log.append(f"Session not active (redirected to {page.url}). Attempting credential login...")

    username = (app_data.get("linkedin_username") or
                app_data.get("linkedin_session_email", ""))
    password = (app_data.get("linkedin_password") or
                app_data.get("linkedin_session_pw", ""))

    if not username or not password:
        log.append(
            "No LinkedIn credentials available for fallback login. "
            "Please reconnect LinkedIn in the dashboard (Settings → LinkedIn Connection)."
        )
        return False

    try:
        return await _linkedin_login(page, {"linkedin_username": username, "linkedin_password": password}, log)
    except Exception as e:
        log.append(f"LinkedIn credential login raised an unexpected error: {e}")
        return False


async def _fill_linkedin_easy_apply_form(page, app_data: dict, log: list) -> dict:
    """
    Navigate and fill the LinkedIn Easy Apply multi-step dialog.
    Handles: text inputs, phone, selects/dropdowns, number fields,
    file upload, and Next/Review/Submit/Done button progression.
    """
    # Resolve CV path to absolute so Playwright can find it
    cv_path = app_data.get("cv_path", "")
    if cv_path and not os.path.isabs(cv_path):
        cv_path = os.path.abspath(cv_path)

    # Wait for the Easy Apply modal to fully appear
    try:
        await page.wait_for_selector(
            '.jobs-easy-apply-modal, [data-test-modal-id="easy-apply-modal"], '
            '.artdeco-modal[role="dialog"], .top-level-modal-container',
            state="visible", timeout=8000
        )
        log.append("Easy Apply modal opened.")
    except Exception:
        log.append("Warning: Easy Apply modal not detected within 8s, attempting anyway...")

    max_steps = 15
    prev_step_html = ""

    for step in range(max_steps):
        await _human_delay(800, 1500)
        log.append(f"Easy Apply step {step + 1}...")

        # ── Check for CAPTCHA ──────────────────────────────────────────────
        if await page.query_selector('iframe[title*="captcha"]') or \
           await page.query_selector('[class*="captcha"]'):
            return {
                "success": False, "intervention": True,
                "message": "CAPTCHA detected on LinkedIn Easy Apply. Please solve it manually.",
                "log": log,
            }

        # ── Check for early success (confirmation text visible) ────────────
        # Generic "Done" or "Dismiss" buttons are too risky if they belong to cookies/popups.
        # We require specific confirmation text for a success return.
        success_indicators = [
            'h2:has-text("Application submitted")',
            'h3:has-text("Your application was sent")',
            'h2:has-text("applied")',
            '.artdeco-toast-item--success'
        ]
        for indicator in success_indicators:
            el = await page.query_selector(indicator)
            if el and await el.is_visible():
                log.append(f"Application success confirmed via indicator: {indicator}")
                return {"success": True, "intervention": False,
                        "message": "Applied via LinkedIn Easy Apply.", "log": log}

        # ── Phone number ───────────────────────────────────────────────────
        phone_field = await page.query_selector('input[id*="phoneNumber"], input[name*="phone"]')
        if phone_field and await phone_field.is_visible():
            val = await phone_field.input_value()
            if not val and app_data.get("phone"):
                await phone_field.fill(app_data["phone"])
                await _human_delay(200, 500)

        # ── All visible text/email/number inputs ───────────────────────────
        text_inputs = await page.query_selector_all(
            'input[type="text"], input[type="email"], input[type="number"], input[type="tel"]'
        )
        for inp in text_inputs:
            try:
                if not await inp.is_visible():
                    continue
                val = await inp.input_value()
                if val:
                    continue  # already filled

                # Try to read associated label text
                input_id = await inp.get_attribute("id") or ""
                label_text = ""
                if input_id:
                    lbl = await page.query_selector(f'label[for="{input_id}"]')
                    if lbl:
                        label_text = (await lbl.text_content() or "").lower()

                # Fallback: look for closest label via aria-labelledby
                if not label_text:
                    labelledby = await inp.get_attribute("aria-labelledby") or ""
                    if labelledby:
                        lbl_el = await page.query_selector(f'#{labelledby}')
                        if lbl_el:
                            label_text = (await lbl_el.text_content() or "").lower()

                placeholder = (await inp.get_attribute("placeholder") or "").lower()
                combined = label_text + " " + placeholder

                if "city" in combined or "location" in combined:
                    await inp.fill(app_data.get("location", "Zurich"))
                elif "linkedin" in combined:
                    await inp.fill(app_data.get("linkedin_url", ""))
                elif "phone" in combined or "mobile" in combined:
                    if app_data.get("phone"):
                        await inp.fill(app_data["phone"])
                elif "year" in combined and ("experience" in combined or "exp" in combined):
                    # "How many years of experience..." — fill with sensible default
                    await inp.fill("8")
                elif "salary" in combined or "compensation" in combined:
                    await inp.fill("140000")
                elif await inp.get_attribute("type") == "number":
                    # Generic number field — fill with 1 as safe default
                    await inp.fill("1")
                await _human_delay(100, 300)
            except Exception:
                continue

        # ── Select / dropdown elements ─────────────────────────────────────
        selects = await page.query_selector_all('select')
        for sel_el in selects:
            try:
                if not await sel_el.is_visible():
                    continue
                current_val = await sel_el.input_value()
                if current_val and current_val not in ("", "Select an option", "-- Select --"):
                    continue  # already has a value

                # Get all options
                options = await sel_el.query_selector_all('option')
                non_empty_opts = []
                for opt in options:
                    v = await opt.get_attribute("value") or ""
                    t = (await opt.text_content() or "").strip()
                    if v and t and t.lower() not in ("select an option", "-- select --",
                                                      "choose an option", "please select"):
                        non_empty_opts.append(v)

                if non_empty_opts:
                    # Pick "Yes" if available (for work-auth type questions), else first option
                    yes_opt = next((v for v in non_empty_opts if v.lower() in ("yes", "true")), None)
                    await sel_el.select_option(yes_opt or non_empty_opts[0])
                    log.append(f"Selected dropdown option: {yes_opt or non_empty_opts[0]}")
                    await _human_delay(200, 400)
            except Exception:
                continue

        # ── File upload (CV/Resume) ────────────────────────────────────────
        upload_field = await page.query_selector('input[type="file"]')
        if upload_field and cv_path and os.path.exists(cv_path):
            try:
                log.append("Uploading CV...")
                await upload_field.set_input_files(cv_path)
                await _human_delay(1500, 2500)
            except Exception as ue:
                log.append(f"CV upload warning: {ue}")

        # ── Detect Submit / Review / Next / Done buttons ───────────────────
        submit_btn = None
        next_btn = None

        # "Submit application" is the final step
        for sel in [
            'button:has-text("Submit application")', 
            'button:has-text("Submit")',
            'button[aria-label*="Submit application"]'
        ]:
            b = await page.query_selector(sel)
            if b and await b.is_visible():
                submit_btn = b
                break
        
        # "Review" precedes Submit
        if not submit_btn:
            for sel in ['button:has-text("Review")', 'button[aria-label*="Review your application"]']:
                b = await page.query_selector(sel)
                if b and await b.is_visible():
                    submit_btn = b  # treat Review as a submit-path button
                    break

        # "Next" / "Continue"
        if not submit_btn:
            for sel in [
                'button:has-text("Next")', 
                'button:has-text("Continue")', 
                'button:has-text("Weiter")',
                'button[aria-label*="Continue to next step"]'
            ]:
                b = await page.query_selector(sel)
                if b and await b.is_visible():
                    next_btn = b
                    break

        # Vision Fallback for navigation buttons
        if not submit_btn and not next_btn:
            log.append("Navigation buttons not found in form. Attempting Vision recovery...")
            vision_id = await _identify_with_vision(page, "Find the 'Next', 'Review', 'Continue', or 'Submit application' button to proceed.", log)
            if vision_id:
                target = await page.query_selector(f'[data-cr-id="{vision_id}"]')
                if target:
                    text = (await target.inner_text() or "").lower()
                    # Filter out obvious navigation icons or unrelated elements
                    if any(nav in text for nav in ["home", "jobs", "messaging", "notifications", "me"]):
                        log.append(f"Vision recovery misidentified navigation element {vision_id} as button. Skipping.")
                    elif "submit" in text or "review" in text:
                        submit_btn = target
                        log.append(f"Vision recovery matched: SUBMIT (via ID {vision_id})")
                        # Add force-click for vision targets too
                        try:
                            await target.click(force=True, timeout=5000)
                        except Exception:
                            await page.evaluate("el => el.click()", target)
                    else:
                        next_btn = target
                        log.append(f"Vision recovery matched: NEXT (via ID {vision_id})")
                        # Add force-click for vision targets too
                        try:
                            await target.click(force=True, timeout=5000)
                        except Exception:
                            await page.evaluate("el => el.click()", target)

        # ── Detect stuck state (same page for 2 iterations) ───────────────
        try:
            current_html = await page.inner_html('.jobs-easy-apply-modal, .artdeco-modal, .top-level-modal-container') or ""
        except Exception:
            current_html = ""

        if submit_btn:
            # Uncheck "Follow company" if present
            for follow_sel in ['input[id*="follow-company"]', 'input[aria-label*="follow"]']:
                fc = await page.query_selector(follow_sel)
                if fc:
                    try: await fc.uncheck()
                    except Exception: pass

            log.append("Clicking Submit application...")
            try:
                # Force click to bypass transparent overlays
                await submit_btn.click(force=True, timeout=5000)
            except Exception:
                await page.evaluate("el => el.click()", submit_btn)
            await _human_delay(3000, 5000)

            # Check for success confirmation
            for conf_sel in [
                '[data-test-modal-id="post-apply-modal"]',
                'h2:has-text("Application submitted")',
                'h3:has-text("Your application was sent")',
                '.artdeco-toast-item--success',
                'h2:has-text("applied")',
                'button:has-text("Done")',
                'button:has-text("Dismiss")',
            ]:
                conf = await page.query_selector(conf_sel)
                if conf and await conf.is_visible():
                    log.append("Application submitted successfully!")
                    try: await conf.click()
                    except Exception: pass
                    return {"success": True, "intervention": False,
                            "message": "Applied via LinkedIn Easy Apply.", "log": log}

            # If no confirmation found, treat as another step and keep going
            log.append("Submit clicked — checking for next step or confirmation...")

        elif next_btn:
            # Check if Next is disabled (required fields not filled)
            is_disabled = await next_btn.get_attribute("disabled")
            aria_disabled = await next_btn.get_attribute("aria-disabled")
            if is_disabled is not None or aria_disabled == "true":
                log.append("Next button is disabled — required fields may be empty. Stopping.")
                break

            log.append("Clicking Next...")
            try:
                # Force click to bypass transparent overlays
                await next_btn.click(force=True, timeout=5000)
            except Exception:
                await page.evaluate("el => el.click()", next_btn)
            
            # Wait for form to transition to next step
            await _human_delay(1200, 2000)
            try:
                await page.wait_for_load_state("domcontentloaded", timeout=5000)
            except Exception:
                pass

        else:
            # No navigation button found
            if current_html and current_html == prev_step_html:
                log.append("Form appears stuck — no progress detected.")
                break
            log.append("No Next/Submit button found — checking for completion...")
            # One last success check - must be specific
            for conf_sel in ['h2:has-text("Application submitted")', 'h3:has-text("Your application was sent")']:
                conf = await page.query_selector(conf_sel)
                if conf and await conf.is_visible():
                    return {"success": True, "intervention": False,
                            "message": "Applied via LinkedIn Easy Apply.", "log": log}
            break

        prev_step_html = current_html

    # Final check after loop - must be specific
    for conf_sel in [
        'h2:has-text("Application submitted")',
        'h3:has-text("Your application was sent")',
    ]:
        conf = await page.query_selector(conf_sel)
        if conf and await conf.is_visible():
            return {"success": True, "intervention": False,
                    "message": "Applied via LinkedIn Easy Apply.", "log": log}

    return {
        "success": False,
        "intervention": True,
        "message": (
            "LinkedIn Easy Apply needs manual completion — likely has required questions "
            "(e.g. work authorization, specific screening questions) that need your input. "
            "The screenshot shows the questions it stopped on. Open the posting yourself to "
            "answer them and submit, then mark the application as applied."
        ),
        "log": log,
    }


async def _apply_workday(page, app_data: dict, creds: dict, user_email: str) -> dict:
    """Workday ATS application flow."""
    log = []
    try:
        log.append("Navigating to Workday job posting...")
        await page.goto(app_data["url"], wait_until="domcontentloaded", timeout=30000)
        await _human_delay(2000, 4000)

        # Check for "Sign in with LinkedIn"
        li_signin = await page.query_selector('button:has-text("LinkedIn")') or \
                    await page.query_selector('[aria-label*="LinkedIn"]') or \
                    await page.query_selector('a:has-text("Sign in with LinkedIn")')
        if li_signin and creds.get("linkedin_username"):
            log.append("Attempting 'Sign in with LinkedIn'...")
            # The click MUST happen inside expect_popup so Playwright can intercept the new window
            try:
                async with page.expect_popup(timeout=10000) as popup_info:
                    await li_signin.click()
                popup = await popup_info.value
                if popup:
                    login_ok = await _linkedin_login(popup, creds, log)
                    if not login_ok:
                        log.append("LinkedIn SSO login needs manual verification — continuing without SSO.")
                    else:
                        await popup.wait_for_close(timeout=20000)
            except Exception as popup_err:
                # No popup opened — LinkedIn SSO may have redirected in the same tab
                log.append(f"LinkedIn SSO popup not detected ({popup_err}), checking page state...")
            await _human_delay(2000, 3000)

        # Click "Apply"
        apply_btn = await page.query_selector('a[data-automation-id*="Apply"]') or \
                    await page.query_selector('button:has-text("Apply")')
        if not apply_btn:
            return {
                "success": False,
                "intervention": True,
                "message": "Could not find the Apply button on this Workday posting.",
                "log": log
            }
        await apply_btn.click()
        await _human_delay(2000, 4000)

        # Account creation / login
        create_account_btn = await page.query_selector('a:has-text("Create Account")') or \
                             await page.query_selector('button:has-text("Create Account")')
        existing_login_btn = await page.query_selector('input#username')

        new_account = None
        if existing_login_btn:
            # Try existing email login
            await _type_like_human(page, 'input#username', user_email)
            pwd_field = await page.query_selector('input#password')
            if pwd_field:
                # We don't know the existing Workday password — needs intervention
                return {
                    "success": False,
                    "intervention": True,
                    "message": f"Workday requires login for this company. Please enter your password for {user_email} on the job portal, then click 'Resume Automation'.",
                    "log": log,
                }
        elif create_account_btn:
            # Create a new account
            await create_account_btn.click()
            await _human_delay(1500, 3000)
            password = _generate_password()
            new_account = {
                "platform_name": f"Workday @ {app_data.get('company', 'unknown')}",
                "platform_url": app_data["url"],
                "username": user_email,
                "password": password,
                "notes": "Account auto-created during job application",
            }

            # Fill registration form
            email_fields = await page.query_selector_all('input[type="email"]')
            for f in email_fields:
                await f.fill(user_email)
            pass_fields = await page.query_selector_all('input[type="password"]')
            for f in pass_fields:
                await f.fill(password)
            await _human_delay(500, 1000)

            confirm_btn = await page.query_selector('button:has-text("Create Account")') or \
                          await page.query_selector('button[type="submit"]')
            if confirm_btn:
                await confirm_btn.click()
                await _human_delay(3000, 5000)

            # Check for email verification notice
            if await page.query_selector('text=verify') or await page.query_selector('text=check your email'):
                return {
                    "success": False,
                    "intervention": True,
                    "message": "Email verification required. Please check your inbox and click the verification link, then click 'Resume Automation'.",
                    "log": log,
                    "new_account": new_account,
                }

        # Generic form fill
        result = await _fill_generic_form(page, app_data, log)
        result["new_account"] = new_account
        return result

    except Exception as e:
        logger.exception("Workday apply error")
        return {"success": False, "intervention": False, "message": f"Error: {str(e)}", "log": log}


async def _apply_greenhouse(page, app_data: dict, user_email: str) -> dict:
    """Greenhouse ATS application flow."""
    log = []
    try:
        log.append("Navigating to Greenhouse job posting...")
        await page.goto(app_data["url"], wait_until="domcontentloaded", timeout=30000)
        await _human_delay(1500, 3000)

        # Greenhouse typically has a direct form
        log.append("Filling Greenhouse application form...")

        # Upload CV
        upload = await page.query_selector('input[type="file"]')
        if upload and app_data.get("cv_path") and os.path.exists(app_data["cv_path"]):
            log.append("Uploading CV...")
            await upload.set_input_files(app_data["cv_path"])
            await _human_delay(1500, 3000)

        # Fill standard fields
        for selector, value in [
            ('#first_name', app_data.get("first_name", "")),
            ('#last_name', app_data.get("last_name", "")),
            ('#email', user_email),
            ('#phone', app_data.get("phone", "")),
        ]:
            field = await page.query_selector(selector)
            if field and value:
                await field.fill("")
                await _type_like_human(page, selector, value)
                await _human_delay(200, 500)

        # Cover letter (textarea)
        cl_field = await page.query_selector('textarea[name*="cover"]') or \
                   await page.query_selector('#cover_letter_text')
        if cl_field and app_data.get("cover_letter"):
            await cl_field.fill(app_data["cover_letter"][:3000])
            await _human_delay(500, 1000)

        # Submit
        submit = await page.query_selector('#submit_app')
        if submit:
            log.append("Submitting application...")
            await submit.click()
            await _human_delay(3000, 5000)
            if "confirmation" in page.url or await page.query_selector('text=thank you'):
                log.append("Greenhouse application submitted!")
                return {"success": True, "intervention": False, "message": "Applied via Greenhouse.", "log": log}

        return {
            "success": False,
            "intervention": True,
            "message": "Greenhouse submission could not be confirmed. Please check and complete manually.",
            "log": log,
        }
    except Exception as e:
        logger.exception("Greenhouse apply error")
        return {"success": False, "intervention": False, "message": f"Error: {str(e)}", "log": log}


async def _apply_lever(page, app_data: dict, user_email: str) -> dict:
    """Lever ATS application flow (jobs.lever.co)."""
    log = []
    try:
        log.append("Navigating to Lever job posting...")
        await page.goto(app_data["url"], wait_until="domcontentloaded", timeout=30000)
        await _human_delay(1500, 3000)

        # Click Apply button if present
        apply_btn = await page.query_selector('a.postings-btn:has-text("Apply")') or \
                    await page.query_selector('a:has-text("Apply for this job")')
        if apply_btn:
            log.append("Clicking Apply button...")
            await apply_btn.click()
            await _human_delay(1500, 3000)

        log.append("Filling Lever application form...")

        # Upload CV
        upload = await page.query_selector('input[type="file"]')
        if upload and app_data.get("cv_path") and os.path.exists(app_data["cv_path"]):
            log.append("Uploading CV...")
            await upload.set_input_files(app_data["cv_path"])
            await _human_delay(1500, 3000)

        # Standard Lever field IDs
        for selector, value in [
            ('input[name="name"]', f"{app_data.get('first_name', '')} {app_data.get('last_name', '')}".strip()),
            ('input[name="email"]', user_email),
            ('input[name="phone"]', app_data.get("phone", "")),
            ('input[name="org"]', app_data.get("company", "")),
            ('input[name="urls[LinkedIn]"]', app_data.get("linkedin_url", "")),
        ]:
            field = await page.query_selector(selector)
            if field and value:
                await field.fill("")
                await field.fill(value)
                await _human_delay(200, 400)

        # Cover letter textarea
        cl_field = await page.query_selector('textarea[name="comments"]') or \
                   await page.query_selector('textarea[name*="cover"]')
        if cl_field and app_data.get("cover_letter"):
            await cl_field.fill(app_data["cover_letter"][:3000])
            await _human_delay(500, 1000)

        # Submit
        submit = await page.query_selector('button[type="submit"]:has-text("Submit application")') or \
                 await page.query_selector('button[type="submit"]')
        if submit:
            log.append("Submitting application...")
            await submit.click()
            await _human_delay(3000, 5000)
            if "thanks" in page.url or "confirmation" in page.url or \
               await page.query_selector('h2:has-text("Thank")') or \
               await page.query_selector('text=application has been submitted'):
                log.append("Lever application submitted!")
                return {"success": True, "intervention": False, "message": "Applied via Lever.", "log": log}

        return {
            "success": False,
            "intervention": True,
            "message": "Lever submission could not be confirmed. Please check and complete manually.",
            "log": log,
        }
    except Exception as e:
        logger.exception("Lever apply error")
        return {"success": False, "intervention": False, "message": f"Error: {str(e)}", "log": log}


async def _apply_jobsch(page, app_data: dict, user_email: str) -> dict:
    """Jobs.ch application flow — typically redirects to company ATS or has a native apply form."""
    log = []
    try:
        log.append("Navigating to jobs.ch posting...")
        await page.goto(app_data["url"], wait_until="domcontentloaded", timeout=30000)
        await _human_delay(2000, 4000)

        # jobs.ch often has a direct "Jetzt bewerben" / "Apply now" button that redirects to company portal
        apply_btn = await page.query_selector('a:has-text("Jetzt bewerben")') or \
                    await page.query_selector('a:has-text("Apply now")') or \
                    await page.query_selector('button:has-text("Jetzt bewerben")') or \
                    await page.query_selector('a[data-cy="apply-button"]') or \
                    await page.query_selector('a.job-application-link')

        if apply_btn:
            # Capture where this redirects — may go to an external company ATS
            external_url = await apply_btn.get_attribute("href") or ""
            if external_url and "jobs.ch" not in external_url.lower():
                # Redirects to company ATS — detect and route
                redirected_ats = _detect_ats(external_url)
                log.append(f"jobs.ch redirects to: {redirected_ats.upper()} — {external_url}")
                redirect_data = dict(app_data)
                redirect_data["url"] = external_url
                if redirected_ats == "workday":
                    return await _apply_workday(page, redirect_data, app_data, user_email)
                elif redirected_ats == "greenhouse":
                    return await _apply_greenhouse(page, redirect_data, user_email)
                elif redirected_ats == "lever":
                    return await _apply_lever(page, redirect_data, user_email)
                else:
                    log.append("Clicking apply button to navigate to form...")
                    async with page.expect_navigation(timeout=15000):
                        await apply_btn.click()
                    await _human_delay(2000, 4000)
                    # Re-detect after navigation
                    new_ats = _detect_ats(page.url)
                    if new_ats != "generic":
                        redirect_data["url"] = page.url
                        if new_ats == "workday":
                            return await _apply_workday(page, redirect_data, app_data, user_email)
                        elif new_ats == "greenhouse":
                            return await _apply_greenhouse(page, redirect_data, user_email)
                        elif new_ats == "lever":
                            return await _apply_lever(page, redirect_data, user_email)
                    return await _fill_generic_form(page, redirect_data, log)
            else:
                log.append("Clicking apply button...")
                await apply_btn.click()
                await _human_delay(2000, 4000)
                return await _fill_generic_form(page, app_data, log)

        return {
            "success": False,
            "intervention": True,
            "message": "Could not find the Apply button on jobs.ch. Please apply manually.",
            "log": log,
        }
    except Exception as e:
        logger.exception("jobs.ch apply error")
        return {"success": False, "intervention": False, "message": f"Error: {str(e)}", "log": log}


async def _fill_generic_form(page, app_data: dict, log: list) -> dict:
    """
    Generic form filler: tries to fill common fields and upload CV.
    Falls back to intervention if it can't determine progress.
    """
    log.append("Running generic form-fill strategy...")

    # Upload CV if file upload present
    upload = await page.query_selector('input[type="file"]')
    if upload and app_data.get("cv_path") and os.path.exists(app_data["cv_path"]):
        log.append("Uploading CV...")
        await upload.set_input_files(app_data["cv_path"])
        await _human_delay(1500, 3000)

    # Fill email
    for sel in ['input[type="email"]', 'input[name*="email"]', 'input[id*="email"]']:
        field = await page.query_selector(sel)
        if field:
            val = await field.input_value()
            if not val:
                await field.fill(app_data.get("email", ""))
                break

    # Fill name fields
    for sel in ['input[name*="first"]', 'input[id*="first"]', 'input[placeholder*="First"]']:
        field = await page.query_selector(sel)
        if field:
            val = await field.input_value()
            if not val:
                await field.fill(app_data.get("first_name", ""))

    for sel in ['input[name*="last"]', 'input[id*="last"]', 'input[placeholder*="Last"]']:
        field = await page.query_selector(sel)
        if field:
            val = await field.input_value()
            if not val:
                await field.fill(app_data.get("last_name", ""))

    # Check for CAPTCHA
    if await page.query_selector('iframe[title*="reCAPTCHA"]') or \
       await page.query_selector('[class*="captcha"]'):
        return {
            "success": False,
            "intervention": True,
            "message": "CAPTCHA detected. The portal requires a human check, so this application needs to be finished by hand — open the posting from the dialog and submit it there.",
            "log": log,
        }

    # Try finding submit button
    submit = await page.query_selector('button[type="submit"]') or \
             await page.query_selector('input[type="submit"]') or \
             await page.query_selector('button:has-text("Submit")') or \
             await page.query_selector('button:has-text("Apply")')

    if not submit:
        return {
            "success": False,
            "intervention": True,
            "message": "This application form requires manual completion. Please fill in remaining fields and submit, then click 'Resume Automation'.",
            "log": log,
        }

    log.append("Submitting application...")
    await submit.click()
    await _human_delay(3000, 5000)
    log.append("Form submitted.")
    return {"success": True, "intervention": False, "message": "Application submitted via generic form.", "log": log}


# ─────────────────────────────────────────────────────────────────────────────
# Universal Interaction Loop (The Cognitive Engine)
# ─────────────────────────────────────────────────────────────────────────────

async def _universal_interaction_loop(page, app_data: dict, user_email: str, ats_hint: str = "generic") -> dict:
    """
    Unified loop that uses Gemini Vision to navigate any site and complete applications.
    """
    log = [f"Starting Universal Interaction Loop (Hint: {ats_hint})"]
    step_history = []
    max_steps = 25
    llm = LLMAnalysisService()
    
    # 1. Initial Navigation
    try:
        log.append(f"Navigating to {app_data['url']}")
        await page.goto(app_data["url"], wait_until="domcontentloaded", timeout=45000)
        await _human_delay(2000, 4000)
    except Exception as e:
        log.append(f"Initial navigation failed: {str(e)}")
        return {"success": False, "intervention": False, "message": f"Navigation error: {str(e)}", "log": log}

    # 2. Main Loop
    for step in range(max_steps):
        log.append(f"--- Cognitive Step {step + 1} ---")
        
        # A. Recursive Cleanup: Ensure no overlays are blocking the view
        # We do this up to 3 times to handle layered popups (e.g. Cookie -> Sign In)
        for i in range(3):
            if await _dismiss_overlays(page, log):
                await _human_delay(1000, 2000)
            else:
                break
        
        # B. Check for Login Wall on Job Page
        # If we see a sign-in modal/wall but we are supposed to be logged in, 
        # we try to close it once, or re-verify session.
        if await page.query_selector('.modal__overlay--visible, [data-test-id="auth-wall"], .login-modal'):
            log.append("Detected potential Login Wall / Modal. Attempting to dismiss or handle...")
            # Try specific dismiss button for LinkedIn's 'Sign in to see more'
            dismiss = await page.query_selector('.modal__dismiss, button[aria-label="Dismiss"], button[aria-label="Close"]')
            if dismiss:
                log.append("Found dismiss button for Auth Modal. Clicking...")
                await dismiss.click()
                await _human_delay(1500, 2500)
        
        # C. Label elements
        try:
            labeled_count = await page.evaluate(_LABEL_ELEMENTS_JS)
            log.append(f"Labeled {labeled_count} elements.")
        except Exception as e:
            log.append(f"Error labeling elements: {str(e)}")
        
        # C. Take screenshot
        screenshot = await page.screenshot(type="png", full_page=False)
        
        # D. Decide action
        decision = await llm.decide_universal_apply_action(
            screenshot_bytes=screenshot,
            page_url=page.url,
            user_profile=app_data, # Contains all user details
            step_history=step_history
        )
        
        # Clean up labels
        await page.evaluate("document.querySelectorAll('.cr-vision-label').forEach(e => e.remove())")
        
        log.append(f"Decision: {decision.get('action')} - {decision.get('reasoning')}")
        step_history.append(f"{decision.get('action')}: {decision.get('reasoning')}")
        
        # E. Process Decision
        action = decision.get("action")
        current_stage = decision.get("current_stage")
        account_meta = decision.get("account_metadata", {})
        
        if account_meta.get("is_creating_account"):
            log.append(f"Detected account creation for platform: {account_meta.get('platform_name')}")
            # The AutoApplyAgent.run_automation method will handle saving this to DB
            # if we include it in the return dict.
            result_account = {
                "platform_name": account_meta.get("platform_name"),
                "platform_url": page.url,
                "username": account_meta.get("username") or app_data.get("email"),
                "password": account_meta.get("password") or "Auto-generated",
                "notes": f"Created during {current_stage} stage"
            }
        else:
            result_account = None

        if action == "FINISH_SUCCESS" or decision.get("is_success_page"):
            log.append("LLM confirmed application success page. Running final validation...")
            
            # Final Validation Lock: Check for email confirmation
            email_verified = False
            if app_data.get("email_username") and app_data.get("email_password"):
                log.append("Polling email for confirmation...")
                verifier = EmailVerificationService(app_data["email_username"], app_data["email_password"])
                # Wait a bit for email to arrive
                await asyncio.sleep(10)
                email_verified = await verifier.verify_confirmation(app_data.get("company", ""), app_data.get("job_title", ""))
                if email_verified:
                    log.append("Email confirmation received! Double-lock success verified.")
                else:
                    log.append("No confirmation email found yet (this is common, visual success still holds).")

            return {
                "success": True, 
                "intervention": False, 
                "message": "Applied successfully. Visual confirmation verified." + (" Email verified." if email_verified else ""), 
                "log": log,
                "new_account": result_account
            }
            
        if action == "INTERVENTION":
            log.append(f"Intervention required: {decision.get('reason')}")
            return {"success": False, "intervention": True, "message": decision.get("reason", "Agent got stuck."), "log": log}
            
        if action == "WAIT":
            await _human_delay(3000, 5000)
            continue
            
        # F. Execute Action
        try:
            executed = await _execute_agent_action(page, decision, app_data, log)
            if not executed:
                log.append("Action execution failed or was skipped.")
        except Exception as e:
            log.append(f"Error executing action {action}: {str(e)}")
            
        await _human_delay(1500, 3000)
        
        # Check for URL change as progress indicator
        if step > 0 and step % 5 == 0:
            log.append(f"Step {step}: Current URL is {page.url}")

    return {
        "success": False,
        "intervention": True,
        "message": "Maximum steps reached without confirmation.",
        "log": log
    }

async def _dismiss_overlays(page, log) -> bool:
    """Attempt to clear common blocking elements. Returns True if something was clicked."""
    dismissed = False
    for sel in [
        'button:has-text("Accept")', 'button:has-text("Agree")', 'button:has-text("Akzeptieren")',
        'button[aria-label="Dismiss"]', 'button[aria-label="Close"]', 'button[aria-label="Close modal"]',
        '.artdeco-modal__dismiss', '.modal__close', '.privacy-policy-banner__dismiss',
        'button:has-text("Reject")', 'button:has-text("Ablehnen")',
        '.artdeco-toast-item__dismiss', 'button:has-text("Agree & Join")',
        'button:has-text("Maybe later")', 'button:has-text("Not now")',
        'button[aria-label="Dismiss notification"]',
        '.p0.m0.artdeco-button--tertiary[aria-label*="Dismiss"]' # LinkedIn specific
    ]:
        try:
            el = await page.query_selector(sel)
            if el and await el.is_visible():
                await el.click(timeout=2000)
                log.append(f"Dismissed overlay: {sel}")
                dismissed = True
                # Small delay between multiple dismissals
                await asyncio.sleep(0.5)
        except Exception:
            pass
    return dismissed

async def _execute_agent_action(page, decision: dict, app_data: dict, log: list) -> bool:
    """Helper to perform the Playwright action decided by the LLM."""
    action = decision.get("action")
    element_id = decision.get("element_id")
    value = decision.get("value")
    
    if not element_id and action not in ["WAIT", "FINISH_SUCCESS", "INTERVENTION"]:
        log.append(f"Warning: {action} requested but no element_id provided.")
        return False
        
    selector = f'[data-cr-id="{element_id}"]'
    target = await page.query_selector(selector)
    if not target:
        log.append(f"Error: Element [{element_id}] not found on page.")
        return False

    if action == "CLICK":
        log.append(f"Action: Clicking element [{element_id}]")
        try:
            await target.click(timeout=5000)
        except Exception:
            await page.evaluate("el => el.click()", target) # Force click via JS
        return True
        
    if action == "TYPE":
        log.append(f"Action: Typing into element [{element_id}]")
        await target.scroll_into_view_if_needed()
        await target.fill("") # Clear first
        await target.type(value or "", delay=random.randint(50, 150))
        return True
        
    if action == "UPLOAD":
        log.append(f"Action: Uploading file to element [{element_id}]")
        cv_path = app_data.get("cv_path")
        if cv_path and os.path.exists(cv_path):
            await target.set_input_files(cv_path)
            return True
        log.append("Upload failed: CV path missing or file not found.")
        return False
        
    if action == "SELECT":
        log.append(f"Action: Selecting '{value}' in element [{element_id}]")
        await target.select_option(label=value) if value else None
        return True
        
    return False

#: Chromium flags that make a headless run look like an ordinary browser.
#: Mirrors `linkedin_browser._STEALTH_ARGS`, which has been running headless
#: against LinkedIn for months — so this is a proven set, not a guess.
_HEADLESS_ARGS = [
    "--disable-blink-features=AutomationControlled",
    "--no-sandbox",
    "--disable-dev-shm-usage",
    "--disable-infobars",
    "--disable-extensions",
    "--disable-gpu",
    "--window-size=1280,900",
    "--lang=en-US,en",
    "--no-first-run",
    "--no-default-browser-check",
    "--disable-features=IsolateOrigins,site-per-process",
]

#: Flags for the headed debugging mode. Kept separate so the two cannot drift
#: into one list that is wrong for both.
_HEADED_ARGS = [
    "--start-maximized",
    "--disable-blink-features=AutomationControlled",
    "--disable-infobars",
    "--no-first-run",
    "--no-default-browser-check",
]

#: How many form fields to describe back to the user. A long portal form has
#: dozens; the point is to show what the agent was looking at, not to mirror
#: the page.
_MAX_REPORTED_FIELDS = 25


async def _capture_intervention_evidence(page, app_data: dict, user_email: str) -> dict:
    """Record what the agent was looking at when it got stuck (MT-1).

    This is the whole reason headless is now safe. Previously the only way to
    see why an application stalled was to look at the Chromium window on the
    server's desktop — which the user could not reach even locally once the
    session had closed, because the context is torn down before they are asked
    anything. "Check the browser window" was already an instruction nobody
    could follow.

    Captured **before** `context.close()`, because afterwards there is nothing
    left to look at:

    * a full-page screenshot, stored under the user's own upload directory and
      served only through an authenticated route (§0.11);
    * the URL, title and the visible, editable form fields, so a question the
      agent could not answer is legible as text rather than only as a picture.

    A failure here must never turn a recoverable intervention into an error —
    the diagnosis may not break what it describes (§0.8). Everything is
    best-effort and returns `{}` on failure.
    """
    evidence: dict = {}
    try:
        evidence["url"] = page.url
    except Exception:
        pass
    try:
        evidence["title"] = await page.title()
    except Exception:
        pass

    # ── the fields ──────────────────────────────────────────────────────────
    try:
        evidence["fields"] = await page.evaluate(
            """
            () => {
              const out = [];
              const els = document.querySelectorAll(
                'input:not([type=hidden]), textarea, select'
              );
              for (const el of els) {
                const r = el.getBoundingClientRect();
                if (!r.width || !r.height) continue;          // invisible
                let label = '';
                if (el.labels && el.labels.length) label = el.labels[0].innerText;
                label = (label || el.getAttribute('aria-label') ||
                         el.getAttribute('placeholder') || el.name || el.id || '').trim();
                out.push({
                  label: label.slice(0, 120),
                  type: (el.type || el.tagName || '').toLowerCase(),
                  required: !!el.required,
                  filled: !!(el.value && String(el.value).trim()),
                });
                if (out.length >= 60) break;
              }
              return out;
            }
            """
        )
        if isinstance(evidence.get("fields"), list):
            evidence["fields"] = evidence["fields"][:_MAX_REPORTED_FIELDS]
    except Exception as e:
        logger.debug(f"Could not read form fields for intervention evidence: {e}")

    # ── the screenshot ──────────────────────────────────────────────────────
    try:
        safe_user = user_email.replace("@", "_").replace(".", "_")
        app_id = app_data.get("application_id") or "unknown"
        from app.config import settings as _settings
        rel_dir = os.path.join(
            _settings.upload_base_path or "uploads", str(app_data.get("user_id") or safe_user),
            "applications", str(app_id),
        )
        os.makedirs(rel_dir, exist_ok=True)
        name = f"intervention_{datetime.utcnow().strftime('%Y%m%d_%H%M%S')}.png"
        path = os.path.join(rel_dir, name)
        await page.screenshot(path=path, full_page=True)
        evidence["screenshot_path"] = path
        logger.info(f"Captured intervention screenshot: {path}")
        # The form's structure, for building handlers against real markup
        # without anyone signing in by hand. Scripts and styles removed, password
        # values blanked; private like the screenshot — no route serves it.
        try:
            snap = await page.evaluate("""() => {
                const c = document.documentElement.cloneNode(true);
                c.querySelectorAll('script, style, noscript, svg, link').forEach(e => e.remove());
                c.querySelectorAll('input[type=password]').forEach(e => e.setAttribute('value', ''));
                return '<!-- ' + location.href + ' -->' + c.outerHTML;
            }""")
            snap_path = path.replace(".png", "_form.html")
            with open(snap_path, "w", encoding="utf-8") as fh:
                fh.write(snap)
            evidence["form_snapshot_path"] = snap_path
        except Exception as e_snap:
            logger.warning(f"Could not save form snapshot: {e_snap}")
    except Exception as e:
        logger.warning(f"Could not capture intervention screenshot: {e}")

    return evidence


async def _attach_evidence(page, app_data: dict, user_email: str, result: dict) -> dict:
    """Attach intervention evidence to `result`, if it needs any.

    The branch lives here rather than inline in the browser session so it can
    be tested without a real Playwright. Mutation testing caught this: with the
    decision inline, disabling it left the whole suite green — the capture
    helper was covered, and nothing proved it was ever reached.

    A successful run gets no screenshot: it is not a diagnosis, and taking one
    costs a full-page render on every application.
    """
    if not result.get("intervention"):
        return result
    result["evidence"] = await _capture_intervention_evidence(page, app_data, user_email)
    return result


def _run_playwright_in_thread(ats: str, app_data: dict, user_email: str, linkedin_cookies: list = None) -> dict:
    """
    Run the full Playwright browser session in a dedicated thread with its own
    event loop. Required on Windows because FastAPI's SelectorEventLoop cannot
    spawn subprocesses (Playwright needs ProactorEventLoop on Windows).

    Uses the new ApplyOrchestrator (state machine + LLMBridge) instead of the
    legacy monolithic interaction loop.
    """
    async def _browser_session():
        from playwright.async_api import async_playwright
        from agents.apply_engine.orchestrator import ApplyOrchestrator
        import json as _json_mod
        import pathlib
        import os

        profile_dir = os.path.join(
            os.getcwd(), "browser_profiles",
            user_email.replace("@", "_").replace(".", "_")
        )
        os.makedirs(profile_dir, exist_ok=True)

        # Reset Chromium's crash flag before launch so the "Chromium didn't shut
        # down correctly" restore dialog never appears.  The flag is written when
        # Chromium exits uncleanly (e.g. the previous context wasn't closed).
        _prefs = pathlib.Path(profile_dir) / "Default" / "Preferences"
        if _prefs.exists():
            try:
                _pdata = _json_mod.loads(_prefs.read_text(encoding="utf-8"))
                _pdata.setdefault("profile", {})["exit_type"] = "Normal"
                _pdata.setdefault("profile", {})["exited_cleanly"] = True
                _prefs.write_text(_json_mod.dumps(_pdata), encoding="utf-8")
            except Exception as _e:
                logger.warning(f"Could not reset Chromium exit flag: {_e}")

        from app.config import settings as _settings
        headless = bool(getattr(_settings, "auto_apply_headless", True))

        async with async_playwright() as pw:
            ua = _stealth_headers()["User-Agent"]
            identity = {"user_agent": ua}
            if ats == "linkedin" and linkedin_cookies:
                # A random user agent presenting the LinkedIn session gets it revoked.
                from app.services.linkedin_browser import LINKEDIN_CONTEXT_OPTIONS
                identity = dict(LINKEDIN_CONTEXT_OPTIONS)
            context = await pw.chromium.launch_persistent_context(
                user_data_dir=profile_dir,
                # MT-1: headless by default. A visible window belongs to
                # whoever is sitting at the server, which on a hosted instance
                # is nobody. See `settings.auto_apply_headless`.
                headless=headless,
                args=_HEADLESS_ARGS if headless else _HEADED_ARGS,
                viewport=_random_viewport(),
                **identity,
            )
            logger.info(
                f"Auto-apply browser launched ({'headless' if headless else 'headed'}) "
                f"for {ats}"
            )

            try:
                # Inject LinkedIn session cookies to bypass login
                if ats == "linkedin" and linkedin_cookies:
                    try:
                        from app.services.linkedin_browser import apply_linkedin_identity
                        await apply_linkedin_identity(context, linkedin_cookies)
                        logger.info(f"Injected {len(linkedin_cookies)} LinkedIn cookies.")
                    except Exception as e:
                        logger.warning(f"Cookie injection failed: {e}")

                # Stealth: hide webdriver flag
                await context.add_init_script("""
                    Object.defineProperty(navigator, 'webdriver', { get: () => undefined });
                    Object.defineProperty(navigator, 'plugins',   { get: () => [1, 2, 3] });
                """)

                page = context.pages[0] if context.pages else await context.new_page()
                if not headless:
                    try:
                        await page.bring_to_front()
                    except Exception:
                        pass

                # For LinkedIn: verify the session is live before navigating to the job URL.
                # Stale cookies cause /signup/cold-join redirects if we skip this step.
                session_log: list = []
                if ats == "linkedin":
                    session_ok = await _ensure_linkedin_session(page, app_data, session_log)
                    for line in session_log:
                        logger.info(line)
                    if not session_ok:
                        result_dict = {
                            "success": False,
                            "intervention": True,
                            "message": (
                                "Could not establish a LinkedIn session. "
                                "Please reconnect LinkedIn from the dashboard "
                                "(Settings → LinkedIn Connection) and try again."
                            ),
                            "log": session_log,
                        }
                        return await _attach_evidence(
                            page, app_data, user_email, result_dict
                        )

                # Run the new state-machine orchestrator with user's preferred AI provider
                orchestrator = ApplyOrchestrator(provider=app_data.get("llm_provider", "gemini"))
                apply_result = await orchestrator.run(page, app_data)

                logger.info(f"Orchestrator call summary: {orchestrator.call_summary()}")

                await _human_delay(2000, 4000)
                result_dict = apply_result.to_dict()
                # Prepend session warm-up log so the user can see the login steps
                # in the intervention/result modal, not just in the server log.
                if session_log:
                    result_dict["log"] = session_log + result_dict.get("log", [])

                # Capture the evidence while the page still exists. Every
                # intervention path reaches here or the LinkedIn branch above,
                # and both go through the same helper (§0.5) — which decides
                # whether evidence is needed, so that decision is testable.
                return await _attach_evidence(
                    page, app_data, user_email, result_dict
                )

            finally:
                # Always close cleanly so Chromium marks exit_type=Normal.
                # Without this, any unhandled exception leaves the profile in
                # "Crashed" state and triggers the restore dialog on next launch.
                try:
                    await context.close()
                except Exception:
                    pass

    if sys.platform == "win32":
        loop = asyncio.ProactorEventLoop()
    else:
        loop = asyncio.new_event_loop()

    asyncio.set_event_loop(loop)
    try:
        return loop.run_until_complete(_browser_session())
    finally:
        loop.close()


# ─────────────────────────────────────────────────────────────────────────────
# Main AutoApplyAgent class
# ─────────────────────────────────────────────────────────────────────────────

def _languages_with_levels(db, user_id: int) -> list:
    """['Hindi (native)', 'German (professional)', ...] from stored language skills."""
    try:
        from app.models.database import UserSkill
        rows = db.query(UserSkill).filter(UserSkill.user_id == user_id, UserSkill.category == "language").all()
        return [f"{r.skill_name} ({r.proficiency})" if r.proficiency else r.skill_name for r in rows if r.skill_name]
    except Exception:
        return []


def _work_history_rows(db, user_id: int) -> list:
    """Every stored role with month-precise dates, including sub-roles held at
    the same employer (role_progression). The master summary keeps only years
    and top-level titles, so a required Start Date could not be filled and real
    sub-role titles looked invented."""
    import json as _json
    try:
        from app.models.database import UserExperience
        rows = (db.query(UserExperience).filter(UserExperience.user_id == user_id)
                .order_by(UserExperience.start_date.desc()).all())
    except Exception:
        return []
    out = []
    for r in rows:
        start = r.start_date.strftime("%Y-%m") if r.start_date else ""
        end = "present" if (r.is_current or not r.end_date) else r.end_date.strftime("%Y-%m")
        out.append({"title": (r.position or "").strip(), "company": (r.company or "").strip(),
                    "start": start, "end": end, "dates": f"{start} - {end}"})
        try:
            for sub in _json.loads(r.role_progression or "[]") or []:
                if isinstance(sub, dict) and sub.get("title"):
                    out.append({"title": sub["title"].strip(), "company": (r.company or "").strip(),
                                "dates": str(sub.get("dates") or ""), "sub_role_of": (r.position or "").strip()})
        except Exception:
            pass
    return out


def _earliest_start_from_notice(notice) -> str:
    """'2 Months' -> first of the month after today + 2 months, as DD.MM.YYYY.
    Derived from the user's stated notice period; empty if none is stated."""
    import re as _re
    from datetime import date as _date
    m = _re.search(r"(\d+)\s*(month|monat|mois)", str(notice or ""), _re.IGNORECASE)
    if not m:
        return ""
    months = int(m.group(1))
    t = _date.today()
    y, mo = t.year, t.month + months + 1
    y += (mo - 1) // 12
    mo = (mo - 1) % 12 + 1
    return f"01.{mo:02d}.{y}"



# ── Portal probe progress (§0.7 rule 1) ─────────────────────────────────────
#: States that are not themselves progress. Visiting one of these three times in
#: one probe means the portal is going in circles, even if never twice in a row.
# job_description: a third return to the posting means "Apply" had no effect
# (LinkedIn's external Apply opens a new tab the probe did not follow, 2026-12-01).
_NON_PROGRESS_BUCKETS = ("auth", "overlay", "unknown", "loading", "redirect", "job_description")
MAX_BUCKET_VISITS = 3
_MISSING_PAGE = (
    "page not found", "404", "no longer available", "job not found", "position not found",
    "this job is no longer", "seite nicht gefunden", "nicht mehr verfügbar", "existiert nicht",
    "page introuvable", "n'est plus disponible", "pagina non trovata",
)


def linkedin_offsite_destination(request_url: str):
    """The employer URL inside LinkedIn's external-apply redirect, or None.
    LinkedIn routes "Apply on company website" through
    /jobs/view/externalApply/<id>?url=…, a /redir/ link, or the share-profile
    dialog's /safety/go/?url=… "Continue" link."""
    from urllib.parse import urlparse, parse_qs, unquote
    try:
        u = urlparse(request_url or "")
    except Exception:
        return None
    host = (u.hostname or "").lower()
    if not (host == "linkedin.com" or host.endswith(".linkedin.com")):
        return None
    path = u.path.lower()
    # /safety/go/?url=... is the "Continue" link in LinkedIn's "Share your
    # profile?" dialog (2026-12-01) — the employer's application page.
    if "externalapply" not in path and "/redir" not in path and "/safety/go" not in path:
        return None
    for key in ("url", "redirect", "dest"):
        vals = parse_qs(u.query).get(key)
        if vals:
            dest = unquote(vals[0])
            dh = (urlparse(dest).hostname or "").lower()
            if dest.startswith("http") and dh and not (dh == "linkedin.com" or dh.endswith(".linkedin.com")):
                return dest
    return None


def newest_tab(page, log=None):
    """The newest open tab in this page's browser context — where a click that
    opened a new window (LinkedIn's external Apply) actually went."""
    try:
        open_pages = [p for p in page.context.pages if not p.is_closed()
                      and (p.url.startswith("http") or p.url == "about:blank")]
        if open_pages and open_pages[-1] is not page:
            if log is not None:
                log.append(f"[PortalProbe] Following the new tab: {open_pages[-1].url[:120]}")
            return open_pages[-1]
    except Exception:
        pass
    return page


def looks_like_missing_page(page_text: str, step_label: str = "") -> bool:
    blob = f"{step_label or ''} {page_text or ''}".lower()
    return any(k in blob for k in _MISSING_PAGE)


def probe_progress_verdict(history: list, state, fields) -> "Optional[str]":
    """
    Record this probe step; return why to stop, or None.

    The earlier guard stopped only on the SAME state twice IN A ROW. On
    2026-11-30 job-room went login -> login -> overlay -> login -> login: the
    overlay broke every run of repeats, and the sixth identical prompt was
    refused by the budget's loop detector instead. LOGIN and REGISTER count as
    one "auth" bucket so a portal cannot alternate between them either.
    """
    value = getattr(state, "value", str(state))
    bucket = "auth" if value in ("login", "register") else value
    sig = (bucket, len(fields or []),
           tuple((f.get("label") or f.get("name") or "")[:20] for f in (fields or [])[:5]))
    history.append(sig)
    if history[-3:] == [sig, sig, sig]:
        return f"same page three times in a row ({value})"
    if bucket in _NON_PROGRESS_BUCKETS and sum(1 for h in history if h[0] == bucket) >= MAX_BUCKET_VISITS:
        return f"returned to a {bucket} page {MAX_BUCKET_VISITS} times"
    return None


class AutoApplyAgent:
    """Orchestrates the full auto-apply process for a given JobApplication."""

    def __init__(self, db: Session):
        self.db = db

    def _set_status(self, app: JobApplication, status: str, message: str = "", log_lines: list = None):
        """Update application status and feedback fields in DB."""
        app.status = status
        if message:
            app.intervention_message = message
        if log_lines:
            existing = json.loads(app.auto_apply_log or "[]")
            existing.extend(log_lines)
            app.auto_apply_log = json.dumps(existing)
        self.db.commit()

    def _get_app_data(self, application: JobApplication, user: User, profile: UserProfile,
                      creds: Optional[AutoApplyCredential], ats_identity=None) -> dict:
        """Build the app_data dict passed to platform strategies, enriched with 3-Tier Ontology & Master Profile context."""
        from app.services.profile_context import build_master_context

        full_name = (user.full_name or "").strip()
        name_parts = full_name.split(" ", 1)

        # Get URL — prefer job.application_url, else application.application_url
        url = application.application_url or ""
        company = ""
        job_title = ""
        if application.job_opportunity_id:
            job = self.db.query(JobOpportunity).filter(JobOpportunity.id == application.job_opportunity_id).first()
            if job:
                url = url or job.application_url
                company = job.company
                job_title = job.title

        # Enrich with full Master Profile context (3-Tier Competency Matrix, Work Auth, Languages, Certs, Years Exp)
        master_ctx = {}
        try:
            master_ctx = build_master_context(self.db, user.id) or {}
        except Exception as e:
            logger.warning(f"Could not load master profile context for auto-apply: {e}")

        personal = master_ctx.get("personal_details") or {}
        # Resolve LinkedIn credentials from AutoApplyCredential OR LinkedInSession fallback
        li_user = (creds.linkedin_username if creds else "") or ""
        li_pass = (decrypt_value(creds.linkedin_password_enc) if (creds and creds.linkedin_password_enc) else "") or ""
        if not li_user or not li_pass:
            session_row = self.db.query(LinkedInSession).filter(LinkedInSession.user_id == user.id).first()
            if session_row:
                if not li_user and session_row.linkedin_email_enc:
                    li_user = decrypt_value(session_row.linkedin_email_enc) or ""
                if not li_pass and session_row.linkedin_pw_enc:
                    li_pass = decrypt_value(session_row.linkedin_pw_enc) or ""

        # Resolve or generate portal account credentials for external ATS login/registration
        from urllib.parse import urlparse
        from app.services.consolidator_resolver import is_shared_tenant_ats_host, is_consolidator_url
        domain = ""
        try:
            domain = urlparse(url).netloc.lower()
        except Exception:
            domain = ""
        co_label = (company or getattr(application, "company_name", "") or "").strip()

        existing_acct = None
        # 1. Exact identity: same ATS platform AND tenant. Decisive when known.
        if ats_identity is not None and getattr(ats_identity, "known", False) and ats_identity.tenant:
            existing_acct = (
                self.db.query(AutoApplyAccount)
                .filter(AutoApplyAccount.user_id == user.id,
                        AutoApplyAccount.ats_platform == ats_identity.platform,
                        AutoApplyAccount.ats_tenant.ilike(ats_identity.tenant))
                .order_by(AutoApplyAccount.created_at.desc())
                .first()
            )
        user_accounts = (
            [] if existing_acct is not None else
            self.db.query(AutoApplyAccount)
            .filter(AutoApplyAccount.user_id == user.id)
            .order_by(AutoApplyAccount.created_at.desc())
            .all()
        )
        shared_tenant = is_shared_tenant_ats_host(domain)
        for acct in user_accounts:
            acct_url = (acct.platform_url or "").lower()
            acct_name = (acct.platform_name or "").lower()
            # Never reuse a consolidator account (e.g. auth.jobs.ch) as an employer ATS account
            if is_consolidator_url(acct_url):
                continue
            from app.services.portal_links import same_company
            co_match = same_company(co_label, acct.platform_name)
            dom_match = bool(domain and len(domain) > 4 and domain in acct_url)
            if shared_tenant:
                # On shared multi-employer hosts (e.g. career2.successfactors.eu, career5.successfactors.eu),
                # Company A's account does NOT exist on Company B's tenant — require company match!
                if co_match:
                    existing_acct = acct
                    break
            else:
                if dom_match or co_match:
                    existing_acct = acct
                    break

        portal_username = (existing_acct.username if existing_acct and existing_acct.username else None) or (creds.email_username if creds and creds.email_username else None) or user.email
        portal_password = (existing_acct.password if existing_acct and existing_acct.password else None) or _generate_password()

        # Load user's configurable Standard Portal Questionnaire Defaults (with sensible executive defaults)
        # Salutation and gender are personal facts: never defaulted. Empty means
        # the agent leaves those questions unanswered (app/services/portal_answers.py).
        # One table (app/services/portal_defaults.py): policies only, every
        # personal fact blank until the user states it (§0.13).
        from app.services.portal_defaults import fresh_defaults
        portal_defaults = fresh_defaults()
        portal_defaults.setdefault("salutation", "")
        portal_defaults.setdefault("gender", "")
        # Permit facts follow from the profile's work authorisation. "C" (Swiss
        # settlement permit) already says: authorised to work, no permit or
        # sponsorship needed. Asking the user the same thing again on a
        # settings screen — and not using the profile — left EY's "Do you
        # need a work permit?" unanswered.
        # Salary from the profile's monthly expectation (Dashboard → Job
        # Preferences). Forms ask for an annual 100% figure, so 12 × monthly.
        try:
            _monthly = int(re.sub(r"[^0-9]", "", str(getattr(profile, "salary_expectation", "") or "")) or 0)
        except Exception:
            _monthly = 0
        if _monthly:
            portal_defaults["salary_single_chf"] = str(_monthly * 12)
            portal_defaults["salary_monthly_chf"] = str(_monthly)
        from app.services.portal_answers import permit_facts_from_work_auth
        for k, v in permit_facts_from_work_auth(getattr(profile, "work_auth", None) if profile else None).items():
            portal_defaults[k] = v
        if creds and creds.other_credentials_enc:
            try:
                raw_pd = creds.other_credentials_enc
                try:
                    # Plain JSON is not a token: decrypting it logged a false "Decryption failed".
                    raw_pd = (decrypt_value(raw_pd) or raw_pd) if is_encrypted_at_rest(raw_pd) else raw_pd
                except Exception:
                    pass
                parsed_pd = json.loads(raw_pd)
                if isinstance(parsed_pd, dict):
                    pd_inner = parsed_pd.get("portal_defaults", parsed_pd)
                    if isinstance(pd_inner, dict):
                        for k, v in pd_inner.items():
                            if v is not None and str(v).strip() != "":
                                portal_defaults[k] = v
            except Exception:
                pass

        return {
            "url": url,
            # Same trap as `co_label` above: not a column.
            "company": company or getattr(application, "company_name", "") or "",
            "job_title": job_title or getattr(application, "job_title", "") or "",
            "email": user.email,
            "portal_username": portal_username,
            "portal_password": portal_password,
            "has_existing_portal_account": bool(existing_acct),
            "first_name": name_parts[0] if name_parts else "",
            "last_name": name_parts[1] if len(name_parts) > 1 else "",
            # The profile is the source; Auto-Application Settings is the fallback.
            "salutation": (getattr(profile, "salutation", None) if profile else None) or portal_defaults["salutation"],
            "gender": (getattr(profile, "gender", None) if profile else None) or portal_defaults["gender"],
            "data_retention": (getattr(profile, "data_retention", None) if profile else None) or "",
            "referral_source": portal_defaults["referral_source"],
            "phone": (profile.phone if profile else "") or personal.get("phone", ""),
            "location": (profile.location if profile else "") or personal.get("location", "Switzerland"),
            "linkedin_url": (profile.linkedin_url if profile else "") or (creds.linkedin_url if creds else "") or personal.get("linkedin_url", ""),
            # Personal facts come from the profile or not at all. These fallbacks
            # used to be one specific user's nationality, permit and date of birth,
            # which any other user lacking the field would have submitted as theirs.
            # (The profile column is `work_auth`; `work_authorization` never existed,
            # so the hardcoded permit text was used on every run.)
            "work_authorization": (getattr(profile, "work_auth", None) if profile else None) or portal_defaults.get("work_permit_type") or personal.get("work_authorization", ""),
            "nationality": (profile.nationality if profile and getattr(profile, "nationality", None) else "") or personal.get("nationality", ""),
            "dob": (profile.dob if profile and getattr(profile, "dob", None) else "") or personal.get("dob", ""),
            "earliest_start_date": _earliest_start_from_notice(portal_defaults.get("notice_period_dropdown") or (profile.notice_period if profile else None)),
            "years_experience": (profile.years_experience if profile and getattr(profile, "years_experience", None) else None) or master_ctx.get("years_experience"),
            "desired_job_title": (profile.desired_job_title if profile and getattr(profile, "desired_job_title", None) else "") or master_ctx.get("target_title", ""),
            "notice_period": portal_defaults["notice_period_text"],
            "notice_period_dropdown": portal_defaults["notice_period_dropdown"],
            "salary_policy": "Leave optional salary fields BLANK. Only if required: a numeric ANNUAL field (Jahresgehalt, annual salary, 100%) gets salary_single_chf; a MONTHLY field gets salary_monthly_chf; free text gets salary_statement. Never invent a range.",
            "salary_monthly_chf": portal_defaults.get("salary_monthly_chf", ""),
            "salary_statement": portal_defaults["salary_statement"],
            "salary_range_chf": portal_defaults["salary_range_chf"],
            "salary_single_chf": portal_defaults["salary_single_chf"],
            "portal_defaults": portal_defaults,
            # With levels, from the stored skills ("German (professional)"). The
            # master summary carries names only, and the form step then GUESSED
            # proficiency (EY #5: "Hindi — lowest label match").
            "languages": _languages_with_levels(self.db, user.id) or master_ctx.get("languages") or [],
            "certifications": master_ctx.get("certifications", []),
            # Work history as the profile records it, so required experience rows
            # (Job/Functional Title, Start Date) are filled with real entries.
            # These rows used to be filled with an invented title and date.
            "work_history": _work_history_rows(self.db, user.id) or [
                {"title": e.get("role"), "company": e.get("company"), "dates": e.get("dates")}
                for e in (master_ctx.get("experience") or [])[:6]
            ],
            # Education as the profile records it. Absent until 2026-11-30, so
            # the form step had no degree to answer with and submitted EY's
            # education rows as "High School Diploma/GED" (§0.13).
            "education": [
                {"degree": ed.degree or "", "field": ed.field_of_study or "", "institution": ed.institution or ""}
                for ed in self.db.query(UserEducation).filter(UserEducation.user_id == user.id).all()
            ],
            "competency_pillars": [
                {"pillar": p.get("pillar"), "capabilities": p.get("items", [])[:6]}
                for p in (master_ctx.get("competency_matrix") or [])[:3]
                if isinstance(p, dict)
            ],
            "top_skills": (master_ctx.get("skills") or [])[:25],
            "cv_path": application.cv_path,
            "cover_letter": application.cover_letter,
            "linkedin_username": li_user,
            "linkedin_password": li_pass,
            "email_username": creds.email_username if creds else user.email,
            "email_password": decrypt_value(creds.email_password_enc) if (creds and creds.email_password_enc) else "",
            "llm_provider": (creds.llm_provider or "gemini") if creds else "gemini",
        }

    def _resolve_job_room(self, application: JobApplication, url: str, log: list):
        """Turn a job-room.ch ad into a destination, or a reason to stop (APP-2).

        Returns ``(stop_result, resolved_url)`` — exactly one is set.

        * **Closed at the source** (`CANCELLED` / `ARCHIVED`): the job is
          retired through the one liveness rule, the application goes back to
          draft with the reason, and no browser starts. 36.5% of sampled
          "live" job-room ads were in this state.
        * **A URL to apply at**: returned, and the caller re-detects the ATS on
          it — a third of published ads land on jobs.ch or a known ATS.
        * **E-mail, phone or post only**: an intervention naming the channel.
          The app does not send e-mail on the user's behalf, so it says where
          to send it rather than pretending it can.
        * **API unreachable**: an intervention, never a guess, and never the
          old behaviour of driving the job-room page itself.
        """
        from app.services import job_room
        from app.services.job_liveness import JobLivenessService, LivenessVerdict, DEAD

        ad = job_room.fetch_ad(url)
        if ad is None:
            # A job-room host without an ad id (a search page, the RAV sign-up
            # page): there is nothing here to apply to.
            msg = ("This job-room.ch link is not a job ad (no ad id in the URL), "
                   "so there is nothing to apply to. Open the posting and use its "
                   "own application link.")
            self._set_status(application, "requires_intervention", msg, [msg])
            return {"status": "intervention", "message": msg}, None

        log.append(f"job-room ad {ad.ad_id}: status {ad.status or 'unknown'}, channel {ad.channel}")

        if ad.is_open is False:
            if application.job_opportunity_id:
                job = self.db.query(JobOpportunity).filter(
                    JobOpportunity.id == application.job_opportunity_id
                ).first()
                if job is not None:
                    JobLivenessService().apply_verdict(
                        self.db, job,
                        LivenessVerdict(DEAD, f"job-room reports the ad as {ad.status}", "TAPI", 200),
                    )
            msg = (f"This posting was withdrawn on job-room.ch (status {ad.status}). "
                   "Nothing was submitted, and it has been removed from your matches.")
            self._set_status(application, "closed", f"[job_closed] {msg}", log + [msg])
            return {"status": "closed", "message": msg}, None

        if ad.is_open is None and ad.error:
            msg = (f"Could not reach job-room.ch to find where this job takes applications "
                   f"({ad.error}). Nothing was submitted — try again shortly.")
            self._set_status(application, "requires_intervention", msg, log + [msg])
            return {"status": "intervention", "message": msg}, None

        if ad.channel == "url":
            log.append(f"job-room points to {ad.apply_url}")
            return None, ad.apply_url

        where = {
            "email": f"by e-mail to {ad.email}",
            "phone": f"by phone on {ad.phone}",
            "post": f"by post to {ad.post_address}",
        }.get(ad.channel)
        if where:
            msg = (f"{ad.company or 'This employer'} takes applications {where}, not through "
                   "a web form, so auto-apply cannot submit it. Your tailored CV and cover "
                   "letter are ready to download and send.")
        else:
            msg = ("job-room.ch lists no application channel for this ad. Open the posting "
                   "to find the employer's contact details.")
        self._set_status(application, "requires_intervention", msg, log + [msg])
        return {"status": "intervention", "message": msg, "channel": ad.channel}, None

    def _linkedin_session_cookies(self, user_id: int):
        """The user's LinkedIn session cookies, or None. One loader for the apply
        run and the Prepare-time probe: the probe opened LinkedIn without them and
        stopped on the sign-up wall (Bavarian Nordic, 2026-12-01)."""
        row = self.db.query(LinkedInSession).filter(LinkedInSession.user_id == user_id).first()
        if not (row and row.cookies_enc):
            return None
        try:
            return json.loads(decrypt_value(row.cookies_enc))
        except Exception as e:
            logger.warning(f"Could not load LinkedIn cookies: {e}")
            return None

    def _resolve_target(self, application: JobApplication, url: str) -> dict:
        """Where this application is actually submitted — resolved before any
        browser opens (§0.14 rule 1). One implementation for the apply run and
        the Prepare-time portal probe: the probe used to skip it and drove a
        job-room listing's own login page until the LLM loop guard tripped.

        Returns {"stop": result-or-None, "url", "ats", "identity", "log"}. A
        non-None "stop" means the status is already set (closed /
        unresolved / jobs.ch-internal) and no browser may start."""
        ats = _detect_ats(url)

        # A LinkedIn posting that says "Apply on company website" is a listing
        # too: resolve the employer's page before any browser fills anything.
        # Easy Apply postings stay on LinkedIn's own flow.
        if ats == "linkedin":
            from app.services.linkedin_browser import resolve_offsite_apply_url_sync
            from app.services.system_issues import raise_issue, resolve_issue
            off = resolve_offsite_apply_url_sync(application.user_id, url)
            early_log = [f"LinkedIn apply route: {off.get('method') or ('Easy Apply' if off.get('easy_apply') else 'unresolved')}"
                         f"{' — ' + off['note'] if off.get('note') else ''}"]
            if off.get("url"):
                try:
                    resolve_issue(self.db, "linkedin_apply_link_unresolved"); self.db.commit()
                except Exception:
                    pass
                url = off["url"]
                ats = _detect_ats(url)
                early_log.append(f"LinkedIn hands off to the employer: {ats.upper()} ({url})")
            elif not off.get("easy_apply"):
                msg = ("[linkedin_offsite_unresolved] LinkedIn says 'Apply on company website' but the employer link "
                       f"could not be read ({off.get('note') or 'unknown'}). Your documents can still be prepared; "
                       "open the posting on LinkedIn to apply.")
                try:
                    raise_issue(self.db, "linkedin_apply_link_unresolved",
                                "LinkedIn employer links could not be read",
                                f"{msg[:300]} Every tier (new tab, dialog link, network) was tried.")
                    self.db.commit()
                except Exception:
                    pass
                self._set_status(application, "requires_intervention", msg, early_log + [msg])
                return {"stop": {"status": "intervention", "message": msg}, "url": url, "ats": ats,
                        "identity": None, "log": early_log}
        else:
            early_log = []

        # APP-2: a job-room.ch ad is a listing, not a form. Resolve it to where
        # one actually applies before any browser starts. It used to fall
        # through to `generic`, which drove the job-room page itself — 56% of
        # the catalogue, none of it ever reachable that way.
        resolution_log: list = list(early_log)
        if ats == "jobroom":
            stop, resolved = self._resolve_job_room(application, url, resolution_log)
            if stop is not None:
                return {"stop": stop, "url": url, "ats": ats, "identity": None, "log": resolution_log}
            url = resolved
            ats = _detect_ats(url)
            resolution_log.append(f"Applying at the destination: {ats.upper()} ({url})")

        # Consolidator Stage-2 Resolution: if the URL (or the destination resolved from job-room.ch)
        # is a jobs.ch vacancy, resolve it via the jobs.ch public API to its real employer ATS URL
        # (or retire it immediately if HTTP 404/410) BEFORE launching any browser!
        if ats == "jobsch":
            from app.services import consolidator_resolver as cr
            from app.services.job_liveness import JobLivenessService, LivenessVerdict, DEAD

            jch_ad = cr.fetch_jobs_ch_ad(url)
            if jch_ad is not None:
                resolution_log.append(
                    f"jobs.ch ad {jch_ad.ad_id}: open={jch_ad.is_open}, method={jch_ad.application_method}"
                )
                if jch_ad.is_open is False:
                    if application.job_opportunity_id:
                        job = self.db.query(JobOpportunity).filter(
                            JobOpportunity.id == application.job_opportunity_id
                        ).first()
                        if job is not None:
                            JobLivenessService().apply_verdict(
                                self.db, job,
                                LivenessVerdict(DEAD, jch_ad.status_reason, "TAPI", jch_ad.http_status or 410),
                            )
                    msg = (
                        f"This vacancy has expired on jobs.ch ({jch_ad.status_reason}). "
                        "Nothing was submitted, and it has been removed from your matches."
                    )
                    self._set_status(application, "closed", f"[job_closed] {msg}", resolution_log + [msg])
                    return {"stop": {"status": "closed", "message": msg}, "url": url, "ats": ats, "identity": None, "log": resolution_log}
                if jch_ad.apply_url:
                    url = jch_ad.apply_url
                    ats = _detect_ats(url)
                    resolution_log.append(
                        f"jobs.ch consolidator resolved to employer ATS: {ats.upper()} ({url})"
                    )
                elif jch_ad.is_open is True and not jch_ad.apply_url:
                    msg = (
                        f"{jch_ad.company or 'This employer'} collects applications inside jobs.ch's "
                        "own 2FA/magic-link portal rather than an external employer ATS. "
                        "Click Open Portal to submit your prepared CV & Cover Letter directly on jobs.ch."
                    )
                    self._set_status(application, "requires_intervention", msg, resolution_log + [msg])
                    return {"stop": {"status": "intervention", "message": msg}, "url": url, "ats": ats, "identity": None, "log": resolution_log}
        # One resolver for every target (app/services/application_target.py):
        # any consolidator other than job-room/jobs.ch is resolved through its
        # outbound link to a known ATS, or stopped here — before a browser ever
        # opens on a listing page. The employer portal's ATS and tenant are
        # identified once and travel with the run.
        ats_identity = None
        if ats != "linkedin":
            try:
                from app.services.application_target import resolve_application_target
                target = resolve_application_target(url)
                resolution_log.extend(target.steps)
                if target.outcome == "unresolved":
                    self._set_status(application, "requires_intervention",
                                     f"[consolidator_unresolved] {target.message}",
                                     resolution_log + [target.message])
                    return {"stop": {"status": "intervention", "message": target.message}, "url": url, "ats": ats, "identity": None, "log": resolution_log}
                url = target.url
                ats_identity = target.identity
                if ats_identity.known:
                    ats = ats_identity.platform
            except Exception as e_t:
                resolution_log.append(f"Target resolution skipped: {e_t}")
        return {"stop": None, "url": url, "ats": ats, "identity": ats_identity, "log": resolution_log}

    async def run_automation(self, application_id: int) -> dict:
        """
        Main entry point. Launches Playwright, detects ATS, runs the correct strategy.
        Handles feedback loop and account tracking.
        """
        application = self.db.query(JobApplication).filter(JobApplication.id == application_id).first()
        if not application:
            return {"status": "error", "message": "Application not found"}

        user = self.db.query(User).filter(User.id == application.user_id).first()
        profile = self.db.query(UserProfile).filter(UserProfile.user_id == application.user_id).first()
        creds = self.db.query(AutoApplyCredential).filter(AutoApplyCredential.user_id == application.user_id).first()

        if not application.tailored_cv or not application.cover_letter:
            self._set_status(application, "requires_intervention",
                             "Materials not prepared. Please generate a Tailored CV and Cover Letter first.")
            return {"status": "intervention", "message": "Materials not ready"}

        if application.status == "needs_review":
            self._set_status(
                application,
                "needs_review",
                "Application materials contain ungrounded claims flagged by the grounding gate. "
                "Please open Prep, review/edit the CV & Cover Letter, and save before auto-applying.",
            )
            return {
                "status": "intervention",
                "error_code": "grounding_review_required",
                "message": "Application requires review of flagged claims before auto-apply.",
            }

        url = application.application_url or ""
        if application.job_opportunity_id:
            job = self.db.query(JobOpportunity).filter(JobOpportunity.id == application.job_opportunity_id).first()
            if job:
                url = url or job.application_url

        if not url:
            self._set_status(application, "requires_intervention", "No job application URL found.")
            return {"status": "intervention", "message": "No URL to navigate to"}

        # Normalize LinkedIn collection/search URLs to direct job view URLs
        if "linkedin.com" in url.lower():
            normalized = _normalize_linkedin_url(url)
            if normalized != url:
                logger.info(f"Normalized LinkedIn URL: {url} -> {normalized}")
                url = normalized
                application.application_url = normalized
                self.db.commit()

        resolved_t = self._resolve_target(application, url)
        if resolved_t["stop"] is not None:
            return resolved_t["stop"]
        url, ats, ats_identity, resolution_log = resolved_t["url"], resolved_t["ats"], resolved_t["identity"], resolved_t["log"]

        # Clear the previous run's evidence before starting, or the modal shows
        # a screenshot of a page this run never visited — a stale diagnosis is
        # worse than none, because it is believed.
        application.intervention_screenshot_path = None
        application.intervention_context = None
        self._set_status(application, "applying",
                         f"Starting automation for {ats.upper()} platform...",
                         resolution_log + [f"Detected ATS: {ats.upper()}", f"Target URL: {url}"])

        app_data = self._get_app_data(application, user, profile, creds, ats_identity=ats_identity)
        app_data["url"] = url
        app_data["ats_identity"] = ats_identity.to_dict() if ats_identity else None
        # Needed so an intervention screenshot lands in this user's own upload
        # directory, under this application (MT-1).
        app_data["application_id"] = application.id
        app_data["user_id"] = application.user_id

        # AA-RESUME-1: the user's answer to the last intervention (a
        # verification code or activation link), handed to this run once and
        # then cleared, so a stale one-time code is never re-typed on a later run.
        answer = (application.auto_apply_intervention_data or "").strip()
        if answer:
            app_data["user_intervention_answer"] = answer
            application.auto_apply_intervention_data = None
            self.db.commit()

        result = {"success": False, "intervention": True, "message": "Unknown error", "log": []}

        # Load LinkedIn session cookies + credentials for warm-up fallback
        linkedin_cookies = None
        if ats == "linkedin":
            session_row = self.db.query(LinkedInSession).filter(LinkedInSession.user_id == application.user_id).first()
            linkedin_cookies = self._linkedin_session_cookies(application.user_id)
            if linkedin_cookies:
                logger.info(f"Retrieved {len(linkedin_cookies)} cookies from LinkedInSession for user {user.email}")
            # Also expose the session login credentials so _ensure_linkedin_session can
            # fall back to a full credential login when the injected cookies are stale.
            # These are the credentials from the LinkedIn Connection setup, which always
            # exist if the user has connected LinkedIn — unlike AutoApplyCredential.
            if session_row and session_row.linkedin_email_enc and session_row.linkedin_pw_enc:
                try:
                    app_data["linkedin_session_email"] = decrypt_value(session_row.linkedin_email_enc)
                    app_data["linkedin_session_pw"] = decrypt_value(session_row.linkedin_pw_enc)
                except Exception as e:
                    logger.warning(f"Could not decrypt LinkedIn session credentials for fallback: {e}")

        try:
            # On Windows, FastAPI runs on a SelectorEventLoop which cannot spawn subprocesses
            # (required by Playwright). We run Playwright in a separate thread with its own
            # ProactorEventLoop to avoid the NotImplementedError.
            result = await asyncio.get_event_loop().run_in_executor(
                None, _run_playwright_in_thread, ats, app_data, user.email, linkedin_cookies
            )
        except ImportError:
            result = {
                "success": False,
                "intervention": True,
                "message": "Playwright is not installed. Run: pip install playwright && playwright install chromium",
                "log": ["Playwright not found."],
            }
        except Exception as e:
            logger.exception("Auto-apply runtime error")
            result = {
                "success": False,
                "intervention": True,
                "message": f"Automation error: {str(e)}",
                "log": [f"Error: {str(e)}"],
            }

        # === Handle result ===
        log_lines = result.get("log", [])
        new_account = result.get("new_account")

        if result.get("success"):
            application.status = "applied"
            application.applied_at = datetime.utcnow()
            application.intervention_message = None

            # Polling email for confirmation (Double-lock verification)
            email_verified = False
            if app_data.get("email_username") and app_data.get("email_password"):
                log_lines.append("Polling email for application confirmation (Double-lock verification)...")
                try:
                    # Allow 15 seconds for confirmation email to arrive
                    await asyncio.sleep(15)
                    verifier = EmailVerificationService(app_data["email_username"], app_data["email_password"])
                    email_verified = await verifier.verify_confirmation(app_data.get("company", ""), app_data.get("job_title", ""))
                    if email_verified:
                        log_lines.append("Email confirmation received! Double-lock success verified.")
                    else:
                        log_lines.append("No confirmation email found yet (this is common, visual success still holds).")
                except Exception as ev_err:
                    log_lines.append(f"Email verification check failed: {ev_err}")

            # Send WhatsApp notification for successful submission
            try:
                from app.services.whatsapp_notifier import WhatsAppNotificationService
                WhatsAppNotificationService().notify_application_submitted(
                    company=app_data.get("company", "Company"),
                    job_title=app_data.get("job_title", "Role"),
                    email_verified=email_verified,
                    dedupe_key=f"submitted:{application.id}",
                )
            except Exception:
                pass
        elif result.get("intervention"):
            application.status = "requires_intervention"
            application.intervention_message = result.get("message", "")

            # MT-1: the browser is headless, so this evidence is the only thing
            # standing between the user and "it didn't work, no idea why".
            evidence = result.get("evidence") or {}
            shot = evidence.get("screenshot_path")
            application.intervention_screenshot_path = shot or None
            context = {k: v for k, v in evidence.items() if k != "screenshot_path"}
            application.intervention_context = json.dumps(context) if context else None
            if shot:
                log_lines.append("Captured a screenshot of the page where the agent stopped.")
            else:
                # Say so, rather than leaving the user wondering why the modal
                # has no picture (§0.2 rule 7).
                log_lines.append(
                    "Could not capture a screenshot of the page — the browser "
                    "session had already ended."
                )

            # Send WhatsApp notification when human action is required
            try:
                from app.services.whatsapp_notifier import WhatsAppNotificationService, reason_fingerprint
                WhatsAppNotificationService().notify_action_required(
                    company=app_data.get("company", "Company"),
                    job_title=app_data.get("job_title", "Role"),
                    reason=result.get("message", "Human review required"),
                    url=app_data.get("url", ""),
                    # Once per application per distinct blocker: a rerun that stops
                    # on the same field must not page the user again.
                    dedupe_key=f"action:{application.id}:{reason_fingerprint(result.get('message', ''))}",
                )
            except Exception:
                pass
        else:
            application.status = "draft"
            application.intervention_message = result.get("message", "")

        # Append log
        existing_log = json.loads(application.auto_apply_log or "[]")
        existing_log.extend(log_lines)
        application.auto_apply_log = json.dumps(existing_log[-50:])  # Keep last 50 entries

        # A password the portal has ACCEPTED after an automatic reset replaces the
        # stored one — the only path that may overwrite a saved password, because
        # the orchestrator signed in with it before reporting it.
        cred = result.get("credential_update") or {}
        if cred.get("verified") and cred.get("password"):
            acct = None
            if cred.get("platform") and cred.get("tenant"):
                acct = (self.db.query(AutoApplyAccount)
                        .filter(AutoApplyAccount.user_id == application.user_id,
                                AutoApplyAccount.ats_platform == cred["platform"],
                                AutoApplyAccount.ats_tenant.ilike(cred["tenant"]))
                        .first())
            if acct is None:
                acct = AutoApplyAccount(user_id=application.user_id, application_id=application.id,
                                        platform_name=f"{cred.get('company') or cred.get('tenant')} ({cred.get('platform')})"[:250],
                                        ats_platform=cred.get("platform"), ats_tenant=cred.get("tenant"))
                self.db.add(acct)
            acct.username = cred.get("username") or acct.username
            acct.password = cred["password"]
            acct.platform_url = cred.get("platform_url") or acct.platform_url
            acct.status = "active"
            acct.last_login_ok_at = datetime.utcnow()
            acct.notes = "Password reset automatically by e-mail and verified by signing in."
            new_account = None  # already stored

        # Every portal step, for the per-platform success measure.
        try:
            from app.models.database import PortalEvent
            ident = (app_data.get("ats_identity") or {}) if isinstance(app_data, dict) else {}
            events = list(result.get("portal_events") or [])
            events.append({"platform": ident.get("platform") or ats, "tenant": ident.get("tenant"), "event": "apply",
                           "outcome": "applied" if result.get("success") else ("intervention" if result.get("intervention") else "error"),
                           "detail": (result.get("message") or "")[:300],
                           "first_attempt": not app_data.get("has_existing_portal_account") if isinstance(app_data, dict) else False})
            for ev in events:
                self.db.add(PortalEvent(user_id=application.user_id, application_id=application.id,
                                        platform=ev.get("platform") or "unknown", tenant=ev.get("tenant"),
                                        event=ev.get("event"), outcome=ev.get("outcome"),
                                        first_attempt=bool(ev.get("first_attempt")), detail=ev.get("detail")))
                if ev.get("event") == "sign_in" and ev.get("outcome") == "ok" and ev.get("tenant"):
                    a = (self.db.query(AutoApplyAccount)
                         .filter(AutoApplyAccount.user_id == application.user_id,
                                 AutoApplyAccount.ats_platform == ev.get("platform"),
                                 AutoApplyAccount.ats_tenant.ilike(ev["tenant"])).first())
                    if a:
                        a.status, a.last_login_ok_at = "active", datetime.utcnow()
        except Exception as e_ev:
            logger.warning(f"Portal events not recorded: {e_ev}")

        # Save new account if created (avoid duplicate rows for the same platform_url + username)
        if new_account:
            existing_acct = None
            if new_account.get("ats_platform") and new_account.get("ats_tenant"):
                existing_acct = (
                    self.db.query(AutoApplyAccount)
                    .filter(AutoApplyAccount.user_id == application.user_id,
                            AutoApplyAccount.ats_platform == new_account["ats_platform"],
                            AutoApplyAccount.ats_tenant.ilike(new_account["ats_tenant"]))
                    .first()
                )
            if existing_acct is None:
                existing_acct = (
                    self.db.query(AutoApplyAccount)
                    .filter(
                        AutoApplyAccount.user_id == application.user_id,
                        AutoApplyAccount.username == new_account.get("username", ""),
                        AutoApplyAccount.platform_name == new_account.get("platform_name", ""),
                    )
                    .first()
                )
            if existing_acct:
                # Never replace the stored password here. A "new account" for a
                # platform we already hold an account on means a registration was
                # ATTEMPTED on an existing email — which the portal refuses — so
                # its freshly generated password was never accepted. Overwriting
                # replaced a working EY password with a dead one (2026-11-29).
                # Password changes come only from the user (Fix Login).
                existing_acct.notes = new_account.get("notes", existing_acct.notes)
            else:
                account = AutoApplyAccount(
                    user_id=application.user_id,
                    application_id=application.id,
                    platform_name=new_account.get("platform_name", ""),
                    platform_url=new_account.get("platform_url", ""),
                    username=new_account.get("username", ""),
                    password=new_account.get("password", ""),
                    notes=new_account.get("notes", ""),
                    ats_platform=new_account.get("ats_platform"),
                    ats_tenant=new_account.get("ats_tenant"),
                    status=new_account.get("status") or "registered",
                )
                self.db.add(account)

        self.db.commit()

        return {
            "status": "applied" if result.get("success") else ("intervention" if result.get("intervention") else "error"),
            "message": result.get("message", ""),
            "log": log_lines,
            "new_account_created": bool(new_account),
            "llm_refused": bool(result.get("llm_refused")),
        }

    async def probe_and_prepare_portal(self, application_id: int) -> dict:
        """
        Live Portal Probe & Account Verification (called during Prepare to Apply):
          1. Visits the actual job URL in headless Playwright.
          2. Verifies the posting is still live and has an active Apply entry point.
          3. Checks if the portal requires login/account creation — re-validates existing
             DB credentials or creates a new account (with IMAP verification) if needed.
          4. Classifies the portal truthfully (`auto_apply:full` vs `auto_apply:assisted`
             vs `auto_apply:blocked` CAPTCHA) WITHOUT submitting the application yet,
             and updates both `AutoApplyAccount` and `JobApplication.status`.
        """
        from urllib.parse import urlparse

        application = self.db.query(JobApplication).filter(JobApplication.id == application_id).first()
        if not application:
            return {"status": "error", "message": "Application not found"}

        user = self.db.query(User).filter(User.id == application.user_id).first()
        profile = self.db.query(UserProfile).filter(UserProfile.user_id == application.user_id).first()
        creds = self.db.query(AutoApplyCredential).filter(AutoApplyCredential.user_id == application.user_id).first()

        url = application.application_url or ""
        if application.job_opportunity_id:
            job = self.db.query(JobOpportunity).filter(JobOpportunity.id == application.job_opportunity_id).first()
            if job:
                url = url or job.application_url
        if not url:
            return {"status": "skipped", "message": "No URL to probe"}

        # Resolve the real application target first: a closed ad or a listing
        # with no route to the employer must not be driven in a browser.
        resolved_t = self._resolve_target(application, url)
        if resolved_t["stop"] is not None:
            stop = resolved_t["stop"]
            return {"status": stop.get("status"), "message": stop.get("message"),
                    "is_live_open": stop.get("status") != "closed",
                    "portal_mode": "auto_apply:blocked", "issue_code": "target_unresolved" if stop.get("status") != "closed" else "job_closed"}
        url = resolved_t["url"]

        app_data = self._get_app_data(application, user, profile, creds, ats_identity=resolved_t["identity"])
        probe_cookies = self._linkedin_session_cookies(application.user_id) if resolved_t.get("ats") == "linkedin" else None
        app_data["url"] = url
        dom = urlparse(url).netloc.lower()
        co_name = app_data.get("company") or dom

        def _probe_sync() -> dict:
            async def _run_probe():
                from playwright.async_api import async_playwright
                from agents.apply_engine.orchestrator import ApplyOrchestrator
                from agents.apply_engine.page_analyst import PageState

                log = [f"[PortalProbe] Probing {url}"]
                new_acct = None
                # Inconclusive until an application form is actually reached: the
                # probe used to start at "verified" and keep it after six steps that
                # never left the job posting (Bavarian Nordic, 2026-12-01).
                portal_mode = "auto_apply:assisted"
                issue_code = "probe_inconclusive"
                reason = "The portal probe did not reach an application form — use Open Portal"
                is_live_open = True
                final_url = url

                def _classify_portal_issue(text_low: str, fallback_code: str, fallback_msg: str):
                    tried_email = app_data.get("portal_username") or app_data.get("email") or "your email"
                    if "wrong email address or password or your account might be locked" in text_low:
                        return (
                            "account_locked",
                            f'Portal ({dom}) rejected login for {tried_email}: "You may have entered the wrong email address or password or your account might be locked." Click Fix Login to enter your existing password or reset it.',
                        )
                    if any(k in text_low for k in ("account is locked", "account locked", "too many failed", "temporarily locked", "unlock your account")):
                        return (
                            "account_locked",
                            f"Portal ({dom}) reports the account for {tried_email} is locked. Unlock or reset your password on the portal, then update it via Fix Login.",
                        )
                    if any(k in text_low for k in ("already exists", "already registered", "email is already in use", "account with this email", "duplicate email", "user already exists")):
                        return (
                            "email_already_exists",
                            f"An account for {tried_email} already exists on {dom} with a different password. Click Fix Login to enter your existing portal password.",
                        )
                    if any(k in text_low for k in ("invalid email", "invalid password", "incorrect password", "wrong password", "authentication failed", "unable to sign in", "login failed", "credentials are incorrect")):
                        return (
                            "login_failed",
                            f"Portal ({dom}) rejected stored password for {tried_email}. Click Fix Login to enter your working password.",
                        )
                    if any(k in text_low for k in ("captcha", "recaptcha", "hcaptcha", "verify you are human", "two-factor", "authenticator", "2fa")):
                        return "captcha_or_mfa", f"Portal ({dom}) requires human CAPTCHA or 2FA verification — click Open Portal."
                    if any(k in text_low for k in ("single sign-on", "sso required")):
                        return "sso_only", f"Portal ({dom}) requires Single Sign-On (SSO) — click Open Portal."
                    return fallback_code, fallback_msg

                async with async_playwright() as pw:
                    browser = await pw.chromium.launch(headless=True)
                    if probe_cookies:
                        # The LinkedIn session only under LinkedIn's own identity —
                        # any other fingerprint gets the session revoked.
                        from app.services.linkedin_browser import LINKEDIN_CONTEXT_OPTIONS, apply_linkedin_identity
                        context = await browser.new_context(viewport={"width": 1280, "height": 900},
                                                            **LINKEDIN_CONTEXT_OPTIONS)
                        try:
                            await apply_linkedin_identity(context, probe_cookies)
                        except Exception as e:
                            log.append(f"[PortalProbe] LinkedIn session not applied: {e}")
                    else:
                        context = await browser.new_context(
                            viewport={"width": 1440, "height": 900},
                            user_agent=_stealth_headers()["User-Agent"],
                        )
                    page = await context.new_page()
                    # LinkedIn's "Apply on company website": the click requests its
                    # external-apply redirect, which carries the employer's URL, even
                    # when headless Chromium never opens the new tab (2026-12-01).
                    offsite = {"url": None}

                    def _watch_offsite(req):
                        dest = linkedin_offsite_destination(req.url)
                        if dest and not offsite["url"]:
                            offsite["url"] = dest
                    context.on("request", _watch_offsite)
                    try:
                        from app.services.llm_budget import reset_loop_state
                        reset_loop_state()
                    except Exception:
                        pass
                    orch = ApplyOrchestrator(provider=app_data.get("llm_provider", "gemini"))
                    orch._new_account = None
                    probe_history: list = []

                    try:
                        await page.goto(url, wait_until="domcontentloaded", timeout=35000)
                        if "myworkdayjobs.com" in page.url:
                            try:
                                await page.wait_for_load_state("networkidle", timeout=15000)
                            except Exception:
                                pass
                        await _human_delay(1800, 2800)
                        await orch._dismiss_overlays(page, log)

                        # Up to 6 probe steps: Job Description -> Click Apply -> Login/Register -> Email Verify -> Verify Form State (STOP before submit!)
                        for step in range(6):
                            # Follow a tab the last click opened (an external "Apply").
                            page = newest_tab(page, log)
                            # ...or the employer URL LinkedIn's redirect revealed.
                            if offsite["url"] and "linkedin.com" in (page.url or ""):
                                log.append(f"[PortalProbe] LinkedIn external apply -> {offsite['url'][:120]}")
                                try:
                                    await page.goto(offsite["url"], wait_until="domcontentloaded", timeout=30000)
                                    await _human_delay(1500, 2500)
                                except Exception as e:
                                    log.append(f"[PortalProbe] Could not open the employer page: {e}")
                                offsite["url"] = "followed"
                            final_url = page.url or final_url
                            analysis = await orch._analyst.analyse(page)
                            log.append(f"[PortalProbe step {step+1}] state={analysis.state.value} step='{analysis.step_label}'")
                            if analysis.raw.get("llm_refused"):
                                portal_mode = "auto_apply:assisted"
                                issue_code = "llm_refused"
                                reason = analysis.raw.get("error") or "LLM budget/loop guard refused analysis"
                                break
                            stuck = probe_progress_verdict(probe_history, analysis.state, analysis.fields)
                            if stuck:
                                portal_mode = "auto_apply:assisted"
                                issue_code = "portal_stuck"
                                reason = f"Portal did not advance from '{analysis.step_label or analysis.state.value}' ({stuck}) — use Open Portal"
                                log.append(f"[PortalProbe] Stopped: {stuck}")
                                break

                            if analysis.state == PageState.CAPTCHA:
                                portal_mode = "auto_apply:blocked"
                                issue_code = "captcha_or_mfa"
                                reason = "CAPTCHA detected on portal — requires Open Portal"
                                break

                            # Every state has a branch (§0.7 rule 2). These four used to
                            # fall through to the next step and re-send the same DOM
                            # prompt: a LinkedIn "Page Not Found" cost three calls.
                            if analysis.state in (PageState.UNKNOWN, PageState.LOADING,
                                                  PageState.REDIRECT, PageState.SUCCESS):
                                try:
                                    page_text = f"{await page.title()} {(await page.inner_text('body'))[:2000]}"
                                except Exception:
                                    page_text = ""
                                if looks_like_missing_page(page_text, analysis.step_label):
                                    is_live_open = False
                                    portal_mode = "auto_apply:assisted"
                                    issue_code = "job_closed"
                                    reason = f"The posting page says it no longer exists ('{analysis.step_label}')"
                                    break
                                if analysis.state in (PageState.LOADING, PageState.REDIRECT):
                                    await _human_delay(2500, 4000)
                                    continue   # bounded by probe_progress_verdict
                                portal_mode = "auto_apply:assisted"
                                issue_code = "portal_unrecognised"
                                reason = f"Portal page not recognised ('{analysis.step_label or analysis.state.value}') — use Open Portal"
                                break

                            if analysis.state == PageState.JOB_DESCRIPTION:
                                res = await orch._click_apply_button(page, analysis, app_data, log)
                                if res == "INTERVENTION":
                                    is_live_open = False
                                    portal_mode = "auto_apply:assisted"
                                    issue_code = "job_closed"
                                    reason = "No Apply button found — posting may have expired or changed"
                                    break
                                continue

                            # Tighten SAP SuccessFactors / ATS gate: if analyst says FORM_STEP, check for email passcode/OTP first, then login/register gate!
                            effective_state = analysis.state
                            if effective_state in (PageState.FORM_STEP, PageState.REVIEW):
                                body_low = (await page.inner_text("body"))[:3000].lower()
                                has_passcode = (
                                    "passcode" in body_low
                                    or "verification code" in body_low
                                    or await page.locator('input[aria-label*="passcode" i], input[placeholder*="passcode" i], label:has-text("Passcode")').count() > 0
                                )
                                if has_passcode:
                                    effective_state = PageState.EMAIL_VERIFY
                                    log.append(f"[PortalProbe] Detected email Passcode/OTP prompt inside {analysis.state.value} -> switching to email_verify")
                                else:
                                    has_pw_input = await page.locator('input[type="password"]:visible').count() > 0
                                    has_create_acct = (
                                        await page.locator('#fbclc_createAccountButton:visible, a:has-text("Create an account"):visible, button:has-text("Create Account"):visible').count() > 0
                                    )
                                    has_sign_in = (
                                        await page.locator('button:has-text("Sign In"):visible, input[type="submit"][value*="Sign In" i]:visible, button:has-text("Log In"):visible').count() > 0
                                    )
                                    if has_pw_input and (has_create_acct or has_sign_in or "sign in" in body_low or "create an account" in body_low):
                                        effective_state = PageState.REGISTER if (has_create_acct and not has_sign_in) else PageState.LOGIN
                                        log.append(f"[PortalProbe] Detected auth gate inside {analysis.state.value} -> switching to {effective_state.value}")

                            if effective_state in (PageState.LOGIN, PageState.REGISTER):
                                analysis.state = effective_state
                                res = await orch._handle_auth(page, analysis, app_data, log)
                                if orch._new_account:
                                    new_acct = orch._new_account
                                body_low = (await page.inner_text("body"))[:3000].lower()
                                log_low = " ".join(log[-6:]).lower()
                                # If Workday/SuccessFactors blocked sign-in after registration, try IMAP email activation link first!
                                if "confirm that you are not a robot" in (body_low + " " + log_low) or "confirm you are not a robot" in (body_low + " " + log_low):
                                    portal_mode = "auto_apply:blocked"
                                    issue_code = "captcha_or_mfa"
                                    reason = "Portal registration requires CAPTCHA ('Confirm you are not a robot') — click Open Portal to register once"
                                    break
                                if "wrong email address or password or your account might be locked" in (body_low + " " + log_low):
                                    if step < 4:
                                        ev_res = await orch._handle_email_verify(page, analysis, app_data, log)
                                        if ev_res == "CONTINUE":
                                            continue
                                    portal_mode = "auto_apply:assisted"
                                    issue_code, reason = _classify_portal_issue(
                                        body_low + " " + log_low,
                                        "login_failed",
                                        "Portal rejected credentials or account already exists with a different password — use Fix Login",
                                    )
                                    break
                                if res == "INTERVENTION":
                                    portal_mode = "auto_apply:assisted"
                                    issue_code, reason = _classify_portal_issue(
                                        body_low + " " + log_low,
                                        "portal_auth_required",
                                        "Portal login/registration requires manual intervention — use Fix Login",
                                    )
                                    break
                                continue

                            if effective_state == PageState.OVERLAY:
                                dismissed_ov = await orch._dismiss_overlays(page, log)
                                body_low = (await page.inner_text("body"))[:3000].lower()
                                has_pw_input = await page.locator('input[type="password"]:visible').count() > 0
                                if has_pw_input or "sign in" in body_low or "create account" in body_low or "register" in body_low or "anmelden" in body_low:
                                    analysis.state = PageState.LOGIN
                                    res = await orch._handle_auth(page, analysis, app_data, log)
                                    if orch._new_account:
                                        new_acct = orch._new_account
                                    if res == "INTERVENTION":
                                        portal_mode = "auto_apply:assisted"
                                        issue_code = "portal_auth_required"
                                        reason = f"Portal ({dom}) showed an account sign-in/registration modal — click Open Portal or Fix Login"
                                        break
                                    continue
                                if not dismissed_ov:
                                    portal_mode = "auto_apply:assisted"
                                    issue_code = "portal_auth_required"
                                    reason = f"Portal ({dom}) showed a modal prompt ('{analysis.step_label}') that requires manual interaction — click Open Portal"
                                    break
                                continue

                            if effective_state == PageState.EMAIL_VERIFY:
                                res = await orch._handle_email_verify(page, analysis, app_data, log)
                                if res == "INTERVENTION":
                                    portal_mode = "auto_apply:assisted"
                                    issue_code = "email_verify_required"
                                    reason = "Portal requires manual email verification — check inbox or Open Portal"
                                    break
                                continue

                            if effective_state in (PageState.FORM_STEP, PageState.REVIEW):
                                body_low = (await page.inner_text("body"))[:2500].lower()
                                if any(k in body_low for k in ("captcha", "recaptcha", "hcaptcha", "verify you are human")):
                                    portal_mode = "auto_apply:blocked"
                                    issue_code = "captcha_or_mfa"
                                    reason = "CAPTCHA detected on application form — requires Open Portal"
                                else:
                                    portal_mode = "auto_apply:full"
                                    issue_code = None
                                    reason = "Live application form & portal access verified — Ready for Run Auto"
                                break

                    except Exception as e:
                        portal_mode = "auto_apply:assisted"
                        issue_code = "portal_error"
                        reason = f"Portal probe error ({str(e)[:80]}) — use Open Portal"
                        log.append(f"[PortalProbe] Error: {e}")
                    finally:
                        await browser.close()

                return {
                    "is_live_open": is_live_open,
                    "portal_mode": portal_mode,
                    "issue_code": issue_code,
                    "reason": reason,
                    "new_account": new_acct,
                    "final_domain": urlparse(final_url).netloc.lower() or urlparse(url).netloc.lower(),
                    "log": log,
                }

            loop = asyncio.ProactorEventLoop() if sys.platform == "win32" else asyncio.new_event_loop()
            asyncio.set_event_loop(loop)
            try:
                return loop.run_until_complete(_run_probe())
            finally:
                loop.close()

        probe_res = await asyncio.get_event_loop().run_in_executor(None, _probe_sync)

        # Persist verified portal account & updated auto_apply capability in DB
        new_acct = probe_res.get("new_account")
        mode_tag = f"{probe_res['portal_mode']} | {probe_res['reason']}"

        if new_acct:
            existing_acct = (
                self.db.query(AutoApplyAccount)
                .filter(
                    AutoApplyAccount.user_id == application.user_id,
                    AutoApplyAccount.platform_url == new_acct.get("platform_url", ""),
                    # The URL alone is not an identity: EY and Endress+Hauser share
                    # career5.successfactors.eu. Without the name, one company's new
                    # password overwrote the other's saved one.
                    AutoApplyAccount.platform_name == new_acct.get("platform_name", f"{co_name} ({dom})"),
                )
                .first()
            )
            if existing_acct:
                # Same rule as run_automation: an attempt never overwrites credentials.
                existing_acct.notes = mode_tag
            else:
                self.db.add(AutoApplyAccount(
                    user_id=application.user_id,
                    application_id=application.id,
                    platform_name=new_acct.get("platform_name", f"{co_name} ({dom})"),
                    platform_url=new_acct.get("platform_url", f"https://{dom}"),
                    username=new_acct.get("username", user.email),
                    password=new_acct.get("password", ""),
                    notes=mode_tag,
                ))
        else:
            # Update existing portal account notes with fresh double-check result if one exists (match final ATS domain, job domain, or company name)
            from sqlalchemy import or_
            from app.services.consolidator_resolver import is_shared_tenant_ats_host
            final_dom = probe_res.get("final_domain") or dom
            co_prefix = (co_name or "").split()[0] if co_name else dom
            existing_acct = (
                self.db.query(AutoApplyAccount)
                .filter(
                    AutoApplyAccount.user_id == application.user_id,
                    # On a shared multi-employer host the host says nothing about
                    # whose account it is — match the company only.
                    (AutoApplyAccount.platform_name.ilike(f"%{co_prefix}%")
                     if is_shared_tenant_ats_host(final_dom) or is_shared_tenant_ats_host(dom)
                     else or_(
                        AutoApplyAccount.platform_url.like(f"%{final_dom}%"),
                        AutoApplyAccount.platform_url.like(f"%{dom}%"),
                        AutoApplyAccount.platform_name.ilike(f"%{co_prefix}%"),
                    )),
                )
                .first()
            )
            if existing_acct:
                existing_acct.notes = mode_tag

        # Update application status truthfully based on live probe (never overwrite needs_review)
        issue_code = probe_res.get("issue_code")
        if application.status != "needs_review":
            if probe_res["portal_mode"] == "auto_apply:full":
                application.status = "prepared"
                application.intervention_message = None
            else:
                application.status = "requires_intervention"
                application.intervention_message = (
                    f"[{issue_code}] {probe_res['reason']}" if issue_code else probe_res["reason"]
                )

                # Send instant Telegram alert for login/auth blockers requiring human intervention
                if issue_code in ("account_locked", "email_already_exists", "login_failed", "captcha_or_mfa", "sso_only", "portal_auth_required"):
                    try:
                        from app.services.whatsapp_notifier import send_whatsapp_alert
                        alert_msg = (
                            f"⚠️ *Portal Login Action Required*\n"
                            f"*Company:* {co_name}\n"
                            f"*Issue:* `{issue_code}`\n"
                            f"*Details:* {probe_res['reason']}\n"
                            f"*Portal:* {url}\n"
                            f"Open Applying Engine → click *Fix Login* to update credentials & re-verify."
                        )
                        send_whatsapp_alert(alert_msg, dedupe_key=f"probe:{application.id}:{issue_code}")
                    except Exception as te:
                        logger.warning(f"Telegram alert failed during portal probe: {te}")

        existing_log = json.loads(application.auto_apply_log or "[]")
        existing_log.extend(probe_res.get("log", []))
        application.auto_apply_log = json.dumps(existing_log[-50:])
        self.db.commit()

        return probe_res
