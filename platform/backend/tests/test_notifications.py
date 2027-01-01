"""Per-customer Telegram notification settings and dispatch.

The Notifications tab (Settings page) saves a token + chat_id on the user's
record; the dispatch utility resolves: saved settings → environment → skip.
"""
import pytest

from app.models.user import SignupRequest
from app.services import notify_service
from app.services.notify_service import send_telegram_message


@pytest.fixture
def user_id(user_service):
    res = user_service.signup(SignupRequest(
        full_name="Owner One", mobile="9000000001", password="pass-123456"))
    return res.user.user_id


# --- settings persistence -----------------------------------------------------
def test_notification_settings_default_empty(user_service, user_id):
    settings = user_service.notification_settings(user_id)
    assert settings.telegram_token is None
    assert settings.telegram_chat_id is None
    assert settings.telegram_enabled is True


def test_notification_settings_save_and_roundtrip(user_service, user_id):
    from app.models.user import NotificationSettings
    saved = user_service.save_notification_settings(user_id, NotificationSettings(
        telegram_token="TOK-123", telegram_chat_id="CHAT-456",
        telegram_enabled=True))
    assert saved.telegram_token == "TOK-123"
    again = user_service.notification_settings(user_id)
    assert again.telegram_token == "TOK-123"
    assert again.telegram_chat_id == "CHAT-456"
    assert again.telegram_enabled is True


def test_notification_settings_unknown_user_raises(user_service):
    from app.models.user import NotificationSettings
    with pytest.raises(Exception):
        user_service.save_notification_settings(
            "USR-MISSING", NotificationSettings(
                telegram_token="t", telegram_chat_id="c"))


# --- dispatch resolution ------------------------------------------------------
def test_send_uses_saved_settings_first(user_service, user_id, monkeypatch):
    from app.models.user import NotificationSettings
    user_service.save_notification_settings(user_id, NotificationSettings(
        telegram_token="SAVED-TOK", telegram_chat_id="SAVED-CHAT"))
    seen = {}

    class FakeResponse:
        status_code = 200

    def fake_post(url, json=None, timeout=None):
        seen["url"] = url
        seen["payload"] = json
        return FakeResponse()

    monkeypatch.setattr(notify_service.requests, "post", fake_post)
    monkeypatch.setenv("TELEGRAM_TOKEN", "ENV-TOK")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "ENV-CHAT")
    sent = user_service.send_user_notification(user_id, "hello")
    assert sent is True
    assert "SAVED-TOK" in seen["url"]
    assert seen["payload"]["chat_id"] == "SAVED-CHAT"
    assert seen["payload"]["text"] == "hello"
    assert seen["payload"]["parse_mode"] == "Markdown"


def test_send_falls_back_to_environment(user_service, user_id, monkeypatch):
    monkeypatch.setenv("TELEGRAM_TOKEN", "ENV-TOK")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "ENV-CHAT")
    seen = {}

    class FakeResponse:
        status_code = 200

    monkeypatch.setattr(notify_service.requests, "post",
                        lambda url, json=None, timeout=None:
                        seen.update(url=url, payload=json)
                        or FakeResponse())
    assert user_service.send_user_notification(user_id, "env test") is True
    assert "ENV-TOK" in seen["url"]


def test_send_skips_when_disabled(user_service, user_id, monkeypatch):
    from app.models.user import NotificationSettings
    user_service.save_notification_settings(user_id, NotificationSettings(
        telegram_token="TOK", telegram_chat_id="CHAT", telegram_enabled=False))
    monkeypatch.setattr(notify_service.requests, "post",
                        lambda *a, **k: pytest.fail("must not post"))
    assert user_service.send_user_notification(user_id, "x") is False


def test_send_skips_when_no_credentials_anywhere(user_service, user_id,
                                                 monkeypatch):
    monkeypatch.delenv("TELEGRAM_TOKEN", raising=False)
    monkeypatch.delenv("TELEGRAM_CHAT_ID", raising=False)
    monkeypatch.setattr(notify_service.requests, "post",
                        lambda *a, **k: pytest.fail("must not post"))
    assert user_service.send_user_notification(user_id, "x") is False


def test_send_returns_false_on_api_error(user_service, user_id, monkeypatch):
    from app.models.user import NotificationSettings
    user_service.save_notification_settings(user_id, NotificationSettings(
        telegram_token="TOK", telegram_chat_id="CHAT"))

    class BadResponse:
        status_code = 401

    monkeypatch.setattr(notify_service.requests, "post",
                        lambda *a, **k: BadResponse())
    assert send_telegram_message("x", token="TOK", chat_id="CHAT") is False


def test_send_test_notification_reports_the_verdict(user_service, user_id,
                                                    monkeypatch):
    from app.models.user import NotificationSettings
    user_service.save_notification_settings(user_id, NotificationSettings(
        telegram_token="TOK", telegram_chat_id="CHAT"))

    class OkResponse:
        status_code = 200

    monkeypatch.setattr(notify_service.requests, "post",
                        lambda *a, **k: OkResponse())
    result = user_service.send_test_notification(user_id)
    assert result.sent is True

    user_service.save_notification_settings(user_id, NotificationSettings(
        telegram_enabled=False))
    result = user_service.send_test_notification(user_id)
    assert result.sent is False
    assert "disabled" in result.detail.lower()
