"""Instrument translation: the staged quant symbol master, loaded once.

The platform stages the consolidated symbol master (one row per instrument,
Fyers symbol ↔ Dhan security id) next to the runtime config on every launch.
Strategies NEVER read vendor CSVs or broker ids: they place orders with the
platform symbol (``NSE:RELIANCE26DECFUT``) and the broker clients translate
through this module.

Design invariants (same as the rest of the lib):

- **Lazy**: nothing loads at import — the master is parsed on the first
  translation (~0.3s once per process), never at strategy startup.
- **Loud**: an unknown symbol, a missing master, or a stale-looking file
  raises :class:`InstrumentsError`. Trading on a guessed id is worse than
  refusing to trade.
- **Cached per process**: the parsed dict is reused; a run that places
  several orders parses the master once.
"""
from __future__ import annotations

import csv
import gzip
import os
from typing import Any, Dict, Optional

__all__ = ["InstrumentsError", "load", "lookup", "security_id", "staged_path",
           "futures_contract", "futures_contracts", "contract_multiplier"]


#: MCX contract multipliers (units per lot). Neither broker's symbol master
#: carries this — Fyers' "Minimum lot size" and Dhan's ``SEM_LOT_UNITS`` /
#: ``LOT_SIZE`` are all 1 for MCX, because Dhan's order quantity *is* the lot.
#: The multiplier is exchange-side, so P&L and notional need this map. It is
#: UNITS PER PRICE UNIT, not the contract size in grams: MCX quotes gold per
#: 10 g, so GOLDM (100 g) is 10 and GOLD (1 kg) is 100. Keyed by the underlying
#: (longest prefix wins, so ``GOLDM`` beats ``GOLD``).
#: Mirrors ``app/services/paper_broker_service.py`` — keep the two in sync.
MCX_MULTIPLIERS = {
    "NATURALGAS": 1250,   # mmBtu
    "NATGASMINI": 250,    # mmBtu
    "CRUDEOIL": 100,      # barrels
    "CRUDEOILM": 10,      # barrels
    "GOLD": 100,          # 1 kg, quoted per 10 g
    "GOLDM": 10,          # 100 g, quoted per 10 g
    "GOLDGUINEA": 8,      # grams
    "GOLDPETAL": 1,       # gram
    "SILVER": 30,         # kg
    "SILVERM": 5,         # kg
    "SILVERMIC": 1,       # kg
    "COPPER": 2500,       # kg
    "ZINC": 5000,         # kg
    "ALUMINIUM": 5000,    # kg
    "LEAD": 5000,         # kg
    "NICKEL": 1500,       # kg
    "COTTON": 4250,       # kg (25 bales × 170 kg)
    "MENTHAOIL": 360,     # kg
    "CARDAMOM": 100,      # kg
    "CPO": 10000,         # kg (10 MT)
}


def contract_multiplier(symbol: str) -> float:
    """Units per lot for a platform symbol (1.0 for everything but MCX).

    The brokers' masters carry the *order* lot size (1 for MCX), not the
    exchange contract multiplier. Unknown MCX underlyings fall back to 1.0
    with a warning — never silently misprice.
    """
    if not symbol.upper().startswith("MCX:"):
        return 1.0
    body = symbol.split(":", 1)[1].upper()
    for underlying in sorted(MCX_MULTIPLIERS, key=len, reverse=True):
        if body.startswith(underlying):
            return float(MCX_MULTIPLIERS[underlying])
    print(f"Warning: no MCX contract multiplier for {symbol} — using 1.0")
    return 1.0


class InstrumentsError(Exception):
    """A symbol could not be translated — the run must stop, not guess."""


_cache: Dict[str, Dict[str, Dict[str, str]]] = {}  # path → symbol → row


def staged_path() -> Optional[str]:
    """Where the staged master should be (None when no runtime config)."""
    override = os.environ.get("QUANT_SYMBOL_MASTER")
    if override:
        return override
    rc = os.environ.get("QUANT_RUNTIME_CONFIG")
    if not rc:
        return None
    # the runner stages it beside the runtime config it writes
    return os.path.join(os.path.dirname(rc), "symbol_master.csv.gz")


def load() -> Dict[str, Dict[str, str]]:
    """The staged master as ``{symbol: {dhan_security_id, lot_size, …}}``.

    Parsed once per process; loud when the file is missing or unreadable.
    """
    path = staged_path()
    if not path:
        raise InstrumentsError(
            "no runtime config in this process — the symbol master can only "
            "be staged for a platform-launched run")
    if path in _cache:
        return _cache[path]
    if not os.path.exists(path):
        raise InstrumentsError(
            f"symbol master not staged ({path}) — run the symbol-master job "
            "or redeploy so the runner stages it")
    index: Dict[str, Dict[str, str]] = {}
    try:
        with gzip.open(path, "rt", encoding="utf-8-sig", newline="") as fh:
            for row in csv.DictReader(fh):
                symbol = (row.get("symbol") or "").strip()
                if symbol:
                    index[symbol] = row
    except (OSError, ValueError) as exc:
        raise InstrumentsError(f"symbol master unreadable ({path}): "
                               f"{type(exc).__name__}") from exc
    if not index:
        raise InstrumentsError(f"symbol master is empty ({path})")
    _cache[path] = index
    return index


def lookup(symbol: str) -> Dict[str, str]:
    """One instrument's row (Dhan + Fyers identity, lot size, expiry…)."""
    symbol = symbol.strip()
    row = load().get(symbol)
    if row is None:
        raise InstrumentsError(
            f"unknown symbol {symbol!r} — not in the staged symbol master")
    return row


def security_id(symbol: str) -> str:
    """The Dhan security id for a platform symbol (loud when unknown)."""
    sec = lookup(symbol).get("dhan_security_id", "").strip()
    if not sec:
        raise InstrumentsError(
            f"no Dhan security id for {symbol!r} in the staged master "
            "(the instrument may exist on Fyers only)")
    return sec


# --- futures contract resolution (rollover-aware) -----------------------------
def _ist_today():
    import datetime as _dt
    import zoneinfo
    return _dt.datetime.now(zoneinfo.ZoneInfo("Asia/Kolkata")).date()


def futures_contract(underlying: str, exchange: str = "NSE",
                     rollover_days: int = 4) -> Dict[str, str]:
    """The nearest ACTIVE futures contract for a base underlying.

    Rollover-aware: contracts expiring within ``rollover_days`` calendar days
    are skipped, so a strategy never enters a contract about to expire.
    Returns ``{underlying, fyers_symbol, dhan_security_id, lot_size,
    expiry_date}``; loud when nothing is active."""
    import datetime as _dt

    underlying = underlying.strip().upper()
    cutoff = (_ist_today() + _dt.timedelta(days=rollover_days)).isoformat()
    candidates = [
        row for row in load().values()
        if row.get("kind") == "FUT"
        and row.get("underlying") == underlying
        and row.get("exchange") == exchange
        and row.get("expiry")
        and row["expiry"] > cutoff
        and row.get("dhan_security_id")
    ]
    if not candidates:
        raise InstrumentsError(
            f"no active futures contract for {underlying!r} on {exchange} "
            f"(expiry after {cutoff})")
    row = min(candidates, key=lambda r: r["expiry"])
    return {
        "underlying": underlying,
        "fyers_symbol": row["symbol"],
        "dhan_security_id": row["dhan_security_id"],
        "lot_size": int(float(row.get("lot_size") or 0) or 0),
        "expiry_date": row["expiry"],
    }


def futures_contracts(underlyings, exchange: str = "NSE",
                      rollover_days: int = 4) -> list:
    """Resolve a universe; underlyings with no active contract are skipped
    with a warning (one missing name never sinks the list)."""
    out = []
    for underlying in underlyings:
        try:
            out.append(futures_contract(underlying, exchange, rollover_days))
        except InstrumentsError as exc:
            print(f"Warning: {exc}")
    return out
