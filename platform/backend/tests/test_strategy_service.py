"""Strategy service tests (spec 19)."""
import pytest

from app.models.strategy import StrategyCreate, StrategyUpdate


def test_create_lists_and_updates(strategy_service):
    doc = strategy_service.create(StrategyCreate(name="Alpha", description="d",
                                                files={"main.py": "print('hi')"}))
    assert doc.strategy_id.startswith("STR-")
    listed = strategy_service.list()
    assert listed.count == 1
    updated = strategy_service.update(doc.strategy_id, StrategyUpdate(name="Alpha2"))
    assert updated.name == "Alpha2"


def test_delete_disables_and_removes(strategy_service):
    doc = strategy_service.create(StrategyCreate(name="Beta",
                                                files={"main.py": "print(1)"}))
    result = strategy_service.delete(doc.strategy_id)
    assert "document_deleted" in result["steps"]
    assert strategy_service.list().count == 0


def test_update_configuration(strategy_service):
    from app.models.strategy import Configuration
    doc = strategy_service.create(StrategyCreate(name="Gamma",
                                                files={"main.py": "print(3)"}))
    updated = strategy_service.update(
        doc.strategy_id,
        StrategyUpdate(configuration=Configuration(parameters={"x": 1})),
    )
    assert updated.configuration.parameters == {"x": 1}

    # A subsequent name-only update must NOT clobber configuration.
    again = strategy_service.update(doc.strategy_id, StrategyUpdate(name="Gamma2"))
    assert again.name == "Gamma2"
    assert again.configuration.parameters == {"x": 1}


def test_list_searches_name_and_description(strategy_service):
    """Server-side search, case-insensitive, on name AND description —
    the Strategies page's search bar is a page of the matches."""
    from app.core.security import Principal
    strategy_service.create(StrategyCreate(
        name="BTST Stock Futs", description="daily overnight bet",
        files={"main.py": "print(1)"}), owner_id="u1")
    strategy_service.create(StrategyCreate(
        name="Breakout", description="intraday momentum",
        files={"main.py": "print(2)"}), owner_id="u1")
    principal = Principal("u1", "m1")

    hits = strategy_service.list(principal, query="btst")
    assert hits.total == 1
    assert hits.strategies[0].name == "BTST Stock Futs"
    # description match is also case-insensitive
    assert strategy_service.list(principal, query="MOMENTUM").total == 1
    # no match → an empty page, not an error
    miss = strategy_service.list(principal, query="zzz")
    assert miss.total == 0 and miss.count == 0
    # pagination runs over the MATCHES, not the whole set
    page = strategy_service.list(principal, query="o", page=1, page_size=1)
    assert page.total == 2 and page.count == 1 and page.pages == 2


def test_summary_discloses_unstaged_source_changes(strategy_service,
                                                   settings, monkeypatch):
    """The list page's lime Update button needs the truth: has the SAVED
    project moved on since the last deploy? Editing code after a deploy →
    source_changed; redeploying the saved code → clear again."""
    from app.services.deploy_service import DeployService
    import shutil as _shutil

    doc = strategy_service.create(StrategyCreate(
        name="Alpha", files={"main.py": "print('v1')\n"}))
    assert strategy_service.to_summary(doc).source_changed is False

    # deploy (offline — subprocess mocked, as in test_deploy.py)
    calls: list = []

    def fake_run(cmd, *args, **kwargs):
        if "venv" in cmd:
            from pathlib import Path
            bin_dir = Path(cmd[cmd.index("venv") + 1]) / "bin"
            bin_dir.mkdir(parents=True, exist_ok=True)
            (bin_dir / "python").write_text("#!/bin/sh\n")
            (bin_dir / "pip").write_text("#!/bin/sh\n")

        class _Result:
            returncode = 0
            stdout = ""
            stderr = ""

        return _Result()

    monkeypatch.setattr("app.services.deploy_service.subprocess.run", fake_run)
    monkeypatch.setattr(_shutil, "which", lambda name: "/usr/bin/python3")
    DeployService(settings, strategy_service).deploy(doc.strategy_id)
    assert strategy_service.to_summary(
        strategy_service.get(doc.strategy_id)).source_changed is False

    # the author saves a new version without deploying → the saved project
    # and the deployed snapshot diverge
    from app.models.strategy import CodeUpdate
    from app.services.code_service import CodeService
    code = CodeService(strategy_service.store, settings)
    code.save_code(doc.strategy_id, CodeUpdate(files={"main.py": "print('v2')\n"}))
    assert strategy_service.to_summary(
        strategy_service.get(doc.strategy_id)).source_changed is True


def test_allocation_is_required_for_user_created_strategies(strategy_service):
    """The virtual sub-account: nothing exists without capital. The API
    refuses a create without a positive allocation (the service itself
    allows None — copies are created internally, unallocated)."""
    from fastapi import HTTPException
    from app.api.strategies import create_strategy
    from app.core.security import Principal
    from app.models.strategy import StrategyCreate

    principal = Principal("u1", "m1")
    with pytest.raises(HTTPException) as exc:
        create_strategy(StrategyCreate(name="No capital",
                                       files={"main.py": "x=1"}),
                        principal=principal, svc=strategy_service)
    assert exc.value.status_code == 400
    assert "allocation" in str(exc.value.detail)

    doc = create_strategy(StrategyCreate(name="Funded", allocation=200000.0,
                                         files={"main.py": "x=1"}),
                          principal=principal, svc=strategy_service)
    assert doc.allocation == 200000.0


def test_legacy_documents_must_be_allocated_on_their_next_save(strategy_service):
    from fastapi import HTTPException
    from app.api.strategies import update_strategy
    from app.core.security import Principal
    from app.models.strategy import StrategyCreate, StrategyUpdate

    principal = Principal("u1", "m1")
    doc = strategy_service.create(StrategyCreate(name="Legacy",
                                                 files={"main.py": "x=1"}),
                                  owner_id="u1")
    assert doc.allocation is None
    with pytest.raises(HTTPException) as exc:
        update_strategy(doc.strategy_id, StrategyUpdate(name="Renamed"),
                        principal=principal, svc=strategy_service,
                        copy=_NoopCopy())
    assert exc.value.status_code == 400

    updated = update_strategy(doc.strategy_id,
                              StrategyUpdate(allocation=150000.0),
                              principal=principal, svc=strategy_service,
                              copy=_NoopCopy())
    assert updated.allocation == 150000.0


class _NoopCopy:
    def sync_entry(self, doc):
        return None


def test_unallocated_strategies_never_arm_schedules(strategy_service, settings):
    """A followed copy is born unallocated; its enabled schedules must not
    register until the follower assigns capital."""
    from app.services.scheduler_service import SchedulerService

    doc = strategy_service.create(StrategyCreate(name="Copy",
                                                 files={"main.py": "x=1"}),
                                  owner_id="u1")
    strategy_service.update(doc.strategy_id,
                            __import__("app.models.strategy",
                                       fromlist=["StrategyUpdate"]).StrategyUpdate(
                                enabled=True))
    sched = SchedulerService(settings, strategy_service=strategy_service)
    sched.create_schedule(doc.strategy_id, "hourly", "0 * * * *",
                          "Asia/Kolkata", True)
    assert sched.collect_enabled_schedules() == []

    strategy_service.update(doc.strategy_id,
                            __import__("app.models.strategy",
                                       fromlist=["StrategyUpdate"]).StrategyUpdate(
                                allocation=100000.0))
    assert len(sched.collect_enabled_schedules()) == 1


def test_paper_list_funds_derive_from_the_tradebook(strategy_service,
                                                    settings, fake_s3):
    """The strategies LIST reads the DFA passbook file — but a PAPER
    strategy has no passbook; its truth is the paper tradebook. The list
    must show the tradebook-derived available, matching the Funds tab
    (the two places used to disagree: list '—', tab a number)."""
    from app.models.strategy import StrategyCreate
    from app.storage.paper_store import PaperStore

    doc = strategy_service.create(StrategyCreate(
        name="Energy Mix", description="d", files={"main.py": "print(1)"},
        order_broker="paper", allocation=1_000_000.0))
    ps = PaperStore(storage=fake_s3, settings=settings)
    acct = ps.get(doc.owner_id or "", doc.strategy_id)
    acct["trades"] = [
        {"tag": f"{doc.strategy_id}-1", "ts": "2027-01-01T09:15:00+05:30",
         "symbol": "MCX:NATURALGAS26DECFUT", "side": "BUY",
         "quantity": 2, "price": 250.0, "charges": 50.0},
        {"tag": f"{doc.strategy_id}-1", "ts": "2027-01-01T12:00:00+05:30",
         "symbol": "MCX:NATURALGAS26DECFUT", "side": "SELL",
         "quantity": 2, "price": 260.0, "charges": 50.0},
    ]
    ps.put(doc.owner_id or "", doc.strategy_id, acct)

    listed = strategy_service.list(principal=None)
    mine = [x for x in listed.strategies if x.strategy_id == doc.strategy_id]
    assert mine, "the strategy must be listed"
    # BUY 2@250 then SELL 2@260 (x1250 multiplier): +24,900 - 100 charges
    assert mine[0].dfa_available == 1_024_900.0


def test_paper_list_funds_none_without_trades(strategy_service, settings):
    """A paper strategy with no fills has no tradebook truth yet — the list
    shows None, exactly like the Funds tab."""
    from app.models.strategy import StrategyCreate

    doc = strategy_service.create(StrategyCreate(
        name="Paper Quiet", description="d", files={"main.py": "print(1)"},
        order_broker="paper", allocation=1_000_000.0))
    listed = strategy_service.list(principal=None)
    mine = [x for x in listed.strategies if x.strategy_id == doc.strategy_id]
    assert mine[0].dfa_available is None


def test_live_list_funds_still_read_the_passbook(strategy_service, settings):
    """A live-broker strategy keeps reading the DFA passbook file."""
    import json
    from app.models.strategy import StrategyCreate

    doc = strategy_service.create(StrategyCreate(
        name="Live One", description="d", files={"main.py": "print(1)"},
        order_broker="dhan", allocation=500_000.0))
    path = settings.dfa_state_path(doc.strategy_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"balance": 480_000.0, "positions": {
        "MCX:X": {"reserve": 30_000.0}}}))
    listed = strategy_service.list(principal=None)
    mine = [x for x in listed.strategies if x.strategy_id == doc.strategy_id]
    assert mine[0].dfa_available == 450_000.0
