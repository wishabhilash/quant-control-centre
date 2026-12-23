"""The paper broker: a real broker with simulated money.

The platform keeps the books (``paper/{user_id}.json`` in S3): cash,
positions, the order book and the tradebook — the same records a live broker
exposes. Fills are priced from the platform's own tick snapshot (the feed
worker's last tick), charges are computed at fill time, and every order is
attributed by the correlationId the strategy session stamped.

Why a platform-side broker instead of a client-side simulation: the DFA's
reconcile, the Funds tab and the attribution all read broker records. Paper
being a real broker means ONE code path for both venues — only the record
source differs (Dhan's API vs this service).
"""
from __future__ import annotations

import datetime as _dt
from typing import Any, Dict, List, Optional

from app.core.config import Settings, get_settings
from app.core.logging import get_logger
from app.storage.paper_store import PaperStore

log = get_logger("services.paper_broker")

#: Margin fraction by product: cash products reserve the full notional,
#: leveraged products a fraction (paper has no SPAN).
MARGIN_PCT = {"CNC": 1.0, "INTRADAY": 0.2, "MARGIN": 0.2}

#: The staged quant master, parsed once per process (symbol → row). The margin
#: probe needs the Dhan security id; re-reading S3 on every entry would be
#: wasteful, and the ids do not change between master refreshes.
_MASTER_CACHE: Optional[Dict[str, Dict[str, str]]] = None

#: MCX contract multipliers (units per lot). Neither broker's symbol master
#: carries this — Fyers' "Minimum lot size" and Dhan's ``SEM_LOT_UNITS`` /
#: ``LOT_SIZE`` are all 1 for MCX, because Dhan's order quantity *is* the lot.
#: The multiplier is exchange-side, so the paper broker needs this map to price
#: MCX notional, cash flow and charges correctly. It is UNITS PER PRICE UNIT,
#: not the contract size in grams: MCX quotes gold per 10 g, so GOLDM (100 g)
#: is 10 and GOLD (1 kg) is 100. Keyed by the underlying (longest prefix wins,
#: so ``GOLDM`` beats ``GOLD``). Unknown MCX symbols fall back to 1.0 with a
#: warning — never silently misprice.
MCX_MULTIPLIERS = {
    "NATURALGAS": 1250,   # mmBtu
    "NATGASMINI": 250,    # mmBtu
    "CRUDEOIL": 100,      # barrels
    "CRUDEOILM": 10,      # barrels
    "GOLD": 100,          # 1 kg, quoted per 10 g
    "GOLDM": 10,          # 100 g, quoted per 10 g
    "GOLDGUINEA": 8,      # grams
    "GOLDPETAL": 1,       # gram
    "SILVER": 30,         # kg
    "SILVERM": 5,         # kg
    "SILVERMIC": 1,       # kg
    "COPPER": 2500,       # kg
    "ZINC": 5000,         # kg
    "ALUMINIUM": 5000,    # kg
    "LEAD": 5000,         # kg
    "NICKEL": 1500,       # kg
    "COTTON": 4250,       # kg (25 bales × 170 kg)
    "MENTHAOIL": 360,     # kg
    "CARDAMOM": 100,      # kg
    "CPO": 10000,         # kg (10 MT)
}


def contract_multiplier(symbol: str) -> float:
    """Units per lot for a platform symbol (1.0 for everything but MCX).

    The brokers' masters carry the *order* lot size (1 for MCX), not the
    exchange contract multiplier, so this is the one place the paper broker
    learns it. Loud on an unknown MCX underlying rather than guessing 1.0.
    """
    if not symbol.upper().startswith("MCX:"):
        return 1.0
    body = symbol.split(":", 1)[1].upper()
    for underlying in sorted(MCX_MULTIPLIERS, key=len, reverse=True):
        if body.startswith(underlying):
            return float(MCX_MULTIPLIERS[underlying])
    log.warning("no MCX contract multiplier for %s — pricing at 1.0 "
                "(add it to MCX_MULTIPLIERS)", symbol)
    return 1.0


class PaperBrokerError(Exception):
    """A paper-broker refusal (unknown order, no price, bad request)."""


def _now_iso() -> str:
    return _dt.datetime.now(_dt.timezone.utc).replace(
        microsecond=0).isoformat().replace("+00:00", "Z")


def leg_charges(side: str, price: float, qty: int,
                multiplier: float = 1.0) -> float:
    """Zerodha-style per-leg charges (the backtest's model)."""
    turnover = price * qty * multiplier
    brokerage = min(20.0, turnover * 0.0003)
    stt = turnover * 0.0002 if side == "SELL" else 0.0
    exch = turnover * 0.0000173
    sebi = turnover * 0.000001
    stamp = turnover * 0.00002 if side == "BUY" else 0.0
    gst = (brokerage + exch + sebi) * 0.18
    return round(brokerage + stt + exch + sebi + stamp + gst, 2)


class PaperBrokerService:
    def __init__(self, settings: Optional[Settings] = None,
                 store: Optional[PaperStore] = None,
                 tick_service=None):
        self.settings = settings or get_settings()
        self.store = store or PaperStore(settings=self.settings)
        self.tick_service = tick_service  # TickService (last-tick snapshot)

    # --- pricing -------------------------------------------------------------
    def _snapshot_price(self, user_id: str, symbol: str) -> Optional[float]:
        feed = None
        if self.tick_service is not None:
            feed = self.tick_service._feed(user_id, "fyers")
        tick = (feed.snapshot_ticks() if feed is not None else {}).get(symbol) or {}
        ltp = tick.get("ltp")
        if ltp is None:
            return None
        price = float(ltp)
        # A subscribed-but-not-yet-traded symbol carries ltp 0. That is the
        # ABSENCE of a price, not a price: filling at 0 books a position with
        # a zero average and a nonsense mark-to-market.
        return price if price > 0 else None

    def _price(self, user_id: str, symbol: str,
               wait_seconds: Optional[float] = None) -> float:
        """The live LTP for a fill.

        The paper broker is self-sufficient: if the symbol is not already
        subscribed, it CLAIMS it under the ``paper`` consumer and waits
        (bounded) for the first tick — the same claim registry the strategies
        and the dashboard use. Loud when the feed is off or no tick arrives."""
        import time

        wait_seconds = (self.settings.paper_price_wait_seconds
                        if wait_seconds is None else wait_seconds)
        ltp = self._snapshot_price(user_id, symbol)
        if ltp is not None:
            return ltp
        if self.tick_service is None:
            raise PaperBrokerError(
                f"no live price for {symbol} — the tick service is unavailable")
        try:
            self.tick_service.subscribe(user_id, "fyers", [symbol],
                                        consumer="paper")
        except Exception as exc:  # noqa: BLE001 — surfaced below
            raise PaperBrokerError(
                f"cannot subscribe {symbol} for pricing: {exc}") from exc
        deadline = time.monotonic() + wait_seconds
        while time.monotonic() < deadline:
            ltp = self._snapshot_price(user_id, symbol)
            if ltp is not None:
                return ltp
            time.sleep(0.25)
        raise PaperBrokerError(
            f"no live price for {symbol} within {wait_seconds:.0f}s — is the "
            "tick feed enabled and the market open?")

    # --- the trade surface ---------------------------------------------------
    def place_order(self, user_id: str, strategy_id: str,
                    req: Dict[str, Any]) -> Dict[str, Any]:
        symbol = str(req.get("symbol", "")).strip()
        side = str(req.get("side", "")).upper()
        qty = int(req.get("quantity") or 0)
        order_type = str(req.get("order_type", "MARKET")).upper()
        price = float(req.get("price") or 0.0)
        product = str(req.get("product", "MARGIN")).upper()
        tag = str(req.get("tag", ""))
        if not symbol or side not in ("BUY", "SELL") or qty <= 0:
            raise PaperBrokerError("invalid order (symbol/side/quantity)")

        account = self.store.get(user_id, strategy_id)
        order_id = f"PAPER-{len(account['orders']) + 1:06d}-{_now_iso()[-6:]}"
        ltp = self._price(user_id, symbol)

        if order_type == "LIMIT":
            crosses = ((side == "BUY" and price >= ltp)
                       or (side == "SELL" and price <= ltp))
            if not crosses:
                order = {"orderId": order_id, "tag": tag, "symbol": symbol,
                         "side": side, "quantity": qty, "orderType": order_type,
                         "price": price, "product": product,
                         "orderStatus": "PENDING", "filledQty": 0,
                         "averageTradedPrice": 0.0, "createdAt": _now_iso()}
                account["orders"].append(order)
                self.store.put(user_id, strategy_id, account)
                return order

        return self._fill(user_id, strategy_id, account, order_id, tag,
                          symbol, side, qty, product, ltp)

    def modify_to_market(self, user_id: str, strategy_id: str,
                         order_id: str, quantity: int) -> Dict[str, Any]:
        account = self.store.get(user_id, strategy_id)
        order = self._find(account, order_id)
        if order is None:
            raise PaperBrokerError(f"unknown order {order_id}")
        ltp = self._price(user_id, order["symbol"])
        return self._fill(user_id, strategy_id, account, order_id,
                          order.get("tag", ""), order["symbol"], order["side"],
                          int(quantity), order.get("product", "MARGIN"), ltp)

    def cancel_order(self, user_id: str, strategy_id: str,
                     order_id: str) -> bool:
        account = self.store.get(user_id, strategy_id)
        order = self._find(account, order_id)
        if order is None:
            return False
        order["orderStatus"] = "CANCELLED"
        self.store.put(user_id, strategy_id, account)
        return True

    # --- reads ---------------------------------------------------------------
    def orders(self, user_id: str, strategy_id: str) -> List[Dict[str, Any]]:
        return list(self.store.get(user_id, strategy_id).get("orders", []))

    def trades(self, user_id: str, strategy_id: str) -> List[Dict[str, Any]]:
        return list(self.store.get(user_id, strategy_id).get("trades", []))

    def positions(self, user_id: str, strategy_id: str) -> List[Dict[str, Any]]:
        account = self.store.get(user_id, strategy_id)
        return [{"tradingSymbol": symbol, "netQty": pos["qty"],
                 "avgPrice": pos["avg_price"]}
                for symbol, pos in (account.get("positions") or {}).items()
                if pos.get("qty")]

    def funds(self, user_id: str, strategy_id: str) -> Dict[str, Any]:
        account = self.store.get(user_id, strategy_id)
        return {"cash": float(account.get("cash", 0.0)),
                "capital": float(self.settings.paper_capital)}

    def margin_required(self, user_id: str, strategy_id: str,
                        req: Dict[str, Any]) -> Dict[str, Any]:
        symbol = str(req.get("symbol", "")).strip()
        qty = int(req.get("quantity") or 0)
        product = str(req.get("product", "MARGIN")).upper()
        multiplier = contract_multiplier(symbol)

        # Paper must emulate live: ask the connected live broker for its own
        # margin. Only when there is no live connection (or the call fails) do
        # we fall back to the flat estimate.
        live = self._live_margin(user_id, symbol, qty,
                                 str(req.get("side") or "BUY").upper(), product)
        if live is not None:
            price = float(req.get("price") or 0.0)
            notional = price * qty * multiplier if price > 0 else 0.0
            return {"totalMargin": round(live, 2),
                    "notional": round(notional, 2),
                    "marginPct": round(live / notional, 6) if notional else 0.0,
                    "multiplier": multiplier, "source": "live"}

        price = float(req.get("price") or 0.0) or self._price(user_id, symbol)
        notional = price * qty * multiplier
        pct = MARGIN_PCT.get(product, 0.2)
        return {"totalMargin": round(notional * pct, 2),
                "notional": round(notional, 2), "marginPct": pct,
                "multiplier": multiplier, "source": "estimate"}

    # --- live margin ---------------------------------------------------------
    def _live_margin(self, user_id: str, symbol: str, qty: int, side: str,
                     product: str) -> Optional[float]:
        """The live broker's own margin for this order, or None.

        Uses the connected Dhan account's ``/margincalculator`` — the same
        verdict the live order would be gated on. Returns None (never raises)
        when paper has no live connection, the symbol is not in the master, or
        Dhan refuses; the caller then falls back to ``MARGIN_PCT``.
        """
        if not getattr(self.settings, "paper_use_live_margin", True):
            return None
        try:
            from app.services.broker_service import BrokerService
            creds = BrokerService(self.settings).runtime_credentials(
                user_id).get("dhan") or {}
            token = creds.get("access_token")
            if not token:
                return None
            row = self._symbol_row(symbol)
            if not row or not row.get("dhan_security_id"):
                return None
            body = {
                "securityId": str(row["dhan_security_id"]),
                "exchangeSegment": self._dhan_segment(row),
                "transactionType": side,
                "quantity": int(qty),
                "productType": product,
                "price": 0.0,
                "triggerPrice": 0.0,
            }
            import requests
            payload = self._post_with_retry(
                "https://api.dhan.co/v2/margincalculator",
                {"access-token": token, "Content-Type": "application/json"},
                body)
            if payload.get("status") != "success":
                log.warning("Dhan margin refused for %s: %s", symbol, payload)
                return None
            margin = float((payload.get("data") or {}).get("totalMargin") or 0.0)
            return margin if margin > 0 else None
        except Exception as exc:  # noqa: BLE001 — never break paper on a margin probe
            log.warning("live margin unavailable for %s: %s", symbol, exc)
            return None

    @staticmethod
    def _post_with_retry(url: str, headers: Dict[str, str], body: dict,
                         attempts: int = 3, base_delay: float = 0.5) -> dict:
        """POST with bounded exponential backoff on 5xx / timeouts.

        A 4xx is returned as-is (the caller reads the error payload); only
        transient failures are retried.
        """
        import time

        import requests
        last: Optional[Exception] = None
        for i in range(max(1, attempts)):
            try:
                resp = requests.post(url, headers=headers, json=body, timeout=10)
                if resp.status_code >= 500:
                    raise RuntimeError(f"HTTP {resp.status_code}")
                return resp.json()
            except Exception as exc:  # noqa: BLE001
                last = exc
                if i + 1 < attempts:
                    time.sleep(base_delay * (2 ** i))
        raise last  # type: ignore[misc]

    def _symbol_row(self, symbol: str) -> Optional[Dict[str, str]]:
        """The staged quant-master row for ``symbol`` (cached per process)."""
        global _MASTER_CACHE
        if _MASTER_CACHE is None:
            _MASTER_CACHE = self._load_master()
        row = _MASTER_CACHE.get(symbol)
        if row is None:
            # A new contract may have been listed since the cache was built.
            _MASTER_CACHE = self._load_master()
            row = _MASTER_CACHE.get(symbol)
        return row

    def _load_master(self) -> Dict[str, Dict[str, str]]:
        try:
            import csv
            import gzip
            import io
            from app.services.symbol_master_service import SymbolMasterService
            body = SymbolMasterService(self.settings).get_body("quant")
            if not body:
                return {}
            text = gzip.decompress(body).decode("utf-8")
            return {row["symbol"]: row
                    for row in csv.DictReader(io.StringIO(text))
                    if row.get("symbol")}
        except Exception as exc:  # noqa: BLE001
            log.warning("symbol master unavailable for live margin: %s", exc)
            return {}

    @staticmethod
    def _dhan_segment(row: Dict[str, str]) -> str:
        """Dhan's exchange segment: MCX is always ``MCX_COMM``."""
        exchange = str(row.get("exchange", "")).upper()
        kind = str(row.get("kind", "")).upper()
        if exchange == "MCX":
            return "MCX_COMM"
        suffix = {"EQ": "EQ", "FUT": "FNO", "OPT": "FNO"}.get(kind, "EQ")
        return f"{exchange}_{suffix}"

    # --- internals -----------------------------------------------------------
    @staticmethod
    def _find(account: Dict[str, Any], order_id: str) -> Optional[dict]:
        for order in account.get("orders", []):
            if order.get("orderId") == order_id:
                return order
        return None

    def _fill(self, user_id: str, strategy_id: str, account: Dict[str, Any],
              order_id: str, tag: str, symbol: str, side: str, qty: int,
              product: str, price: float) -> Dict[str, Any]:
        if price <= 0:
            raise PaperBrokerError(
                f"refusing to fill {symbol} at {price} — no valid price")
        multiplier = contract_multiplier(symbol)
        charges = leg_charges(side, price, qty, multiplier)
        positions = account.setdefault("positions", {})
        pos = positions.get(symbol) or {"qty": 0, "avg_price": 0.0}
        signed = qty if side == "BUY" else -qty
        # Cash moves by the CONTRACT value, not price × lots: for MCX one lot
        # is 1,250 mmBtu (NATURALGAS), so a ₹1 move is ₹1,250 per lot.
        value = price * qty * multiplier

        if side == "BUY":
            account["cash"] = round(account["cash"] - value - charges, 2)
        else:
            account["cash"] = round(account["cash"] + value - charges, 2)

        old_qty = int(pos["qty"])
        new_qty = old_qty + signed
        if new_qty == 0:
            positions.pop(symbol, None)
            # The position is gone — stop paying for its ticks (the paper
            # consumer's claim only; strategies/dashboard keep theirs).
            if self.tick_service is not None:
                try:
                    self.tick_service.unsubscribe(user_id, "fyers", [symbol],
                                                  consumer="paper")
                except Exception:  # noqa: BLE001 — cleanup is best-effort
                    pass
        else:
            # avg_price is the weighted ENTRY price of the open side:
            # opening/adding re-weights it, a partial close leaves it alone,
            # and a flip through zero starts a new average at this fill.
            if old_qty == 0 or (old_qty > 0) == (signed > 0):
                pos["avg_price"] = round(
                    (pos["avg_price"] * abs(old_qty) + price * abs(signed))
                    / abs(new_qty), 4)
            elif (old_qty > 0) != (new_qty > 0):
                pos["avg_price"] = round(price, 4)
            pos["qty"] = new_qty
            positions[symbol] = pos

        order = self._find(account, order_id)
        if order is None:
            order = {"orderId": order_id, "tag": tag, "symbol": symbol,
                     "side": side, "quantity": qty, "orderType": "MARKET",
                     "price": price, "product": product,
                     "createdAt": _now_iso()}
            account["orders"].append(order)
        order.update({"orderStatus": "TRADED", "filledQty": qty,
                      "averageTradedPrice": price, "updatedAt": _now_iso()})

        account["trades"].append({
            "tradeId": f"T-{len(account['trades']) + 1:06d}",
            "orderId": order_id, "tag": tag, "symbol": symbol, "side": side,
            "quantity": qty, "price": price, "charges": charges,
            "ts": _now_iso(),
        })
        self.store.put(user_id, strategy_id, account)
        return order
