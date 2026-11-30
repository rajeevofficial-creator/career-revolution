"""
Interactive LinkedIn Login Helper Script
Launches a visible Chromium window so you can enter your credentials, complete 2FA or CAPTCHA verification,
and save your authenticated session cookies directly into the SQLite database.
"""

import asyncio
import os
import sys
import json
from datetime import datetime

from dotenv import load_dotenv
load_dotenv()
sys.path.insert(0, '.')

from app.models.database import SessionLocal, User, LinkedInSession
from app.utils.security import encrypt_value, decrypt_value
from playwright.async_api import async_playwright
from playwright_stealth import Stealth

_stealth = Stealth()

async def run_interactive_login():
    db = SessionLocal()
    user = db.query(User).filter(User.email == 'rajeev.sharma@mail.ch').first()
    if not user:
        print("User rajeev.sharma@mail.ch not found in database.")
        return

    session = db.query(LinkedInSession).filter(LinkedInSession.user_id == user.id).first()
    email = decrypt_value(session.linkedin_email_enc) if session and session.linkedin_email_enc else ""
    password = decrypt_value(session.linkedin_pw_enc) if session and session.linkedin_pw_enc else ""

    print("=" * 65)
    print("  CAREER REVOLUTION — INTERACTIVE LINKEDIN LOGIN HELPER")
    print("=" * 65)
    print("Launching visible browser window...")
    print("Complete any CAPTCHA / 2FA check if prompted by LinkedIn.")
    print("The script will automatically detect when you reach your feed and save your session!")
    print("-" * 65)

    async with async_playwright() as pw:
        browser = await pw.chromium.launch(headless=False, args=["--start-maximized"])
        ctx = await browser.new_context(
            user_agent="Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36",
            viewport=None,
            locale="en-US"
        )
        page = await ctx.new_page()
        await _stealth.apply_stealth_async(page)

        await page.goto("https://www.linkedin.com/login")
        await asyncio.sleep(2)

        if email and password:
            try:
                email_el = page.locator("input[type='email']:visible")
                pw_el = page.locator("input[type='password']:visible")
                if await email_el.is_visible():
                    await email_el.fill(email)
                if await pw_el.is_visible():
                    await pw_el.fill(password)
                await asyncio.sleep(1)
                import re
                btn = page.locator("button:visible").filter(has_text=re.compile(r"^\s*(Einloggen|Sign in|Log in)\s*$", re.I)).first
                if await btn.is_visible():
                    await btn.click()
            except Exception:
                pass

        print("Waiting for login completion (up to 3 minutes)...")
        for step in range(180):
            await asyncio.sleep(1)
            curr = page.url
            if any(key in curr for key in ["feed", "mynetwork", "jobs", "in/me"]):
                cookies = await ctx.cookies()
                has_li_at = any(c.get("name") == "li_at" for c in cookies)
                if has_li_at:
                    if not session:
                        session = LinkedInSession(user_id=user.id)
                        db.add(session)

                    session.cookies_enc = encrypt_value(json.dumps(cookies))
                    session.is_valid = True
                    session.last_login_at = datetime.utcnow()
                    session.last_error = None
                    db.commit()

                    print("SUCCESS! Captured authenticated LinkedIn session cookies.")
                    print("Saved to database successfully!")
                    await asyncio.sleep(2)
                    await browser.close()
                    return

        print("Login timed out or incomplete.")
        await browser.close()

if __name__ == "__main__":
    asyncio.run(run_interactive_login())
