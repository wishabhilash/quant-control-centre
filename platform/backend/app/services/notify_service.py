"""Telegram notifications.

Per-customer settings (token + chat_id) live on the user's record; the
dispatch resolves them saved-first, then the environment, and skips quietly
when neither is present — a missing alert must never break a trade flow.
"""
from __future__ import annotations

import logging
import os

import requests

log = logging.getLogger(__name__)

__all__ = ["send_telegram_message"]


def _dispatch(text: str, token: str, chat_id: str) -> bool:
    """One post to the Telegram Bot API. Returns whether it succeeded."""
    url = f"https://api.telegram.org/bot{token}/sendMessage"
    payload = {
        "chat_id": chat_id,
        "text": text,
        "parse_mode": "Markdown",
    }
    try:
        response = requests.post(url, json=payload, timeout=10)
        if response.status_code != 200:
            logging.error("Telegram API responded with error code: %s",
                          response.status_code)
            return False
        return True
    except Exception as e:  # noqa: BLE001 — a notification must never raise
        logging.error("Failed to transmit Telegram package: %s", e)
        return False


def send_telegram_message(text: str, token: str | None = None,
                          chat_id: str | None = None) -> bool:
    """Utility to dispatch styled markdown alerts straight to your phone.

    Explicit credentials win; otherwise the environment
    (``TELEGRAM_TOKEN`` / ``TELEGRAM_CHAT_ID``). Returns whether the message
    was dispatched (False = skipped or failed — callers decide if that
    matters). Customer-scoped dispatch lives on UserService
    (``send_user_notification``), which resolves the saved settings.
    """
    token = token or os.environ.get("TELEGRAM_TOKEN")
    chat_id = chat_id or os.environ.get("TELEGRAM_CHAT_ID")
    if not token or not chat_id:
        logging.warning("Telegram environment variables missing. "
                        "Skipping alert dispatch.")
        return False
    return _dispatch(text, token, chat_id)
