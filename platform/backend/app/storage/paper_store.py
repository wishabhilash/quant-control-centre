"""The paper broker's books: one S3 document per (user, strategy).

``paper/{user_id}/{strategy_id}.json`` holds the account (cash + positions),
the order book and the tradebook — the same records a real broker keeps, so
the reconcile job and the Funds tab read them exactly like Dhan's. One book
per strategy: the paper broker exists to EVALUATE a strategy, so two paper
strategies must never net against each other. S3 is the store (golden rule 1);
there is no other state.
"""
from __future__ import annotations

import datetime as _dt
import json
from typing import Any, Dict, Optional

from app.core.config import Settings, get_settings
from app.core.logging import get_logger
from app.storage.s3 import S3Error, S3Storage

log = get_logger("storage.paper")

PREFIX = "paper/"
#: The paper account's starting cash (a fresh account is seeded with it).
DEFAULT_PAPER_CAPITAL = 1_000_000.0
#: Bounded books: the newest N orders/trades are kept.
MAX_RECORDS = 5000


def _now_iso() -> str:
    return _dt.datetime.now(_dt.timezone.utc).replace(
        microsecond=0).isoformat().replace("+00:00", "Z")


class PaperStore:
    def __init__(self, storage: Optional[S3Storage] = None,
                 settings: Optional[Settings] = None):
        self.settings = settings or get_settings()
        self.storage = storage or S3Storage(self.settings)

    def _key(self, user_id: str, strategy_id: str) -> str:
        return f"{PREFIX}{user_id}/{strategy_id}.json"

    def get(self, user_id: str, strategy_id: str) -> Dict[str, Any]:
        """The strategy's paper account (created + seeded on first use)."""
        try:
            raw = self.storage.get_object(self._key(user_id, strategy_id))
            return json.loads(raw.decode("utf-8"))
        except S3Error:
            account = {
                "user_id": user_id,
                "strategy_id": strategy_id,
                "cash": float(self.settings.paper_capital),
                "positions": {},
                "orders": [],
                "trades": [],
                "created_at": _now_iso(),
                "updated_at": _now_iso(),
            }
            self.put(user_id, strategy_id, account)
            return account

    def put(self, user_id: str, strategy_id: str,
            account: Dict[str, Any]) -> None:
        account["updated_at"] = _now_iso()
        account["orders"] = account.get("orders", [])[-MAX_RECORDS:]
        account["trades"] = account.get("trades", [])[-MAX_RECORDS:]
        self.storage.put_object(
            key=self._key(user_id, strategy_id),
            body=json.dumps(account, indent=2).encode("utf-8"))
