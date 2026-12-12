"""The paper broker client: a thin HTTP client to the platform's paper broker.

Offline: the transport is a fake that mimics the platform's paper broker
(fills at a fixed price, funds, margin). What is under test: the wire
mapping, the loud failures, and the DFA working over the HTTP client.
"""
import pytest

from quant_client.brokers import (Broker, BrokerError, OrderRequest,
                                  ORDER_TYPE_LIMIT, PRODUCT_CNC,
                                  PRODUCT_MARGIN, SIDE_BUY, SIDE_SELL)
from quant_client.brokers.paper import PaperClient

SYMBOL = "NSE:SBIN-EQ"
URL = "http://paper.test/api/v1/paper"


class FakePaper:
    """A scripted paper broker: fills at ``price``, tracks orders."""

    def __init__(self, price=812.5, cash=1_000_000.0):
        self.price = price
        self.cash = cash
        self.orders = {}
        self.seq = 0
        self.calls = []

    def __call__(self, method, url, headers, body):
        self.calls.append((method, url, body))
        assert headers["Authorization"].startswith("Bearer ")
        path = url.split("/api/v1/paper", 1)[1]

        class _R:
            status_code = 200

            def __init__(self, payload):
                self._payload = payload

            def json(self):
                return self._payload

        if method == "POST" and path == "/orders":
            self.seq += 1
            oid = f"PAPER-{self.seq:06d}"
            order = {"orderId": oid, "orderStatus": "TRADED",
                     "averageTradedPrice": self.price,
                     "filledQty": body["quantity"], **body}
            if body.get("order_type") == ORDER_TYPE_LIMIT:
                crosses = ((body["side"] == "BUY" and body["price"] >= self.price)
                           or (body["side"] == "SELL" and body["price"] <= self.price))
                if not crosses:
                    order.update({"orderStatus": "PENDING",
                                  "averageTradedPrice": 0.0, "filledQty": 0})
            self.orders[oid] = order
            return _R(order)
        if method == "GET" and path == "/orders":
            return _R({"orders": list(self.orders.values())})
        if method == "PUT" and path.startswith("/orders/"):
            oid = path.rsplit("/", 1)[-1]
            self.orders[oid].update({"orderStatus": "TRADED",
                                     "averageTradedPrice": self.price,
                                     "filledQty": body["quantity"]})
            return _R(self.orders[oid])
        if method == "DELETE" and path.startswith("/orders/"):
            oid = path.rsplit("/", 1)[-1]
            self.orders[oid]["orderStatus"] = "CANCELLED"
            return _R({"cancelled": True})
        if method == "GET" and path == "/funds":
            return _R({"cash": self.cash, "capital": 1_000_000.0})
        if method == "GET" and path == "/positions":
            return _R({"positions": []})
        if method == "POST" and path == "/margin":
            return _R({"totalMargin": self.price * body["quantity"]})
        return _R({"detail": "not found"})


def _client(transport):
    return PaperClient(URL, "tok", transport=transport)


def _req(side=SIDE_BUY, qty=1, order_type="MARKET", price=0.0,
         product=PRODUCT_CNC):
    return OrderRequest(symbol=SYMBOL, side=side, quantity=qty,
                        order_type=order_type, price=price, product=product)


def test_market_order_fills_at_the_platform_price():
    t = FakePaper()
    res = _client(t).place_order(_req())
    assert res.status == "TRADED"
    assert res.traded_price == 812.5
    assert res.filled_qty == 1


def test_limit_crossing_fills_and_resting_waits():
    t = FakePaper()
    c = _client(t)
    assert c.place_order(_req(order_type=ORDER_TYPE_LIMIT, price=820.0)).status == "TRADED"
    assert c.place_order(_req(order_type=ORDER_TYPE_LIMIT, price=800.0)).status == "PENDING"


def test_market_fallback_fills_the_remainder():
    t = FakePaper()
    c = _client(t)
    res = c.place_order(_req(order_type=ORDER_TYPE_LIMIT, price=800.0))
    filled = c.modify_order_to_market(res.order_id, 1)
    assert filled.status == "TRADED"


def test_cancel_and_reads():
    t = FakePaper()
    c = _client(t)
    res = c.place_order(_req(order_type=ORDER_TYPE_LIMIT, price=800.0))
    assert c.cancel_order(res.order_id) is True
    assert c.available_balance() == 1_000_000.0
    assert c.get_positions() == []
    assert c.margin_required(_req())["totalMargin"] == 812.5


def test_missing_connection_is_loud():
    with pytest.raises(BrokerError, match="paper broker connection missing"):
        PaperClient("", "")


def test_the_dfa_works_over_the_http_client(tmp_path):
    config = {"strategy_id": "STR-009",
              "allocation": {"capital": 200000.0,
                             "state_path": str(tmp_path / "dfa_state.json")},
              "brokers": {"paper": {"url": URL, "token": "tok"}}}
    b = Broker("paper", config)
    b.client._transport = FakePaper()
    res = b.enter(_req(), wait=True, timeout=5)
    assert res.status == "TRADED"
    assert b.available() == 200000.0 - 812.5
