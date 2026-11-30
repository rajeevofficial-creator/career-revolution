"""
The post-submit "double-lock" e-mail check. It accepted ANY of the last five
mails of the past day that mentioned the company, ignoring its own
`window_minutes` — so an earlier mail from the same employer (a previous
application, a job alert) "confirmed" a submission that may not have happened.
It also matched only the full source label ('Brack.Alltron AG'), which a
sender like recruiting@brackalltron.ch never contains.
"""

from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
from email.utils import format_datetime

import pytest

import app.services.email_verification as ev


def _mail(sender, subject, body, minutes_ago):
    m = EmailMessage()
    m["From"], m["Subject"] = sender, subject
    m["Date"] = format_datetime(datetime.now(timezone.utc) - timedelta(minutes=minutes_ago))
    m.set_content(body)
    return m.as_bytes()


class _FakeImap:
    def __init__(self, mails):
        self.mails = mails

    def __call__(self, *_a, **_k):
        return self

    def login(self, *_a): pass
    def select(self, *_a): pass
    def logout(self): pass

    def search(self, *_a):
        return "OK", [b" ".join(str(i + 1).encode() for i in range(len(self.mails)))]

    def fetch(self, mid, _what):
        return "OK", [(None, self.mails[int(mid) - 1])]


async def _verify(monkeypatch, mails):
    monkeypatch.setattr(ev.imaplib, "IMAP4_SSL", _FakeImap(mails))
    return await ev.EmailVerificationService("u@example.invalid", "x").verify_confirmation("Brack.Alltron AG", "Head of Engineering")


async def test_a_fresh_receipt_from_the_employers_domain_confirms(monkeypatch):
    assert await _verify(monkeypatch, [_mail("recruiting@brackalltron.ch",
                                             "Deine Bewerbung ist bei uns eingetroffen", "Danke für deine Bewerbung", 2)])


async def test_an_older_mail_from_the_same_employer_does_not_confirm(monkeypatch):
    assert not await _verify(monkeypatch, [_mail("recruiting@brackalltron.ch",
                                                 "Deine Bewerbung ist bei uns eingetroffen", "Danke für deine Bewerbung", 300)])
