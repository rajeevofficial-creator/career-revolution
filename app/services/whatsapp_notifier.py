"""
WhatsApp Notification Service — Sends instant WhatsApp alerts to the user
for high-priority Career Revolution events:
  1. Application Ready / Human Action Required (e.g. CAPTCHA, custom questions, incomplete reminder)
  2. Application Successfully Submitted (visual + email verified)
  3. Recruiter Reply / Interview Invitation detected in IMAP inbox

Supports two zero-friction transports (configured via .env):
  - CallMeBot Free Personal WhatsApp API (WHATSAPP_PHONE + CALLMEBOT_API_KEY) — 1-minute free setup
  - Twilio WhatsApp Business API (TWILIO_ACCOUNT_SID + TWILIO_AUTH_TOKEN + TWILIO_WHATSAPP_FROM + WHATSAPP_PHONE)
"""

import logging
import os
import urllib.parse
import urllib.request
from typing import Dict, Any, Optional

logger = logging.getLogger(__name__)


class WhatsAppNotificationService:
    def __init__(self):
        # No default number: a fallback to one user's phone sends every other
        # user's alerts to that person.
        self.phone = (os.getenv("WHATSAPP_PHONE") or "").strip()
        self.callmebot_key = (os.getenv("CALLMEBOT_API_KEY") or "").strip()
        self.twilio_sid = (os.getenv("TWILIO_ACCOUNT_SID") or "").strip()
        self.twilio_token = (os.getenv("TWILIO_AUTH_TOKEN") or "").strip()
        self.twilio_from = (os.getenv("TWILIO_WHATSAPP_FROM") or "whatsapp:+14155238886").strip()
        self.telegram_token = (os.getenv("TELEGRAM_BOT_TOKEN") or "").strip()
        self.telegram_chat_id = (os.getenv("TELEGRAM_CHAT_ID") or "").strip()

    def is_configured(self) -> bool:
        return bool(
            (getattr(self, "telegram_token", "") and getattr(self, "telegram_chat_id", ""))
            or getattr(self, "callmebot_key", "")
            or (getattr(self, "twilio_sid", "") and getattr(self, "twilio_token", ""))
        )

    def send_message(self, message: str, phone_override: Optional[str] = None,
                     dedupe_key: Optional[str] = None) -> Dict[str, Any]:
        """Send an instant alert via Telegram Bot (preferred), CallMeBot, or Twilio WhatsApp.

        With `dedupe_key`, the alert is sent at most once per key, across every
        process and restart (see NotificationLog)."""
        if not self.is_configured():
            return {"sent": False, "reason": "not_configured"}
        # Claimed only when we would actually send, so an unconfigured or
        # sealed (test) process never writes to the shared notification log.
        if dedupe_key and not claim_notification(dedupe_key):
            logger.info(f"[Notify] Suppressed repeat alert: {dedupe_key}")
            return {"sent": False, "reason": "already_sent", "dedupe_key": dedupe_key}
        # 1. Telegram Bot API (100% free, unlimited, instant push alerts)
        if self.telegram_token and self.telegram_chat_id:
            try:
                import json
                url = f"https://api.telegram.org/bot{self.telegram_token}/sendMessage"
                payload = json.dumps({
                    "chat_id": self.telegram_chat_id,
                    "text": message,
                    "disable_web_page_preview": False,
                }).encode("utf-8")
                req = urllib.request.Request(
                    url,
                    data=payload,
                    headers={"Content-Type": "application/json"},
                )
                with urllib.request.urlopen(req, timeout=12) as resp:
                    body = resp.read().decode("utf-8", errors="ignore")
                logger.info(f"[Telegram] Sent alert to chat {self.telegram_chat_id}: HTTP {resp.status}")
                return {"sent": True, "provider": "telegram", "status": resp.status}
            except Exception as e:
                logger.warning(f"[Telegram] Failed: {e}")
                return {"sent": False, "provider": "telegram", "error": str(e)}

        target_phone = (phone_override or self.phone or "").replace(" ", "").replace("-", "")
        if not target_phone:
            return {"sent": False, "reason": "No Telegram or WhatsApp target configured"}

        # 1. CallMeBot Free Personal WhatsApp API
        if self.callmebot_key:
            try:
                encoded_msg = urllib.parse.quote_plus(message)
                clean_phone = target_phone.lstrip("+")
                url = (
                    f"https://api.callmebot.com/whatsapp.php"
                    f"?phone={clean_phone}&text={encoded_msg}&apikey={self.callmebot_key}"
                )
                req = urllib.request.Request(url, headers={"User-Agent": "CareerRevolution/1.0"})
                with urllib.request.urlopen(req, timeout=12) as resp:
                    body = resp.read().decode("utf-8", errors="ignore")
                logger.info(f"[WhatsApp/CallMeBot] Sent alert to +{clean_phone}: HTTP {resp.status}")
                return {"sent": True, "provider": "callmebot", "status": resp.status, "response": body[:200]}
            except Exception as e:
                logger.warning(f"[WhatsApp/CallMeBot] Failed: {e}")
                return {"sent": False, "provider": "callmebot", "error": str(e)}

        # 2. Twilio WhatsApp API
        if self.twilio_sid and self.twilio_token:
            try:
                import base64
                to_val = f"whatsapp:{target_phone}" if not target_phone.startswith("whatsapp:") else target_phone
                data = urllib.parse.urlencode({
                    "From": self.twilio_from,
                    "To": to_val,
                    "Body": message,
                }).encode("utf-8")
                auth = base64.b64encode(f"{self.twilio_sid}:{self.twilio_token}".encode()).decode()
                url = f"https://api.twilio.com/2010-04-01/Accounts/{self.twilio_sid}/Messages.json"
                req = urllib.request.Request(
                    url,
                    data=data,
                    headers={
                        "Authorization": f"Basic {auth}",
                        "Content-Type": "application/x-www-form-urlencoded",
                    },
                )
                with urllib.request.urlopen(req, timeout=12) as resp:
                    body = resp.read().decode("utf-8", errors="ignore")
                logger.info(f"[WhatsApp/Twilio] Sent alert to {to_val}: HTTP {resp.status}")
                return {"sent": True, "provider": "twilio", "status": resp.status}
            except Exception as e:
                logger.warning(f"[WhatsApp/Twilio] Failed: {e}")
                return {"sent": False, "provider": "twilio", "error": str(e)}

        logger.info("[WhatsApp] Alert skipped (add CALLMEBOT_API_KEY or TWILIO credentials in .env to enable).")
        return {"sent": False, "reason": "not_configured"}

    def notify_action_required(self, company: str, job_title: str, reason: str, url: str = "",
                               dedupe_key: Optional[str] = None) -> Dict[str, Any]:
        msg = (
            f"🔔 Career Revolution — Action Required\n"
            f"Role: {job_title}\n"
            f"Company: {company}\n"
            f"Status: {reason}\n"
            f"{f'Portal: {url}' if url else ''}\n"
            f"Open http://localhost:8010 to finish & mark applied."
        ).strip()
        return self.send_message(msg, dedupe_key=dedupe_key)

    def notify_application_submitted(self, company: str, job_title: str, email_verified: bool = False,
                                     dedupe_key: Optional[str] = None) -> Dict[str, Any]:
        badge = "✅ Email Verified" if email_verified else "✅ Submitted"
        msg = (
            f"🚀 Career Revolution — Application Submitted ({badge})\n"
            f"Role: {job_title}\n"
            f"Company: {company}"
        )
        return self.send_message(msg, dedupe_key=dedupe_key)

    def notify_recruiter_email(self, company: str, subject: str, category: str,
                               dedupe_key: Optional[str] = None) -> Dict[str, Any]:
        icon = "🎯" if category == "interview" else ("⚠️" if category == "action_required" else "📩")
        msg = (
            f"{icon} Career Revolution — {category.replace('_', ' ').title()}\n"
            f"From: {company}\n"
            f"Subject: {subject}\n"
            f"Check your inbox or http://localhost:8010."
        )
        return self.send_message(msg, dedupe_key=dedupe_key)


def reason_fingerprint(reason: str) -> str:
    """Stable identity of a blocker message: numbers and counters removed, so
    "3 AI calls" and "4 AI calls" on the same page are one alert, not two."""
    import re
    r = re.sub(r"\d+", "#", (reason or "").lower())
    r = re.sub(r"\s+", " ", r).strip()
    return r[:120]


def claim_notification(dedupe_key: str) -> bool:
    """True exactly once per key. Inserting the key IS the check, so two
    processes racing on one alert cannot both send it. A failure to record
    degrades to sending (an extra alert beats a lost one, §0.8)."""
    try:
        from app.models.database import SessionLocal, NotificationLog
        from sqlalchemy.exc import IntegrityError
        db = SessionLocal()
        try:
            db.add(NotificationLog(dedupe_key=dedupe_key[:300]))
            db.commit()
            return True
        except IntegrityError:
            db.rollback()
            return False
        finally:
            db.close()
    except Exception as e:
        logger.warning(f"[Notify] dedupe store unavailable, sending anyway: {e}")
        return True


def send_whatsapp_alert(message: str, dedupe_key: Optional[str] = None) -> Dict[str, Any]:
    """Module-level helper. It was imported by the portal probe but never
    existed, so every probe login alert failed silently."""
    return WhatsAppNotificationService().send_message(message, dedupe_key=dedupe_key)
