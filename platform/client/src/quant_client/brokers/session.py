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

from .base import BrokerClient, BrokerError, OrderRequest, OrderResult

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

    # --- the strategy surface ------------------------------------------------
    def enter(self, req: OrderRequest) -> OrderResult:
        """An exposure-increasing order. The allocator gates it on margin;
        the session stamps its attribution tag."""
        return self._place(req)

    def exit(self, req: OrderRequest) -> OrderResult:
        """A closing order: no margin gate (the reserve is already held).
        The allocator releases the reserve and folds the P&L on fill."""
        return self._place(req)

    def margin(self, req: OrderRequest) -> Dict[str, Any]:
        """The broker's own margin verdict for this prospective order."""
        return self.client.margin_required(req)

    # --- passthrough reads ---------------------------------------------------
    def get_order(self, order_id: str):
        return self.client.get_order(order_id)

    def available_balance(self) -> float:
        return self.client.available_balance()

    def get_positions(self):
        return self.client.get_positions()

    # --- internals -----------------------------------------------------------
    def _next_tag(self) -> str:
        with self._lock:
            self._seq += 1
            return f"{self._strategy_id}-{_ist_date()}-{self._seq:04d}"

    def _place(self, req: OrderRequest) -> OrderResult:
        tag = req.tag or self._next_tag()
        stamped = OrderRequest(
            symbol=req.symbol, side=req.side, quantity=req.quantity,
            instrument_id=req.instrument_id,
            exchange_segment=req.exchange_segment,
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
    client = BROKERS[name].from_config(section)
    return BrokerSession(client, config)
