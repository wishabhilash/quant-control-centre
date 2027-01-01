"""Telegram notifications, strategy-side.

``notify(text)`` is the one-call surface strategies use::

    from quant_client import notify
    notify("NATURALGAS exit filled @ 259.3 — +2.1% on the leg")

Credential resolution, quietest-first:

1. :func:`configure_notify` — explicit wiring (a strategy that reads its own
   config may call it once at startup);
2. the platform-injected runtime config's ``notifications`` section — the
   owner's saved Telegram settings, dropped in at launch;
3. the environment (``TELEGRAM_TOKEN`` / ``TELEGRAM_CHAT_ID``).

Nothing anywhere → the dispatch is skipped (False). A missing alert must
never break a strategy run: the WHOLE body is guarded — notify() never
raises, whatever the inputs; failures are logged and returned as False.
"""
from __future__ import annotations

import json
import logging
import os

import requests

log = logging.getLogger(__name__)

__all__ = ["notify", "configure_notify"]

# Explicit wiring (configure_notify) — the top of the resolution order.
_configured: dict = {"token": None, "chat_id": None}


def configure_notify(token: str | None = None,
                     chat_id: str | None = None) -> None:
    """Pin the credentials explicitly (e.g. from a strategy's own config)."""
    _configured["token"] = token or None
    _configured["chat_id"] = chat_id or None


def _runtime_creds() -> tuple[str | None, str | None]:
    """The platform-injected ``notifications`` section of the runtime config
    (the owner's saved Telegram settings), or ``(None, None)``."""
    path = os.environ.get("QUANT_RUNTIME_CONFIG")
    if not path:
        return None, None
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return None, None
    section = data.get("notifications") or {}
    return section.get("telegram_token"), section.get("telegram_chat_id")


def _resolve_creds() -> tuple[str | None, str | None]:
    """configure_notify() → the runtime config's notifications section →
    the environment."""
    token = _configured["token"]
    chat_id = _configured["chat_id"]
    if not token or not chat_id:
        rt_token, rt_chat = _runtime_creds()
        token = token or rt_token
        chat_id = chat_id or rt_chat
    if not token or not chat_id:
        token = token or os.environ.get("TELEGRAM_TOKEN")
        chat_id = chat_id or os.environ.get("TELEGRAM_CHAT_ID")
    return token, chat_id


def notify(text: str) -> bool:
    """Dispatch a Telegram alert. Returns whether it was dispatched — False
    is a skip or a failure, and by design raises nothing.

    Two guard layers: a credential-resolution surprise falls back to the
    environment; anything else (dispatch, construction, the unknown) is
    logged and returned as False. notify() NEVER raises."""
    try:
        try:
            token, chat_id = _resolve_creds()
        except Exception as e:  # noqa: BLE001 — resolution must not kill the run
            logging.error("notify() credential resolution failed: %s — "
                          "falling back to the environment", e)
            token = os.environ.get("TELEGRAM_TOKEN")
            chat_id = os.environ.get("TELEGRAM_CHAT_ID")
        if not token or not chat_id:
            logging.warning("Telegram credentials missing. "
                            "Skipping notify().")
            return False

        url = f"https://api.telegram.org/bot{token}/sendMessage"
        payload = {
            "chat_id": chat_id,
            "text": text,
            "parse_mode": "Markdown",
        }
        response = requests.post(url, json=payload, timeout=10)
        if response.status_code != 200:
            logging.error("Telegram API responded with error code: %s",
                          response.status_code)
            return False
        return True
    except Exception as e:  # noqa: BLE001 — a notification must never raise
        logging.error("notify() failed: %s", e)
        return False
