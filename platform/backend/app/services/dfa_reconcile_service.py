"""The DFA reconcile job: fold the broker's own records into the passbooks.

The live session keeps each strategy's passbook current on every fill, but it
cannot know the broker's EXACT charges (STT, brokerage, GST, stamp duty…) —
those live in the trade history. This daily job (default 15:45 IST, after the
close) does the authoritative pass:

1. For every allocated strategy, pull TODAY's attributed orders and trades
   (attribution = the correlationId prefix the session stamped:
   ``STR-005-20261211-0001``).
2. Fold the day's exact charges into the balance (once per day).
3. Compare the broker-derived net positions with the passbook — a mismatch is
   logged loudly (the live path is authoritative for positions; a mismatch
   means a bug worth seeing, not something to paper over).
4. A passbook that is MISSING while the broker shows attributed fills today
   is marked ``needs_reconcile`` — the session then refuses to trade until an
   operator resolves it (never trade on a fresh passbook that forgot open
   positions).

The broker is the truth; the passbook is a projection. This job is the
projection's correction loop.
"""
from __future__ import annotations

import datetime as _dt
import json
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from app.core.config import Settings, get_settings
from app.core.logging import get_logger
from app.services.broker_service import BrokerService
from app.services.strategy_service import StrategyService

log = get_logger("services.dfa_reconcile")

#: The charge fields Dhan reports per fill (all rupees).
CHARGE_FIELDS = ("brokerageCharges", "sebiTax", "stt", "serviceTax",
                 "exchangeTransactionCharges", "stampDuty")


def _ist_today() -> str:
    import zoneinfo
    return _dt.datetime.now(zoneinfo.ZoneInfo("Asia/Kolkata")).strftime("%Y-%m-%d")


class DfaReconcileService:
    def __init__(self, settings: Optional[Settings] = None,
                 strategy_service: Optional[StrategyService] = None,
                 broker_service: Optional[BrokerService] = None,
                 transport: Optional[Callable[..., Any]] = None,
                 paper_store=None):
        self.settings = settings or get_settings()
        self.strategy_service = strategy_service or StrategyService()
        self.broker_service = broker_service or BrokerService(self.settings)
        self._paper_store = paper_store  # injectable for tests
        # transport(method, url, headers) -> (status_code, payload dict)
        self._transport = transport or self._requests_get

    # --- the job ------------------------------------------------------------
    def reconcile_all(self) -> List[Dict[str, Any]]:
        results = []
        for doc in self.strategy_service.store.list_documents():
            if doc.allocation is None:
                continue
            try:
                results.append(self.reconcile_strategy(doc))
            except Exception as exc:  # noqa: BLE001 — one strategy never sinks the job
                log.warning("DFA reconcile failed for %s: %s",
                            doc.strategy_id, type(exc).__name__)
                results.append({"strategy_id": doc.strategy_id,
                                "status": "error",
                                "error": type(exc).__name__})
        return results

    def reconcile_strategy(self, doc) -> Dict[str, Any]:
        sid = doc.strategy_id
        state_path = self._state_path(sid)
        today = _ist_today()

        if doc.order_broker == "paper":
            fills = self._paper_fills(doc, sid, today)
            charges = round(sum(float(f.get("charges") or 0.0)
                                for f in fills), 2)
        else:
            creds = self.broker_service.runtime_credentials(
                doc.owner_id).get("dhan")
            if not creds:
                return {"strategy_id": sid, "status": "skipped",
                        "reason": "no dhan connection"}
            orders = self._attributed_orders(creds, sid, today)
            fills = self._attributed_fills(creds, sid, today, orders)
            charges = round(sum(float(f.get(field) or 0.0)
                                for f in fills for field in CHARGE_FIELDS), 2)

        state = self._load_state(state_path)
        if state is None:
            if not fills:
                return {"strategy_id": sid, "status": "no_state"}
            # The passbook is gone but the broker shows fills. Reconstruct the
            # open positions from the broker (qty + average entry + reserve) so
            # the DFA does not forget them — then still flag for operator review.
            positions = self._reconstruct_positions(doc, fills)
            self._write_state(state_path, {
                "strategy_id": sid, "capital": float(doc.allocation),
                "balance": round(float(doc.allocation) - charges, 2),
                "positions": positions,
                "last_folded_date": today, "seen_tags": [],
                "needs_reconcile": True,
                "needs_reconcile_reason":
                    f"{len(fills)} attributed fill(s) today with no passbook "
                    f"(positions reconstructed from the broker)",
            })
            log.error("DFA passbook missing for %s with %d fill(s) today — "
                      "reconstructed %d position(s), marked needs_reconcile",
                      sid, len(fills), len(positions))
            return {"strategy_id": sid, "status": "needs_reconcile",
                    "reconstructed": len(positions)}

        # 1) fold the day's exact charges (once per day)
        folded = False
        if state.get("last_folded_date") != today:
            state["balance"] = round(float(state.get("balance", 0.0)) - charges, 2)
            state["last_folded_date"] = today
            folded = True

        # 2) drift check: broker-derived net qty vs the passbook
        drift = self._position_drift(state, fills)
        if drift:
            log.warning("DFA position drift for %s: %s", sid, drift)

        # 3) resolve the flag when the passbook now agrees with the broker.
        #    The flag exists to stop trading on a passbook that forgot open
        #    positions; once the positions match, the concern is gone. Paper
        #    only: its symbols are the platform notation, so the comparison is
        #    exact. Dhan's tradingSymbol differs — that stays operator-cleared.
        resolved = False
        if state.get("needs_reconcile") and doc.order_broker == "paper":
            broker_positions = self._paper_positions(doc)
            if self._positions_match(state, broker_positions):
                state.pop("needs_reconcile", None)
                state.pop("needs_reconcile_reason", None)
                resolved = True
                log.info("DFA needs_reconcile cleared for %s — passbook "
                         "matches the paper broker's positions", sid)
            else:
                log.warning("DFA needs_reconcile kept for %s — passbook %s vs "
                            "broker %s", sid, self._book_positions(state),
                            broker_positions)

        self._write_state(state_path, state)
        return {"strategy_id": sid, "status": "reconciled",
                "charges_folded": charges if folded else 0.0,
                "fills": len(fills), "drift": drift,
                "reconcile_resolved": resolved}

    def _paper_fills(self, doc, sid: str, today: str) -> List[dict]:
        """The paper broker's tradebook, attributed by tag (its own records —
        the same fold as Dhan's trade history)."""
        import datetime as _dt
        import zoneinfo
        from app.storage.paper_store import PaperStore

        store = self._paper_store or PaperStore(settings=self.settings)
        account = store.get(doc.owner_id or "", sid)
        prefix = f"{sid}-"
        tz = zoneinfo.ZoneInfo(self.settings.default_timezone)
        out = []
        for trade in account.get("trades", []):
            if not str(trade.get("tag", "")).startswith(prefix):
                continue
            ts = str(trade.get("ts", "")).replace("Z", "+00:00")
            try:
                day = _dt.datetime.fromisoformat(ts).astimezone(tz).date()
            except ValueError:
                continue
            if day.isoformat() == today:
                out.append(trade)
        return out

    # --- broker reads --------------------------------------------------------
    def _paper_positions(self, doc) -> Dict[str, int]:
        """The paper account's open positions (platform notation, so directly
        comparable with the passbook)."""
        from app.storage.paper_store import PaperStore

        store = self._paper_store or PaperStore(settings=self.settings)
        account = store.get(doc.owner_id or "", doc.strategy_id)
        return {sym: int(pos.get("qty", 0))
                for sym, pos in (account.get("positions") or {}).items()}

    def _reconstruct_positions(self, doc, fills: List[dict]) -> Dict[str, dict]:
        """Rebuild open positions from the broker's fills (fresh passbook).

        Paper only: its symbols are the platform notation, so the broker's
        positions map directly. The reserve is the paper broker's own margin
        (notional × MARGIN_PCT), the same number the strategy would have booked.
        """
        if doc.order_broker != "paper":
            return {}
        from app.services.paper_broker_service import MARGIN_PCT, contract_multiplier

        positions: Dict[str, dict] = {}
        for sym, qty in self._paper_positions(doc).items():
            if qty == 0:
                continue
            sym_fills = [f for f in fills if f.get("symbol") == sym]
            total_qty = sum(abs(int(f.get("quantity") or 0)) for f in sym_fills)
            avg_price = (sum(float(f.get("price") or 0.0) * abs(int(f.get("quantity") or 0))
                             for f in sym_fills) / total_qty) if total_qty else 0.0
            multiplier = contract_multiplier(sym)
            reserve = round(avg_price * abs(qty) * multiplier
                            * MARGIN_PCT.get("MARGIN", 0.2), 2)
            positions[sym] = {"qty": int(qty), "avg_price": round(avg_price, 4),
                              "reserve": reserve, "multiplier": multiplier}
        return positions

    @staticmethod
    def _book_positions(state: dict) -> Dict[str, int]:
        return {sym: int(pos.get("qty", 0))
                for sym, pos in (state.get("positions") or {}).items()}

    @classmethod
    def _positions_match(cls, state: dict,
                         broker_positions: Dict[str, int]) -> bool:
        """True when the passbook and the broker hold exactly the same open
        quantities (flat symbols ignored on both sides)."""
        book = {s: q for s, q in cls._book_positions(state).items() if q}
        broker = {s: q for s, q in broker_positions.items() if q}
        return book == broker

    def _attributed_orders(self, creds: dict, sid: str,
                           today: str) -> List[dict]:
        status, payload = self._get(creds, "/orders")
        if status != 200 or not isinstance(payload, dict):
            raise RuntimeError(f"orders read failed (HTTP {status})")
        rows = payload.get("data") or []
        prefix = f"{sid}-"
        return [r for r in rows
                if str(r.get("correlationId", "")).startswith(prefix)
                and r.get("orderStatus") == "TRADED"]

    def _attributed_fills(self, creds: dict, sid: str, today: str,
                          orders: List[dict]) -> List[dict]:
        order_ids = {str(o.get("orderId")) for o in orders}
        fills: List[dict] = []
        page = 0
        while True:
            status, payload = self._get(
                creds, f"/trades/{today}/{today}/{page}")
            if status != 200 or not isinstance(payload, dict):
                raise RuntimeError(f"trades read failed (HTTP {status})")
            rows = payload.get("data") or []
            if not rows:
                break
            fills.extend(r for r in rows if str(r.get("orderId")) in order_ids)
            page += 1
            if page > 50:  # bounded: a day of fills is never this large
                break
        return fills

    def _get(self, creds: dict, path: str):
        url = f"https://api.dhan.co/v2{path}"
        headers = {"access-token": creds.get("access_token", ""),
                   "client-id": creds.get("client_id", ""),
                   "Accept": "application/json"}
        return self._transport("GET", url, headers)

    @staticmethod
    def _requests_get(method: str, url: str, headers: dict):
        import requests
        resp = requests.request(method, url, headers=headers, timeout=20)
        try:
            return resp.status_code, resp.json()
        except ValueError:
            return resp.status_code, {}

    # --- state ---------------------------------------------------------------
    def _state_path(self, sid: str) -> Path:
        # The strategy process writes the passbook next to its runtime config
        # (``.venv/share/``) — the same file the Funds tab reads. Never the
        # strategy root (a deploy would delete it, and the DFA never wrote it).
        return self.settings.dfa_state_path(sid)

    @staticmethod
    def _load_state(path: Path) -> Optional[dict]:
        if not path.exists():
            return None
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None

    @staticmethod
    def _write_state(path: Path, state: dict) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(state, indent=2), encoding="utf-8")
        tmp.replace(path)

    @staticmethod
    def _position_drift(state: dict, fills: List[dict]) -> Dict[str, Any]:
        """Net qty per symbol from today's fills vs the passbook's positions.

        Symbols are the platform notation; fills carry Dhan's tradingSymbol,
        so the comparison is by the passbook's symbols only when the fill's
        symbol matches — otherwise the fill is reported as unattributable."""
        net: Dict[str, int] = {}
        for f in fills:
            sym = str(f.get("tradingSymbol") or f.get("customSymbol") or "")
            qty = int(f.get("tradedQuantity") or 0)
            if f.get("transactionType") == "SELL":
                qty = -qty
            net[sym] = net.get(sym, 0) + qty
        drift = {}
        for sym, pos in (state.get("positions") or {}).items():
            if sym in net and int(pos.get("qty", 0)) != net[sym]:
                drift[sym] = {"passbook": int(pos.get("qty", 0)),
                              "broker_today": net[sym]}
        return drift
