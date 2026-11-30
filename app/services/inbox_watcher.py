"""
Application Inbox Watcher — Scans the user's configured IMAP inbox (rajeev.sharma@mail.ch)
for real-time ATS & recruiter signals:
  1. submission_confirmed  — Official application received confirmation
  2. account_created       — New career portal account welcome/activation email
  3. action_required       — "Complete and Submit Your Job Application" / verification / assessment
  4. interview             — Interview invitation / scheduling request
  5. rejection             — Application declined

Matches emails back to tracked JobApplication & AutoApplyAccount records, updates DB notes/status,
caches active alerts for the UI Top Action Banner, and triggers WhatsApp notifications.
"""

import email
import imaplib
import logging
import re
from datetime import datetime, timedelta
from email.header import decode_header
from typing import Any, Dict, List, Optional

from sqlalchemy.orm import Session

from app.models.database import AutoApplyAccount, AutoApplyCredential, JobApplication
from app.services.email_verification import EmailVerificationService
from app.services.whatsapp_notifier import WhatsAppNotificationService
from app.utils.security import decrypt_value

logger = logging.getLogger(__name__)

# In-memory cache of latest inbox alerts per user_id (fast UI polling without hitting IMAP on every page load)
_LATEST_ALERTS_BY_USER: Dict[int, Dict[str, Any]] = {}
_NOTIFIED_MESSAGE_IDS: set = set()


def _decode_hdr(raw_val: str) -> str:
    if not raw_val:
        return ""
    try:
        parts = decode_header(raw_val)
        out = []
        for content, enc in parts:
            if isinstance(content, bytes):
                out.append(content.decode(enc or "utf-8", errors="ignore"))
            else:
                out.append(str(content))
        return " ".join(out).strip()
    except Exception:
        return str(raw_val).strip()


#: Phrases that invite the candidate to an interview.
_INTERVIEW_INVITE = (
    "invite you to an interview", "invite you for an interview", "invite you to interview",
    "like to invite you", "would like to meet you", "interview invitation", "schedule an interview",
    "schedule your interview", "book a time", "book an interview", "select a time slot", "choose a slot",
    "first interview", "video interview", "phone screen", "einladung zum vorstellungsgespräch",
    "einladung zu einem gespräch", "laden sie herzlich", "vorstellungsgespräch einladen",
    "kennenlerngespräch", "entretien", "vous inviter",
)
#: Markers that make a sentence a possibility, not an invitation.
_CONDITIONAL = (
    "if ", "should your", "should you", "in case", "may ", "might ", "once we", "will contact you if",
    "we will be in touch", "next step", "next steps", "shortlisted candidates", "selected candidates",
    "suitable candidates", "falls ", "sollte", "gegebenenfalls", "sofern", "si votre", "le cas échéant",
)


def _is_interview_invitation(subject: str, body: str) -> bool:
    """True only for an affirmative invitation. The subject decides when it is
    explicit; otherwise a body sentence must invite without a conditional."""
    if re.search(r"\b(interview|einladung|vorstellungsgespräch|entretien)\b", subject) and \
            not re.search(r"\b(your application|application received|bewerbungseingang|thank you for applying)\b", subject):
        return True
    for sentence in re.split(r"(?<=[.!?])\s+|\n+", body):
        sl = sentence.strip()
        if any(k in sl for k in _INTERVIEW_INVITE) and not any(c in sl for c in _CONDITIONAL):
            return True
    return False


#: Statuses an application can hold before the employer has confirmed it.
_PRE_SUBMISSION_STATUSES = ("draft", "prepared", "applying", "requires_intervention", "needs_review")


def html_to_text(html: str) -> str:
    """Readable text of an HTML mail: style/script blocks removed (Julius Baer's
    body began with its CSS), tags stripped, entities decoded."""
    import html as _html
    t = re.sub(r"(?is)<(style|script|head)[^>]*>.*?</\1>", " ", html or "")
    t = re.sub(r"<[^>]+>", " ", t)
    return re.sub(r"\s+", " ", _html.unescape(t)).strip()


def _norm_title(t: str) -> str:
    return re.sub(r"[^a-z0-9äöüéèàç]+", " ", (t or "").lower().replace("&amp;", "&")).strip()


def pick_application_for_email(apps, from_low: str, subj_low: str, body_low: str):
    """
    The one application this email is about, or None.

    The old rule took the FIRST application with any company word in the mail
    ("jobs" counted as a company word), so with five EY applications an EY mail
    updated whichever came first. Now:

    * the employer must appear as a whole word in sender, subject or opening body
      (company_core — "EY" is a name, not noise);
    * with several applications at that employer, the job title must appear too;
      if none of them is named, nothing is updated rather than the wrong one.
    """
    from app.services.portal_links import company_core
    head = f"{from_low} {subj_low} {body_low[:800]}"
    text_norm = " " + _norm_title(f"{subj_low} {body_low[:6000]}") + " "
    candidates = []
    for app in apps:
        opp = app.job_opportunity
        co = (opp.company if opp else getattr(app, "company_name", "")) or ""
        core = company_core(co)
        if not core:
            continue
        words = [w for w in core.split() if len(w) >= 2]
        sender_domain = from_low.rsplit("@", 1)[-1] if "@" in from_low else ""
        named = any(re.search(rf"(?<![a-z0-9]){re.escape(w)}(?![a-z0-9])", head) for w in words[:1]) or             any(len(w) >= 4 and (re.search(rf"(?<![a-z0-9]){re.escape(w)}(?![a-z0-9])", head) or w in sender_domain)
                for w in words)
        if not named:
            continue
        title = _norm_title((opp.title if opp else getattr(app, "job_title", "")) or "")
        title_hit = bool(title) and len(title) >= 8 and (" " + title[:40].rsplit(" ", 1)[0] + " ") in text_norm
        candidates.append((title_hit, app))
    if not candidates:
        return None
    titled = [a for hit, a in candidates if hit]
    if len(titled) == 1:
        return titled[0]
    if len(titled) > 1:
        return None
    return candidates[0][1] if len(candidates) == 1 else None


def _classify_email(subject: str, from_addr: str, body: str) -> Optional[str]:
    s = (subject or "").lower()
    f = (from_addr or "").lower()
    b = (body or "").lower()[:2000]
    combined = f"{s} {b}"

    # Ignore LinkedIn job alerts, newsletters, and marketing promos
    ignore_senders = (
        "jobalerts-noreply@linkedin.com",
        "updates-noreply@linkedin.com",
        "messages-noreply@linkedin.com",
        "newsletters-noreply@linkedin.com",
        "jobmail@jobs.ch",
        "mailer@certs.",
        "oracle-mail.com",
        "newsletter@",
        "marketing@",
    )
    if any(ig in f for ig in ignore_senders):
        return None

    # 0. A subject that says the application was received decides it, unless
    #    the subject itself asks for action. Swiss Re's "Thank you for your
    #    application" was filed as action_required because its body mentioned a
    #    possible assessment.
    if any(k in s for k in ("thank you for your application", "thank you for applying", "application received",
                            "we have received your application", "vielen dank für ihre bewerbung",
                            "eingangsbestätigung", "merci pour votre candidature", "confirmation of receipt"))             and not any(k in s for k in ("incomplete", "complete your", "action required", "didn't submit",
                                         "didn’t submit", "unvollständig", "abschliessen")):
        return "submission_confirmed"

    # 1. Incomplete application / action required reminder
    if any(k in combined for k in (
        "complete and submit your job application",
        "didn't submit it", "didn’t submit it",
        "incomplete application", "finish your application",
        "action required", "assessment", "coding challenge",
        "bewerbung abschliessen", "bewerbung vervollständigen",
    )):
        return "action_required"

    # Order matters, and it used to be wrong: "interview" was tested before
    # "application received", on bare phrases anywhere in the body. Novartis's
    # acknowledgement ("Your Application to Director, AI Foundations
    # Engineering") was recorded as an INTERVIEW because its body described a
    # possible next step ("...we will contact you to arrange an interview with
    # the team"). A conditional sentence is not an invitation.

    # 2. Rejection — decisive, and may mention interviews ("after the interview...")
    if any(k in combined for k in (
        "unfortunately", "not to move forward", "decided not to proceed", "not been successful",
        "regret to inform", "leider müssen wir ihnen mitteilen", "absage", "nous regrettons",
    )) and any(k in combined for k in ("application", "position", "role", "bewerbung", "candidature")):
        return "rejection"

    # 3. Interview — an invitation stated affirmatively, never a conditional mention
    if _is_interview_invitation(s, b):
        return "interview"

    # 4. Submission confirmed
    if any(k in combined for k in (
        "thank you for applying", "application has been submitted",
        "we have received your application", "received your application",
        "vielen dank für ihre bewerbung", "eingangsbestätigung",
        "bestätigung ihrer bewerbung", "application confirmation",
        "receipt of application", "application received",
        "confirmation of receipt", "your application to", "thank you for your application",
        "merci pour votre candidature", "nous avons bien reçu votre candidature",
    )):
        return "submission_confirmed"

    # 5. Portal account created / welcome
    if any(k in combined for k in (
        "thanks for creating", "careers profile", "welcome to",
        "account has been created", "activate your account",
        "verify your email", "konto wurde erstellt",
    )) and any(k in f or k in s for k in ("talent", "career", "recruit", "hr", "jobs", "workday", "successfactors", "ey.com")):
        return "account_created"

    return None


def scan_user_inbox_sync(db: Session, user_id: int, days_back: int = 5, send_whatsapp: bool = False) -> Dict[str, Any]:
    """
    Synchronously scan the user's IMAP inbox for recent application/account emails,
    update matching JobApplication / AutoApplyAccount records, and return structured alerts.
    """
    creds = db.query(AutoApplyCredential).filter(AutoApplyCredential.user_id == user_id).first()
    if not creds or not creds.email_username or not creds.email_password_enc:
        return {"ok": False, "reason": "IMAP credentials not configured", "alerts": []}

    email_user = creds.email_username
    email_pass = decrypt_value(creds.email_password_enc) or ""
    if not email_pass:
        return {"ok": False, "reason": "Could not decrypt IMAP password", "alerts": []}

    svc = EmailVerificationService(email_user, email_pass)
    wa = WhatsAppNotificationService()

    apps = db.query(JobApplication).filter(JobApplication.user_id == user_id).all()
    accounts = db.query(AutoApplyAccount).filter(AutoApplyAccount.user_id == user_id).all()

    alerts: List[Dict[str, Any]] = []
    seen_keys = set()

    try:
        mail = imaplib.IMAP4_SSL(svc.imap_server, timeout=12)
        mail.login(email_user, email_pass)
        mail.select("inbox")

        date_since = (datetime.now() - timedelta(days=days_back)).strftime("%d-%b-%Y")
        status, messages = mail.search(None, f'(SINCE "{date_since}")')
        if status == "OK" and messages and messages[0]:
            msg_ids = messages[0].split()[-100:]
            for mid in reversed(msg_ids):
                st, data = mail.fetch(mid, "(RFC822)")
                if st != "OK" or not data or not data[0]:
                    continue
                msg = email.message_from_bytes(data[0][1])
                msg_id_hdr = str(msg.get("Message-ID") or mid.decode(errors="ignore"))
                subject = _decode_hdr(msg.get("subject", ""))
                from_addr = _decode_hdr(msg.get("from", ""))
                date_str = str(msg.get("date", ""))

                body = ""
                if msg.is_multipart():
                    for part in msg.walk():
                        ctype = part.get_content_type()
                        if ctype in ("text/plain", "text/html"):
                            payload = part.get_payload(decode=True)
                            if payload:
                                txt = payload.decode(errors="ignore")
                                if ctype == "text/html":
                                    txt = html_to_text(txt)
                                body += " " + txt
                                if ctype == "text/plain":
                                    break
                else:
                    payload = msg.get_payload(decode=True)
                    if payload:
                        body = payload.decode(errors="ignore")
                        if msg.get_content_type() == "text/html" or "<html" in body[:500].lower():
                            body = html_to_text(body)
                body = re.sub(r"\s+", " ", body).strip()

                category = _classify_email(subject, from_addr, body)
                if not category:
                    continue

                # Keyed on the mail itself. Sender+subject collapsed EY's two
                # "Thank you for applying to EY" mails — one per role — into one,
                # so the second application was never confirmed.
                dedup_key = (category, str(msg.get("Message-ID") or "") or (from_addr.lower()[:40], subject.lower()[:60], body[:200]))
                if dedup_key in seen_keys:
                    continue
                seen_keys.add(dedup_key)

                # Match to a portal account (mark email verified)
                for acct in accounts:
                    co_token = (acct.platform_name or "").split("(")[0].strip().lower()
                    if co_token and len(co_token) >= 2 and (co_token.split()[0] in from_addr.lower() or co_token.split()[0] in subject.lower()):
                        if category == "account_created" and "email verified" not in (acct.notes or "").lower():
                            acct.notes = ((acct.notes or "") + " | Email Verified ✓").strip(" |")

                # Match to a JobApplication
                matched_app_id = None
                matched_url = ""
                from_low = from_addr.lower()
                subj_low = subject.lower()
                body_low = (body or "").lower()[:6000]
                app = pick_application_for_email(apps, from_low, subj_low, body_low)
                if app is not None:
                    matched_app_id = app.id
                    matched_url = app.application_url or (app.job_opportunity.application_url if app.job_opportunity else "")
                    # Statuses only move forward. A receipt mail is older than the
                    # rejection that follows it; letting it apply to a rejected
                    # application flipped Julius Baer back to "applied".
                    # Every status set from a mail carries its evidence — sender and
                    # date — so the user can find the mail and check it. A bare
                    # "Employer Update: <subject>" read as an unsupported claim.
                    evidence = f"{subject} — from {from_addr[:60]} on {date_str[:31]}"
                    if category == "submission_confirmed" and app.status in _PRE_SUBMISSION_STATUSES:
                        app.status = "applied"
                        app.applied_at = app.applied_at or datetime.utcnow()
                        app.intervention_message = f"Confirmed by email: {evidence}"[:500]
                    elif category == "interview" and app.status in _PRE_SUBMISSION_STATUSES + ("applied",):
                        app.status = "interviewing"
                        app.intervention_message = f"Interview invitation by email: {evidence}"[:500]
                    elif category == "rejection" and app.status in _PRE_SUBMISSION_STATUSES + ("applied",):
                        app.status = "rejected"
                        app.intervention_message = f"Rejected by email: {evidence}"[:500]

                alert_item = {
                    "category": category,
                    "from": from_addr,
                    "subject": subject,
                    "date": date_str,
                    "application_id": matched_app_id,
                    "portal_url": matched_url,
                }
                alerts.append(alert_item)

                # Send WhatsApp notification for new high-priority emails if requested
                if send_whatsapp and msg_id_hdr not in _NOTIFIED_MESSAGE_IDS and category in ("action_required", "interview", "submission_confirmed"):
                    _NOTIFIED_MESSAGE_IDS.add(msg_id_hdr)
                    # The in-memory set alone forgot everything on restart and was
                    # separate per server process; the persistent key does not.
                    wa.notify_recruiter_email(from_addr, subject, category,
                                              dedupe_key=f"email:{user_id}:{msg_id_hdr}")

        db.commit()
        mail.logout()
    except Exception as e:
        logger.warning(f"[InboxWatcher] Scan error for user {user_id}: {e}")
        return {"ok": False, "error": str(e), "alerts": alerts}

    result = {
        "ok": True,
        "checked_at": datetime.utcnow().isoformat() + "Z",
        "alerts": alerts,
    }
    _LATEST_ALERTS_BY_USER[user_id] = result
    return result


def get_cached_inbox_alerts(user_id: int) -> Dict[str, Any]:
    return _LATEST_ALERTS_BY_USER.get(user_id, {"ok": True, "checked_at": None, "alerts": []})
