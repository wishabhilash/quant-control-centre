"""Market-data clients: history + quotes, one per broker, offline."""
import gzip
import pytest

from quant_client import Data, DataError, instruments
from quant_client.data import DhanDataClient, FyersDataClient


class FakeTransport:
    def __init__(self, payload):
        self.payload = payload
        self.calls = []

    def __call__(self, url, headers, params_or_body):
        self.calls.append((url, params_or_body))
        return self.payload


CONFIG = {"brokers": {"fyers": {"client_id": "C", "access_token": "T"},
                      "dhan": {"client_id": "C", "access_token": "T"}}}


def test_unknown_data_broker_is_loud():
    with pytest.raises(DataError, match="unknown data broker"):
        Data("zerodha", CONFIG)


def test_unconnected_data_broker_is_loud():
    with pytest.raises(DataError, match="not connected"):
        Data("fyers", {"brokers": {}})


def test_fyers_history_normalizes_candles():
    t = FakeTransport({"s": "ok", "candles": [[1, 10, 11, 9, 10.5, 100]]})
    client = FyersDataClient("C", "T", transport=t)
    assert client.history("NSE:SBIN-EQ", "5", "2026-12-01", "2026-12-11") == \
        [[1, 10, 11, 9, 10.5, 100]]
    url, params = t.calls[0]
    assert url.endswith("/data/history")
    assert params["symbol"] == "NSE:SBIN-EQ" and params["resolution"] == "5"


def test_fyers_history_error_is_loud():
    client = FyersDataClient("C", "T",
                             transport=FakeTransport({"s": "error",
                                                      "message": "auth"}))
    with pytest.raises(DataError, match="Fyers history failed"):
        client.history("NSE:SBIN-EQ", "5", "2026-12-01", "2026-12-11")


def test_fyers_history_no_data_is_empty():
    """Fyers answers s="no_data" for a valid range with no candles — not an
    error (e.g. a range before a newly listed contract's first day)."""
    client = FyersDataClient("C", "T",
                             transport=FakeTransport({"s": "no_data",
                                                      "message": ""}))
    assert client.history("NSE:LTM27JANFUT", "5", "2025-09-27",
                          "2025-12-26") == []


def test_history_stops_when_a_chunk_is_empty():
    """A newly listed contract has no data before its listing date; the
    backwards pagination stops at the first empty chunk instead of failing."""
    calls = []

    class Listed(FyersDataClient):
        def _history_once(self, symbol, resolution, range_from, range_to):
            calls.append((range_from, range_to))
            if range_to < "2026-03-01":
                return []
            import datetime as dt
            ts = int(dt.datetime.fromisoformat(range_to).timestamp())
            return [[ts, 1, 1, 1, 1, 1]]

    client = Listed("C", "T", transport=FakeTransport({}))
    candles = client.history("NSE:LTM27JANFUT", "5", "2025-06-13",
                             "2026-12-25")
    assert len(candles) > 0
    # the empty chunk is the last request — older ranges are never asked
    assert calls[-1][1] < "2026-03-01"


def test_history_invalid_input_before_listing_stops_after_data():
    """Fyers answers "Invalid input" for a range before a contract's listing;
    once newer candles exist, that ends the walk instead of failing."""
    class Listed(FyersDataClient):
        def _history_once(self, symbol, resolution, range_from, range_to):
            if range_to < "2026-03-01":
                raise DataError("Fyers history failed for X: Invalid input")
            import datetime as dt
            ts = int(dt.datetime.fromisoformat(range_to).timestamp())
            return [[ts, 1, 1, 1, 1, 1]]

    client = Listed("C", "T", transport=FakeTransport({}))
    candles = client.history("NSE:LTM27JANFUT", "5", "2025-06-13",
                             "2026-12-25")
    assert len(candles) > 0


def test_history_invalid_input_on_the_newest_chunk_is_loud():
    class Bad(FyersDataClient):
        def _history_once(self, symbol, resolution, range_from, range_to):
            raise DataError("Fyers history failed for X: Invalid input")

    client = Bad("C", "T", transport=FakeTransport({}))
    with pytest.raises(DataError, match="Invalid input"):
        client.history("NSE:NOTREAL", "5", "2026-12-01", "2026-12-11")


def test_fyers_quote_returns_ltp():
    t = FakeTransport({"s": "ok", "d": [{"n": "NSE:SBIN-EQ",
                                         "v": {"lp": 812.5}}]})
    client = FyersDataClient("C", "T", transport=t)
    q = client.quote("NSE:SBIN-EQ")
    assert q["ltp"] == 812.5


def test_fyers_quote_inner_error_is_loud():
    # Expired/unknown symbols come back HTTP 200 with an inner error and no
    # lp — must raise instead of silently returning ltp 0.
    t = FakeTransport({"s": "ok", "d": [{
        "n": "MCX:SILVERM26DECFUT",
        "v": {"n": "MCX:SILVERM26DECFUT",
              "errmsg": "Please provide a valid symbol",
              "code": -300, "s": "error"},
        "s": "ok"}]})
    client = FyersDataClient("C", "T", transport=t)
    with pytest.raises(DataError, match="valid symbol"):
        client.quote("MCX:SILVERM26DECFUT")


def test_dhan_history_translates_via_the_master(tmp_path, monkeypatch):
    import csv, io
    rc = tmp_path / "runtime_config.json"
    rc.write_text("{}")
    out = io.StringIO()
    w = csv.writer(out)
    w.writerow(["symbol", "exchange", "segment", "kind", "underlying",
                "expiry", "strike", "option_type", "lot_size", "tick_size",
                "name", "fytoken", "dhan_security_id", "dhan_trading_symbol",
                "dhan_instrument"])
    w.writerow(["NSE:RELIANCE26DECFUT", "NSE", "NSE_FO", "FUT", "RELIANCE",
                "2026-12-29", "", "XX", "500", "0.1", "x", "t", "59097",
                "RELIANCE-Dec2026-FUT", "FUTSTK"])
    (tmp_path / "symbol_master.csv.gz").write_bytes(
        gzip.compress(out.getvalue().encode()))
    monkeypatch.setenv("QUANT_RUNTIME_CONFIG", str(rc))
    instruments._cache.clear()

    t = FakeTransport({"status": "success", "data": {
        "timestamp": [1], "open": [10], "high": [11], "low": [9],
        "close": [10.5], "volume": [100]}})
    client = DhanDataClient("C", "T", transport=t)
    candles = client.history("NSE:RELIANCE26DECFUT", "5", "2026-12-01", "2026-12-11")
    assert candles == [[1, 10, 11, 9, 10.5, 100]]
    url, body = t.calls[0]
    assert url.endswith("/charts/intraday")
    assert body["securityId"] == "59097"
    assert body["exchangeSegment"] == "NSE_FNO"
    assert body["instrument"] == "FUTSTK"


def test_dhan_quote_returns_ltp(tmp_path, monkeypatch):
    import csv, io
    rc = tmp_path / "runtime_config.json"
    rc.write_text("{}")
    out = io.StringIO()
    w = csv.writer(out)
    w.writerow(["symbol", "exchange", "segment", "kind", "underlying",
                "expiry", "strike", "option_type", "lot_size", "tick_size",
                "name", "fytoken", "dhan_security_id", "dhan_trading_symbol",
                "dhan_instrument"])
    w.writerow(["NSE:SBIN-EQ", "NSE", "NSE_CM", "EQ", "SBIN", "", "", "XX",
                "1", "0.05", "x", "t", "2885", "SBIN", "EQUITY"])
    (tmp_path / "symbol_master.csv.gz").write_bytes(
        gzip.compress(out.getvalue().encode()))
    monkeypatch.setenv("QUANT_RUNTIME_CONFIG", str(rc))
    instruments._cache.clear()

    t = FakeTransport({"status": "success",
                       "data": {"NSE_EQ": {"2885": {"last_price": 812.5}}}})
    client = DhanDataClient("C", "T", transport=t)
    assert client.quote("NSE:SBIN-EQ")["ltp"] == 812.5


def test_history_paginates_long_ranges():
    """A range longer than the broker's per-request cap is fetched in chunks,
    concatenated, deduped and sorted — one call for the strategy."""
    calls = []

    class Chunked(FyersDataClient):
        def _history_once(self, symbol, resolution, range_from, range_to):
            calls.append((range_from, range_to))
            # each chunk returns one candle at its own end date
            import datetime as dt
            ts = int(dt.datetime.fromisoformat(range_to).timestamp())
            return [[ts, 1, 1, 1, 1, 1]]

    client = Chunked("C", "T", transport=FakeTransport({}))
    candles = client.history("NSE:SBIN-EQ", "5", "2026-01-01", "2026-12-11")
    assert len(calls) > 1                     # 90-day chunks for 5m data
    assert len(candles) == len(calls)         # one candle per chunk, deduped
    assert [c[0] for c in candles] == sorted(c[0] for c in candles)


# --- per-strategy request interval -------------------------------------------
def test_default_rate_interval_is_300ms():
    client = Data("fyers", CONFIG)
    assert client.rate_interval == pytest.approx(0.3)


def test_rate_interval_comes_from_the_strategy_config():
    cfg = dict(CONFIG, data={"rate_limit_interval": 0.6})
    assert Data("fyers", cfg).rate_interval == pytest.approx(0.6)
    assert Data("dhan", cfg).rate_interval == pytest.approx(0.6)


def test_rate_interval_is_independent_per_client():
    slow = Data("fyers", dict(CONFIG, data={"rate_limit_interval": 0.5}))
    fast = Data("dhan", CONFIG)
    assert slow.rate_interval == pytest.approx(0.5)
    assert fast.rate_interval == pytest.approx(0.3)


def test_history_throttles_between_chunks(monkeypatch):
    """Two chunks → one throttle before each request (2 waits)."""
    from quant_client import data as data_mod
    waits = []
    monkeypatch.setattr(data_mod, "_throttle", lambda interval: waits.append(interval))
    t = FakeTransport({"s": "ok", "candles": [[1, 10, 11, 9, 10.5, 100]]})
    client = FyersDataClient("C", "T", transport=t, rate_interval=0.4)
    # a 200-day range at 90-day chunks = 3 requests
    client.history("NSE:SBIN-EQ", "5", "2026-01-01", "2026-07-20")
    assert len(waits) == len(t.calls) == 3
    assert all(w == pytest.approx(0.4) for w in waits)
