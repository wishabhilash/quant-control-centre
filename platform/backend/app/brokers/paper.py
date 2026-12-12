"""The paper broker adapter: a connection with no credentials.

Paper trading needs no external account, no TOTP and no token rotation — the
fills are simulated by ``quant_client.PaperClient`` at the platform's live
LTP. This adapter exists so paper is a first-class broker everywhere else:
the Brokers tab card, ``config["brokers"]["paper"]`` injection, and the
strategy-side factory all work exactly like Dhan/Fyers.

Deliberately trivial: nothing is stored in SSM, nothing rotates, nothing can
fail at connect time.
"""
from __future__ import annotations

from typing import Any

from app.brokers.base import BrokerAdapter, _now_iso
from app.core.config import Settings
from app.models.broker import BrokerToken, PaperEnableRequest, PaperSecret


class PaperAdapter(BrokerAdapter):
    name = "paper"
    enable_model = PaperEnableRequest
    secret_model = PaperSecret

    def normalize(self, req: Any) -> dict:
        """Nothing to validate — paper has no credentials."""
        return {}

    def totp_key(self, creds: dict) -> str:
        return ""

    def generate_token(self, creds: dict, settings: Settings) -> BrokerToken:
        """A static token: the paper broker never authenticates anywhere."""
        return BrokerToken(access_token="paper", generated_at=_now_iso(),
                           raw={"mode": "paper"})
