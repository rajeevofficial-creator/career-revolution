"""
Email Verification Service — verifies job applications via confirmation emails.
"""

import imaplib
import email
import logging
import re
from datetime import datetime, timedelta, timezone
import email.utils
from typing import Optional, List

logger = logging.getLogger(__name__)

class EmailVerificationService:
    """Service to poll user's email for job application confirmations."""

    def __init__(self, username: str, password_enc: str):
        self.username = username
        self.password = password_enc # Decrypted by caller
        self.imap_server = self._detect_imap_server(username)

    def _detect_imap_server(self, email_addr: str) -> str:
        """Heuristically detect IMAP server from email domain, including mail.com / mail.ch / GMX."""
        domain = email_addr.split("@")[-1].lower().strip()
        if "gmail" in domain:
            return "imap.gmail.com"
        if "outlook" in domain or "hotmail" in domain or "live." in domain:
            return "outlook.office365.com"
        if "yahoo" in domain:
            return "imap.mail.yahoo.com"
        if "icloud" in domain or "me.com" in domain:
            return "imap.mail.me.com"
        if domain == "mail.ch":
            return "imap.mail.ch"
        if domain in ("mail.com", "email.com", "usa.com", "myself.com", "consultant.com", "post.com", "europe.com"):
            return "imap.mail.com"
        if "gmx." in domain:
            return "imap.gmx.com"
        if "bluewin.ch" in domain:
            return "imaps.bluewin.ch"
        if "proton" in domain:
            return "127.0.0.1"
        # Fallback to imap.domain
        return f"imap.{domain}"

    def test_connection(self) -> dict:
        """
        Test IMAP login for the configured email account and return a clear diagnostic.
        Tries primary IMAP host plus common Swiss/mail.com fallbacks if needed.
        """
        if not self.username or not self.password:
            return {"ok": False, "server": None, "message": "Email address or password is not set."}

        domain = self.username.split("@")[-1].lower().strip()
        candidates = [self.imap_server]
        if domain == "mail.ch":
            for alt in ("imap.mail.com", "imap.mail.ch", "mail.mail.ch"):
                if alt not in candidates:
                    candidates.append(alt)

        last_err = ""
        for host in candidates:
            try:
                mail = imaplib.IMAP4_SSL(host, timeout=10)
                mail.login(self.username, self.password)
                status, _ = mail.select("inbox")
                mail.logout()
                return {
                    "ok": True,
                    "server": host,
                    "message": f"Connected and authenticated to {host} (INBOX status: {status}).",
                }
            except imaplib.IMAP4.error as auth_err:
                err_str = str(auth_err)
                last_err = f"{host}: {err_str}"
                # If authentication failed on the right host, explain POP3/IMAP or App Password setting
                if "authenticationfailed" in err_str.lower() or "login failed" in err_str.lower() or "invalid" in err_str.lower():
                    hint = (
                        "Check your password, or enable 'POP3/IMAP access' in your mail.ch / email webmail settings "
                        "(Settings -> POP3 & IMAP -> Enable IMAP) or use an App-Specific Password if 2FA is active."
                    )
                    return {"ok": False, "server": host, "message": f"IMAP login rejected by {host}: {err_str}. {hint}"}
            except Exception as e:
                last_err = f"{host}: {e}"

        return {
            "ok": False,
            "server": self.imap_server,
            "message": f"Could not connect to IMAP server ({last_err}). Ensure IMAP access is enabled in your email provider settings.",
        }

    async def verify_confirmation(self, company_name: str, job_title: str, window_minutes: int = 20) -> bool:
        """
        Connect to email and search for a confirmation email.
        Returns True if a match is found.
        """
        if not self.username or not self.password:
            return False

        try:
            # imaplib is blocking, but we run it in a thread if needed. 
            # For simplicity in this agent, we'll run it directly as it's a short check.
            mail = imaplib.IMAP4_SSL(self.imap_server)
            mail.login(self.username, self.password)
            mail.select("inbox")

            # Search criteria: emails received today
            date_since = (datetime.now() - timedelta(days=1)).strftime("%d-%b-%Y")
            status, messages = mail.search(None, f'(SINCE "{date_since}")')
            
            if status != "OK":
                return False

            # Check the most recent emails; only those that arrived inside the
            # window count — an older mail from the same employer is not proof
            # that THIS submission went through.
            msg_ids = messages[0].split()[-15:]
            not_before = datetime.now(timezone.utc) - timedelta(minutes=window_minutes)
            core = self.company_core(company_name) or (company_name or "").lower()
            for msg_id in reversed(msg_ids):
                status, data = mail.fetch(msg_id, "(RFC822)")
                if status != "OK":
                    continue
                
                raw_email = data[0][1]
                msg = email.message_from_bytes(raw_email)
                
                try:
                    sent = email.utils.parsedate_to_datetime(msg.get("date", ""))
                    if sent.tzinfo is None:
                        sent = sent.replace(tzinfo=timezone.utc)
                    if sent < not_before:
                        continue
                except Exception:
                    continue
                subject = str(msg.get("subject", "")).lower()
                from_addr = str(msg.get("from", "")).lower()
                body = ""
                
                if msg.is_multipart():
                    for part in msg.walk():
                        if part.get_content_type() == "text/plain":
                            body = part.get_payload(decode=True).decode(errors='ignore').lower()
                            break
                else:
                    body = msg.get_payload(decode=True).decode(errors='ignore').lower()

                # Check if email is from the company and mentions application
                keywords = ["application", "received", "thank you", "received your interest", "bewerbung"]
                squash = lambda t: re.sub(r"[^a-z0-9]", "", t)
                company_match = bool(core) and (core in from_addr or core in subject or core in body
                                                or squash(core) in squash(from_addr))
                keyword_match = any(k in subject or k in body for k in keywords)
                
                if company_match and keyword_match:
                    logger.info(f"Email confirmation verified for {company_name}")
                    mail.logout()
                    return True

            mail.logout()
        except Exception as e:
            logger.error(f"Email verification failed: {e}")
            
        return False

    @staticmethod
    def company_core(company_name: str) -> str:
        """'Swiss Re Careers Switzerland (career2.successfactors.eu)' -> 'swiss re'.

        A verification email names the employer ("Swiss Re MyHR System"), not
        our source label, so matching on the full label never matched."""
        n = re.sub(r"\(.*?\)", " ", (company_name or "").lower())
        n = re.sub(r"[^a-z0-9äöüéèàç&+ ]", " ", n)
        stop = {"careers", "career", "jobs", "job", "switzerland", "schweiz", "suisse", "ag", "sa", "gmbh",
                "ltd", "inc", "group", "gruppe", "co", "the", "portal", "karriere", "international", "holding"}
        toks = [t for t in n.split() if t not in stop and not re.fullmatch(r"ch\d*", t)]
        return " ".join(toks[:2]).strip()

    def _extract_reset_link(self, subject: str, from_addr: str, plain_body: str, html_body: str,
                            company_name: str = "", platform_domain: str = "") -> Optional[dict]:
        """The password-reset link in a reset mail from THIS employer/platform —
        the only mail type the verification reader refuses, and the only one
        the automatic password recovery wants."""
        subj_low = (subject or "").lower()
        from_low = (from_addr or "").lower()
        text = f"{subject}\n{plain_body}\n{html_body}"
        if not any(k in subj_low or k in text.lower()[:600] for k in
                   ("reset your password", "password reset", "reset password", "forgot your password",
                    "passwort zurücksetzen", "passwort vergessen", "réinitialiser")):
            return None
        core = self.company_core(company_name)
        head = f"{from_low}\n{subj_low}"
        dom_root = (platform_domain or "").lower().split(".")[0]
        named = (core and (core in head or core in text.lower()[:1500])) or \
            (dom_root and len(dom_root) >= 4 and dom_root not in ("career2", "career5", "careers", "jobs", "www")
             and dom_root in (from_low + text.lower()[:3000]))
        if not named:
            return None
        for raw_u in re.findall(r'https?://[^\s"\'<>)\]]+', text):
            u = raw_u.rstrip(".,;:").replace("&amp;", "&")
            ul = u.lower()
            if any(t in ul for t in ("logo", "servlet/?companyid", ".png", ".jpg", "unsubscribe", "privacy")):
                continue
            if any(t in ul for t in ("passwordreset", "resetpassword", "reset", "token", "pwd", "password")) and len(u) > 28:
                return {"found": True, "type": "link", "value": u, "subject": subject, "from": from_addr}
        return None

    def _extract_verification_from_email(
        self, subject: str, from_addr: str, plain_body: str, html_body: str,
        company_name: str = "", platform_domain: str = "", purpose: str = "verify"
    ) -> Optional[dict]:
        """
        Inspect an email's subject, sender, plain body, and HTML body to extract either:
        - an account activation / verification URL (`type='link'`), OR
        - a 4–8 digit verification / OTP code (`type='otp'`).
        Supports English, German, and French ATS templates (Workday, SuccessFactors, Umantis,
        Greenhouse, Lever, SmartRecruiters, Abacus, Refline, Taleo, Personio, etc.).
        """
        subj_low = (subject or "").lower()
        from_low = (from_addr or "").lower()
        combined_text = f"{subject}\n{plain_body}\n{html_body}"
        combined_low = combined_text.lower()

        # Ignore marketing, newsletter, and job-alert notification senders
        ignore_senders = (
            "jobalerts-noreply@linkedin.com",
            "messages-noreply@linkedin.com",
            "newsletters-noreply@linkedin.com",
            "updates-noreply@linkedin.com",
            "jobmail@jobs.ch",
            "newsletter@",
            "marketing@",
        )
        if any(ig in from_low for ig in ignore_senders):
            return None

        ats_keywords = (
            "workday", "myworkdayjobs", "successfactors", "sapsf", "umantis",
            "greenhouse", "lever", "smartrecruiters", "taleo", "personio",
            "abacus", "refline", "recruiting", "recruitment", "career", "karriere",
            "talent", "bewerbung", "candidate", "noreply", "no-reply",
        )
        verify_Signals = (
            "verify", "verification", "activate", "activation", "confirm", "confirmation",
            "bestätigen", "bestätigung", "aktivieren", "aktivierung", "code", "passcode",
            "one-time", "otp", "security code", "sicherheitscode", "bestätigungscode",
            "vérifier", "vérification", "confirmer", "welcome", "registration", "registrierung",
            "account", "konto", "pin",
        )

        co_clean = (company_name or "").strip().lower()
        dom_clean = (platform_domain or "").strip().lower()

        if purpose == "reset":
            return self._extract_reset_link(subject, from_addr, plain_body, html_body, company_name, platform_domain)
        # A password-reset mail is never an account verification. Opening one
        # (as happened: a Lonza reset link during a Swiss Re application) acts
        # on another employer's account.
        if any(k in subj_low for k in ("reset your password", "password reset", "passwort zurücksetzen",
                                        "réinitialiser", "reset password", "forgot password")):
            return None

        # The mail must name THIS employer or THIS platform. "noreply" or
        # "career" in a sender matches every ATS mail in the inbox — that is
        # how a Lonza mail was taken for a Swiss Re verification.
        core = self.company_core(company_name)
        head = f"{from_low}\n{subj_low}"
        if core and len(core) >= 3:
            names_employer = core in head or core.replace(" ", "") in head or core in combined_low[:1500]
        else:
            # Short names ("EY") only as a whole word in sender/subject.
            names_employer = bool(core) and re.search(rf"(?<![a-z0-9]){re.escape(core)}(?![a-z0-9])", head) is not None
        dom_root = dom_clean.split(".")[0] if dom_clean else ""
        names_platform = bool(dom_root) and len(dom_root) >= 4 and dom_root not in (
            "career2", "career5", "career", "careers", "jobs", "www") and dom_root in from_low
        has_verify_signal = any(s in subj_low or s in combined_low for s in verify_Signals)
        if not ((names_employer or names_platform) and has_verify_signal):
            return None

        # 1. Look for activation / verification URLs first (Workday, SuccessFactors, Umantis, etc.)
        urls = re.findall(r'https?://[^\s"\'<>)\]]+', combined_text)
        url_verify_tokens = (
            "verify", "activate", "confirm", "validation", "validate", "token",
            "registration", "register", "auth", "optin", "verifyemail", "account",
            "myworkdayjobs", "umantis", "successfactors", "sapsf",
        )
        url_ignore_tokens = (
            "unsubscribe", "privacy", "abmelden", "datenschutz", "impressum",
            "linkedin.com", "facebook.com", "twitter.com", "instagram.com",
            ".png", ".jpg", ".gif", ".svg", ".css", "w3.org", "schemas.microsoft",
            "logo", "servlet", "image", "/img", "passwordreset", "password-reset", "resetpassword",
        )
        is_otp_mail = any(k in subj_low for k in ("one time password", "one-time password", "otp", "passcode",
                                                  "verification code", "security code", "bestätigungscode",
                                                  "sicherheitscode", "code de vérification"))
        for raw_u in ([] if is_otp_mail else urls):
            u = raw_u.rstrip(".,;:")
            u_html_unescaped = u.replace("&amp;", "&")
            u_low = u_html_unescaped.lower()
            if any(ig in u_low for ig in url_ignore_tokens):
                continue
            if any(tok in u_low for tok in url_verify_tokens) and len(u_html_unescaped) > 28:
                return {
                    "found": True,
                    "type": "link",
                    "value": u_html_unescaped,
                    "subject": subject,
                    "from": from_addr,
                }

        # 2. Look for 4–8 digit OTP / verification code near code keywords
        otp_patterns = [
            r'(?:verification|security|confirmation|one-time|activation|login|access|bestätigungs|sicherheits)?\s*(?:code|pin|passcode|otp|token)\s*(?:is|lautet|est|:|-|\s)\s*([0-9]{4,8})\b',
            r'\b([0-9]{6})\b',
        ]
        if any(w in subj_low or w in combined_low for w in ("code", "otp", "pin", "passcode", "verify", "bestätigen", "bestätigungscode", "sicherheitscode")):
            for pat in otp_patterns:
                for m in re.finditer(pat, combined_text, flags=re.IGNORECASE):
                    candidate = m.group(1)
                    # Avoid matching current years like 2024, 2025, 2026 if 4 digits
                    if len(candidate) == 4 and candidate in ("2023", "2024", "2025", "2026", "2027"):
                        continue
                    return {
                        "found": True,
                        "type": "otp",
                        "value": candidate,
                        "subject": subject,
                        "from": from_addr,
                    }

        return None

    async def poll_for_verification_action(
        self,
        company_name: str = "",
        platform_domain: str = "",
        window_minutes: int = 15,
        max_wait_seconds: int = 45,
        poll_interval: int = 7,
        purpose: str = "verify",
    ) -> dict:
        """
        Poll the user's IMAP inbox for a newly arrived portal registration verification link
        or OTP security code.
        Returns {"found": bool, "type": "link"|"otp"|None, "value": str|None, "subject": str, "from": str}.
        """
        import asyncio
        from email.header import decode_header

        if not self.username or not self.password:
            return {"found": False, "type": None, "value": None, "reason": "Email credentials not configured"}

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
                return " ".join(out)
            except Exception:
                return str(raw_val)

        from email.utils import parsedate_to_datetime
        from datetime import timezone as _tz
        # Only mail that could be a reply to THIS submission. The old window was
        # "since yesterday", which handed an earlier application's mail to this one.
        not_before = datetime.now(_tz.utc) - timedelta(minutes=min(window_minutes, 10))

        def _check_inbox_once() -> Optional[dict]:
            mail = imaplib.IMAP4_SSL(self.imap_server, timeout=10)
            try:
                mail.login(self.username, self.password)
                mail.select("inbox")
                date_since = (datetime.now() - timedelta(days=1)).strftime("%d-%b-%Y")
                status, messages = mail.search(None, f'(SINCE "{date_since}")')
                if status != "OK" or not messages or not messages[0]:
                    return None

                msg_ids = messages[0].split()[-10:]
                for msg_id in reversed(msg_ids):
                    st, data = mail.fetch(msg_id, "(RFC822)")
                    if st != "OK" or not data or not data[0]:
                        continue
                    raw_email = data[0][1]
                    msg = email.message_from_bytes(raw_email)
                    try:
                        sent = parsedate_to_datetime(msg.get("date"))
                        if sent.tzinfo is None:
                            sent = sent.replace(tzinfo=_tz.utc)
                        if sent < not_before:
                            continue
                    except Exception:
                        continue  # undated mail cannot be shown to be a reply to this run
                    subject = _decode_hdr(msg.get("subject", ""))
                    from_addr = _decode_hdr(msg.get("from", ""))
                    plain_body = ""
                    html_body = ""
                    if msg.is_multipart():
                        for part in msg.walk():
                            ctype = part.get_content_type()
                            payload = part.get_payload(decode=True)
                            if not payload:
                                continue
                            if ctype == "text/plain" and not plain_body:
                                plain_body = payload.decode(errors="ignore")
                            elif ctype == "text/html" and not html_body:
                                html_body = payload.decode(errors="ignore")
                    else:
                        payload = msg.get_payload(decode=True)
                        if payload:
                            plain_body = payload.decode(errors="ignore")

                    extracted = self._extract_verification_from_email(
                        subject=subject,
                        from_addr=from_addr,
                        plain_body=plain_body,
                        html_body=html_body,
                        company_name=company_name,
                        platform_domain=platform_domain,
                        purpose=purpose,
                    )
                    if extracted:
                        return extracted
                return None
            finally:
                try:
                    mail.logout()
                except Exception:
                    pass

        elapsed = 0
        loop = asyncio.get_event_loop()
        while elapsed <= max_wait_seconds:
            try:
                res = await loop.run_in_executor(None, _check_inbox_once)
                if res and res.get("found"):
                    logger.info(
                        f"[EmailVerification] Found {res['type']} for {company_name or platform_domain}: "
                        f"subject='{res.get('subject')}'"
                    )
                    return res
            except Exception as e:
                logger.warning(f"[EmailVerification] Poll iteration error: {e}")

            if elapsed + poll_interval > max_wait_seconds:
                break
            await asyncio.sleep(poll_interval)
            elapsed += poll_interval

        return {"found": False, "type": None, "value": None, "reason": "No verification email found within polling window"}
