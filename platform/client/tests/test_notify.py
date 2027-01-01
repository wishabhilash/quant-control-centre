"""The strategy-side notify(): Telegram dispatch with layered credential
resolution — configure_notify() → the platform-injected runtime config's
``notifications`` section → the environment — and a quiet skip when nothing
is anywhere. A missing alert must never break a strategy run.
"""
import json

import pytest
import requests

from quant_client import configure_notify, notify


@pytest.fixture(autouse=True)
def _reset_configure():
    configure_notify(None, None)
    yield
    configure_notify(None, None)


@pytest.fixture
def capture_post(monkeypatch):
    seen = {}

    class FakeResponse:
        status_code = 200

    def fake_post(url, json=None, timeout=None):
        seen["url"] = url
        seen["payload"] = json
        return FakeResponse()

    monkeypatch.setattr(requests, "post", fake_post)
    return seen


def test_notify_uses_the_environment(monkeypatch, capture_post):
    monkeypatch.setenv("TELEGRAM_TOKEN", "ENV-TOK")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "ENV-CHAT")
    assert notify("hello") is True
    assert "ENV-TOK" in capture_post["url"]
    assert capture_post["payload"]["chat_id"] == "ENV-CHAT"
    assert capture_post["payload"]["text"] == "hello"
    assert capture_post["payload"]["parse_mode"] == "Markdown"


def test_runtime_config_section_wins_over_env(monkeypatch, capture_post,
                                              tmp_path):
    rc = tmp_path / "runtime_config.json"
    rc.write_text(json.dumps({
        "notifications": {"telegram_token": "RC-TOK",
                          "telegram_chat_id": "RC-CHAT"}}))
    monkeypatch.setenv("QUANT_RUNTIME_CONFIG", str(rc))
    monkeypatch.setenv("TELEGRAM_TOKEN", "ENV-TOK")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "ENV-CHAT")
    assert notify("hello") is True
    assert "RC-TOK" in capture_post["url"]
    assert capture_post["payload"]["chat_id"] == "RC-CHAT"


def test_configure_notify_wins_over_everything(monkeypatch, capture_post,
                                               tmp_path):
    rc = tmp_path / "runtime_config.json"
    rc.write_text(json.dumps({
        "notifications": {"telegram_token": "RC-TOK",
                          "telegram_chat_id": "RC-CHAT"}}))
    monkeypatch.setenv("QUANT_RUNTIME_CONFIG", str(rc))
    monkeypatch.setenv("TELEGRAM_TOKEN", "ENV-TOK")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "ENV-CHAT")
    configure_notify("EXPLICIT-TOK", "EXPLICIT-CHAT")
    assert notify("hello") is True
    assert "EXPLICIT-TOK" in capture_post["url"]
    assert capture_post["payload"]["chat_id"] == "EXPLICIT-CHAT"


def test_notify_skips_without_credentials(monkeypatch):
    monkeypatch.delenv("TELEGRAM_TOKEN", raising=False)
    monkeypatch.delenv("TELEGRAM_CHAT_ID", raising=False)
    monkeypatch.delenv("QUANT_RUNTIME_CONFIG", raising=False)

    def boom(*a, **k):
        pytest.fail("must not post")

    monkeypatch.setattr(requests, "post", boom)
    assert notify("hello") is False


def test_notify_returns_false_on_api_error(monkeypatch, capture_post):
    monkeypatch.setenv("TELEGRAM_TOKEN", "TOK")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "CHAT")

    class Bad:
        status_code = 401

    monkeypatch.setattr(requests, "post", lambda *a, **k: Bad())
    assert notify("hello") is False


def test_notify_swallows_request_errors(monkeypatch):
    monkeypatch.setenv("TELEGRAM_TOKEN", "TOK")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "CHAT")

    def boom(*a, **k):
        raise OSError("network down")

    monkeypatch.setattr(requests, "post", boom)
    assert notify("hello") is False


def test_runtime_config_without_notifications_falls_through(monkeypatch,
                                                            capture_post,
                                                            tmp_path):
    rc = tmp_path / "runtime_config.json"
    rc.write_text(json.dumps({"brokers": {}}))
    monkeypatch.setenv("QUANT_RUNTIME_CONFIG", str(rc))
    monkeypatch.setenv("TELEGRAM_TOKEN", "ENV-TOK")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "ENV-CHAT")
    assert notify("hello") is True
    assert "ENV-TOK" in capture_post["url"]


def test_notify_never_raises_even_if_resolution_blows_up(monkeypatch):
    """The whole body is guarded: a corrupt runtime config (or any surprise
    during credential resolution) must surface as False, never an
    exception — the strategy's run must not die over an alert."""
    import sys
    notify_mod = sys.modules["quant_client.notify"]   # the real module (the
    # package attribute "notify" is the function — it shadows the submodule)
    monkeypatch.setenv("QUANT_RUNTIME_CONFIG", "/nonexistent/does-not-matter")
    monkeypatch.setenv("TELEGRAM_TOKEN", "ENV-TOK")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "ENV-CHAT")
    monkeypatch.setattr(notify_mod, "_runtime_creds",
                        lambda: (_ for _ in ()).throw(RuntimeError("boom")))

    class Ok:
        status_code = 200

    monkeypatch.setattr(requests, "post", lambda *a, **k: Ok())
    assert notify("hello") is True   # resolution failure -> falls to env


def test_notify_returns_false_when_everything_blows_up(monkeypatch):
    import sys
    notify_mod = sys.modules["quant_client.notify"]
    monkeypatch.setenv("QUANT_RUNTIME_CONFIG", "/nonexistent")
    monkeypatch.setattr(notify_mod, "_runtime_creds",
                        lambda: (_ for _ in ()).throw(RuntimeError("boom")))
    monkeypatch.delenv("TELEGRAM_TOKEN", raising=False)
    monkeypatch.delenv("TELEGRAM_CHAT_ID", raising=False)

    def boom(*a, **k):
        raise OSError("nope")

    monkeypatch.setattr(requests, "post", boom)
    assert notify("hello") is False
