"""The DFA reconcile job: fold the broker's exact charges, detect drift.

Offline: the broker transport is scripted (orders + trades), the strategies
dir is a temp dir, and the broker service is a stub returning credentials.
"""
import json
from pathlib import Path

import pytest

from app.services.dfa_reconcile_service import DfaReconcileService


class FakeBrokerService:
    def runtime_credentials(self, user_id):
        return {"dhan": {"client_id": "CID", "access_token": "tok"}}


def _order(order_id, corr, status="TRADED"):
    return {"orderId": order_id, "correlationId": corr,
            "orderStatus": status}


def _fill(order_id, qty, side, price, charges=10.0):
    return {"orderId": order_id, "tradedQuantity": qty,
            "transactionType": side, "tradedPrice": price,
            "tradingSymbol": "RELIANCE-Dec2026-FUT",
            "brokerageCharges": charges / 2, "stt": charges / 2,
            "sebiTax": 0, "serviceTax": 0,
            "exchangeTransactionCharges": 0, "stampDuty": 0}


def _service(settings, strategy_service, orders, fills):
    def transport(method, url, headers):
        if url.endswith("/orders"):
            return 200, {"status": "success", "data": orders}
        if "/trades/" in url:
            page = int(url.rsplit("/", 1)[-1])
            return 200, {"status": "success",
                         "data": fills if page == 0 else []}
        return 404, {}

    return DfaReconcileService(settings, strategy_service,
                               FakeBrokerService(), transport=transport)


def _strategy(strategy_service, allocation=200000.0):
    from app.models.strategy import StrategyCreate
    return strategy_service.create(
        StrategyCreate(name="BTST", allocation=allocation,
                       files={"main.py": "x=1"}), owner_id="u1")


def _state_path(settings, sid):
    return settings.strategies_dir_path() / sid / "dfa_state.json"


def _write_state(settings, sid, **over):
    state = {"strategy_id": sid, "capital": 200000.0, "balance": 200000.0,
             "positions": {}, "last_folded_date": "2000-01-01",
             "seen_tags": []}
    state.update(over)
    p = _state_path(settings, sid)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(state))


def test_charges_are_folded_once_per_day(settings, strategy_service):
    doc = _strategy(strategy_service)
    _write_state(settings, doc.strategy_id)
    orders = [_order("O1", f"{doc.strategy_id}-20261211-0001")]
    fills = [_fill("O1", 1, "BUY", 24180.0, charges=40.0)]
    svc = _service(settings, strategy_service, orders, fills)

    first = svc.reconcile_strategy(doc)
    assert first["status"] == "reconciled"
    assert first["charges_folded"] == 40.0
    state = json.loads(_state_path(settings, doc.strategy_id).read_text())
    assert state["balance"] == 200000.0 - 40.0

    # a second run the same day folds nothing
    second = svc.reconcile_strategy(doc)
    assert second["charges_folded"] == 0.0
    state = json.loads(_state_path(settings, doc.strategy_id).read_text())
    assert state["balance"] == 200000.0 - 40.0


def test_only_attributed_orders_count(settings, strategy_service):
    doc = _strategy(strategy_service)
    _write_state(settings, doc.strategy_id)
    orders = [_order("O1", "STR-999-20261211-0001")]   # another strategy
    fills = [_fill("O1", 1, "BUY", 24180.0, charges=40.0)]
    svc = _service(settings, strategy_service, orders, fills)
    out = svc.reconcile_strategy(doc)
    assert out["fills"] == 0
    state = json.loads(_state_path(settings, doc.strategy_id).read_text())
    assert state["balance"] == 200000.0


def test_missing_passbook_with_fills_is_flagged_not_trusted(
        settings, strategy_service):
    doc = _strategy(strategy_service)
    orders = [_order("O1", f"{doc.strategy_id}-20261211-0001")]
    fills = [_fill("O1", 1, "BUY", 24180.0)]
    svc = _service(settings, strategy_service, orders, fills)
    out = svc.reconcile_strategy(doc)
    assert out["status"] == "needs_reconcile"
    state = json.loads(_state_path(settings, doc.strategy_id).read_text())
    assert state["needs_reconcile"] is True


def test_missing_passbook_without_fills_is_left_alone(settings,
                                                      strategy_service):
    doc = _strategy(strategy_service)
    svc = _service(settings, strategy_service, [], [])
    out = svc.reconcile_strategy(doc)
    assert out["status"] == "no_state"
    assert not _state_path(settings, doc.strategy_id).exists()


def test_position_drift_is_reported(settings, strategy_service):
    doc = _strategy(strategy_service)
    _write_state(settings, doc.strategy_id,
                 positions={"RELIANCE-Dec2026-FUT": {"qty": 2,
                                                     "avg_price": 24180.0,
                                                     "reserve": 100000.0}})
    orders = [_order("O1", f"{doc.strategy_id}-20261211-0001")]
    fills = [_fill("O1", 1, "SELL", 24300.0)]
    svc = _service(settings, strategy_service, orders, fills)
    out = svc.reconcile_strategy(doc)
    assert out["drift"], "a passbook/broker qty mismatch must be reported"
    assert out["drift"]["RELIANCE-Dec2026-FUT"]["broker_today"] == -1


def test_unallocated_strategies_are_skipped(settings, strategy_service):
    from app.models.strategy import StrategyCreate
    doc = strategy_service.create(StrategyCreate(name="Copy",
                                                 files={"main.py": "x=1"}),
                                  owner_id="u1")
    svc = _service(settings, strategy_service, [], [])
    assert svc.reconcile_all() == []


# --- needs_reconcile resolution (paper) --------------------------------------
class FakePaperStore:
    def __init__(self, account):
        self.account = account

    def get(self, user_id):
        return self.account


def _paper_strategy(strategy_service, allocation=200000.0):
    from app.models.strategy import StrategyCreate
    return strategy_service.create(
        StrategyCreate(name="Paper", allocation=allocation,
                       order_broker="paper", files={"main.py": "x=1"}),
        owner_id="u1")


def _paper_service(settings, strategy_service, account):
    return DfaReconcileService(settings, strategy_service, FakeBrokerService(),
                               paper_store=FakePaperStore(account))


def test_needs_reconcile_clears_when_both_are_flat(settings, strategy_service):
    doc = _paper_strategy(strategy_service)
    _write_state(settings, doc.strategy_id, needs_reconcile=True,
                 needs_reconcile_reason="passbook was missing")
    svc = _paper_service(settings, strategy_service,
                         {"positions": {}, "trades": []})

    out = svc.reconcile_strategy(doc)

    assert out["reconcile_resolved"] is True
    state = json.loads(_state_path(settings, doc.strategy_id).read_text())
    assert "needs_reconcile" not in state
    assert "needs_reconcile_reason" not in state


def test_needs_reconcile_clears_when_both_hold_the_same(settings, strategy_service):
    doc = _paper_strategy(strategy_service)
    _write_state(settings, doc.strategy_id, needs_reconcile=True,
                 positions={"NSE:SBIN-EQ": {"qty": 1, "reserve": 0.0}})
    svc = _paper_service(settings, strategy_service,
                         {"positions": {"NSE:SBIN-EQ": {"qty": 1}}, "trades": []})

    out = svc.reconcile_strategy(doc)

    assert out["reconcile_resolved"] is True
    state = json.loads(_state_path(settings, doc.strategy_id).read_text())
    assert "needs_reconcile" not in state


def test_needs_reconcile_stays_when_positions_differ(settings, strategy_service):
    doc = _paper_strategy(strategy_service)
    _write_state(settings, doc.strategy_id, needs_reconcile=True)
    svc = _paper_service(settings, strategy_service,
                         {"positions": {"NSE:SBIN-EQ": {"qty": 1}}, "trades": []})

    out = svc.reconcile_strategy(doc)

    assert out["reconcile_resolved"] is False
    state = json.loads(_state_path(settings, doc.strategy_id).read_text())
    assert state["needs_reconcile"] is True


def test_dhan_strategy_flag_is_left_to_the_operator(settings, strategy_service):
    doc = _strategy(strategy_service)          # order_broker defaults to dhan
    _write_state(settings, doc.strategy_id, needs_reconcile=True)
    orders = [_order("O1", f"{doc.strategy_id}-20261211-0001")]
    fills = [_fill("O1", 1, "BUY", 24180.0, charges=40.0)]
    svc = _service(settings, strategy_service, orders, fills)

    out = svc.reconcile_strategy(doc)

    assert out["reconcile_resolved"] is False
    state = json.loads(_state_path(settings, doc.strategy_id).read_text())
    assert state["needs_reconcile"] is True


def test_missing_paper_passbook_reconstructs_the_position(settings, strategy_service):
    """A fresh passbook with paper fills must rebuild the open position
    (qty + reserve), not reset it to empty — otherwise the Funds tab shows
    Reserved ₹0 while a position is open."""
    import datetime as _dt
    doc = _paper_strategy(strategy_service)
    today = _dt.datetime.now(_dt.timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")
    account = {
        "positions": {"MCX:NATURALGAS26DECFUT": {"qty": 1}},
        "trades": [{"tag": f"{doc.strategy_id}-20261216-0001",
                    "symbol": "MCX:NATURALGAS26DECFUT", "side": "BUY",
                    "quantity": 1, "price": 358.9, "charges": 42.26, "ts": today}],
    }
    svc = _paper_service(settings, strategy_service, account)

    out = svc.reconcile_strategy(doc)

    assert out["status"] == "needs_reconcile"
    assert out["reconstructed"] == 1
    state = json.loads(_state_path(settings, doc.strategy_id).read_text())
    pos = state["positions"]["MCX:NATURALGAS26DECFUT"]
    assert pos["qty"] == 1
    assert pos["avg_price"] == 358.9
    # reserve = 358.9 × 1 × 1250 × 0.20 = 89,725
    assert pos["reserve"] == pytest.approx(89725.0, rel=1e-3)
