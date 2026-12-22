"""The DFA: a strategy's virtual sub-account, offline.

The passbook is a temp-dir file; the broker is a fake client whose margin
verdict and fills are scripted. What is under test: the gate (refuse when the
margin does not fit), the entry/exit bookkeeping (reserve, release, realized
P&L), persistence across processes, and the no-allocation passthrough.
"""
import gzip
import json

import pytest

from quant_client import instruments
from quant_client.brokers import (Broker, BrokerError, OrderRequest,
                                  PRODUCT_MARGIN, SIDE_BUY, SIDE_SELL)
from quant_client.dfa import AllocationExceeded, FundAllocator

SYMBOL = "NSE:RELIANCE26DECFUT"


class FakeBroker:
    """A scripted BrokerClient: margin verdict + fills, no network."""

    name = "fake"

    def __init__(self, margin=78500.0, fill_price=24180.0, status="TRADED"):
        self.margin = margin
        self.fill_price = fill_price
        self.status = status
        self.orders = []

    def place_order(self, req):
        from quant_client.brokers.base import OrderResult
        self.orders.append(req)
        return OrderResult(order_id=f"O-{len(self.orders)}", status=self.status,
                           traded_price=self.fill_price if self.status == "TRADED" else 0.0,
                           filled_qty=req.quantity if self.status == "TRADED" else 0)

    def margin_required(self, req):
        return {"totalMargin": self.margin}

    def get_order(self, order_id): return None
    def available_balance(self): return 1_000_000.0
    def get_positions(self): return []
    def modify_order_to_market(self, order_id, quantity): ...
    def cancel_order(self, order_id): return True


def _session(tmp_path, capital=200000.0, **broker_kw):
    from quant_client.brokers.session import BrokerSession
    config = {"strategy_id": "STR-005",
              "allocation": {"capital": capital,
                             "state_path": str(tmp_path / "dfa_state.json")}}
    return BrokerSession(FakeBroker(**broker_kw), config)


def _req(side=SIDE_BUY, qty=1):
    return OrderRequest(symbol=SYMBOL, side=side, quantity=qty,
                        product=PRODUCT_MARGIN)


def test_enter_within_allocation_is_recorded(tmp_path):
    b = _session(tmp_path)
    res = b.enter(_req())
    assert res.status == "TRADED"
    assert b.available() == 200000.0 - 78500.0
    state = json.loads((tmp_path / "dfa_state.json").read_text())
    assert state["positions"][SYMBOL]["qty"] == 1
    assert state["positions"][SYMBOL]["reserve"] == 78500.0
    assert res.tag_id in state["seen_tags"]


def test_enter_beyond_allocation_is_refused_loudly(tmp_path):
    b = _session(tmp_path, capital=50000.0)   # margin 78500 > 50000
    with pytest.raises(AllocationExceeded, match="allocation exceeded"):
        b.enter(_req())
    assert b.client.orders == []              # nothing reached the broker


def test_second_entry_gated_by_the_first_reserve(tmp_path):
    b = _session(tmp_path, capital=150000.0)  # room for exactly one 78.5k
    b.enter(_req())
    with pytest.raises(AllocationExceeded):
        b.enter(_req())


def test_exit_releases_the_reserve_and_realizes_pnl(tmp_path):
    b = _session(tmp_path, capital=200000.0)
    b.enter(_req())
    b.client.fill_price = 24300.0             # +120 per unit
    res = b.exit(_req(side=SIDE_SELL))
    assert res.status == "TRADED"
    assert b.available() == 200000.0 + 120.0  # reserve released, P&L folded
    state = json.loads((tmp_path / "dfa_state.json").read_text())
    assert SYMBOL not in state["positions"]


def test_the_trade_ledger_records_entries_and_exits(tmp_path):
    """The platform's Positions → Closed tab reads this ledger."""
    b = _session(tmp_path, capital=200000.0)
    b.enter(_req())
    b.client.fill_price = 24300.0
    b.exit(_req(side=SIDE_SELL))
    state = json.loads((tmp_path / "dfa_state.json").read_text())
    trades = state["trades"]
    assert [t["kind"] for t in trades] == ["ENTRY", "EXIT"]
    entry, exit_ = trades
    assert entry["symbol"] == SYMBOL and entry["qty"] == 1
    assert entry["price"] == 24180.0
    assert exit_["avg_price"] == 24180.0
    assert exit_["price"] == 24300.0
    assert exit_["realized"] == 120.0
    assert exit_["ts"].endswith("Z")


def test_mcx_pnl_applies_the_contract_multiplier(tmp_path):
    """One lot of NATURALGAS is 1,250 mmBtu: a ₹1 move is ₹1,250 per lot."""
    from quant_client.brokers.session import BrokerSession
    config = {"strategy_id": "STR-010",
              "allocation": {"capital": 500000.0,
                             "state_path": str(tmp_path / "dfa_state.json")}}
    b = BrokerSession(FakeBroker(margin=90000.0, fill_price=358.0), config)
    mcx = OrderRequest(symbol="MCX:NATURALGAS26DECFUT", side=SIDE_BUY,
                       quantity=1, product=PRODUCT_MARGIN)
    b.enter(mcx)
    b.client.fill_price = 359.0               # +1 per mmBtu
    b.exit(OrderRequest(symbol="MCX:NATURALGAS26DECFUT", side=SIDE_SELL,
                        quantity=1, product=PRODUCT_MARGIN))
    # +1 × 1 lot × 1,250 mmBtu = +1,250
    assert b.available() == 500000.0 + 1250.0


def test_partial_exit_releases_proportionally(tmp_path):
    b = _session(tmp_path, capital=400000.0)
    b.enter(_req(qty=2))                      # reserve 78500 for 2 units
    b.client.fill_price = 24180.0             # flat
    b.exit(_req(side=SIDE_SELL, qty=1))
    state = json.loads((tmp_path / "dfa_state.json").read_text())
    assert state["positions"][SYMBOL]["qty"] == 1
    assert state["positions"][SYMBOL]["reserve"] == 39250.0


def test_state_persists_across_processes(tmp_path):
    b1 = _session(tmp_path)
    b1.enter(_req())
    # a NEW session (another slot, another process) reads the same passbook
    b2 = _session(tmp_path)
    assert b2.available() == 200000.0 - 78500.0


def test_corrupt_state_refuses_to_trade(tmp_path):
    (tmp_path / "dfa_state.json").write_text("{not json")
    with pytest.raises(BrokerError, match="unreadable"):
        _session(tmp_path)


def test_unseen_tags_reports_drift(tmp_path):
    b = _session(tmp_path)
    b.enter(_req())
    tag = b.client.orders and b.dfa._state["seen_tags"][0]
    assert b.dfa.unseen_tags([tag, "STR-005-20261211-9999"]) == \
        ["STR-005-20261211-9999"]


def test_equity_snapshots_are_recorded(tmp_path):
    """The Funds tab's chart reads the passbook's equity series: one point
    per write (every fill), bounded."""
    b = _session(tmp_path)
    b.enter(_req())
    b.client.fill_price = 24300.0
    b.exit(_req(side=SIDE_SELL))
    state = json.loads((tmp_path / "dfa_state.json").read_text())
    equity = state["equity"]
    assert len(equity) >= 2
    assert equity[-1]["balance"] == 200000.0 + 120.0
    assert all("available" in p and "reserved" in p for p in equity)
