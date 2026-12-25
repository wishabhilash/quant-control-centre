"""Symbol masters: one public download per broker per day, stored in S3.

Offline: the transport is injected (fake URL → CSV bytes), the storage is the
in-memory FakeS3. What is under test: the combine rule (Fyers' segment files
→ ONE object, Dhan verbatim), validation (a truncated file is refused), and
the failure semantics (a failed download NEVER overwrites yesterday's object).
"""
import csv
import io

import pytest

from app.services.symbol_master_service import SymbolMasterService

DHAN_HEADER = ["SEM_EXM_EXCH_ID", "SEM_CUSTOM_SYMBOL", "SEM_SMST_SECURITY_ID"]

from app.brokers import ADAPTERS  # noqa: E402

FYERS_COLUMNS = list(ADAPTERS["fyers"].symbol_master_columns)


def _csv(header, rows):
    out = io.StringIO()
    w = csv.writer(out)
    w.writerow(header)
    w.writerows(rows)
    return out.getvalue().encode()


def _dhan_body(n=150):
    return _csv(DHAN_HEADER,
                [["NSE", f"BHEL 26DEC FUT", str(1000 + i)] for i in range(n)])


def _fyers_row(label, i):
    """One headerless data row with the documented 21-column shape."""
    row = [""] * len(FYERS_COLUMNS)
    row[0] = f"tok-{label}-{i}"          # Fytoken
    row[9] = f"NSE:{label}-{i}-EQ"       # Symbol ticker (the identity)
    row[10] = "10"                      # Exchange
    row[11] = "10"                      # Segment
    return row


def _fyers_files():
    files = {}
    for label in ("NSE_CD", "NSE_FO", "NSE_COM", "NSE_CM",
                  "BSE_CM", "BSE_FO", "MCX_COM"):
        out = io.StringIO()
        w = csv.writer(out)
        w.writerows([_fyers_row(label, i) for i in range(40)])
        files[f"https://public.fyers.in/sym_details/{label}.csv"] = \
            out.getvalue().encode()
    return files


@pytest.fixture
def settings_with_bucket(settings):
    return settings


def _service(settings, fake_s3, files):
    class FakeStorage:
        """The slice of S3Storage the service uses, over the in-memory FakeS3."""

        def put_object(self, key, body, content_type=None):
            return fake_s3.put_object(key, body)

        def get_object(self, key):
            return fake_s3.get_object(key)

        def head_object(self, key):
            return fake_s3.head_object(key)

        def list_objects(self, prefix=""):
            return fake_s3.list_objects(prefix)

    def transport(url: str) -> bytes:
        if url not in files:
            raise ConnectionError(f"no such url in fake transport: {url}")
        value = files[url]
        if isinstance(value, Exception):
            raise value
        return value

    return SymbolMasterService(settings, storage=FakeStorage(),
                               transport=transport,
                               min_rows_per_file=1, min_rows_total=2)


def test_dhan_master_is_stored_verbatim(settings, fake_s3):
    files = {"https://images.dhan.co/api-data/api-scrip-master.csv": _dhan_body()}
    svc = _service(settings, fake_s3, files)
    result = svc.refresh("dhan")
    assert result["status"] == "updated"
    assert result["key"].endswith(".csv.gz")
    import gzip
    stored = gzip.decompress(fake_s3.objects[result["key"]]["body"]).decode()
    # verbatim: strategies parse the vendor's own SEM_* columns
    assert stored == _dhan_body().decode()


def test_refresh_all_skips_brokers_without_a_master(settings, fake_s3):
    """Paper has no public master — the job must not fail on it."""
    files = {"https://images.dhan.co/api-data/api-scrip-master.csv": _dhan_body()}
    files.update(_fyers_files())
    svc = _service(settings, fake_s3, files)
    results = svc.refresh_all()
    brokers = {r["broker"] for r in results}
    assert "paper" not in brokers
    assert brokers == {"dhan", "fyers"}


def test_fyers_segment_files_combine_into_one_object(settings, fake_s3):
    svc = _service(settings, fake_s3, _fyers_files())
    result = svc.refresh("fyers")
    assert result["status"] == "updated"
    assert result["rows"] == 7 * 40
    import gzip
    rows = list(csv.reader(io.StringIO(
        gzip.decompress(fake_s3.objects[result["key"]]["body"]).decode())))
    assert rows[0] == ["Segment", *FYERS_COLUMNS]
    segments = {r[0] for r in rows[1:]}
    assert segments == {"NSE_CD", "NSE_FO", "NSE_COM", "NSE_CM",
                        "BSE_CM", "BSE_FO", "MCX_COM"}


def test_a_failed_download_never_overwrites_yesterday(settings, fake_s3):
    svc = _service(settings, fake_s3, _fyers_files())
    first = svc.refresh("fyers")
    assert first["status"] == "updated"
    before = fake_s3.objects[first["key"]]["body"]

    # today the fyers host is down
    broken = {url: ConnectionError("boom") for url in _fyers_files()}
    svc = _service(settings, fake_s3, broken)
    second = svc.refresh("fyers")
    assert second["status"] == "kept_previous"
    assert second["key"] == first["key"]
    # untouched: still yesterday's/previous good object
    assert fake_s3.objects[first["key"]]["body"] == before


def test_a_truncated_file_is_refused(settings, fake_s3):
    files = {"https://images.dhan.co/api-data/api-scrip-master.csv":
             _csv(DHAN_HEADER, [["NSE", "X", "1"]])}  # 1 row
    svc = _service(settings, fake_s3, files)
    result = svc.refresh("dhan")
    assert result["status"] == "kept_previous"
    assert not [k for k in fake_s3.objects if k.startswith("symbol-masters/")]


def test_missing_required_columns_is_refused(settings, fake_s3):
    files = {"https://images.dhan.co/api-data/api-scrip-master.csv":
             _csv(["SOMETHING", "ELSE"],
                  [[str(i), "x"] for i in range(200)])}
    svc = _service(settings, fake_s3, files)
    assert svc.refresh("dhan")["status"] == "kept_previous"


def test_latest_key_picks_the_newest_object(settings, fake_s3):
    svc = _service(settings, fake_s3,
                   {"https://images.dhan.co/api-data/api-scrip-master.csv":
                    _dhan_body()})
    svc.refresh("dhan")
    key = svc.latest_key("dhan")
    assert (key or "").startswith("symbol-masters/dhan/")
    assert (key or "").endswith(".csv.gz")
    assert svc.latest_key("fyers") is None


# --- the quant master (the consolidated join) ---------------------------------
DHAN_FULL_HEADER = ["SEM_EXM_EXCH_ID", "SEM_SEGMENT", "SEM_SMST_SECURITY_ID",
                    "SEM_INSTRUMENT_NAME", "SEM_EXPIRY_CODE",
                    "SEM_TRADING_SYMBOL", "SEM_LOT_UNITS", "SEM_CUSTOM_SYMBOL",
                    "SEM_EXPIRY_DATE", "SEM_STRIKE_PRICE", "SEM_OPTION_TYPE",
                    "SEM_TICK_SIZE", "SEM_EXPIRY_FLAG",
                    "SEM_EXCH_INSTRUMENT_TYPE", "SEM_SERIES", "SM_SYMBOL_NAME"]


def _dhan_row(**kw):
    r = [""] * len(DHAN_FULL_HEADER)
    r[DHAN_FULL_HEADER.index("SEM_EXM_EXCH_ID")] = kw.get("exch", "NSE")
    r[DHAN_FULL_HEADER.index("SEM_SMST_SECURITY_ID")] = kw["sec"]
    r[DHAN_FULL_HEADER.index("SEM_INSTRUMENT_NAME")] = kw["inst"]
    r[DHAN_FULL_HEADER.index("SEM_TRADING_SYMBOL")] = kw["tsym"]
    r[DHAN_FULL_HEADER.index("SEM_LOT_UNITS")] = kw.get("lot", "1.0")
    r[DHAN_FULL_HEADER.index("SEM_EXPIRY_DATE")] = kw.get("expiry", "")
    r[DHAN_FULL_HEADER.index("SEM_STRIKE_PRICE")] = kw.get("strike", "")
    r[DHAN_FULL_HEADER.index("SEM_OPTION_TYPE")] = kw.get("opt", "")
    r[DHAN_FULL_HEADER.index("SEM_TICK_SIZE")] = "0.05"
    return r


def _dhan_master_body():
    return _csv(DHAN_FULL_HEADER, [
        _dhan_row(sec="132500", inst="EQUITY", tsym="RELIANCE"),
        _dhan_row(sec="132599", inst="FUTSTK", tsym="RELIANCE-Dec2026-FUT",
                  lot="500.0", expiry="2026-12-29 14:30:00",
                  strike="-0.01000", opt="XX"),
        _dhan_row(sec="139999", inst="FUTIDX", tsym="NIFTY-Jan2027-FUT",
                  lot="75.0", expiry="2027-01-28 15:30:00",
                  strike="-0.01000", opt="XX"),
        _dhan_row(sec="578249", inst="FUTCOM", tsym="NATURALGAS-28Dec2026-FUT",
                  lot="1.0", expiry="2026-12-28 23:30:00", strike="0.0",
                  opt="XX", exch="MCX"),
    ])


def _fyers_row_full(ticker, details, underlying, expiry, strike, opt, lot="500"):
    r = [""] * 21
    r[0] = f"tok-{ticker}"           # Fytoken
    r[1] = details                   # Symbol Details
    r[3] = lot                       # Minimum lot size
    r[4] = "0.1"                     # Tick size
    r[8] = expiry                    # Expiry date (epoch for derivatives)
    r[9] = ticker                    # Symbol ticker
    r[13] = underlying               # Underlying symbol
    r[15] = strike                   # Strike price
    r[16] = opt                      # Option type
    return r


def _fyers_master_body():
    import datetime as dt
    import zoneinfo
    tz = zoneinfo.ZoneInfo("Asia/Kolkata")
    expiry = str(int(dt.datetime(2026, 12, 29, 15, 30, tzinfo=tz).timestamp()))
    ng_expiry = str(int(dt.datetime(2026, 12, 28, 23, 30, tzinfo=tz).timestamp()))
    segments = {
        "NSE_CM": [_fyers_row_full("NSE:RELIANCE-EQ",
                                   "RELIANCE INDUSTRIES LTD", "RELIANCE",
                                   "", "-1.0", "XX", lot="1")],
        "NSE_FO": [
            _fyers_row_full("NSE:RELIANCE26DECFUT", "RELIANCE 29 Dec 26 FUT",
                            "RELIANCE", expiry, "-1.0", "XX"),
            _fyers_row_full("NSE:RELIANCE26D311020CE",
                            "RELIANCE 31 Dec 26 1020 CE", "RELIANCE",
                            str(int(expiry) + 172800), "1020.0", "CE"),
        ],
        "MCX_COM": [
            _fyers_row_full("MCX:NATURALGAS26DECFUT", "NATURALGAS 28 Dec 26 FUT",
                            "NATURALGAS", ng_expiry, "-1.0", "XX", lot="1"),
        ],
    }
    files = {}
    for label in ("NSE_CD", "NSE_FO", "NSE_COM", "NSE_CM",
                  "BSE_CM", "BSE_FO", "MCX_COM"):
        rows = segments.get(label) or [
            _fyers_row_full(f"NSE:{label}-{i}-EQ", f"{label} filler {i}",
                            f"{label}{i}", "", "-1.0", "XX", lot="1")
            for i in range(12)]
        files[f"https://public.fyers.in/sym_details/{label}.csv"] = \
            _fyers_segment(rows)
    return files


def _fyers_segment(rows):
    """One segment file: headerless rows in the documented column order."""
    import io
    out = io.StringIO()
    w = csv.writer(out)
    for r in rows:
        w.writerow(r)
    return out.getvalue().encode()


def test_quant_master_joins_both_brokers(settings, fake_s3):
    files = _fyers_master_body()
    files["https://images.dhan.co/api-data/api-scrip-master.csv"] = \
        _dhan_master_body()
    svc = _service(settings, fake_s3, files)
    svc.refresh("dhan")
    svc.refresh("fyers")
    result = svc.build_quant_master()
    assert result["status"] == "built"
    assert result["matched"] == 3   # equity + NSE future + MCX future
    assert result["dhan_only"] == 1  # the NIFTY future

    import gzip
    rows = list(csv.reader(io.StringIO(gzip.decompress(
        fake_s3.objects[result["key"]]["body"]).decode())))
    header, data = rows[0], rows[1:]
    ix = {c: i for i, c in enumerate(header)}
    by_symbol = {r[ix["symbol"]]: r for r in data}

    # the joined future: fyers symbol + dhan security id on ONE row
    fut = by_symbol["NSE:RELIANCE26DECFUT"]
    assert fut[ix["dhan_security_id"]] == "132599"
    assert fut[ix["expiry"]] == "2026-12-29"
    assert fut[ix["lot_size"]] == "500"

    # the joined MCX commodity future (FUTCOM → FUT)
    ng = by_symbol["MCX:NATURALGAS26DECFUT"]
    assert ng[ix["dhan_security_id"]] == "578249"
    assert ng[ix["kind"]] == "FUT"
    assert ng[ix["exchange"]] == "MCX"

    # the joined equity
    eq = by_symbol["NSE:RELIANCE-EQ"]
    assert eq[ix["dhan_security_id"]] == "132500"
    assert eq[ix["kind"]] == "EQ"

    # fyers-only keeps its fyers identity, dhan side null — visible, honest
    opt = by_symbol["NSE:RELIANCE26D311020CE"]
    assert opt[ix["dhan_security_id"]] == ""
    assert opt[ix["strike"]] == "1020"

    # dhan-only keeps its dhan identity, symbol null
    orphan = [r for r in data if r[ix["symbol"]] == ""
              and r[ix["underlying"]] == "NIFTY"]
    assert len(orphan) == 1
    assert orphan[0][ix["dhan_security_id"]] == "139999"


def test_quant_master_joins_hyphenated_underlying(settings, fake_s3):
    """Dhan trading symbols embed the underlying before the expiry suffix:
    BAJAJ-AUTO-Jan2027-FUT must join to NSE:BAJAJ-AUTO27JANFUT (splitting on
    the first '-' would yield 'BAJAJ' and leave dhan_security_id empty)."""
    import datetime as dt
    import zoneinfo
    tz = zoneinfo.ZoneInfo("Asia/Kolkata")
    expiry = str(int(dt.datetime(2027, 1, 25, 15, 30, tzinfo=tz).timestamp()))
    segments = {
        "NSE_FO": [
            _fyers_row_full("NSE:BAJAJ-AUTO27JANFUT",
                            "BAJAJ-AUTO 25 Jan 27 FUT", "BAJAJ-AUTO",
                            expiry, "-1.0", "XX", lot="75"),
            _fyers_row_full("NSE:BAJAJ-AUTO27JAN9000CE",
                            "BAJAJ-AUTO 25 Jan 27 9000 CE", "BAJAJ-AUTO",
                            expiry, "9000.0", "CE", lot="75"),
        ],
    }
    files = {}
    for label in ("NSE_CD", "NSE_FO", "NSE_COM", "NSE_CM",
                  "BSE_CM", "BSE_FO", "MCX_COM"):
        rows = segments.get(label) or [
            _fyers_row_full(f"NSE:{label}-{i}-EQ", f"{label} filler {i}",
                            f"{label}{i}", "", "-1.0", "XX", lot="1")
            for i in range(12)]
        files[f"https://public.fyers.in/sym_details/{label}.csv"] = \
            _fyers_segment(rows)
    dhan_rows = [_dhan_row(sec=str(5000 + i), inst="EQUITY",
                           tsym=f"STOCK{i}") for i in range(100)]
    dhan_rows += [
        _dhan_row(sec="9001", inst="FUTSTK", tsym="BAJAJ-AUTO-Jan2027-FUT",
                  lot="75.0", expiry="2027-01-25 15:30:00",
                  strike="-0.01000", opt="XX"),
        _dhan_row(sec="9002", inst="OPTSTK",
                  tsym="BAJAJ-AUTO-Jan2027-9000-CE", lot="75.0",
                  expiry="2027-01-25 15:30:00", strike="9000", opt="CE"),
    ]
    files["https://images.dhan.co/api-data/api-scrip-master.csv"] = \
        _csv(DHAN_FULL_HEADER, dhan_rows)
    svc = _service(settings, fake_s3, files)
    svc.refresh("dhan")
    svc.refresh("fyers")
    result = svc.build_quant_master()

    import gzip
    rows = list(csv.reader(io.StringIO(gzip.decompress(
        fake_s3.objects[result["key"]]["body"]).decode())))
    ix = {c: i for i, c in enumerate(rows[0])}
    by_symbol = {r[ix["symbol"]]: r for r in rows[1:]}
    fut = by_symbol["NSE:BAJAJ-AUTO27JANFUT"]
    assert fut[ix["dhan_security_id"]] == "9001"
    opt = by_symbol["NSE:BAJAJ-AUTO27JAN9000CE"]
    assert opt[ix["dhan_security_id"]] == "9002"


def test_quant_master_requires_both_masters(settings, fake_s3):
    svc = _service(settings, fake_s3,
                   {"https://images.dhan.co/api-data/api-scrip-master.csv":
                    _dhan_body()})
    with pytest.raises(Exception):
        svc.build_quant_master()
