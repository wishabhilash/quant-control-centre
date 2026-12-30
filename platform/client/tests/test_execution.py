"""Order execution policy: wait-to-terminal + market fallback, offline.

The client is scripted: placement status, then a sequence of order-book
snapshots. Sleeps are no-ops, so the tests are instant.
"""
import pytest

from quant_client.brokers import OrderRequest, PRODUCT_MARGIN, SIDE_BUY, SIDE_SELL
from quant_client.brokers.base import OrderResult
from quant_client.brokers.session import BrokerSession

SYMBOL = "NSE:RELIANCE26DECFUT"


class ScriptedClient:
    name = "fake"

    def __init__(self, place_status="PENDING", snapshots=None):
        self.place_status = place_status
        self.snapshots = list(snapshots or [])
        self.modified = []
        self.orders = []

    def place_order(self, req):
        self.orders.append(req)
        return OrderResult(order_id="O-1", status=self.place_status,
                           traded_price=0.0, filled_qty=0)

    def get_order(self, order_id):
        return self.snapshots.pop(0) if self.snapshots else None

    def modify_order_to_market(self, order_id, quantity):
        self.modified.append((order_id, quantity))
        return OrderResult(order_id=order_id, status="PENDING")

    def margin_required(self, req):
        return {"totalMargin": 78500.0}

    def available_balance(self): return 0.0
    def get_positions(self): return []
    def cancel_order(self, order_id): return True


def _session(tmp_path, client):
    config = {"strategy_id": "STR-005",
              "allocation": {"capital": 200000.0,
                             "state_path": str(tmp_path / "dfa_state.json")}}
    return BrokerSession(client, config)


def _req(side=SIDE_BUY, qty=1):
    return OrderRequest(symbol=SYMBOL, side=side, quantity=qty,
                        product=PRODUCT_MARGIN)


@pytest.fixture(autouse=True)
def no_sleep(monkeypatch):
    monkeypatch.setattr("time.sleep", lambda s: None)


def test_wait_polls_to_terminal_and_books_the_fill(tmp_path):
    client = ScriptedClient("PENDING", [
        {"orderStatus": "PENDING"},
        {"orderStatus": "TRADED", "averageTradedPrice": 24180.0,
         "filledQty": 1},
    ])
    b = _session(tmp_path, client)
    res = b.enter(_req(), timeout=5)
    assert res.status == "TRADED"
    assert res.traded_price == 24180.0
    assert b.available() == 200000.0 - 78500.0   # the DFA booked it


def test_market_fallback_converts_the_remainder(tmp_path):
    client = ScriptedClient("PENDING", [
        {"orderStatus": "PENDING"},
        {"orderStatus": "PENDING"},
        {"orderStatus": "TRADED", "averageTradedPrice": 24180.0,
         "filledQty": 1},
    ])
    b = _session(tmp_path, client)
    res = b.enter(_req(), timeout=5, fallback_to_market=True)
    assert res.status == "TRADED"
    assert client.modified == [("O-1", 1)]       # remainder → MARKET


def test_timeout_reports_the_real_state_never_a_fake_fill(tmp_path):
    client = ScriptedClient("PENDING", [
        {"orderStatus": "PENDING"}] * 50)
    b = _session(tmp_path, client)
    res = b.enter(_req(), timeout=0.05)
    assert res.status == "PENDING"
    assert res.filled_qty == 0
    assert b.available() == 200000.0             # nothing booked


def test_wait_false_returns_immediately(tmp_path):
    client = ScriptedClient("PENDING", [])
    b = _session(tmp_path, client)
    res = b.enter(_req(), wait=False)
    assert res.status == "PENDING"
    assert client.snapshots == []                # never polled


def test_partial_fill_books_only_the_filled_quantity(tmp_path):
    client = ScriptedClient("PENDING", [
        {"orderStatus": "TRADED", "averageTradedPrice": 24180.0,
         "filledQty": 1},
    ])
    b = _session(tmp_path, client)
    b.enter(_req(qty=2), timeout=5)
    # 1 of 2 filled → half the margin reserved
    assert b.available() == 200000.0 - 39250.0


def test_exit_waits_and_releases(tmp_path):
    client = ScriptedClient("PENDING", [
        {"orderStatus": "TRADED", "averageTradedPrice": 24180.0,
         "filledQty": 1},
    ])
    b = _session(tmp_path, client)
    b.enter(_req(), timeout=5)                   # books the entry
    client.snapshots = [{"orderStatus": "TRADED",
                         "averageTradedPrice": 24300.0, "filledQty": 1}]
    res = b.exit(_req(side=SIDE_SELL), timeout=5)
    assert res.status == "TRADED"
    assert b.available() == 200000.0 + 120.0     # released + P&L


class TestShortEntriesAreSigned:
    """Dec 30 regression: a DFA short was booked as a phantom LONG (+qty) —
    the panel showed inverted P&L and the exit would have realized the wrong
    sign into the balance. enter() must sign the fill by order side."""

    def _script(self, entry_price, cover_price):
        return ScriptedClient(snapshots=[
            {"orderStatus": "TRADED", "averageTradedPrice": entry_price,
             "filledQty": 1425},
            {"orderStatus": "TRADED", "averageTradedPrice": cover_price,
             "filledQty": 1425},
        ])

    def test_short_entry_books_negative_qty(self, tmp_path):
        client = self._script(400.85, 398.00)
        b = _session(tmp_path, client)
        b.enter(_req(side=SIDE_SELL, qty=1425))
        pos = b.dfa.positions()[SYMBOL]
        assert pos["qty"] == -1425
        assert pos["avg_price"] == 400.85

    def test_profitable_short_cover_realizes_positive(self, tmp_path):
        client = self._script(400.85, 398.00)
        b = _session(tmp_path, client)
        b.enter(_req(side=SIDE_SELL, qty=1425))
        b.exit(_req(side=SIDE_BUY, qty=1425))
        assert SYMBOL not in b.dfa.positions()          # flat
        ledger = [t for t in b.dfa._state.get("trades", [])
                  if t["kind"] == "EXIT"]
        assert ledger[-1]["realized"] == pytest.approx(
            (400.85 - 398.00) * 1425)                   # +4,061.25, not negative
        assert b.dfa.balance > 200000.0                 # folded INTO the balance
