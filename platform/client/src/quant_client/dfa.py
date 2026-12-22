"""The dynamic fund allocator (DFA): a strategy's virtual sub-account.

One strategy, one passbook. The platform assigns an allocation (₹) to the
strategy; the allocator guarantees the strategy can never commit more margin
than that, no matter how many orders it places.

The passbook lives in the strategy's own directory as a runtime file
(``dfa_state.json``) — never in S3, never in a database (golden rule 1):

    {
      "strategy_id": "STR-005",
      "capital": 200000.0,
      "balance": 200000.0,          # capital + realized P&L (gross)
      "positions": {                # open positions and their reserved margin
        "NSE:RELIANCE26DECFUT": {"qty": 1, "avg_price": 24180.0,
                                 "reserve": 78500.0}
      },
      "last_folded_date": "2026-12-11",
      "seen_tags": ["STR-005-20261211-0001"]
    }

Rules (settled in the design):

- **enter** is gated: ``available = balance − Σ reserves`` must cover the
  broker's own margin verdict for the order (``/margincalculator``).
- **exit** is not gated: the reserve is already held; on fill it is released
  and the realized P&L is folded into the balance.
- The state is written atomically after every confirmed fill, so the number
  on disk is always current — a later run (another slot, another process)
  reads it directly.
- Charges are NOT modelled here: the daily reconcile job folds the broker's
  exact charges (trade history) into the balance. Until then the balance is
  gross — conservative for the gate (charges only reduce available funds).
"""
from __future__ import annotations

import datetime as _dt
import json
import os
from pathlib import Path
from typing import Any, Dict, Optional

from .brokers.base import BrokerError

__all__ = ["AllocationExceeded", "FundAllocator"]

STATE_FILE = "dfa_state.json"


class AllocationExceeded(BrokerError):
    """The order would commit more margin than the strategy's allocation."""


def _today() -> str:
    import zoneinfo
    return _dt.datetime.now(zoneinfo.ZoneInfo("Asia/Kolkata")).strftime("%Y-%m-%d")


class FundAllocator:
    """One strategy's passbook: gate entries, release exits, persist."""

    def __init__(self, capital: float, strategy_id: str,
                 state_path: Optional[str] = None):
        if capital is None or float(capital) <= 0:
            raise BrokerError(
                f"invalid allocation {capital!r} — the platform must inject a "
                "positive capital amount")
        self.capital = float(capital)
        self.strategy_id = strategy_id
        self.path = Path(state_path or self._default_path())
        #: True when this process CREATED the passbook (no file existed) —
        #: the session then verifies the broker shows no attributed fills
        #: today before trading (never trade on a passbook that forgot them).
        self.fresh = False
        self._state = self._load()

    # --- location ------------------------------------------------------------
    @staticmethod
    def _default_path() -> str:
        rc = os.environ.get("QUANT_RUNTIME_CONFIG")
        if not rc:
            raise BrokerError(
                "cannot locate the DFA state: no runtime config in this "
                "process (set allocation.state_path for a manual run)")
        return str(Path(rc).parent / STATE_FILE)

    # --- persistence ---------------------------------------------------------
    def _load(self) -> Dict[str, Any]:
        today = _today()
        if self.path.exists():
            try:
                state = json.loads(self.path.read_text(encoding="utf-8"))
            except (OSError, ValueError) as exc:
                raise BrokerError(
                    f"DFA state unreadable ({self.path}): "
                    f"{type(exc).__name__} — refusing to trade on a corrupt "
                    "passbook") from exc
            if state.get("last_folded_date") != today:
                # a new day: yesterday's tags are already folded into the
                # balance; positions persist (overnight holds)
                state["last_folded_date"] = today
                state["seen_tags"] = []
                self._write(state)
            return state
        state = {"strategy_id": self.strategy_id, "capital": self.capital,
                 "balance": self.capital, "positions": {},
                 "last_folded_date": today, "seen_tags": []}
        self._write(state)
        self.fresh = True
        return state

    #: Bounded equity history (the Funds tab's chart).
    MAX_EQUITY_POINTS = 2000

    def _write(self, state: Dict[str, Any]) -> None:
        state["updated_at"] = _dt.datetime.now(
            _dt.timezone.utc).replace(microsecond=0).isoformat()
        # One equity point per write (every fill, plus the daily reset) —
        # the chart's series. Bounded so the passbook stays small.
        positions = state.get("positions") or {}
        reserved = round(sum(float(p.get("reserve", 0.0))
                             for p in positions.values()), 2)
        balance = float(state.get("balance", 0.0))
        equity = state.setdefault("equity", [])
        equity.append({"ts": state["updated_at"], "balance": balance,
                       "reserved": reserved,
                       "available": round(balance - reserved, 2)})
        state["equity"] = equity[-self.MAX_EQUITY_POINTS:]
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(state, indent=2), encoding="utf-8")
        tmp.replace(self.path)

    def _save(self) -> None:
        self._write(self._state)

    # --- the numbers ---------------------------------------------------------
    @property
    def balance(self) -> float:
        return float(self._state.get("balance", self.capital))

    @property
    def reserved(self) -> float:
        return round(sum(float(p.get("reserve", 0.0))
                         for p in self._state.get("positions", {}).values()), 2)

    def available(self) -> float:
        """What the strategy may still commit (balance − open reserves)."""
        return round(self.balance - self.reserved, 2)

    def positions(self) -> Dict[str, Dict[str, Any]]:
        return dict(self._state.get("positions", {}))

    @property
    def needs_reconcile(self) -> bool:
        """The reconcile job flagged this passbook (missing while the broker
        showed fills) — the session must refuse to trade until resolved."""
        return bool(self._state.get("needs_reconcile"))

    #: Bounded trade ledger (the newest N entries/exits are kept).
    MAX_TRADES = 500

    def _log_trade(self, kind: str, tag: str, symbol: str, qty: int,
                   price: float, avg_price: float | None = None,
                   realized: float | None = None) -> None:
        """Append to the passbook's trade ledger.

        The platform's Positions → Closed tab reads it: the strategy's own
        record of what it traded (the broker's tradebook stays the authority
        for charges)."""
        trades = self._state.setdefault("trades", [])
        trades.append({
            "ts": _dt.datetime.now(_dt.timezone.utc).replace(
                microsecond=0).isoformat().replace("+00:00", "Z"),
            "kind": kind,
            "tag": tag,
            "symbol": symbol,
            "qty": int(qty),
            "price": float(price),
            "avg_price": None if avg_price is None else float(avg_price),
            "realized": None if realized is None else float(realized),
        })
        del trades[:-self.MAX_TRADES]

    # --- the gate ------------------------------------------------------------
    def gate(self, need: float, symbol: str) -> None:
        """Refuse an entry that does not fit the allocation — loudly."""
        need = float(need)
        available = self.available()
        if need > available:
            raise AllocationExceeded(
                f"allocation exceeded for {symbol}: needs ₹{need:,.2f} margin, "
                f"available ₹{available:,.2f} (capital ₹{self.capital:,.2f}, "
                f"reserved ₹{self.reserved:,.2f})")

    # --- fills ---------------------------------------------------------------
    def record_entry(self, tag: str, symbol: str, qty: int, price: float,
                     reserve: float) -> None:
        """A confirmed entry fill: the position and its reserved margin."""
        from .instruments import contract_multiplier
        positions = self._state.setdefault("positions", {})
        pos = positions.get(symbol)
        if pos is None:
            positions[symbol] = {"qty": int(qty), "avg_price": float(price),
                                 "reserve": round(float(reserve), 2),
                                 "multiplier": contract_multiplier(symbol)}
        else:
            total_qty = int(pos["qty"]) + int(qty)
            pos["avg_price"] = round(
                (float(pos["avg_price"]) * int(pos["qty"])
                 + float(price) * int(qty)) / total_qty, 4)
            pos["qty"] = total_qty
            pos["reserve"] = round(float(pos["reserve"]) + float(reserve), 2)
        self._log_trade("ENTRY", tag, symbol, qty, price)
        self._seen(tag)
        self._save()

    def record_exit(self, tag: str, symbol: str, qty: int,
                    price: float) -> float:
        """A confirmed exit fill: release the reserve, realize the P&L.

        Returns the realized gross P&L folded into the balance. The P&L is
        ``(exit − entry) × qty × multiplier`` — for MCX one lot is 1,250 mmBtu
        (NATURALGAS), so a ₹1 move is ₹1,250 per lot, not ₹1."""
        positions = self._state.setdefault("positions", {})
        pos = positions.get(symbol)
        realized = 0.0
        if pos is not None:
            held = int(pos["qty"])
            closed = min(int(qty), abs(held))
            if closed > 0:
                sign = 1.0 if held > 0 else -1.0
                multiplier = float(pos.get("multiplier", 1.0))
                realized = round((float(price) - float(pos["avg_price"]))
                                 * closed * sign * multiplier, 2)
                release = round(float(pos["reserve"]) * closed / abs(held), 2)
                pos["reserve"] = round(float(pos["reserve"]) - release, 2)
                pos["qty"] = held - closed * int(sign)
                if pos["qty"] == 0:
                    del positions[symbol]
                self._state["balance"] = round(self.balance + realized, 2)
                self._log_trade("EXIT", tag, symbol, closed, price,
                                avg_price=float(pos["avg_price"]),
                                realized=realized)
        self._seen(tag)
        self._save()
        return realized

    def _seen(self, tag: str) -> None:
        tags = self._state.setdefault("seen_tags", [])
        if tag and tag not in tags:
            tags.append(tag)

    # --- drift detection -----------------------------------------------------
    def unseen_tags(self, todays_tags: list[str]) -> list[str]:
        """Traded tags the passbook has not applied (a crash between fill and
        persist, or an order placed outside the session) — the reconcile job
        heals these; the session only reports them."""
        seen = set(self._state.get("seen_tags", []))
        return [t for t in todays_tags if t and t not in seen]
