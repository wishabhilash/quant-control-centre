"""The strategy-facing broker session: enter / exit / margin.

Strategies never construct a broker client directly — they ask the factory
for a session::

    b = Broker("dhan", config)
    order = b.enter(OrderRequest(symbol="NSE:RELIANCE26DECFUT", side=SIDE_BUY,
                                 quantity=1))
    ...
    b.exit(OrderRequest(symbol="NSE:RELIANCE26DECFUT", side=SIDE_SELL,
                        quantity=1))

The session owns the two things a strategy must never get wrong:

- **Attribution**: every order is stamped with a unique correlationId
  (``STR-005-20261210-0001``) — the key the allocator and the reconcile job
  join fills back to this strategy. The strategy never sees or supplies it.
- **Intent**: ``enter`` is an exposure-increasing order (the allocator gates
  it on margin); ``exit`` is a closing order (no margin gate — the reserve
  is already held; the allocator releases it on fill).

``margin()`` exposes the broker's own margin verdict for a prospective
order, so a strategy can size itself before calling ``enter``.
"""
from __future__ import annotations

import datetime as _dt
import threading
from typing import Any, Dict, Optional

from .base import (BrokerClient, BrokerError, OrderRequest, OrderResult,
                   SIDE_SELL)

__all__ = ["BrokerSession", "Broker"]


def _strategy_id(config: Optional[Dict[str, Any]]) -> str:
    """The strategy's id: the merged config's top level, else the runtime
    config file the runner wrote (the same lookup the tick feed uses)."""
    if config:
        sid = config.get("strategy_id")
        if sid:
            return str(sid)
    from ..feed import _strategy_id_from_env
    return _strategy_id_from_env() or "unknown-strategy"


def _ist_date() -> str:
    import zoneinfo
    return _dt.datetime.now(zoneinfo.ZoneInfo("Asia/Kolkata")).strftime("%Y%m%d")


class BrokerSession:
    """One broker connection, as the strategy sees it."""

    def __init__(self, client: BrokerClient,
                 config: Optional[Dict[str, Any]] = None):
        self.client = client
        self.name = client.name
        self._strategy_id = _strategy_id(config)
        self._seq = 0
        self._lock = threading.Lock()
        # The DFA is mandatory: every armed strategy carries an allocation
        # (the platform injects it; schedules do not arm without one). A
        # session without one must fail loudly, never trade ungated.
        allocation = (config or {}).get("allocation") or {}
        capital = allocation.get("capital")
        if capital is None:
            raise BrokerError(
                "no allocation in the runtime config — the platform injects "
                "config['allocation']; a strategy cannot trade without its "
                "virtual sub-account")
        from ..dfa import FundAllocator
        self.dfa = FundAllocator(float(capital), self._strategy_id,
                                 state_path=allocation.get("state_path"))
        self._fresh_checked = False

    # --- the strategy surface ------------------------------------------------
    def enter(self, req: OrderRequest, wait: bool = True, timeout: float = 30.0,
              fallback_to_market: bool = False,
              poll_interval: float = 1.0) -> OrderResult:
        """An exposure-increasing order: gated on the strategy's allocation
        (the broker's own margin verdict), then stamped and placed.

        With ``wait`` (the default) the session polls the order to a terminal
        state — the DFA books the ACTUAL fill (partial fills included), not
        just an instantly-traded order. ``fallback_to_market`` converts a
        still-pending order's remainder to MARKET once the timeout nears."""
        need = 0.0
        self._guard_passbook()
        margin = self.client.margin_required(req)
        need = float(margin.get("totalMargin", 0.0) or 0.0)
        self.dfa.gate(need, req.symbol)
        result = self._place(req)
        if wait:
            result = self._await_terminal(result, req, timeout, poll_interval,
                                          fallback_to_market)
        if result.filled_qty > 0:
            filled = int(result.filled_qty)
            # Shorts must be SIGNED into the passbook (qty < 0) — brokers
            # report fill quantities as positive regardless of side, and the
            # passbook's realized-P&L math keys off the stored position's
            # sign. Without this, every short is booked as a phantom long:
            # the panel shows inverted P&L and the exit realizes the wrong
            # sign into the balance. (First live short surfaced this Dec 30.)
            sign = -1 if req.side == SIDE_SELL else 1
            reserve = need * filled / max(int(req.quantity), 1)
            self.dfa.record_entry(result.tag_id, req.symbol, filled * sign,
                                  float(result.traded_price or 0.0), reserve)
        return result

    def exit(self, req: OrderRequest, wait: bool = True, timeout: float = 30.0,
             poll_interval: float = 1.0) -> OrderResult:
        """A closing order: no margin gate (the reserve is already held).
        On fill the reserve is released and the realized P&L folded in."""
        result = self._place(req)
        if wait:
            result = self._await_terminal(result, req, timeout, poll_interval,
                                          False)
        if result.filled_qty > 0:
            self.dfa.record_exit(result.tag_id, req.symbol,
                                 int(result.filled_qty),
                                 float(result.traded_price or 0.0))
        return result

    def margin(self, req: OrderRequest) -> Dict[str, Any]:
        """The broker's own margin verdict for this prospective order."""
        return self.client.margin_required(req)

    def available(self) -> float:
        """The strategy's remaining allocation."""
        return self.dfa.available()

    # --- passthrough reads ---------------------------------------------------
    def get_order(self, order_id: str):
        return self.client.get_order(order_id)

    def available_balance(self) -> float:
        return self.client.available_balance()

    def get_positions(self):
        return self.client.get_positions()

    # --- internals -----------------------------------------------------------
    #: Broker statuses that end an order's life.
    TERMINAL = {"TRADED", "REJECTED", "CANCELLED", "EXPIRED"}

    def _await_terminal(self, result: OrderResult, req: OrderRequest,
                        timeout: float, poll_interval: float,
                        fallback_to_market: bool) -> OrderResult:
        """Poll the order to a terminal state (bounded), optionally converting
        a resting remainder to MARKET once. Returns the normalized result."""
        import time
        if result.status in self.TERMINAL or not result.order_id:
            return result
        deadline = time.monotonic() + max(float(timeout), 0.0)
        interval = max(float(poll_interval), 0.1)
        fell_back = False
        while time.monotonic() < deadline:
            time.sleep(interval)
            # mild backoff: 1s, 1s, 2s, 2s, 3s, 3s… (a resting limit must not
            # burn a call every second for the whole timeout)
            interval = min(interval + (0.0 if interval < 2 else 1.0), 3.0)
            order = self.client.get_order(result.order_id)
            if order is None:
                continue
            status = str(order.get("orderStatus", result.status))
            if status in self.TERMINAL:
                return OrderResult(
                    order_id=result.order_id, status=status,
                    traded_price=BrokerClient.fill_price_of(order),
                    filled_qty=BrokerClient.filled_qty_of(order),
                    tag_id=result.tag_id, raw=order)
            if fallback_to_market and not fell_back:
                # the timeout is near and the order is still working: convert
                # the REMAINDER to MARKET (the standard fallback path)
                remaining = int(req.quantity) - BrokerClient.filled_qty_of(order)
                if remaining > 0:
                    fell_back = True
                    try:
                        self.client.modify_order_to_market(result.order_id,
                                                           remaining)
                    except Exception:  # noqa: BLE001 — surfaced by the poll
                        pass
        # timed out: report the last known state honestly (never a fake fill)
        order = self.client.get_order(result.order_id) or {}
        return OrderResult(
            order_id=result.order_id,
            status=str(order.get("orderStatus", result.status)),
            traded_price=BrokerClient.fill_price_of(order),
            filled_qty=BrokerClient.filled_qty_of(order),
            tag_id=result.tag_id, raw=order or result.raw)

    def _guard_passbook(self) -> None:
        """Never trade on a passbook that may have forgotten fills.

        - The reconcile job's flag: refuse until an operator resolves it.
        - A FRESH passbook (created this process): if the broker shows
          attributed TRADED orders today, the passbook lost state — refuse.
          If the broker cannot be read, refuse too (fail closed)."""
        if self.dfa.needs_reconcile:
            raise BrokerError(
                "DFA passbook needs reconciliation "
                f"({self.dfa._state.get('needs_reconcile_reason', 'flagged')}) "
                "— resolve it before trading")
        if not self.dfa.fresh or self._fresh_checked:
            return
        self._fresh_checked = True
        lister = getattr(self.client, "list_orders", None)
        if not callable(lister):
            return
        try:
            orders = lister() or []
        except Exception as exc:  # noqa: BLE001 — fail closed on a fresh book
            raise BrokerError(
                "cannot verify a fresh DFA passbook against the broker "
                f"({type(exc).__name__}) — refusing to trade") from exc
        prefix = f"{self._strategy_id}-"
        lost = [o for o in orders
                if str(o.get("correlationId", "")).startswith(prefix)
                and o.get("orderStatus") == "TRADED"]
        if lost:
            raise BrokerError(
                f"DFA passbook is fresh but the broker shows {len(lost)} "
                "attributed fill(s) today — the passbook lost state; run the "
                "reconcile job before trading")

    def _next_tag(self) -> str:
        with self._lock:
            self._seq += 1
            return f"{self._strategy_id}-{_ist_date()}-{self._seq:04d}"

    def _place(self, req: OrderRequest) -> OrderResult:
        tag = req.tag or self._next_tag()
        stamped = OrderRequest(
            symbol=req.symbol, side=req.side, quantity=req.quantity,
            order_type=req.order_type, price=req.price,
            product=req.product, validity=req.validity, tag=tag)
        result = self.client.place_order(stamped)
        result.tag_id = tag
        return result


def Broker(name: str, config: Optional[Dict[str, Any]] = None) -> BrokerSession:
    """The one entry point: ``Broker("dhan", config)`` → a session.

    Loud on both failure modes — an unknown broker and a broker the account
    has not connected — because a strategy must never trade on a guess."""
    from . import BROKERS

    if name not in BROKERS:
        raise BrokerError(
            f"unknown broker {name!r} — available: {sorted(BROKERS)}")
    section = ((config or {}).get("brokers") or {}).get(name)
    if not section:
        raise BrokerError(
            f"{name} is not connected for this account — connect it in the "
            f"Brokers tab (config['brokers']['{name}'] is missing)")
    client = BROKERS[name].from_config(section, config)
    return BrokerSession(client, config)
