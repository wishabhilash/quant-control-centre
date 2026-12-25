"""Symbol translation: the staged master is the ONLY source of broker ids.

Offline: the master is a small gz file staged next to a fake runtime config;
the env points the lib at it. What is under test: lazy loading, loud errors
(unknown symbol / missing master), and Dhan order translation (symbol →
securityId + exchange segment) with and without caller-supplied ids.
"""
import datetime as _dt
import gzip
import zoneinfo as _tz

import pytest

from quant_client import instruments
from quant_client.brokers import (BrokerError, DhanClient, OrderRequest,
                                  ORDER_TYPE_MARKET, PRODUCT_MARGIN, SIDE_BUY)

# A future-dated expiry so the rollover filter (today + 4 days) never skips
# the fixture as the calendar moves past a hardcoded date.
_FUT_EXPIRY = (_dt.datetime.now(_tz.ZoneInfo("Asia/Kolkata")).date()
               + _dt.timedelta(days=30)).isoformat()

MASTER_ROWS = [
    ["symbol", "exchange", "segment", "kind", "underlying", "expiry",
     "strike", "option_type", "lot_size", "tick_size", "name", "fytoken",
     "dhan_security_id", "dhan_trading_symbol"],
    ["NSE:RELIANCE26DECFUT", "NSE", "NSE_FO", "FUT", "RELIANCE",
     _FUT_EXPIRY, "", "XX", "500", "0.1", "RELIANCE FUT",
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


def test_symbol_outside_the_master_never_trades(staged):
    client = DhanClient("CID", "tok",
                        transport=lambda *a, **k: pytest.fail("must not call"))
    with pytest.raises((BrokerError, instruments.InstrumentsError)):
        client.place_order(OrderRequest(
            symbol="NSE:UNKNOWN-EQ", side=SIDE_BUY, quantity=1,
            product=PRODUCT_MARGIN))


def test_futures_contract_picks_the_nearest_beyond_rollover(staged):
    """Rollover-aware: the nearest expiry BEYOND the rollover window wins."""
    import datetime as dt
    import gzip, csv, io
    from quant_client import instruments as ins

    today = ins._ist_today()
    near = (today + dt.timedelta(days=2)).isoformat()    # inside rollover
    mid = (today + dt.timedelta(days=20)).isoformat()    # the pick
    far = (today + dt.timedelta(days=50)).isoformat()
    out = io.StringIO()
    w = csv.writer(out)
    w.writerow(["symbol", "exchange", "segment", "kind", "underlying",
                "expiry", "strike", "option_type", "lot_size", "tick_size",
                "name", "fytoken", "dhan_security_id", "dhan_trading_symbol",
                "dhan_instrument"])
    for sym, exp, sec in (("NSE:X26NEARFUT", near, "1"),
                          ("NSE:X26MIDFUT", mid, "2"),
                          ("NSE:X26FARFUT", far, "3")):
        w.writerow([sym, "NSE", "NSE_FO", "FUT", "X", exp, "", "XX", "10",
                    "0.1", "x", "t", sec, "X-FUT", "FUTSTK"])
    import os
    rc = os.environ["QUANT_RUNTIME_CONFIG"]
    import pathlib
    (pathlib.Path(rc).parent / "symbol_master.csv.gz").write_bytes(
        gzip.compress(out.getvalue().encode()))
    ins._cache.clear()

    contract = ins.futures_contract("X")
    assert contract["fyers_symbol"] == "NSE:X26MIDFUT"
    assert contract["dhan_security_id"] == "2"
    assert contract["lot_size"] == 10


def test_futures_contract_unknown_underlying_is_loud(staged):
    from quant_client import instruments as ins
    with pytest.raises(ins.InstrumentsError, match="no active futures"):
        ins.futures_contract("NOPE")


def test_futures_contracts_skips_missing_names(staged):
    from quant_client import instruments as ins
    resolved = ins.futures_contracts(["RELIANCE", "NOPE"])
    assert [c["underlying"] for c in resolved] == ["RELIANCE"]


def test_contract_multiplier_is_one_outside_mcx():
    from quant_client import instruments as ins
    assert ins.contract_multiplier("NSE:RELIANCE26DECFUT") == 1.0
    assert ins.contract_multiplier("NSE:SBIN-EQ") == 1.0


def test_contract_multiplier_maps_mcx_underlyings():
    from quant_client import instruments as ins
    assert ins.contract_multiplier("MCX:NATURALGAS26DECFUT") == 1250
    assert ins.contract_multiplier("MCX:NATGASMINI26DECFUT") == 250
    # longest prefix wins: GOLDM (10) must not match GOLD (100)
    assert ins.contract_multiplier("MCX:GOLDM26DECFUT") == 10
    assert ins.contract_multiplier("MCX:GOLD26DECFUT") == 100
    assert ins.contract_multiplier("MCX:CRUDEOILM26DECFUT") == 10
    # unknown MCX underlying is loud but safe
    assert ins.contract_multiplier("MCX:UNKNOWN26DECFUT") == 1.0
