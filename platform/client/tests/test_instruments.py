"""Symbol translation: the staged master is the ONLY source of broker ids.

Offline: the master is a small gz file staged next to a fake runtime config;
the env points the lib at it. What is under test: lazy loading, loud errors
(unknown symbol / missing master), and Dhan order translation (symbol →
securityId + exchange segment) with and without caller-supplied ids.
"""
import gzip

import pytest

from quant_client import instruments
from quant_client.brokers import (BrokerError, DhanClient, OrderRequest,
                                  ORDER_TYPE_MARKET, PRODUCT_MARGIN, SIDE_BUY)

MASTER_ROWS = [
    ["symbol", "exchange", "segment", "kind", "underlying", "expiry",
     "strike", "option_type", "lot_size", "tick_size", "name", "fytoken",
     "dhan_security_id", "dhan_trading_symbol"],
    ["NSE:RELIANCE26DECFUT", "NSE", "NSE_FO", "FUT", "RELIANCE",
     "2026-12-29", "", "XX", "500", "0.1", "RELIANCE 29 Dec 26 FUT",
     "tok-1", "59097", "RELIANCE-Dec2026-FUT"],
    ["NSE:RELIANCE-EQ", "NSE", "NSE_CM", "EQ", "RELIANCE", "", "", "XX",
     "1", "0.05", "RELIANCE INDUSTRIES LTD", "tok-2", "2885",
     "RELIANCE"],
]


@pytest.fixture
def staged(tmp_path, monkeypatch):
    rc = tmp_path / "runtime_config.json"
    rc.write_text("{}")
    master = tmp_path / "symbol_master.csv.gz"
    import io
    out = io.StringIO()
    import csv
    w = csv.writer(out)
    w.writerows(MASTER_ROWS)
    master.write_bytes(gzip.compress(out.getvalue().encode()))
    monkeypatch.setenv("QUANT_RUNTIME_CONFIG", str(rc))
    monkeypatch.delenv("QUANT_SYMBOL_MASTER", raising=False)
    # the lib caches per path — a fresh tmp_path per test is a fresh cache
    instruments._cache.clear()
    return rc


def test_security_id_translates_from_the_staged_master(staged):
    assert instruments.security_id("NSE:RELIANCE26DECFUT") == "59097"
    assert instruments.lookup("NSE:RELIANCE-EQ")["lot_size"] == "1"


def test_unknown_symbol_is_loud(staged):
    with pytest.raises(instruments.InstrumentsError, match="unknown symbol"):
        instruments.security_id("NSE:DOESNOTEXIST-EQ")


def test_missing_master_is_loud(tmp_path, monkeypatch):
    monkeypatch.setenv("QUANT_RUNTIME_CONFIG", str(tmp_path / "rc.json"))
    (tmp_path / "rc.json").write_text("{}")
    instruments._cache.clear()
    with pytest.raises(instruments.InstrumentsError, match="not staged"):
        instruments.load()


def test_dhan_order_translates_symbol_to_security_id(staged):
    calls = []

    def transport(method, url, headers, body):
        calls.append(body)
        class _R:
            status_code = 200
            def json(self):
                return {"status": "success", "data": {"orderId": "O-1",
                                                      "orderStatus": "TRADED"}}
        return _R()

    client = DhanClient("CID", "tok", transport=transport)
    # NO instrument_id, NO exchange_segment — the master supplies both
    client.place_order(OrderRequest(
        symbol="NSE:RELIANCE26DECFUT", side=SIDE_BUY, quantity=1,
        order_type=ORDER_TYPE_MARKET, product=PRODUCT_MARGIN))
    assert calls[0]["securityId"] == "59097"
    assert calls[0]["exchangeSegment"] == "NSE_FNO"


def test_caller_supplied_ids_still_win(staged):
    calls = []

    def transport(method, url, headers, body):
        calls.append(body)
        class _R:
            status_code = 200
            def json(self):
                return {"status": "success", "data": {"orderId": "O-1"}}
        return _R()

    client = DhanClient("CID", "tok", transport=transport)
    client.place_order(OrderRequest(
        symbol="NSE:RELIANCE26DECFUT", instrument_id="99999",
        exchange_segment="NSE_FNO", side=SIDE_BUY, quantity=1,
        product=PRODUCT_MARGIN))
    assert calls[0]["securityId"] == "99999"


def test_symbol_outside_the_master_never_trades(staged):
    client = DhanClient("CID", "tok",
                        transport=lambda *a, **k: pytest.fail("must not call"))
    with pytest.raises((BrokerError, instruments.InstrumentsError)):
        client.place_order(OrderRequest(
            symbol="NSE:UNKNOWN-EQ", side=SIDE_BUY, quantity=1,
            product=PRODUCT_MARGIN))
