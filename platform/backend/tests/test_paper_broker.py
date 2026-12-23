"""The paper broker: a real broker with simulated money, offline.

The tick snapshot is faked (a feed with last ticks), the store is the
in-memory FakeS3. What is under test: fills at the snapshot price, charges,
cash/positions, resting limits + the market fallback, the token scoping, the
runner injection, and the reconcile folding the paper tradebook.
"""
import pytest

from app.core.security import (Principal, decode_paper_token,
                               issue_paper_token)
from app.services.paper_broker_service import PaperBrokerError, PaperBrokerService
from app.storage.paper_store import PaperStore


class FakeFeed:
    def __init__(self, ticks):
        self._ticks = ticks

    def snapshot_ticks(self):
        return dict(self._ticks)


class FakeTickService:
    def __init__(self, ticks):
        self.feed = FakeFeed(ticks)
        self.claims = []

    def _feed(self, user_id, broker):
        return self.feed

    def subscribe(self, user_id, broker, symbols, consumer="dashboard"):
        self.claims.append((consumer, list(symbols)))

    def unsubscribe(self, user_id, broker, symbols, consumer="dashboard"):
        pass


def _service(settings, fake_s3, price=812.5):
    store = PaperStore(storage=fake_s3, settings=settings)
    ticks = FakeTickService({"NSE:SBIN-EQ": {"ltp": price}})
    return PaperBrokerService(settings, store=store, tick_service=ticks)


def _order(**over):
    body = {"symbol": "NSE:SBIN-EQ", "side": "BUY", "quantity": 1,
            "order_type": "MARKET", "price": 0.0, "product": "CNC",
            "tag": "STR-009-20261212-0001"}
    body.update(over)
    return body


def test_market_order_fills_at_the_snapshot_price(settings, fake_s3):
    svc = _service(settings, fake_s3)
    order = svc.place_order("u1", "STR-009", _order())
    assert order["orderStatus"] == "TRADED"
    assert order["averageTradedPrice"] == 812.5
    account = svc.store.get("u1", "STR-009")
    assert account["cash"] < settings.paper_capital
    assert account["positions"]["NSE:SBIN-EQ"]["qty"] == 1
    trade = account["trades"][0]
    assert trade["tag"] == "STR-009-20261212-0001"
    assert trade["charges"] > 0


def test_limit_crossing_fills_resting_waits_and_fallback_fills(settings, fake_s3):
    svc = _service(settings, fake_s3)
    crossing = svc.place_order("u1", "STR-009", _order(order_type="LIMIT", price=820.0))
    assert crossing["orderStatus"] == "TRADED"
    resting = svc.place_order("u1", "STR-009", _order(order_type="LIMIT", price=800.0))
    assert resting["orderStatus"] == "PENDING"
    filled = svc.modify_to_market("u1", "STR-009", resting["orderId"], 1)
    assert filled["orderStatus"] == "TRADED"


def test_cancel_and_reads(settings, fake_s3):
    svc = _service(settings, fake_s3)
    resting = svc.place_order("u1", "STR-009", _order(order_type="LIMIT", price=800.0))
    assert svc.cancel_order("u1", "STR-009", resting["orderId"]) is True
    assert svc.orders("u1", "STR-009")[0]["orderStatus"] == "CANCELLED"
    assert svc.funds("u1", "STR-009")["cash"] == settings.paper_capital
    assert svc.positions("u1", "STR-009") == []


def test_margin_is_notional_times_the_product_fraction(settings, fake_s3):
    svc = _service(settings, fake_s3)
    assert svc.margin_required("u1", "STR-009", _order())["totalMargin"] == 812.5
    fut = svc.margin_required("u1", "STR-009", _order(product="MARGIN"))
    assert fut["totalMargin"] == pytest.approx(812.5 * 0.2)


def _mcx_service(settings, fake_s3, price=358.4):
    store = PaperStore(storage=fake_s3, settings=settings)
    ticks = FakeTickService({"MCX:NATURALGAS26DECFUT": {"ltp": price}})
    return PaperBrokerService(settings, store=store, tick_service=ticks)


def _mcx_order(**over):
    body = {"symbol": "MCX:NATURALGAS26DECFUT", "side": "BUY", "quantity": 1,
            "order_type": "MARKET", "price": 0.0, "product": "MARGIN",
            "tag": "STR-010-20261215-0001"}
    body.update(over)
    return body


def test_mcx_margin_applies_the_contract_multiplier(settings, fake_s3):
    # 1 lot of NATURALGAS = 1,250 mmBtu; notional = 358.4 × 1,250, margin 20%.
    svc = _mcx_service(settings, fake_s3)
    out = svc.margin_required("u1", "STR-009", _mcx_order())
    assert out["multiplier"] == 1250
    assert out["notional"] == pytest.approx(358.4 * 1250)
    assert out["totalMargin"] == pytest.approx(358.4 * 1250 * 0.2)


def test_mcx_fill_moves_the_contract_value_not_the_lot_count(settings, fake_s3):
    svc = _mcx_service(settings, fake_s3)
    svc.place_order("u1", "STR-009", _mcx_order())
    account = svc.store.get("u1", "STR-009")
    # cash drops by the contract value (price × 1,250), not price × 1
    spent = settings.paper_capital - account["cash"]
    assert spent == pytest.approx(358.4 * 1250, rel=1e-3)
    assert account["positions"]["MCX:NATURALGAS26DECFUT"]["qty"] == 1


def test_equity_margin_is_unchanged_by_the_multiplier(settings, fake_s3):
    svc = _service(settings, fake_s3)
    out = svc.margin_required("u1", "STR-009", _order())
    assert out["multiplier"] == 1.0
    assert out["notional"] == pytest.approx(812.5)


def test_contract_multiplier_uses_the_longest_prefix():
    from app.services.paper_broker_service import contract_multiplier
    assert contract_multiplier("MCX:NATURALGAS26DECFUT") == 1250
    assert contract_multiplier("MCX:NATGASMINI26DECFUT") == 250
    assert contract_multiplier("MCX:GOLDM26DECFUT") == 10       # not GOLD=100
    assert contract_multiplier("MCX:GOLD26DECFUT") == 100       # 1 kg / 10 g
    assert contract_multiplier("MCX:CRUDEOILM26DECFUT") == 10   # not CRUDEOIL=100
    assert contract_multiplier("NSE:SBIN-EQ") == 1.0
    assert contract_multiplier("MCX:UNKNOWN26DECFUT") == 1.0    # loud fallback


def test_paper_margin_uses_the_live_broker_when_connected(settings, fake_s3,
                                                          monkeypatch):
    """Paper emulates live: a connected Dhan account supplies the margin."""
    svc = _mcx_service(settings, fake_s3)
    monkeypatch.setattr(svc, "_symbol_row", lambda s: {
        "symbol": s, "exchange": "MCX", "kind": "FUT",
        "dhan_security_id": "578249"})

    class FakeBrokerService:
        def __init__(self, *a, **k):
            pass

        def runtime_credentials(self, user_id):
            return {"dhan": {"access_token": "tok"}}

    monkeypatch.setattr("app.services.broker_service.BrokerService",
                        FakeBrokerService)

    class FakeResp:
        status_code = 200

        def json(self):
            return {"status": "success", "data": {"totalMargin": 115561.0}}

    monkeypatch.setattr("requests.post", lambda *a, **k: FakeResp())
    out = svc.margin_required("u1", "STR-009", _mcx_order())
    assert out["source"] == "live"
    assert out["totalMargin"] == 115561.0


def test_paper_margin_falls_back_without_a_live_connection(settings, fake_s3):
    svc = _mcx_service(settings, fake_s3)
    out = svc.margin_required("u1", "STR-009", _mcx_order())
    assert out["source"] == "estimate"
    assert out["totalMargin"] == pytest.approx(358.4 * 1250 * 0.2)


def test_dhan_segment_is_mcx_comm_for_commodities():
    from app.services.paper_broker_service import PaperBrokerService
    assert PaperBrokerService._dhan_segment(
        {"exchange": "MCX", "kind": "FUT"}) == "MCX_COMM"
    assert PaperBrokerService._dhan_segment(
        {"exchange": "NSE", "kind": "FUT"}) == "NSE_FNO"
    assert PaperBrokerService._dhan_segment(
        {"exchange": "NSE", "kind": "EQ"}) == "NSE_EQ"


def test_no_price_is_loud(settings, fake_s3):
    settings = settings.model_copy(update={"paper_price_wait_seconds": 0.2})
    store = PaperStore(storage=fake_s3, settings=settings)
    ticks = FakeTickService({})
    svc = PaperBrokerService(settings, store=store, tick_service=ticks)
    with pytest.raises(PaperBrokerError, match="no live price"):
        svc.place_order("u1", "STR-009", _order())
    # it claimed the symbol under the paper consumer before giving up
    assert ticks.claims == [("paper", ["NSE:SBIN-EQ"])]


def test_a_zero_ltp_is_not_a_price(settings, fake_s3):
    """A subscribed-but-untraded symbol carries ltp 0 — never fill at it."""
    settings = settings.model_copy(update={"paper_price_wait_seconds": 0.2})
    store = PaperStore(storage=fake_s3, settings=settings)
    ticks = FakeTickService({"NSE:SBIN-EQ": {"ltp": 0.0}})
    svc = PaperBrokerService(settings, store=store, tick_service=ticks)
    with pytest.raises(PaperBrokerError, match="no live price"):
        svc.place_order("u1", "STR-009", _order())
    assert svc.store.get("u1", "STR-009")["positions"] == {}


def test_a_short_position_carries_its_fill_price(settings, fake_s3):
    svc = _service(settings, fake_s3)
    svc.place_order("u1", "STR-009", _order(side="SELL", quantity=3))
    pos = svc.store.get("u1", "STR-009")["positions"]["NSE:SBIN-EQ"]
    assert pos["qty"] == -3
    assert pos["avg_price"] == 812.5


def test_covering_a_short_does_not_divide_by_zero(settings, fake_s3):
    svc = _service(settings, fake_s3)
    svc.place_order("u1", "STR-009", _order(side="SELL", quantity=3))
    svc.place_order("u1", "STR-009", _order(side="BUY", quantity=3))
    assert svc.store.get("u1", "STR-009")["positions"] == {}


def test_adding_to_a_short_reweights_the_average(settings, fake_s3):
    store = PaperStore(storage=fake_s3, settings=settings)
    ticks = FakeTickService({"NSE:SBIN-EQ": {"ltp": 800.0}})
    svc = PaperBrokerService(settings, store=store, tick_service=ticks)
    svc.place_order("u1", "STR-009", _order(side="SELL", quantity=2))
    ticks.feed._ticks["NSE:SBIN-EQ"] = {"ltp": 900.0}
    svc.place_order("u1", "STR-009", _order(side="SELL", quantity=2))
    pos = svc.store.get("u1", "STR-009")["positions"]["NSE:SBIN-EQ"]
    assert pos["qty"] == -4
    assert pos["avg_price"] == 850.0


def test_two_paper_strategies_never_net(settings, fake_s3):
    """The paper broker evaluates a strategy: each has its own book."""
    svc = _service(settings, fake_s3)
    svc.place_order("u1", "STR-A", _order(side="BUY", quantity=1))
    svc.place_order("u1", "STR-B", _order(side="SELL", quantity=3))
    a = svc.store.get("u1", "STR-A")["positions"]["NSE:SBIN-EQ"]
    b = svc.store.get("u1", "STR-B")["positions"]["NSE:SBIN-EQ"]
    assert a["qty"] == 1
    assert b["qty"] == -3
    assert svc.store.get("u1", "STR-A")["cash"] != svc.store.get("u1", "STR-B")["cash"]


def test_paper_tokens_are_scoped_and_typed(settings):
    token = issue_paper_token("u1", "STR-009", settings)
    payload = decode_paper_token(token, settings)
    assert payload["sub"] == "u1" and payload["sid"] == "STR-009"
    assert decode_paper_token("garbage", settings) is None


def test_runner_injects_the_paper_connection(settings, strategy_service,
                                             fake_s3):
    from app.services.process_service import ProcessService

    class _Doc:
        status = "connected"

    class FakeBrokerService:
        class store:
            @staticmethod
            def get(user_id, broker):
                return _Doc() if broker == "paper" else None

    doc = strategy_service.create(
        __import__("app.models.strategy", fromlist=["StrategyCreate"]).StrategyCreate(
            name="BTST", allocation=200000.0, order_broker="paper",
            files={"main.py": "x=1"}), owner_id="u1")
    svc = ProcessService(settings, strategy_service,
                         broker_service=FakeBrokerService())
    svc._write_runtime_config(doc)
    import json
    runtime = json.loads(svc.runtime_config_path(doc.strategy_id).read_text())
    assert runtime["paper"]["url"].endswith("/api/v1/paper")
    assert decode_paper_token(runtime["paper"]["token"], settings)["sid"] \
        == doc.strategy_id


def test_reconcile_folds_the_paper_tradebook(settings, strategy_service,
                                             fake_s3):
    from app.services.dfa_reconcile_service import DfaReconcileService

    doc = strategy_service.create(
        __import__("app.models.strategy", fromlist=["StrategyCreate"]).StrategyCreate(
            name="BTST", allocation=200000.0, order_broker="paper",
            files={"main.py": "x=1"}), owner_id="u1")
    svc = _service(settings, fake_s3)
    svc.place_order("u1", doc.strategy_id, _order(tag=f"{doc.strategy_id}-20261212-0001"))

    state_path = settings.dfa_state_path(doc.strategy_id)
    state_path.parent.mkdir(parents=True, exist_ok=True)
    state_path.write_text('{"balance": 200000.0, "positions": {}, '
                          '"last_folded_date": "2000-01-01", "seen_tags": []}')

    class FakeBrokerService:
        def runtime_credentials(self, user_id):
            return {}

    recon = DfaReconcileService(settings, strategy_service,
                                FakeBrokerService(),
                                paper_store=svc.store)
    out = recon.reconcile_strategy(doc)
    assert out["status"] == "reconciled"
    assert out["charges_folded"] > 0


def test_the_api_routes_use_the_token_scope(settings, fake_s3):
    from app.api.paper import funds, place_order

    svc = _service(settings, fake_s3)
    token = {"sub": "u1", "sid": "STR-009", "kind": "paper"}
    order = place_order(_order(), token=token, svc=svc)
    assert order["orderStatus"] == "TRADED"
    assert funds(token=token, svc=svc)["cash"] < settings.paper_capital


def test_trades_and_paper_account_endpoints(settings, strategy_service,
                                            fake_s3):
    from app.api.strategies import strategy_paper_account, strategy_trades

    doc = strategy_service.create(
        __import__("app.models.strategy", fromlist=["StrategyCreate"]).StrategyCreate(
            name="BTST", allocation=200000.0, order_broker="paper",
            files={"main.py": "x=1"}), owner_id="u1")
    svc = _service(settings, fake_s3)
    svc.place_order("u1", doc.strategy_id, _order(tag=f"{doc.strategy_id}-20261212-0001"))

    trades = strategy_trades(doc.strategy_id, principal=Principal("u1", "m1"),
                             svc=strategy_service)["trades"]
    assert len(trades) == 1
    assert trades[0]["tag"].startswith(doc.strategy_id)

    paper = strategy_paper_account(doc.strategy_id,
                                   principal=Principal("u1", "m1"),
                                   svc=strategy_service)["paper"]
    assert paper["cash"] < paper["capital"]
    assert paper["positions"]["NSE:SBIN-EQ"]["qty"] == 1


def test_funds_paper_branch_reports_the_open_reserve(settings,
                                                     strategy_service,
                                                     fake_s3):
    """Regression: the paper branch hard-coded ``reserved: 0.0`` — the Funds
    tab showed a flat zero while a position was open. The reserve must be the
    open positions' margin (notional × MARGIN_PCT), both in the final state
    and in the equity series."""
    import json
    from app.api.strategies import strategy_funds

    doc = strategy_service.create(
        __import__("app.models.strategy", fromlist=["StrategyCreate"]).StrategyCreate(
            name="BTST", allocation=200000.0, order_broker="paper",
            files={"main.py": "x=1"}), owner_id="u1")
    svc = _service(settings, fake_s3)
    svc.place_order("u1", doc.strategy_id, _order(tag=f"{doc.strategy_id}-20261212-0001",
                                 product="MARGIN"))

    # The DFA's passbook lives next to the runtime config, not at the root.
    state_path = settings.dfa_state_path(doc.strategy_id)
    state_path.parent.mkdir(parents=True, exist_ok=True)
    state_path.write_text(json.dumps({
        "strategy_id": doc.strategy_id, "capital": 200000.0,
        "balance": 200000.0,
        "positions": {"NSE:SBIN-EQ": {"qty": 1, "avg_price": 812.5,
                                      "reserve": 162.5, "multiplier": 1.0}},
        "last_folded_date": "2026-12-16", "seen_tags": [],
    }))

    out = strategy_funds(doc.strategy_id, principal=Principal("u1", "m1"),
                         svc=strategy_service)

    assert out["state"]["reserved"] == 162.5
    assert out["state"]["equity"][-1]["reserved"] == 162.5
    assert out["state"]["available"] == round(out["state"]["balance"] - 162.5, 2)


def test_live_strategies_have_no_paper_views(settings, strategy_service):
    from app.api.strategies import strategy_paper_account, strategy_trades

    doc = strategy_service.create(
        __import__("app.models.strategy", fromlist=["StrategyCreate"]).StrategyCreate(
            name="Live", allocation=200000.0, order_broker="dhan",
            files={"main.py": "x=1"}), owner_id="u1")
    assert strategy_trades(doc.strategy_id, principal=Principal("u1", "m1"),
                           svc=strategy_service)["trades"] == []
    assert strategy_paper_account(doc.strategy_id,
                                  principal=Principal("u1", "m1"),
                                  svc=strategy_service)["paper"] is None


def test_post_with_retry_retries_5xx_then_succeeds(monkeypatch):
    from app.services.paper_broker_service import PaperBrokerService
    calls = {"n": 0}

    class Resp:
        def __init__(self, code, payload):
            self.status_code = code
            self._payload = payload

        def json(self):
            return self._payload

    def fake_post(url, headers, json, timeout):
        calls["n"] += 1
        if calls["n"] < 3:
            return Resp(503, {})
        return Resp(200, {"status": "success", "data": {"totalMargin": 1.0}})

    monkeypatch.setattr("requests.post", fake_post)
    out = PaperBrokerService._post_with_retry(
        "http://x", {}, {}, attempts=3, base_delay=0.0)
    assert out["status"] == "success"
    assert calls["n"] == 3


def test_post_with_retry_does_not_retry_4xx(monkeypatch):
    from app.services.paper_broker_service import PaperBrokerService
    calls = {"n": 0}

    class Resp:
        status_code = 401

        def json(self):
            return {"status": "failed", "remarks": {"error_code": "DH-901"}}

    def fake_post(url, headers, json, timeout):
        calls["n"] += 1
        return Resp()

    monkeypatch.setattr("requests.post", fake_post)
    out = PaperBrokerService._post_with_retry(
        "http://x", {}, {}, attempts=3, base_delay=0.0)
    assert out["status"] == "failed"
    assert calls["n"] == 1
