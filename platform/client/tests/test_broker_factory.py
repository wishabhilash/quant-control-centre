"""The Broker factory + session: enter / exit / margin.

Offline: the transport is injected, the symbol master is staged in a temp
dir. What is under test: the factory's loud failures, the unique
correlationId stamping (sent as Dhan's ``correlationId``), the enter/exit
split (exit makes NO margin call), and the margin passthrough.
"""
import gzip

import pytest

from quant_client import instruments
from quant_client.brokers import (Broker, BrokerError, DhanClient,
                                  OrderRequest, ORDER_TYPE_LIMIT,
                                  PRODUCT_MARGIN, SIDE_BUY, SIDE_SELL)

CONFIG = {
    "strategy_id": "STR-005",
    "allocation": {"capital": 200000.0},
    "brokers": {"dhan": {"client_id": "CID-1", "access_token": "tok-1"}},
}


class FakeTransport:
    def __init__(self):
        self.calls = []

    def __call__(self, method, url, headers, body):
        self.calls.append({"method": method, "url": url, "body": body})
        if url.endswith("/margincalculator"):
            payload = {"status": "success",
                       "data": {"totalMargin": 78500.0,
                                "spanMargin": 70000.0,
                                "exposureMargin": 8500.0,
                                "brokerage": 20.0}}
        else:
            payload = {"status": "success",
                       "data": {"orderId": f"O-{len(self.calls)}",
                                "orderStatus": "TRADED"}}
        class _R:
            status_code = 200
            def json(self):
                return payload
        return _R()


@pytest.fixture
def staged(tmp_path, monkeypatch):
    rc = tmp_path / "runtime_config.json"
    rc.write_text("{}")
    import csv, io
    out = io.StringIO()
    w = csv.writer(out)
    w.writerow(["symbol", "exchange", "segment", "kind", "underlying",
                "expiry", "strike", "option_type", "lot_size", "tick_size",
                "name", "fytoken", "dhan_security_id", "dhan_trading_symbol"])
    w.writerow(["NSE:RELIANCE26DECFUT", "NSE", "NSE_FO", "FUT", "RELIANCE",
                "2026-12-29", "", "XX", "500", "0.1", "RELIANCE FUT",
                "tok", "59097", "RELIANCE-Dec2026-FUT"])
    (tmp_path / "symbol_master.csv.gz").write_bytes(
        gzip.compress(out.getvalue().encode()))
    monkeypatch.setenv("QUANT_RUNTIME_CONFIG", str(rc))
    monkeypatch.delenv("QUANT_SYMBOL_MASTER", raising=False)
    instruments._cache.clear()


def _session(transport):
    b = Broker("dhan", CONFIG)
    b.client._transport = transport
    return b


def _req(side=SIDE_BUY, qty=1):
    return OrderRequest(symbol="NSE:RELIANCE26DECFUT", side=side,
                        quantity=qty, product=PRODUCT_MARGIN)


def test_unknown_broker_is_loud():
    with pytest.raises(BrokerError, match="unknown broker"):
        Broker("zerodha", CONFIG)


def test_unconnected_broker_is_loud():
    with pytest.raises(BrokerError, match="not connected"):
        Broker("dhan", {"brokers": {}})


def test_factory_returns_a_session(staged):
    b = Broker("dhan", CONFIG)
    assert b.name == "dhan"
    assert isinstance(b.client, DhanClient)


def test_enter_stamps_unique_tags_and_sends_correlation_id(staged):
    t = FakeTransport()
    b = _session(t)
    r1 = b.enter(_req())
    r2 = b.enter(_req())
    assert r1.tag_id.startswith("STR-005-")
    assert r1.tag_id != r2.tag_id
    # the gate's margin calls come first; the ORDER calls carry the tags
    orders = [c for c in t.calls
              if c["url"].endswith("/orders") and c["method"] == "POST"]
    assert orders[0]["body"]["correlationId"] == r1.tag_id
    assert orders[1]["body"]["correlationId"] == r2.tag_id


def test_exit_places_without_a_margin_call(staged):
    t = FakeTransport()
    b = _session(t)
    b.exit(_req(side=SIDE_SELL))
    assert len(t.calls) == 1                      # the order only
    assert not any("margincalculator" in c["url"] for c in t.calls)
    assert t.calls[0]["body"]["transactionType"] == SIDE_SELL


def test_margin_returns_the_brokers_own_verdict(staged):
    t = FakeTransport()
    b = _session(t)
    m = b.margin(_req())
    assert m["totalMargin"] == 78500.0
    call = t.calls[0]
    assert call["url"].endswith("/margincalculator")
    assert call["body"]["securityId"] == "59097"
    assert call["body"]["exchangeSegment"] == "NSE_FNO"


def test_margin_is_loud_for_a_broker_without_an_api(staged):
    from quant_client.brokers.base import BrokerClient

    class NoMarginClient(BrokerClient):
        name = "nomargin"
        def place_order(self, req): ...
        def modify_order_to_market(self, order_id, quantity): ...
        def cancel_order(self, order_id): ...
        def get_order(self, order_id): ...
        def available_balance(self): return 0.0
        def get_positions(self): return []

    from quant_client.brokers.session import BrokerSession
    b = BrokerSession(NoMarginClient(), CONFIG)
    with pytest.raises(BrokerError, match="no margin API"):
        b.margin(_req())


def test_limit_price_flows_into_the_margin_query(staged):
    t = FakeTransport()
    b = _session(t)
    b.margin(OrderRequest(symbol="NSE:RELIANCE26DECFUT", side=SIDE_BUY,
                          quantity=1, order_type=ORDER_TYPE_LIMIT,
                          price=13541.0, product=PRODUCT_MARGIN))
    assert t.calls[0]["body"]["price"] == 13541.0
