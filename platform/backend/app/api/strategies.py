"""Strategy CRUD endpoints (spec section 14).

Every strategy belongs to the user who created it: the list is filtered by the
caller and every single-strategy route enforces ownership (the admin token
bypasses it).
"""
from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Response, status

from app.api.deps import (get_broker_service, get_copy_service,
                          get_deploy_service, get_dfa_reconcile_service,
                          get_process_service, get_strategy_service)
from app.core.security import (Principal, get_current_user,
                               require_admin, require_auth)
from app.models.strategy import (
    StrategyCreate,
    StrategyDocument,
    StrategyListResponse,
    StrategyUpdate,
)
from typing import TYPE_CHECKING, Optional

from app.services.strategy_service import StrategyService, StrategyServiceError

if TYPE_CHECKING:
    from app.services.copy_service import CopyService
    from app.services.deploy_service import DeployService

router = APIRouter(prefix="/strategies", tags=["strategies"], dependencies=[Depends(require_auth)])


@router.get("", response_model=StrategyListResponse)
def list_strategies(page: int = 1, page_size: int = 10,
                    query: Optional[str] = None,
                    principal: Principal = Depends(get_current_user),
                    svc: StrategyService = Depends(get_strategy_service)) -> StrategyListResponse:
    return svc.list(principal, page=page, page_size=page_size, query=query)


@router.get("/{strategy_id}/source-state")
def source_state(strategy_id: str,
                 principal: Principal = Depends(get_current_user),
                 svc: StrategyService = Depends(get_strategy_service)) -> dict:
    """The workspace header's update signals: does the saved project differ
    from the deployed snapshot (deploy the update), and — for a followed
    copy — has the leader's project moved on since the copy (pull it)."""
    try:
        doc = svc.get_for_user(strategy_id, principal)
    except StrategyServiceError as exc:
        raise HTTPException(status.HTTP_403_FORBIDDEN if "access" in str(exc)
                            else status.HTTP_404_NOT_FOUND, str(exc)) from exc
    return svc.source_state(doc)


@router.post("/{strategy_id}/copy-trading")
def set_copy_trading(strategy_id: str, body: dict,
                     principal: Principal = Depends(get_current_user),
                     svc: StrategyService = Depends(get_strategy_service),
                     copy: "CopyService" = Depends(get_copy_service)) -> dict:
    """The LEADER opts a strategy in (or out) of the copy-trading Universe.

    Owner-only. A copied strategy cannot itself be offered (no chains)."""
    from app.services.copy_service import CopyError

    try:
        doc = svc.get_for_user(strategy_id, principal)
    except StrategyServiceError as exc:
        raise HTTPException(status.HTTP_403_FORBIDDEN if "access" in str(exc)
                            else status.HTTP_404_NOT_FOUND, str(exc)) from exc
    try:
        return copy.set_copy_trading(strategy_id, bool(body.get("enabled")))
    except CopyError as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(exc)) from exc


@router.post("/{strategy_id}/pull-leader-update")
def pull_leader_update(strategy_id: str,
                       principal: Principal = Depends(get_current_user),
                       svc: StrategyService = Depends(get_strategy_service),
                       copy: "CopyService" = Depends(get_copy_service),
                       deploy: "DeployService" = Depends(get_deploy_service)) -> dict:
    """A FOLLOWER pulls the leader's latest project into their copy and
    deploys it — one click. The frozen snapshot never moves on its own
    (the leader's updates do NOT propagate); this is the follower's
    deliberate pull. Owner-only; the leader's source code is written into
    the copy, never displayed."""
    from app.services.copy_service import CopyError

    try:
        svc.get_for_user(strategy_id, principal)
    except StrategyServiceError as exc:
        raise HTTPException(status.HTTP_403_FORBIDDEN if "access" in str(exc)
                            else status.HTTP_404_NOT_FOUND, str(exc)) from exc
    try:
        return copy.pull_leader_update(strategy_id, principal.user_id,
                                       deploy_service=deploy)
    except CopyError as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(exc)) from exc


@router.post("/{strategy_id}/follow", status_code=status.HTTP_201_CREATED)
def follow_strategy(strategy_id: str,
                    principal: Principal = Depends(get_current_user),
                    copy: "CopyService" = Depends(get_copy_service)) -> dict:
    """Follow a strategy = the platform creates YOUR OWN copy of it.

    The compliant model (run the algo for the user, under their control):
    a deep copy of the leader's project — disabled, with the leader's
    schedules as DISABLED drafts — owned by you, with YOUR broker tokens
    injected at run time, YOUR tick claims and YOUR logs. The leader's
    source code is never shown to you. Control: deploy, schedules, halt,
    kill switch — like any strategy of your own."""
    try:
        return copy.follow(strategy_id, principal.user_id)
    except CopyError as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(exc)) from exc
    except StrategyServiceError as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, str(exc)) from exc


@router.post("", response_model=StrategyDocument, status_code=status.HTTP_201_CREATED)
def create_strategy(req: StrategyCreate, principal: Principal = Depends(get_current_user),
                    svc: StrategyService = Depends(get_strategy_service)) -> StrategyDocument:
    # The virtual sub-account: a strategy must declare its capital at birth —
    # nothing exists without an allocation (the DFA gates every entry on it).
    if req.allocation is None or float(req.allocation) <= 0:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            "allocation is required: set the strategy's initial capital (₹)")
    # New strategies start on PAPER — the Go-live control flips the broker
    # once the strategy has proven itself.
    if req.order_broker is None:
        req = req.model_copy(update={"order_broker": "paper"})
    return svc.create(req, owner_id=None if principal.is_admin else principal.user_id)


@router.get("/positions")
def live_positions(principal: Principal = Depends(get_current_user),
                   svc: StrategyService = Depends(get_strategy_service)) -> dict:
    """Open positions across the caller's strategies (from the DFA passbooks).

    The Funds tab is per-strategy; this is the cross-strategy view the
    Dashboard's Positions panel uses. Symbols are platform notation, so the
    frontend can mark them to the live tick feed directly."""
    import json

    from app.storage.paper_store import PaperStore

    paper_store = PaperStore(storage=svc.store.storage, settings=svc.settings)
    out = []
    for doc in svc.list(principal=principal, page_size=1000).strategies:
        if doc.order_broker == "paper":
            # The paper broker keeps ONE book per strategy — read it directly,
            # so two paper strategies never net into one position. The list
            # returns summaries (no owner), so resolve it from the document.
            try:
                owner = svc.get(doc.strategy_id).owner_id or principal.user_id
            except Exception:  # noqa: BLE001 — fall back to the caller
                owner = principal.user_id
            account = paper_store.get(owner, doc.strategy_id)
            for sym, pos in (account.get("positions") or {}).items():
                qty = int(pos.get("qty", 0) or 0)
                if qty == 0:
                    continue
                out.append({"strategy_id": doc.strategy_id,
                            "strategy_name": doc.name, "broker": "paper",
                            "symbol": sym, "qty": qty,
                            "avg_price": float(pos.get("avg_price", 0.0) or 0.0),
                            "reserve": 0.0})
            continue
        path = svc.settings.dfa_state_path(doc.strategy_id)
        if not path.exists():
            continue
        try:
            state = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        for sym, pos in (state.get("positions") or {}).items():
            qty = int(pos.get("qty", 0) or 0)
            if qty == 0:
                continue
            out.append({"strategy_id": doc.strategy_id, "strategy_name": doc.name,
                        "broker": doc.order_broker,
                        "symbol": sym, "qty": qty,
                        "avg_price": float(pos.get("avg_price", 0.0) or 0.0),
                        "reserve": float(pos.get("reserve", 0.0) or 0.0)})
    return {"positions": out}


@router.get("/closed-trades")
def closed_trades(date: str | None = None,
                  principal: Principal = Depends(get_current_user),
                  svc: StrategyService = Depends(get_strategy_service)) -> dict:
    """Realized trades across the caller's strategies — TODAY's (IST) EXITs.

    The DFA passbook's trade ledger is the strategy's own record of every
    entry/exit; this returns today's EXITs (the round-trips), newest first.
    Pass ``?date=YYYY-MM-DD`` to look at another IST day."""
    import datetime as _dt
    import json
    import zoneinfo

    ist = zoneinfo.ZoneInfo("Asia/Kolkata")
    day = date or _dt.datetime.now(ist).strftime("%Y-%m-%d")

    def _ist_day(ts) -> str:
        if not ts:
            return ""
        try:
            dt = _dt.datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=_dt.timezone.utc)
            return dt.astimezone(ist).strftime("%Y-%m-%d")
        except ValueError:
            return str(ts)[:10]

    out = []
    for doc in svc.list(principal=principal, page_size=1000).strategies:
        path = svc.settings.dfa_state_path(doc.strategy_id)
        if not path.exists():
            continue
        try:
            state = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        for t in (state.get("trades") or []):
            if t.get("kind") != "EXIT":
                continue
            if _ist_day(t.get("ts")) != day:
                continue
            out.append({"strategy_id": doc.strategy_id,
                        "strategy_name": doc.name,
                        "broker": doc.order_broker,
                        "ts": t.get("ts"),
                        "symbol": t.get("symbol"),
                        "qty": t.get("qty"),
                        "price": t.get("price"),
                        "avg_price": t.get("avg_price"),
                        "realized": t.get("realized")})
    out.sort(key=lambda t: str(t.get("ts") or ""), reverse=True)
    return {"trades": out[:200], "date": day}


@router.get("/{strategy_id}", response_model=StrategyDocument)
def get_strategy(strategy_id: str, response: Response,
                 principal: Principal = Depends(get_current_user),
                 svc: StrategyService = Depends(get_strategy_service)) -> StrategyDocument:
    try:
        doc = svc.get_for_user(strategy_id, principal)
    except StrategyServiceError as exc:
        raise HTTPException(status.HTTP_403_FORBIDDEN if "access" in str(exc)
                            else status.HTTP_404_NOT_FOUND, str(exc)) from exc
    # Expose the S3 ETag as a transport header so clients can use conditional
    # (If-Match) writes to detect concurrent edits (spec 8). It is not stored
    # in the document, so the S3 JSON schema is untouched (spec 1, 5).
    etag = svc.store.get_etag(strategy_id)
    if etag:
        response.headers["ETag"] = etag
    return doc


@router.put("/{strategy_id}", response_model=StrategyDocument)
def update_strategy(strategy_id: str, patch: StrategyUpdate,
                   principal: Principal = Depends(get_current_user),
                   svc: StrategyService = Depends(get_strategy_service),
                   copy: "CopyService" = Depends(get_copy_service),
                   brokers=Depends(get_broker_service)) -> StrategyDocument:
    try:
        existing = svc.get_for_user(strategy_id, principal)  # ownership check
        # Legacy documents (and unallocated copies) must be allocated on
        # their next save — the DFA cannot gate an unallocated strategy.
        if patch.allocation is None and existing.allocation is None:
            raise HTTPException(
                status.HTTP_400_BAD_REQUEST,
                "allocation is required: set the strategy's initial capital (₹)")
        # A change to the sub-account's terms starts a FRESH book: archive
        # the passbook (same rule as the order-broker switch). Never with a
        # position open — the old book is its only record.
        if (patch.allocation is not None
                and float(patch.allocation) != float(existing.allocation or 0)):
            import json
            trade_path = (svc.settings.strategies_dir_path() / strategy_id
                          / "trade_state.json")
            if trade_path.exists():
                try:
                    trade = json.loads(trade_path.read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    trade = {}
                active = trade.get("active_trade") or {}
                if active and active.get("status") != "CLOSED":
                    raise HTTPException(
                        status.HTTP_409_CONFLICT,
                        f"a trade is open ({active.get('fyers_symbol')} — "
                        f"{active.get('status')}) — close it before changing "
                        "the allocation")
            state_path = svc.settings.dfa_state_path(strategy_id)
            if state_path.exists():
                state_path.replace(state_path.with_name(
                    f"dfa_state.alloc-{int(float(existing.allocation or 0))}.bak"))
            import datetime as _dt
            patch.allocation_changed_at = _dt.datetime.now(
                _dt.timezone.utc).replace(microsecond=0).isoformat().replace(
                    "+00:00", "Z")
        # The order broker rides the normal Save too: validate the target,
        # refuse with a trade open, archive the old book on a change.
        if patch.order_broker is not None and patch.order_broker != existing.order_broker:
            _apply_order_broker_change(svc, brokers, existing, patch.order_broker)
        if patch.data_broker is not None and patch.data_broker != existing.data_broker:
            _require_broker_connected(brokers, existing, patch.data_broker)
        doc = svc.update(strategy_id, patch)
    except StrategyServiceError as exc:
        raise HTTPException(status.HTTP_403_FORBIDDEN if "access" in str(exc)
                            else status.HTTP_404_NOT_FOUND, str(exc)) from exc
    # Marketplace: keep the offering's name/description current (best-effort
    # — the hourly rebuild is the backstop for cosmetic drift).
    try:
        copy.sync_entry(doc)
    except Exception:  # noqa: BLE001
        pass
    return doc


@router.delete("/{strategy_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_strategy(strategy_id: str, force_stop: bool = False,
                    principal: Principal = Depends(get_current_user),
                    svc: StrategyService = Depends(get_strategy_service),
                    copy: "CopyService" = Depends(get_copy_service)):
    try:
        svc.get_for_user(strategy_id, principal)  # ownership check
        result = svc.delete(strategy_id, force_stop=force_stop)
    except StrategyServiceError as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, str(exc)) from exc
    # Marketplace cleanup: the deleted strategy's offering and any follower
    # copies of it leave the index (best-effort — the hourly rebuild is the
    # backstop).
    try:
        copy.on_strategy_deleted(strategy_id)
    except Exception:  # noqa: BLE001
        pass
    return {"deleted": True, **result}


@router.get("/{strategy_id}/funds")
def strategy_funds(strategy_id: str,
                   principal: Principal = Depends(get_current_user),
                   svc: StrategyService = Depends(get_strategy_service)) -> dict:
    """The strategy's DFA passbook (its virtual sub-account), read from the
    runtime file the session maintains. Owner-only."""
    import json

    try:
        doc = svc.get_for_user(strategy_id, principal)
    except StrategyServiceError as exc:
        raise HTTPException(status.HTTP_403_FORBIDDEN if "access" in str(exc)
                            else status.HTTP_404_NOT_FOUND, str(exc)) from exc
    path = svc.settings.dfa_state_path(strategy_id)
    state = None
    if path.exists():
        try:
            state = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            state = None

    # PAPER: the broker's tradebook is the truth — derive the equity series
    # (and the balance) from it, so the chart survives venue switches and
    # always matches the trades below it.
    if doc.order_broker == "paper":
        from app.storage.paper_store import PaperStore
        from app.services.paper_broker_service import (MARGIN_PCT,
                                                       contract_multiplier)
        account = PaperStore(storage=svc.store.storage,
                             settings=svc.settings).get(
                                 doc.owner_id or "", strategy_id)
        prefix = f"{strategy_id}-"
        since = doc.allocation_changed_at
        fills = [t for t in account.get("trades", [])
                 if str(t.get("tag", "")).startswith(prefix)
                 and (not since or str(t.get("ts", "")) >= since)]
        if fills:
            capital = float(doc.allocation or 0.0)
            cash = capital
            held: dict = {}       # symbol -> signed qty
            last_price: dict = {}  # symbol -> latest fill price
            margin_pct = MARGIN_PCT.get("MARGIN", 0.2)

            def _reserved() -> float:
                # The margin the open positions tie up — the SAME number the
                # DFA books (notional × margin pct), so the chart's reserved
                # line matches the Funds tab instead of a flat zero.
                return round(sum(
                    abs(q) * last_price.get(sym, 0.0)
                    * contract_multiplier(sym) * margin_pct
                    for sym, q in held.items() if q), 2)

            equity = [{"ts": fills[0].get("ts"), "balance": round(capital, 2),
                       "reserved": 0.0, "available": round(capital, 2)}]
            for t in fills:
                qty = int(t.get("quantity") or 0)
                price = float(t.get("price") or 0.0)
                charges = float(t.get("charges") or 0.0)
                symbol = str(t.get("symbol", ""))
                multiplier = contract_multiplier(symbol)
                # Cash moves by the CONTRACT value (MCX: one lot is 1,250
                # mmBtu, so a ₹1 move is ₹1,250 per lot), exactly as the
                # paper broker books it.
                if t.get("side") == "BUY":
                    cash -= price * qty * multiplier + charges
                    held[symbol] = held.get(symbol, 0) + qty
                else:
                    cash += price * qty * multiplier - charges
                    held[symbol] = held.get(symbol, 0) - qty
                last_price[symbol] = price
                # MARK-TO-MARKET: equity = cash + the open positions' value at
                # the latest price. A buy converts cash into a position (no
                # sawtooth); only P&L and charges move the curve.
                mtm = sum(q * last_price[sym] * contract_multiplier(sym)
                          for sym, q in held.items() if q)
                reserved = _reserved()
                equity.append({"ts": t.get("ts"),
                               "balance": round(cash + mtm, 2),
                               "reserved": reserved,
                               "available": round(cash + mtm - reserved, 2)})
            final = equity[-1]["balance"]
            state = {
                "balance": final, "reserved": equity[-1]["reserved"],
                "available": equity[-1]["available"],
                "positions": (state or {}).get("positions") or {},
                "equity": equity,
                "needs_reconcile": bool((state or {}).get("needs_reconcile")),
                "last_folded_date": (state or {}).get("last_folded_date"),
                "source": "paper-tradebook",
            }

    if state is None:
        return {"strategy_id": strategy_id, "allocation": doc.allocation,
                "state": None}
    positions = state.get("positions") or {}
    if positions:
        reserved = round(sum(float(p.get("reserve", 0.0))
                             for p in positions.values()), 2)
    else:
        # No passbook positions (a fresh/missing passbook): the paper branch
        # already derived the reserve from the tradebook — use it rather than
        # reporting a misleading zero.
        reserved = round(float(state.get("reserved", 0.0)), 2)
    balance = float(state.get("balance", 0.0))
    return {"strategy_id": strategy_id, "allocation": doc.allocation,
            "state": {"balance": balance, "reserved": reserved,
                      "available": round(balance - reserved, 2),
                      "positions": positions,
                      "equity": state.get("equity") or [],
                      "needs_reconcile": bool(state.get("needs_reconcile")),
                      "last_folded_date": state.get("last_folded_date")}}


@router.post("/{strategy_id}/reconcile")
def reconcile_strategy_funds(strategy_id: str,
                             principal: Principal = Depends(get_current_user),
                             svc: StrategyService = Depends(get_strategy_service),
                             reconcile=Depends(get_dfa_reconcile_service)) -> dict:
    """Run the DFA reconcile for ONE strategy now (fold today's exact charges,
    check drift). Owner-scoped: it reads the owner's broker records."""
    try:
        doc = svc.get_for_user(strategy_id, principal)
    except StrategyServiceError as exc:
        raise HTTPException(status.HTTP_403_FORBIDDEN if "access" in str(exc)
                            else status.HTTP_404_NOT_FOUND, str(exc)) from exc
    return reconcile.reconcile_strategy(doc)


@router.post("/{strategy_id}/funds/clear-reconcile")
def clear_reconcile_flag(strategy_id: str,
                         _: None = Depends(require_admin),
                         svc: StrategyService = Depends(get_strategy_service)) -> dict:
    """Operator-only: clear a `needs_reconcile` flag after the position has
    been verified by hand. The passbook itself is left as-is."""
    import json
    from app.core.config import get_settings

    path = svc.settings.dfa_state_path(strategy_id)
    if not path.exists():
        raise HTTPException(status.HTTP_404_NOT_FOUND,
                            "no passbook for this strategy")
    try:
        state = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST,
                            "passbook unreadable") from exc
    state.pop("needs_reconcile", None)
    state.pop("needs_reconcile_reason", None)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, indent=2), encoding="utf-8")
    tmp.replace(path)
    return {"strategy_id": strategy_id, "needs_reconcile": False}


def _require_broker_connected(brokers, doc, broker: str) -> None:
    if broker == "paper":
        return
    conn = brokers.store.get(doc.owner_id or "", broker)
    if conn is None or conn.status != "connected":
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            f"{broker} is not connected for this account — connect it in "
            "the Brokers tab first")


def _apply_order_broker_change(svc, brokers, doc, target: str) -> None:
    """Validate + archive the passbook when the ORDER broker changes."""
    import json
    from app.brokers import SUPPORTED_BROKERS

    if target not in SUPPORTED_BROKERS:
        raise HTTPException(status.HTTP_400_BAD_REQUEST,
                            f"unknown broker {target!r}")
    _require_broker_connected(brokers, doc, target)
    trade_path = (svc.settings.strategies_dir_path() / doc.strategy_id
                  / "trade_state.json")
    if trade_path.exists():
        try:
            trade = json.loads(trade_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            trade = {}
        active = trade.get("active_trade") or {}
        if active and active.get("status") != "CLOSED":
            raise HTTPException(
                status.HTTP_409_CONFLICT,
                f"a trade is open ({active.get('fyers_symbol')} — "
                f"{active.get('status')}) — close it before switching broker")
    state_path = svc.settings.dfa_state_path(doc.strategy_id)
    if state_path.exists():
        state_path.replace(state_path.with_name(
            f"dfa_state.{doc.order_broker}.bak"))


@router.post("/{strategy_id}/dfa/reset")
def reset_dfa(strategy_id: str, force: bool = False,
              principal: Principal = Depends(get_current_user),
              svc: StrategyService = Depends(get_strategy_service),
              process=Depends(get_process_service)) -> dict:
    """Reset the strategy's virtual sub-account.

    Archives the passbook so the next run starts from the allocation again.
    Refused while the strategy is running (the process holds the passbook in
    memory and would write it straight back) and while a position is open —
    the passbook is its only record. ``force`` overrides the position guard
    for a PAPER passbook only (a phantom/stuck book); a live book is never
    force-reset, because the broker still holds the position."""
    import datetime as _dt
    import json

    try:
        doc = svc.get_for_user(strategy_id, principal)   # ownership check
    except StrategyServiceError as exc:
        raise HTTPException(status.HTTP_403_FORBIDDEN if "access" in str(exc)
                            else status.HTTP_404_NOT_FOUND, str(exc)) from exc
    if process.is_running(strategy_id):
        raise HTTPException(status.HTTP_409_CONFLICT,
                            "the strategy is running — stop it before resetting "
                            "the passbook")
    path = svc.settings.dfa_state_path(strategy_id)
    if not path.exists():
        raise HTTPException(status.HTTP_404_NOT_FOUND,
                            "no passbook for this strategy")
    try:
        state = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST,
                            "passbook unreadable") from exc
    open_positions = {sym: pos for sym, pos in (state.get("positions") or {}).items()
                      if int(pos.get("qty", 0) or 0) != 0}
    if open_positions:
        held = ", ".join(f"{sym} {pos.get('qty')}"
                         for sym, pos in open_positions.items())
        if not force:
            raise HTTPException(
                status.HTTP_409_CONFLICT,
                f"a position is open ({held}) — close it before resetting "
                "the passbook (or force-reset a paper passbook)")
        if doc.order_broker != "paper":
            raise HTTPException(
                status.HTTP_409_CONFLICT,
                f"a position is open ({held}) on a live broker — close it "
                "before resetting the passbook")
    stamp = _dt.datetime.now(_dt.timezone.utc).strftime("%Y%m%d-%H%M%S")
    archived = path.with_name(f"dfa_state.reset-{stamp}.bak")
    path.replace(archived)
    return {"strategy_id": strategy_id, "reset": True,
            "archived": archived.name}


@router.post("/{strategy_id}/order-broker")
def set_order_broker(strategy_id: str, body: dict,
              principal: Principal = Depends(get_current_user),
              svc: StrategyService = Depends(get_strategy_service),
              brokers=Depends(get_broker_service)) -> dict:
    """Go live / switch to paper — the ONE deliberate order-broker action.

    Validates the target broker is connected and no trade is open, archives
    the old passbook (paper results are retired, not lost), then sets the
    strategy's order broker. The runner injects it as config["order_broker"] on the next
    launch; the strategy never reads a config parameter for this."""
    import json
    from app.brokers import SUPPORTED_BROKERS
    from app.core.config import get_settings

    target = str(body.get("order_broker", "")).strip()
    data_target = str(body.get("data_broker", "")).strip()
    if target and target not in SUPPORTED_BROKERS:
        raise HTTPException(status.HTTP_400_BAD_REQUEST,
                            f"unknown broker {target!r}")
    if data_target and data_target not in SUPPORTED_BROKERS:
        raise HTTPException(status.HTTP_400_BAD_REQUEST,
                            f"unknown data broker {data_target!r}")
    try:
        doc = svc.get_for_user(strategy_id, principal)
    except StrategyServiceError as exc:
        raise HTTPException(status.HTTP_403_FORBIDDEN if "access" in str(exc)
                            else status.HTTP_404_NOT_FOUND, str(exc)) from exc

    order_changed = bool(target) and target != doc.order_broker
    if order_changed:
        _apply_order_broker_change(svc, brokers, doc, target)
    if data_target:
        _require_broker_connected(brokers, doc, data_target)

    patch = StrategyUpdate()
    if target:
        patch.order_broker = target
    if data_target:
        patch.data_broker = data_target
    updated = svc.update(strategy_id, patch)
    return {"strategy_id": strategy_id, "order_broker": updated.order_broker,
            "data_broker": updated.data_broker}


@router.get("/{strategy_id}/trades")
def strategy_trades(strategy_id: str,
                    principal: Principal = Depends(get_current_user),
                    svc: StrategyService = Depends(get_strategy_service)) -> dict:
    """The strategy's tradebook. Paper strategies read the paper broker's
    tradebook (tag-attributed); live strategies return [] for now (their
    fills live at the broker and are joined by the reconcile)."""
    from app.storage.paper_store import PaperStore

    try:
        doc = svc.get_for_user(strategy_id, principal)
    except StrategyServiceError as exc:
        raise HTTPException(status.HTTP_403_FORBIDDEN if "access" in str(exc)
                            else status.HTTP_404_NOT_FOUND, str(exc)) from exc
    if doc.order_broker != "paper":
        return {"strategy_id": strategy_id, "trades": []}
    account = PaperStore(storage=svc.store.storage,
                         settings=svc.settings).get(doc.owner_id or "",
                                                    strategy_id)
    prefix = f"{strategy_id}-"
    trades = [t for t in account.get("trades", [])
              if str(t.get("tag", "")).startswith(prefix)]
    return {"strategy_id": strategy_id, "trades": trades}


@router.get("/{strategy_id}/paper-account")
def strategy_paper_account(strategy_id: str,
                           principal: Principal = Depends(get_current_user),
                           svc: StrategyService = Depends(get_strategy_service)) -> dict:
    """The paper broker's account (cash + positions) for a paper strategy."""
    from app.storage.paper_store import PaperStore

    try:
        doc = svc.get_for_user(strategy_id, principal)
    except StrategyServiceError as exc:
        raise HTTPException(status.HTTP_403_FORBIDDEN if "access" in str(exc)
                            else status.HTTP_404_NOT_FOUND, str(exc)) from exc
    if doc.order_broker != "paper":
        return {"strategy_id": strategy_id, "paper": None}
    account = PaperStore(storage=svc.store.storage,
                         settings=svc.settings).get(doc.owner_id or "",
                                                    strategy_id)
    return {"strategy_id": strategy_id,
            "paper": {"cash": float(account.get("cash", 0.0)),
                      "capital": float(svc.settings.paper_capital),
                      "positions": account.get("positions") or {}}}
