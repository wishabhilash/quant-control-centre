"""The brokers' symbol masters: one download per broker per day, in S3.

Every broker publishes its instrument master publicly (Dhan: one composite
CSV; Fyers: one file per exchange segment). The symbol-master job downloads
them once a day (default 08:30 IST, right after the token rotation), folds
Fyers' segment files into ONE object, and stores it in the platform bucket:

    symbol-masters/{broker}/{date}.csv

This is the shared dictionary every consumer translates against — the
strategy-side ``quant_client`` resolves platform (Fyers-notation) symbols to
broker-native ids from it, so no strategy downloads its own copy and no
order translation ever guesses.

Failure semantics (deliberately boring):

- Any download or validation failure ⇒ **no write** — yesterday's object
  stays and serves (symbol masters barely change day-to-day). The only
  content a stale master can miss is a brand-new contract series (rollover
  day), so the warning is loud.
- Validation = the required columns exist and the row count is sane; a
  truncated or half-downloaded file is refused, never half-trusted.
- Local disk is transient staging only (golden rule 1: S3 is the store).

Downloads are PUBLIC data — no credentials, no tokens; this is plumbing,
deliberately separate from the 08:00 token flow.
"""
from __future__ import annotations

import csv
import datetime as _dt
import io
from typing import Any, Callable, Dict, List, Optional, Tuple

from app.brokers import ADAPTERS, SUPPORTED_BROKERS
from app.core.config import Settings, get_settings
from app.core.logging import get_logger
from app.storage.s3 import S3Storage

log = get_logger("services.symbol_master")

S3_PREFIX = "symbol-masters"
#: A downloaded master below this many data rows is treated as broken
#: (truncated download), even if the header parses.
MIN_ROWS = 100

# --- the quant master: the consolidated, per-instrument join ------------------
#: The ONE file strategies consume: one row per instrument with BOTH
#: brokers' identities side by side (fyers symbol = platform notation).
QUANT_COLUMNS = ["symbol", "exchange", "segment", "kind", "underlying",
                 "expiry", "strike", "option_type", "lot_size", "tick_size",
                 "name", "fytoken", "dhan_security_id", "dhan_trading_symbol",
                 "dhan_instrument"]

#: Dhan's instrument names → the normalized kind.
DHAN_KINDS = {"EQUITY": "EQ", "FUTSTK": "FUT", "FUTIDX": "FUT",
              "FUTCOM": "FUT", "OPTSTK": "OPT", "OPTIDX": "OPT",
              "OPTFUT": "OPT"}


class SymbolMasterError(Exception):
    """A symbol-master refresh failed — the previous object serves."""


def _ist_date(settings: Settings) -> str:
    """The trading-day key: the platform timezone's date (IST)."""
    import zoneinfo
    tz = zoneinfo.ZoneInfo(settings.default_timezone)
    return _dt.datetime.now(tz).strftime("%Y-%m-%d")


class SymbolMasterService:
    def __init__(self, settings: Optional[Settings] = None,
                 storage: Optional[S3Storage] = None,
                 transport: Optional[Callable[[str], bytes]] = None,
                 min_rows_per_file: int = 10,
                 min_rows_total: int = MIN_ROWS):
        self.settings = settings or get_settings()
        self.storage = storage or S3Storage(self.settings)
        # row floors: a downloaded file below these is treated as truncated.
        # Constructor knobs so tests can use tiny fixtures; production uses
        # the defaults.
        self.min_rows_per_file = min_rows_per_file
        self.min_rows_total = min_rows_total
        # transport: injectable for offline tests; the real one fetches a URL
        # and returns the body bytes.
        self._transport = transport or self._urlfetch

    # --- the job ------------------------------------------------------------
    def refresh(self, broker: str) -> Dict[str, Any]:
        """Download, validate and store one broker's master for today."""
        adapter = ADAPTERS.get(broker)
        if adapter is None or not adapter.symbol_master_files:
            raise SymbolMasterError(
                f"no symbol master configured for broker {broker!r}")
        date = _ist_date(self.settings)
        key = f"{S3_PREFIX}/{broker}/{date}.csv.gz"
        try:
            combined, rows = self._download_and_combine(adapter)
            # gzip: a 28 MB master becomes ~6 MB; pandas reads .gz natively
            # (pd.read_csv on the key path) — no extra dependencies anywhere.
            import gzip
            body = gzip.compress(combined.encode("utf-8"))
        except Exception as exc:  # noqa: BLE001 — no write, yesterday serves
            log.warning("symbol master refresh for %s failed (%s) — keeping "
                        "the previous object", broker, type(exc).__name__)
            return {"broker": broker, "status": "kept_previous", "key": key,
                    "error": f"{type(exc).__name__}: {exc}"}
        self.storage.put_object(key=key, body=body,
                                content_type="application/gzip")
        log.info("symbol master %s updated: %s (%d rows)", broker, key, rows)
        return {"broker": broker, "status": "updated", "key": key, "rows": rows}

    def refresh_all(self) -> List[Dict[str, Any]]:
        """Every broker that declares a master (the scheduled job body).

        Brokers without a public master (paper) are skipped — the symbol
        master is a broker-data concern, not a venue concern. Including them
        would make the job fail on a broker that has nothing to download.
        """
        return [self.refresh(broker) for broker in SUPPORTED_BROKERS
                if ADAPTERS[broker].symbol_master_files]

    def latest_key(self, broker: str) -> Optional[str]:
        """The newest available master for a broker (None when none yet)."""
        keys = [obj["Key"]
                for obj in (self.storage.list_objects(f"{S3_PREFIX}/{broker}/")
                            or [])
                if obj["Key"].endswith(".csv.gz")]
        return max(keys) if keys else None

    def latest_info(self, broker: str) -> Optional[Dict[str, Any]]:
        """The newest master's key, date, size and S3's last-modified stamp."""
        key = self.latest_key(broker)
        if key is None:
            return None
        date = key.rsplit("/", 1)[-1].removesuffix(".csv.gz")
        head = self.storage.head_object(key)
        last_modified = head.get("LastModified")
        return {"broker": broker, "key": key, "date": date,
                "size_bytes": int(head.get("ContentLength", 0) or 0),
                "updated_at": (last_modified.isoformat()
                               if hasattr(last_modified, "isoformat")
                               else last_modified)}

    def get_body(self, broker: str) -> Optional[bytes]:
        """The newest master's bytes (None when none yet) — the download path."""
        key = self.latest_key(broker)
        if key is None:
            return None
        return self.storage.get_object(key)

    # --- download + combine -------------------------------------------------
    def _download_and_combine(self, adapter) -> Tuple[str, int]:
        """Fetch every file, validate, and produce ONE csv text.

        Single-file brokers (Dhan) keep their file byte-for-byte — strategies
        parse the vendor's own columns. Multi-file brokers (Fyers) get one
        combined file: a self-describing header plus a leading ``Segment``
        column recording which file each row came from."""
        expected = list(adapter.symbol_master_columns)
        required = {c.strip() for c in adapter.symbol_master_required_columns}
        header: Optional[List[str]] = None
        parts: List[Tuple[str, List[List[str]]]] = []  # (label, rows)
        total = 0
        for label, url in adapter.symbol_master_files:
            raw = self._download(url).decode("utf-8-sig", errors="replace")
            rows = [r for r in csv.reader(io.StringIO(raw)) if r]
            if not rows:
                raise SymbolMasterError(f"{label}: empty file ({url})")
            if adapter.symbol_master_has_header:
                file_header = [c.strip() for c in rows[0]]
                data = rows[1:]
            else:
                # headerless (Fyers): the column order is documented, so the
                # documented names ARE the header; validate the shape
                if not expected:
                    raise SymbolMasterError(
                        f"{label}: headerless file but no documented columns")
                file_header = expected
                data = rows
                bad = sum(1 for r in data if len(r) != len(expected))
                if data and bad / len(data) > 0.1:
                    raise SymbolMasterError(
                        f"{label}: {bad}/{len(data)} rows do not have "
                        f"{len(expected)} columns")
            if header is None:
                missing = required - set(file_header)
                if missing:
                    raise SymbolMasterError(
                        f"{label}: required columns missing {sorted(missing)}")
                header = file_header
            elif file_header != header:
                raise SymbolMasterError(
                    f"{label}: header differs from the first file")
            if len(data) < self.min_rows_per_file:
                raise SymbolMasterError(
                    f"{label}: only {len(data)} rows — looks truncated")
            parts.append((label, raw, data))
            total += len(data)
        if total < self.min_rows_total:
            raise SymbolMasterError(f"combined master has only {total} rows")
        if len(adapter.symbol_master_files) == 1:
            # preserve the broker's own file verbatim (strategies parse the
            # vendor columns directly, e.g. Dhan's SEM_*)
            return parts[0][1], total  # (label, RAW, data) — [1] is the raw text
        out = io.StringIO()
        writer = csv.writer(out)
        writer.writerow(["Segment", *header])
        written = 0
        for label, _raw, data in parts:
            for row in data:
                if not row:
                    continue
                writer.writerow([label, *row])
                written += 1
        return out.getvalue(), written

    # --- plumbing -----------------------------------------------------------
    def _download(self, url: str) -> bytes:
        """Fetch one public master file through the injected transport."""
        return self._transport(url)

    @staticmethod
    def _urlfetch(url: str) -> bytes:
        """The default transport: plain requests, no credentials."""
        import requests
        resp = requests.get(url, timeout=60)
        resp.raise_for_status()
        return resp.content

    # --- the quant master (the consolidated join) ----------------------------
    def build_quant_master(self) -> Dict[str, Any]:
        """Join the two broker masters into ONE quant symbol master.

        One row per instrument, keyed by the Fyers symbol (the platform's
        notation), carrying the Dhan id beside it and only the columns our
        strategies actually need. Both source masters stay in S3 as the raw
        inputs; this file is the derived artifact everything reads.

        Join keys: equities on (exchange, trading symbol); derivatives on
        (exchange, underlying, expiry date, strike, option type). Rows that
        match on only one side are KEPT with the other side null — a missing
        mapping must be visible, never silently dropped."""
        dhan_key, fyers_key = self.latest_key("dhan"), self.latest_key("fyers")
        if not dhan_key or not fyers_key:
            raise SymbolMasterError(
                "both broker masters must exist before building the "
                "quant master (missing: "
                f"{[b for b, k in (('dhan', dhan_key), ('fyers', fyers_key)) if not k]})")

        import gzip
        dhan = self._read_gz_csv(self.storage.get_object(dhan_key))
        fyers = self._read_gz_csv(self.storage.get_object(fyers_key))
        dhan_header, dhan_data = dhan[0], dhan[1:]
        fyers_header, fyers_data = fyers[0], fyers[1:]

        # index dhan rows by their join key
        dh_ix = {c: i for i, c in enumerate(dhan_header)}
        dhan_index: Dict[Tuple, List[List[str]]] = {}
        for row in dhan_data:
            key = self._dhan_join_key(row, dh_ix)
            if key is not None:
                dhan_index.setdefault(key, []).append(row)

        # walk the fyers rows (the platform's notation side)
        fy_ix = {c: i for i, c in enumerate(fyers_header)}
        out: List[Dict[str, Any]] = []
        matched = 0
        for row in fyers_data:
            key = self._fyers_join_key(row, fy_ix)
            hit = dhan_index.get(key) if key is not None else None
            drow = hit.pop(0) if hit else None
            if drow is not None:
                matched += 1
            out.append(self._quant_row(row, fy_ix, drow, dh_ix))

        # dhan-only instruments stay visible (symbol null), honestly
        dhan_only = 0
        for leftover in dhan_index.values():
            for row in leftover:
                dhan_only += 1
                out.append(self._quant_row(None, fy_ix, row, dh_ix))

        rows = [[r[c] for c in QUANT_COLUMNS] for r in out]
        date = _ist_date(self.settings)
        key = f"{S3_PREFIX}/quant/{date}.csv.gz"
        buf = io.StringIO()
        writer = csv.writer(buf)
        writer.writerow(QUANT_COLUMNS)
        writer.writerows(rows)
        import gzip
        self.storage.put_object(key=key,
                                body=gzip.compress(buf.getvalue().encode("utf-8")),
                                content_type="application/gzip")
        log.info("quant symbol master built: %s (%d rows; %d matched, "
                 "%d fyers-only, %d dhan-only)",
                 key, len(rows), matched, len(rows) - matched - dhan_only,
                 dhan_only)
        return {"broker": "quant", "status": "built", "key": key,
                "rows": len(rows), "matched": matched, "dhan_only": dhan_only}

    # --- quant-master helpers ------------------------------------------------
    @staticmethod
    def _read_gz_csv(body: bytes) -> List[List[str]]:
        import gzip
        text = gzip.decompress(body).decode("utf-8-sig", errors="replace")
        return [r for r in csv.reader(io.StringIO(text)) if r]

    @staticmethod
    def _expiry_date_of_dhan(value: str) -> str:
        """Dhan's ``SEM_EXPIRY_DATE`` ("2026-12-29 14:30:00") → the date."""
        return value.strip()[:10] if value.strip() else ""

    @staticmethod
    def _expiry_date_of_fyers(value: str) -> str:
        """Fyers' expiry (epoch seconds) → the IST trading date."""
        import zoneinfo
        value = value.strip()
        if not value or value == "-1":
            return ""
        tz = zoneinfo.ZoneInfo("Asia/Kolkata")
        return _dt.datetime.fromtimestamp(int(float(value)), tz).strftime("%Y-%m-%d")

    @staticmethod
    def _norm_strike(value: str) -> str:
        """Strikes normalize to a plain number; the brokers' "no strike"
        sentinels (-1.0 / empty / 0.0 on a future) all collapse to ""."""
        value = value.strip()
        try:
            f = float(value)
        except ValueError:
            return ""
        if f <= 0:
            return ""
        return str(int(f)) if f == int(f) else str(f)

    @staticmethod
    def _dhan_underlying(trading: str, kind: str) -> str:
        """The underlying from Dhan's trading symbol.

        Dhan formats derivatives as ``UNDERLYING-EXPIRY-FUT`` or
        ``UNDERLYING-EXPIRY-STRIKE-CE/PE``. The underlying itself may contain
        hyphens (``BAJAJ-AUTO-Jan2027-FUT``), so strip the known suffix
        instead of splitting on the first ``-``.
        """
        if kind == "EQ":
            return trading
        parts = trading.split("-")
        if kind == "FUT" and len(parts) >= 3:
            return "-".join(parts[:-2])
        if kind == "OPT" and len(parts) >= 4 and parts[-1] in ("CE", "PE"):
            return "-".join(parts[:-3])
        return parts[0]

    def _dhan_join_key(self, row: List[str], ix: Dict[str, int]) -> Optional[Tuple]:
        """(exchange, kind, underlying, expiry, strike, option type) — or
        None for instruments we don't join (kept as dhan-only rows)."""
        kind = DHAN_KINDS.get(row[ix["SEM_INSTRUMENT_NAME"]])
        if kind is None:
            return None
        trading = row[ix["SEM_TRADING_SYMBOL"]].strip().upper()
        underlying = self._dhan_underlying(trading, kind)
        strike = self._norm_strike(row[ix["SEM_STRIKE_PRICE"]]) if kind == "OPT" else ""
        option_type = (row[ix["SEM_OPTION_TYPE"]].strip().upper() or "XX") \
            if kind == "OPT" else "XX"
        return (row[ix["SEM_EXM_EXCH_ID"]].strip().upper(), kind, underlying,
                self._expiry_date_of_dhan(row[ix["SEM_EXPIRY_DATE"]]),
                strike, option_type)

    def _fyers_join_key(self, row: List[str], ix: Dict[str, int]) -> Optional[Tuple]:
        segment = row[0]  # the leading Segment column (source file label)
        ticker = row[ix["Symbol ticker"]].strip()
        exchange = ticker.split(":", 1)[0].strip().upper() or "NSE"
        if segment.endswith("_CM"):
            kind = "EQ"
        elif ticker.endswith("FUT"):
            kind = "FUT"
        elif ticker.endswith(("CE", "PE")):
            kind = "OPT"
        else:
            return None  # currencies/commodities stay fyers-only for now
        strike = self._norm_strike(row[ix["Strike price"]]) if kind == "OPT" else ""
        option_type = row[ix["Option type"]].strip().upper() or "XX"
        return (exchange, kind, row[ix["Underlying symbol"]].strip().upper(),
                self._expiry_date_of_fyers(row[ix["Expiry date"]]),
                strike, option_type)

    def _quant_row(self, fyers_row: Optional[List[str]],
                   fy_ix: Dict[str, int], dhan_row: Optional[List[str]],
                   dh_ix: Dict[str, int]) -> Dict[str, Any]:
        def fy(col: str, default: str = "") -> str:
            if fyers_row is None:
                return default
            return fyers_row[fy_ix[col]].strip() if col in fy_ix else default

        def dh(col: str, default: str = "") -> str:
            if dhan_row is None:
                return default
            return dhan_row[dh_ix[col]].strip() if col in dh_ix else default

        segment = fyers_row[0] if fyers_row else \
            {"EQ": "CM", "FUT": "FO", "OPT": "FO"}.get(
                DHAN_KINDS.get(dh("SEM_INSTRUMENT_NAME"), ""), "")
        kind = ("EQ" if segment.endswith("_CM")
                else "FUT" if fy("Symbol ticker").endswith("FUT")
                else "OPT" if fy("Symbol ticker").endswith(("CE", "PE"))
                else DHAN_KINDS.get(dh("SEM_INSTRUMENT_NAME"), ""))
        underlying = (fy("Underlying symbol")
                      or self._dhan_underlying(
                          dh("SEM_TRADING_SYMBOL").strip().upper(), kind))
        return {
            "symbol": fy("Symbol ticker"),
            "exchange": fy("Symbol ticker").split(":", 1)[0] if fyers_row
                        else dh("SEM_EXM_EXCH_ID"),
            "segment": segment,
            "kind": kind,
            "underlying": underlying,
            "expiry": (self._expiry_date_of_fyers(fy("Expiry date"))
                       if fyers_row else
                       self._expiry_date_of_dhan(dh("SEM_EXPIRY_DATE"))),
            "strike": self._norm_strike(fy("Strike price")) if fyers_row
                      else self._norm_strike(dh("SEM_STRIKE_PRICE")),
            "option_type": fy("Option type") or "XX",
            "lot_size": fy("Minimum lot size")
                        or str(int(float(dh("SEM_LOT_UNITS") or 0) or 0)),
            "tick_size": fy("Tick size") or dh("SEM_TICK_SIZE"),
            "name": fy("Symbol Details") or dh("SM_SYMBOL_NAME")
                    or dh("SEM_CUSTOM_SYMBOL"),
            "fytoken": fy("Fytoken"),
            "dhan_security_id": dh("SEM_SMST_SECURITY_ID"),
            "dhan_trading_symbol": dh("SEM_TRADING_SYMBOL"),
            # Dhan's own instrument name (EQUITY / FUTSTK / FUTIDX / OPTSTK…)
            # — the charts/marketfeed APIs need it verbatim
            "dhan_instrument": dh("SEM_INSTRUMENT_NAME"),
        }
