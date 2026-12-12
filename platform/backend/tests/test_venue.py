"""The order-broker control: Go live / switch to paper.

Offline: a fake broker service answers the connection check; the strategies
dir is a temp dir. What is under test: the archive-on-switch, the connected
check, the open-trade refusal, and the runner's venue injection.
"""
import json

import pytest
from fastapi import HTTPException

from app.api.strategies import set_order_broker
from app.core.security import Principal
from app.models.strategy import StrategyCreate


class FakeBrokerService:
    def __init__(self, connected=("paper", "dhan")):
        self.connected = set(connected)

        class _Store:
            def __init__(self, outer):
                self.outer = outer

            def get(self, user_id, broker):
                if broker not in self.outer.connected:
                    return None

                class _Doc:
                    status = "connected"
                return _Doc()

        self.store = _Store(self)


def _strategy(strategy_service, venue="paper"):
    return strategy_service.create(
        StrategyCreate(name="BTST", allocation=200000.0,
                       order_broker=venue,
                       files={"main.py": "x=1"}), owner_id="u1")


def test_go_live_archives_the_paper_passbook(settings, strategy_service):
    doc = _strategy(strategy_service, "paper")
    state = settings.strategies_dir_path() / doc.strategy_id / "dfa_state.json"
    state.parent.mkdir(parents=True, exist_ok=True)
    state.write_text(json.dumps({"balance": 210000.0}))

    out = set_order_broker(doc.strategy_id, {"order_broker": "dhan"},
                    principal=Principal("u1", "m1"),
                    svc=strategy_service,
                    brokers=FakeBrokerService())
    assert out["order_broker"] == "dhan"
    assert not state.exists()
    assert (state.parent / "dfa_state.paper.bak").exists()
    assert strategy_service.get(doc.strategy_id).order_broker == "dhan"


def test_go_live_requires_the_target_broker_connected(settings,
                                                     strategy_service):
    doc = _strategy(strategy_service, "paper")
    with pytest.raises(HTTPException) as exc:
        set_order_broker(doc.strategy_id, {"order_broker": "dhan"},
                  principal=Principal("u1", "m1"), svc=strategy_service,
                  brokers=FakeBrokerService(connected=("paper",)))
    assert exc.value.status_code == 400
    assert "not connected" in str(exc.value.detail)


def test_venue_switch_refuses_while_a_trade_is_open(settings,
                                                    strategy_service):
    doc = _strategy(strategy_service, "paper")
    trade = settings.strategies_dir_path() / doc.strategy_id / "trade_state.json"
    trade.parent.mkdir(parents=True, exist_ok=True)
    trade.write_text(json.dumps({"active_trade": {
        "fyers_symbol": "NSE:SBIN26DECFUT", "status": "OPEN"}}))
    with pytest.raises(HTTPException) as exc:
        set_order_broker(doc.strategy_id, {"order_broker": "dhan"},
                  principal=Principal("u1", "m1"), svc=strategy_service,
                  brokers=FakeBrokerService())
    assert exc.value.status_code == 409


def test_unknown_venue_is_rejected(settings, strategy_service):
    doc = _strategy(strategy_service, "paper")
    with pytest.raises(HTTPException) as exc:
        set_order_broker(doc.strategy_id, {"order_broker": "zerodha"},
                  principal=Principal("u1", "m1"), svc=strategy_service,
                  brokers=FakeBrokerService())
    assert exc.value.status_code == 400


def test_runner_injects_the_venue(settings, strategy_service):
    from app.services.process_service import ProcessService

    doc = _strategy(strategy_service, "paper")
    svc = ProcessService(settings, strategy_service)
    svc._write_runtime_config(doc)
    runtime = json.loads(svc.runtime_config_path(doc.strategy_id).read_text())
    assert runtime["order_broker"] == "paper"
    assert runtime["data_broker"] == "fyers"
    assert runtime["allocation"] == {"capital": 200000.0}


def test_allocation_change_archives_the_passbook(settings, strategy_service):
    from app.api.strategies import update_strategy
    from app.models.strategy import StrategyUpdate

    doc = _strategy(strategy_service, "paper")
    state = settings.strategies_dir_path() / doc.strategy_id / "dfa_state.json"
    state.parent.mkdir(parents=True, exist_ok=True)
    state.write_text(json.dumps({"balance": 210000.0}))

    update_strategy(doc.strategy_id, StrategyUpdate(allocation=300000.0),
                    principal=Principal("u1", "m1"), svc=strategy_service,
                    copy=_NoopCopy())
    assert not state.exists()
    assert (state.parent / "dfa_state.alloc-200000.bak").exists()
    assert strategy_service.get(doc.strategy_id).allocation == 300000.0


def test_same_allocation_does_not_archive(settings, strategy_service):
    from app.api.strategies import update_strategy
    from app.models.strategy import StrategyUpdate

    doc = _strategy(strategy_service, "paper")
    state = settings.strategies_dir_path() / doc.strategy_id / "dfa_state.json"
    state.parent.mkdir(parents=True, exist_ok=True)
    state.write_text(json.dumps({"balance": 210000.0}))

    update_strategy(doc.strategy_id, StrategyUpdate(allocation=200000.0),
                    principal=Principal("u1", "m1"), svc=strategy_service,
                    copy=_NoopCopy())
    assert state.exists()


def test_allocation_change_refuses_while_a_trade_is_open(settings,
                                                         strategy_service):
    from app.api.strategies import update_strategy
    from app.models.strategy import StrategyUpdate

    doc = _strategy(strategy_service, "paper")
    trade = settings.strategies_dir_path() / doc.strategy_id / "trade_state.json"
    trade.parent.mkdir(parents=True, exist_ok=True)
    trade.write_text(json.dumps({"active_trade": {
        "fyers_symbol": "NSE:SBIN26DECFUT", "status": "OPEN"}}))
    with pytest.raises(HTTPException) as exc:
        update_strategy(doc.strategy_id, StrategyUpdate(allocation=300000.0),
                        principal=Principal("u1", "m1"), svc=strategy_service,
                        copy=_NoopCopy())
    assert exc.value.status_code == 409


class _NoopCopy:
    def sync_entry(self, doc):
        return None
