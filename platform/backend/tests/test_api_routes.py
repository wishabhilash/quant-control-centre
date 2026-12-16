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
