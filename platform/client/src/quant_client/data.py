"""Market-data clients: history and quotes, one per broker.

The DATA side is deliberately separate from the TRADE side (``Broker``):
a strategy often reads from one broker and trades on another (BTST reads
Fyers history and places orders on Dhan). Each broker's data API lives in
its own client behind one normalized interface::

    from quant_client import Data

    data = Data("fyers", config)          # loud: unknown / not connected
    candles = data.history("NSE:SBIN-EQ", "5", "2026-12-01", "2026-12-11")
    # -> [[ts_epoch, open, high, low, close, volume], ...]
    q = data.quote("NSE:SBIN-EQ")         # -> {"symbol", "ltp", "raw"}

Design invariants (same as the rest of the lib):

- **Normalized**: candles are ``[ts, o, h, l, c, v]`` lists (no pandas in the
  lib — strategies convert); quotes carry ``ltp``.
- **Loud**: unknown broker, missing connection, or a broker error raises
  ``DataError`` with the broker's real message — never an empty frame that
  looks like "no data".
- **Symbols are platform notation** (Fyers style); each client translates to
  its own wire format (Dhan resolves the securityId from the staged master).
"""
from __future__ import annotations

import os
import time
from abc import ABC, abstractmethod
from typing import Any, Dict, List, Optional

__all__ = ["DataError", "DataClient", "FyersDataClient", "DhanDataClient",
           "DATA_CLIENTS", "Data"]


class DataError(Exception):
    """A market-data call failed — carries the broker's real verdict."""


#: Broker data requests are throttled process-wide: Fyers allows ~10/s and a
#: strategy fanning out over 70 symbols would otherwise be throttled. The
#: limiter is a single monotonic timestamp (no locks) — the data client is
#: called serially, so a plain global is exact.
#:
#: The interval is per strategy: ``config["data"]["rate_limit_interval"]``
#: (seconds, default 0.3). Two strategies fetching at the same time share the
#: account's broker limit, so each should set a conservative interval (e.g.
#: 0.5–0.6) when they run concurrently.
_DEFAULT_INTERVAL = float(os.environ.get("QUANT_DATA_INTERVAL_SEC", "0.3"))
_next_allowed = 0.0


def _throttle(interval: float) -> None:
    global _next_allowed
    now = time.monotonic()
    if now < _next_allowed:
        time.sleep(_next_allowed - now)
        now = time.monotonic()
    _next_allowed = now + max(interval, 0.0)


def _interval_from(config: Optional[Dict[str, Any]]) -> Optional[float]:
    """The per-strategy request interval from ``config["data"]`` (seconds)."""
    data = (config or {}).get("data") or {}
    value = data.get("rate_limit_interval")
    return float(value) if value is not None else None


def _is_rate_limit(exc: Exception) -> bool:
    text = str(exc).lower()
    return ("rate" in text and "limit" in text) or "too many requests" in text


class DataClient(ABC):
    """The normalized market-data surface.

    ``history()`` is the PUBLIC call and handles pagination itself: brokers
    cap how much one request may cover (Fyers: ~366 days daily / ~100 days
    intraday), so long ranges are fetched in chunks, concatenated, deduped by
    timestamp and sorted — every strategy gets the whole range from one call.
    Each broker implements the single-request primitive ``_history_once``."""

    name: str = "?"

    #: Seconds between two broker requests (per strategy; see
    #: ``config["data"]["rate_limit_interval"]``).
    rate_interval: float = _DEFAULT_INTERVAL

    #: Max calendar days per request, by resolution family.
    CHUNK_DAYS_DAILY = 300
    CHUNK_DAYS_INTRADAY = 90

    def history(self, symbol: str, resolution: str,
                range_from: str, range_to: str) -> List[List[Any]]:
        """Candles over [range_from, range_to] as ``[ts, o, h, l, c, v]``,
        transparently paginated."""
        import datetime as _dt

        def _d(value: str) -> _dt.date:
            return _dt.date.fromisoformat(str(value)[:10])

        start, end = _d(range_from), _d(range_to)
        chunk = (self.CHUNK_DAYS_DAILY if str(resolution).upper() == "D"
                 else self.CHUNK_DAYS_INTRADAY)
        candles: List[List[Any]] = []
        cursor = end
        while cursor >= start:
            chunk_start = max(cursor - _dt.timedelta(days=chunk), start)
            _throttle(self.rate_interval)
            try:
                got = self._history_once(
                    symbol, resolution, chunk_start.isoformat(),
                    cursor.isoformat())
            except Exception as exc:  # noqa: BLE001 — retry only throttles
                if _is_rate_limit(exc):
                    time.sleep(2.0)
                    _throttle(self.rate_interval)
                    got = self._history_once(
                        symbol, resolution, chunk_start.isoformat(),
                        cursor.isoformat())
                elif candles and "invalid input" in str(exc).lower():
                    # Fyers answers "Invalid input" for a range that predates
                    # the contract's listing. Chunks walk backwards, so once we
                    # already have newer candles this is the start of history.
                    break
                else:
                    raise
            if not got:
                # Chunks walk backwards: an empty chunk means no data before
                # this point (e.g. a newly listed contract) — stop here rather
                # than asking for older ranges.
                break
            candles.extend(got)
            cursor = chunk_start - _dt.timedelta(days=1)
        # dedupe by timestamp, chronological
        by_ts = {c[0]: c for c in candles}
        return [by_ts[ts] for ts in sorted(by_ts)]

    @abstractmethod
    def _history_once(self, symbol: str, resolution: str,
                      range_from: str, range_to: str) -> List[List[Any]]:
        """ONE broker request's candles (the chunking primitive)."""

    @abstractmethod
    def quote(self, symbol: str) -> Dict[str, Any]:
        """The latest quote: ``{"symbol", "ltp", "raw"}``."""


# --- Fyers --------------------------------------------------------------------
class FyersDataClient(DataClient):
    """Fyers v3 data API: ``GET /data/history`` and ``GET /data/quotes``.

    The 50-symbol GET quotes route is the only usable one from the box (the
    POST-1000 variant is Cloudflare-blocked); single-symbol quotes are what
    this client exposes."""

    name = "fyers"
    BASE = "https://api-t1.fyers.in/data"

    def __init__(self, client_id: str, access_token: str, transport=None,
                 rate_interval: Optional[float] = None):
        if not client_id or not access_token:
            raise DataError(
                "Fyers credentials missing — connect Fyers for the account")
        self.headers = {"Authorization": f"{client_id}:{access_token}"}
        self._transport = transport or self._requests_get
        if rate_interval is not None:
            self.rate_interval = float(rate_interval)

    @classmethod
    def from_config(cls, section: Dict[str, Any],
                    config: Optional[Dict[str, Any]] = None) -> "FyersDataClient":
        return cls(str(section.get("client_id", "")),
                   str(section.get("access_token", "")),
                   rate_interval=_interval_from(config))

    @staticmethod
    def _requests_get(url: str, headers: Dict[str, str],
                      params: Dict[str, str]) -> Dict[str, Any]:
        import requests
        resp = requests.get(url, headers=headers, params=params, timeout=20)
        try:
            return resp.json()
        except ValueError as exc:
            raise DataError(f"Fyers returned non-JSON (HTTP {resp.status_code})") from exc

    def _history_once(self, symbol: str, resolution: str,
                      range_from: str, range_to: str) -> List[List[Any]]:
        payload = self._transport(
            f"{self.BASE}/history", self.headers,
            {"symbol": symbol, "resolution": resolution, "date_format": "1",
             "range_from": range_from, "range_to": range_to, "cont_flag": "1"})
        if payload.get("s") == "no_data":
            # A valid range with no candles (weekends/holidays, or a range
            # before a contract's listing) — not an error.
            return []
        if payload.get("s") != "ok" or "candles" not in payload:
            raise DataError(
                f"Fyers history failed for {symbol}: "
                f"{payload.get('message', payload)}")
        return [list(c) for c in payload["candles"]]

    def quote(self, symbol: str) -> Dict[str, Any]:
        payload = self._transport(
            f"{self.BASE}/quotes", self.headers, {"symbols": symbol})
        if payload.get("s") != "ok" or not payload.get("d"):
            raise DataError(
                f"Fyers quote failed for {symbol}: "
                f"{payload.get('message', payload)}")
        entry = payload["d"][0]
        v = entry.get("v") or {}
        # Fyers returns HTTP 200 with an inner error for an expired/unknown
        # symbol (e.g. ``{"errmsg": "Please provide a valid symbol",
        # "code": -300, "s": "error"}``). Treat that as a loud failure — a
        # silent ltp=0 would make a stop check skip the position.
        if (entry.get("s") == "error" or v.get("s") == "error"
                or v.get("errmsg") or v.get("code") == -300):
            raise DataError(
                f"Fyers quote failed for {symbol}: "
                f"{v.get('errmsg') or payload.get('message') or entry}")
        return {"symbol": symbol,
                "ltp": float(v.get("lp", 0.0) or 0.0),
                "raw": entry}


# --- Dhan ---------------------------------------------------------------------
class DhanDataClient(DataClient):
    """Dhan v2 data API: ``POST /charts/intraday`` and ``POST /marketfeed/quote``.

    Symbols are translated through the staged quant symbol master (the same
    dictionary the trade client uses) — the charts API needs the securityId,
    the exchange segment and Dhan's instrument name."""

    name = "dhan"
    BASE = "https://api.dhan.co/v2"

    def __init__(self, client_id: str, access_token: str, transport=None,
                 rate_interval: Optional[float] = None):
        if not client_id or not access_token:
            raise DataError(
                "Dhan credentials missing — connect Dhan for the account")
        self.client_id = client_id
        self.access_token = access_token
        self._transport = transport or self._requests_post
        if rate_interval is not None:
            self.rate_interval = float(rate_interval)

    @classmethod
    def from_config(cls, section: Dict[str, Any],
                    config: Optional[Dict[str, Any]] = None) -> "DhanDataClient":
        return cls(str(section.get("client_id", "")),
                   str(section.get("access_token", "")),
                   rate_interval=_interval_from(config))

    @staticmethod
    def _requests_post(url: str, headers: Dict[str, str],
                       body: Dict[str, Any]) -> Dict[str, Any]:
        import requests
        resp = requests.post(url, headers=headers, json=body, timeout=20)
        try:
            return resp.json()
        except ValueError as exc:
            raise DataError(f"Dhan returned non-JSON (HTTP {resp.status_code})") from exc

    def _headers(self) -> Dict[str, str]:
        return {"access-token": self.access_token,
                "client-id": self.client_id,
                "Content-Type": "application/json",
                "Accept": "application/json"}

    def _resolve(self, symbol: str) -> Dict[str, str]:
        from . import instruments
        row = instruments.lookup(symbol)
        security_id = (row.get("dhan_security_id") or "").strip()
        if not security_id:
            raise DataError(f"no Dhan security id for {symbol!r}")
        return {"security_id": security_id,
                "segment": _segment_of(row),
                "instrument": (row.get("dhan_instrument") or "").strip()}

    def _history_once(self, symbol: str, resolution: str,
                      range_from: str, range_to: str) -> List[List[Any]]:
        ref = self._resolve(symbol)
        payload = self._transport(
            f"{self.BASE}/charts/intraday", self._headers(),
            {"securityId": ref["security_id"],
             "exchangeSegment": ref["segment"],
             "instrument": ref["instrument"],
             "interval": str(resolution),
             "fromDate": range_from, "toDate": range_to})
        if payload.get("status") != "success":
            raise DataError(
                f"Dhan history failed for {symbol}: "
                f"{payload.get('remarks', payload)}")
        data = payload.get("data") or {}
        ts = data.get("timestamp") or []
        opens = data.get("open") or []
        highs = data.get("high") or []
        lows = data.get("low") or []
        closes = data.get("close") or []
        volumes = data.get("volume") or []
        return [[t, o, h, l, c, v] for t, o, h, l, c, v in
                zip(ts, opens, highs, lows, closes, volumes)]

    def quote(self, symbol: str) -> Dict[str, Any]:
        ref = self._resolve(symbol)
        payload = self._transport(
            f"{self.BASE}/marketfeed/quote", self._headers(),
            {ref["segment"]: [ref["security_id"]]})
        if payload.get("status") != "success":
            raise DataError(
                f"Dhan quote failed for {symbol}: "
                f"{payload.get('remarks', payload)}")
        data = (payload.get("data") or {}).get(ref["segment"]) or {}
        entry = data.get(ref["security_id"]) or {}
        return {"symbol": symbol,
                "ltp": float(entry.get("last_price", 0.0) or 0.0),
                "raw": entry}


def _segment_of(row: Dict[str, str]) -> str:
    """Dhan's exchange segment from a master row (NSE + FUT → NSE_FNO)."""
    exchange = str(row.get("exchange", "NSE")).upper()
    if exchange == "MCX":
        return "MCX_COMM"
    suffix = {"EQ": "EQ", "FUT": "FNO", "OPT": "FNO", "CUR": "CURRENCY",
              "COM": "COMM"}.get(row.get("kind", ""), "EQ")
    return f"{exchange}_{suffix}"


DATA_CLIENTS = {"fyers": FyersDataClient, "dhan": DhanDataClient}


def Data(name: str, config: Optional[Dict[str, Any]] = None) -> DataClient:
    """The one data entry point: ``Data("fyers", config)`` → a data client.

    Loud on both failure modes — an unknown broker and a broker the account
    has not connected."""
    if name not in DATA_CLIENTS:
        raise DataError(
            f"unknown data broker {name!r} — available: {sorted(DATA_CLIENTS)}")
    section = ((config or {}).get("brokers") or {}).get(name)
    if not section:
        raise DataError(
            f"{name} is not connected for this account — connect it in the "
            f"Brokers tab (config['brokers']['{name}'] is missing)")
    return DATA_CLIENTS[name].from_config(section, config)
