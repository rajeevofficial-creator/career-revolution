"""
An alert is sent once per thing it is about — across reruns, restarts and processes.

Production symptom (2026-11-29): Telegram repeated the same messages. The inbox
monitor kept "already sent" in a process-local set (lost on restart, separate in
each of three running servers), and "action required" fired on every rerun of an
application that stopped on the same field.
"""

from unittest.mock import patch

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.models.database import Base


@pytest.fixture
def notify_db(monkeypatch):
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)
    import app.models.database as dbmod
    monkeypatch.setattr(dbmod, "SessionLocal", Session)
    yield Session


def _svc():
    from app.services.whatsapp_notifier import WhatsAppNotificationService
    s = WhatsAppNotificationService.__new__(WhatsAppNotificationService)
    s.telegram_token, s.telegram_chat_id = "t", "c"
    return s


def test_same_key_is_sent_once(notify_db):
    from app.services.whatsapp_notifier import claim_notification
    assert claim_notification("email:1:<abc@x>") is True
    assert claim_notification("email:1:<abc@x>") is False


def test_rerun_on_the_same_blocker_does_not_resend(notify_db):
    from app.services.whatsapp_notifier import reason_fingerprint
    sent = []
    with patch("urllib.request.urlopen") as op:
        op.return_value.__enter__.return_value.status = 200
        op.side_effect = lambda *a, **k: sent.append(1) or op.return_value
        for calls in (3, 4):  # same page, different counter
            msg = f"[llm_app_cap] Paused ({calls} AI calls without the form moving)"
            _svc().notify_action_required("EY", "Manager", msg, dedupe_key=f"action:18:{reason_fingerprint(msg)}")
    assert len(sent) == 1


def test_a_different_blocker_is_a_new_alert(notify_db):
    from app.services.whatsapp_notifier import claim_notification, reason_fingerprint
    assert claim_notification(f"action:18:{reason_fingerprint('What is your gender? is required')}")
    assert claim_notification(f"action:18:{reason_fingerprint('Login rejected')}")


def test_missing_store_degrades_to_sending(monkeypatch):
    import app.models.database as dbmod
    def boom():
        raise RuntimeError("db down")
    monkeypatch.setattr(dbmod, "SessionLocal", boom)
    from app.services.whatsapp_notifier import claim_notification
    assert claim_notification("x") is True


def test_probe_alert_helper_exists():
    """The portal probe imported send_whatsapp_alert, which never existed."""
    from app.services.whatsapp_notifier import send_whatsapp_alert  # noqa: F401


def test_the_suite_cannot_send_real_alerts():
    """Test runs paged the owner's phone: .env's real bot token reached the notifier."""
    from app.services.whatsapp_notifier import WhatsAppNotificationService
    with patch("urllib.request.urlopen") as op:
        r = WhatsAppNotificationService().notify_action_required("X", "Y", "stub", dedupe_key="action:0:stub")
    assert r.get("sent") is False and not op.called


def test_no_personal_phone_default():
    import pathlib
    assert "+41799288670" not in pathlib.Path("app/services/whatsapp_notifier.py").read_text(encoding="utf-8")
