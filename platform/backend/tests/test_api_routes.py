"""Route ordering: a static path must not be shadowed by a dynamic one.

`GET /strategies/positions` was matched by `GET /strategies/{strategy_id}`
("positions" parsed as an id → S3 NoSuchKey). The static route must be
registered first.
"""
from app.api import strategies as strategies_api


def test_positions_route_precedes_the_dynamic_strategy_route():
    paths = [r.path for r in strategies_api.router.routes]
    static = paths.index("/strategies/positions")
    dynamic = paths.index("/strategies/{strategy_id}")
    assert static < dynamic, "the static /positions route must come first"


def test_live_positions_reads_the_passbooks(settings, strategy_service):
    """The endpoint must accept the caller's principal (not owner_id) and
    return the open positions from the DFA passbooks."""
    import json
    from app.api.strategies import live_positions
    from app.core.security import Principal

    doc = strategy_service.create(
        __import__("app.models.strategy", fromlist=["StrategyCreate"]).StrategyCreate(
            name="NatGas", allocation=500000.0, files={"main.py": "x=1"}),
        owner_id="u1")
    path = settings.dfa_state_path(doc.strategy_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({
        "positions": {"MCX:NATURALGAS26DECFUT": {"qty": 1, "avg_price": 358.9,
                                                 "reserve": 89725.0}},
    }))

    out = live_positions(principal=Principal("u1", "m1"), svc=strategy_service)

    assert len(out["positions"]) == 1
    p = out["positions"][0]
    assert p["symbol"] == "MCX:NATURALGAS26DECFUT"
    assert p["qty"] == 1
    assert p["avg_price"] == 358.9
    assert p["broker"] == "dhan"


def test_funds_reads_the_passbook_the_strategy_writes(settings,
                                                      strategy_service):
    """Regression: the DFA writes ``dfa_state.json`` next to its runtime
    config (``.venv/share``). The Funds tab read the strategy ROOT, so it
    never found the passbook and reported ``reserved ₹0`` while a position
    was open. The endpoint must read the same file the strategy writes."""
    import json
    from app.api.strategies import strategy_funds
    from app.core.security import Principal

    doc = strategy_service.create(
        __import__("app.models.strategy", fromlist=["StrategyCreate"]).StrategyCreate(
            name="BTST", allocation=200000.0, files={"main.py": "x=1"}),
        owner_id="u1")
    path = settings.dfa_state_path(doc.strategy_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({
        "strategy_id": doc.strategy_id, "capital": 200000.0,
        "balance": 199946.18,
        "positions": {"NSE:SUNPHARMA26DECFUT": {
            "qty": 350, "avg_price": 2075.9, "reserve": 145313.0,
            "multiplier": 1.0}},
        "last_folded_date": "2026-12-16", "seen_tags": [],
    }))

    out = strategy_funds(doc.strategy_id, principal=Principal("u1", "m1"),
                         svc=strategy_service)

    assert out["state"]["reserved"] == 145313.0
    assert out["state"]["available"] == round(199946.18 - 145313.0, 2)
    assert "NSE:SUNPHARMA26DECFUT" in out["state"]["positions"]


class _Proc:
    def __init__(self, running=False):
        self.running = running

    def is_running(self, strategy_id):
        return self.running


def _passbook(settings, strategy_service, state, broker="paper"):
    import json
    from app.models.strategy import StrategyCreate

    doc = strategy_service.create(
        StrategyCreate(name="NatGas", allocation=500000.0,
                       order_broker=broker, files={"main.py": "x=1"}),
        owner_id="u1")
    path = settings.dfa_state_path(doc.strategy_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(state))
    return doc, path


def test_reset_dfa_refuses_with_an_open_position(settings, strategy_service):
    import pytest
    from fastapi import HTTPException
    from app.api.strategies import reset_dfa
    from app.core.security import Principal

    doc, path = _passbook(settings, strategy_service, {
        "positions": {"MCX:NATURALGAS26DECFUT": {"qty": -3, "avg_price": 0.0}}})
    with pytest.raises(HTTPException) as exc:
        reset_dfa(doc.strategy_id, principal=Principal("u1", "m1"),
                  svc=strategy_service, process=_Proc())
    assert exc.value.status_code == 409
    assert "position is open" in exc.value.detail
    assert path.exists()


def test_reset_dfa_refuses_while_running(settings, strategy_service):
    import pytest
    from fastapi import HTTPException
    from app.api.strategies import reset_dfa
    from app.core.security import Principal

    doc, path = _passbook(settings, strategy_service, {"positions": {}})
    with pytest.raises(HTTPException) as exc:
        reset_dfa(doc.strategy_id, principal=Principal("u1", "m1"),
                  svc=strategy_service, process=_Proc(running=True))
    assert exc.value.status_code == 409
    assert path.exists()


def test_reset_dfa_archives_a_flat_passbook(settings, strategy_service):
    from app.api.strategies import reset_dfa
    from app.core.security import Principal

    doc, path = _passbook(settings, strategy_service,
                          {"balance": 500000.0, "positions": {}})
    out = reset_dfa(doc.strategy_id, principal=Principal("u1", "m1"),
                    svc=strategy_service, process=_Proc())
    assert out["reset"] is True
    assert not path.exists()
    assert (path.parent / out["archived"]).exists()


def test_reset_dfa_force_drops_a_paper_position(settings, strategy_service):
    from app.api.strategies import reset_dfa
    from app.core.security import Principal

    doc, path = _passbook(settings, strategy_service, {
        "positions": {"MCX:NATURALGAS26DECFUT": {"qty": -3, "avg_price": 0.0}}})
    out = reset_dfa(doc.strategy_id, force=True,
                    principal=Principal("u1", "m1"),
                    svc=strategy_service, process=_Proc())
    assert out["reset"] is True
    assert not path.exists()


def test_reset_dfa_never_forces_a_live_position(settings, strategy_service):
    import json
    import pytest
    from fastapi import HTTPException
    from app.api.strategies import reset_dfa
    from app.core.security import Principal

    doc, path = _passbook(settings, strategy_service, {
        "positions": {"MCX:NATURALGAS26DECFUT": {"qty": -3, "avg_price": 0.0}}},
        broker="dhan")
    with pytest.raises(HTTPException) as exc:
        reset_dfa(doc.strategy_id, force=True,
                  principal=Principal("u1", "m1"),
                  svc=strategy_service, process=_Proc())
    assert exc.value.status_code == 409
    assert "live broker" in exc.value.detail
    assert path.exists()


def test_live_positions_includes_paper_books_with_the_strategy_name(
        settings, strategy_service, fake_s3):
    """Paper positions come from the strategy's OWN paper book, labelled with
    its name — two paper strategies must never collapse into one row."""
    from app.api.strategies import live_positions
    from app.core.security import Principal
    from app.models.strategy import StrategyCreate
    from app.storage.paper_store import PaperStore

    doc = strategy_service.create(
        StrategyCreate(name="NatGas", allocation=500000.0,
                       order_broker="paper", files={"main.py": "x=1"}),
        owner_id="u1")
    store = PaperStore(storage=fake_s3, settings=settings)
    account = store.get("u1", doc.strategy_id)
    account["positions"] = {"MCX:NATURALGAS26DECFUT": {"qty": -1,
                                                       "avg_price": 326.6}}
    store.put("u1", doc.strategy_id, account)

    out = live_positions(principal=Principal("u1", "m1"), svc=strategy_service)

    row = [p for p in out["positions"] if p["strategy_id"] == doc.strategy_id][0]
    assert row["strategy_name"] == "NatGas"
    assert row["broker"] == "paper"
    assert row["qty"] == -1
    assert row["avg_price"] == 326.6


def test_closed_trades_reads_the_passbook_ledger(settings, strategy_service):
    import datetime as dt
    import json
    import zoneinfo
    from app.api.strategies import closed_trades
    from app.core.security import Principal
    from app.models.strategy import StrategyCreate

    today = dt.datetime.now(zoneinfo.ZoneInfo("Asia/Kolkata")).strftime("%Y-%m-%d")
    doc = strategy_service.create(
        StrategyCreate(name="BTST", allocation=200000.0, order_broker="paper",
                       files={"main.py": "x=1"}), owner_id="u1")
    path = settings.dfa_state_path(doc.strategy_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({
        "positions": {},
        "trades": [
            {"ts": f"{today}T03:50:00Z", "kind": "ENTRY",
             "symbol": "NSE:TITAN26DECFUT", "qty": 1, "price": 4749.8,
             "avg_price": None, "realized": None},
            {"ts": f"{today}T04:20:00Z", "kind": "EXIT",
             "symbol": "NSE:TITAN26DECFUT", "qty": 1, "price": 4762.4,
             "avg_price": 4749.8, "realized": 1260.0},
            # an older day's exit — must not appear in today's view
            {"ts": "2026-12-22T04:20:00Z", "kind": "EXIT",
             "symbol": "NSE:OLD26DECFUT", "qty": 1, "price": 100.0,
             "avg_price": 90.0, "realized": 10.0},
        ],
    }))

    out = closed_trades(principal=Principal("u1", "m1"), svc=strategy_service)

    assert out["date"] == today
    assert len(out["trades"]) == 1
    t = out["trades"][0]
    assert t["strategy_name"] == "BTST"
    assert t["symbol"] == "NSE:TITAN26DECFUT"
    assert t["avg_price"] == 4749.8
    assert t["price"] == 4762.4
    assert t["realized"] == 1260.0

    # the older day is still reachable explicitly
    old = closed_trades(date="2026-12-22", principal=Principal("u1", "m1"),
                        svc=strategy_service)
    assert [t["symbol"] for t in old["trades"]] == ["NSE:OLD26DECFUT"]
