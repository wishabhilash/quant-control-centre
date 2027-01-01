"""Strategy CRUD orchestration and summary generation.

Coordinates the document store, code service, scheduler and process managers to
implement the create/edit/delete workflows (spec sections 5, 6).
"""
from __future__ import annotations

from typing import List, Optional

from app.core.config import Settings, get_settings
from app.core.logging import get_logger
from app.models.strategy import (
    CodeBlock,
    Configuration,
    Schedule,
    StrategyCreate,
    StrategyDocument,
    StrategyListResponse,
    StrategySummary,
    StrategyUpdate,
)
from app.services.code_service import CodeService
from app.storage.strategy_store import StrategyStore, StrategyNotFoundError


def ensure_access(principal, owner_id: Optional[str]) -> None:
    """Ownership check for a strategy document.

    Only the owner may reach a strategy — the operator's break-glass token does
    NOT bypass this. Administrative access to user data is an explicit, audited
    action (assign / claim), not an ambient capability: the platform's operator
    account must not casually browse every user's strategies.

    Documents created before user accounts existed (``owner_id=None``) belong to
    nobody and can only be claimed by an administrator.
    """
    if owner_id and principal is not None and owner_id == principal.user_id:
        return
    raise StrategyServiceError("you do not have access to this strategy")

log = get_logger("services.strategy")


class StrategyServiceError(Exception):
    pass


class StrategyService:
    def __init__(
        self,
        store: Optional[StrategyStore] = None,
        code_service: Optional[CodeService] = None,
        settings: Optional[Settings] = None,
    ):
        self.store = store or StrategyStore()
        self.code_service = code_service or CodeService(self.store)
        self.settings = settings or get_settings()

    # --- create -----------------------------------------------------------
    def create(self, req: StrategyCreate, owner_id: Optional[str] = None) -> StrategyDocument:
        existing = self.store._list_strategy_ids()
        strategy_id = self.store.generate_strategy_id(existing)
        code = self.code_service.encode_project(req.files)
        doc = StrategyDocument(
            strategy_id=strategy_id,
            name=req.name,
            description=req.description,
            enabled=req.enabled,
            owner_id=owner_id,
            allocation=req.allocation,
            order_broker=req.order_broker or "dhan",
            data_broker=req.data_broker or "fyers",
            allow_concurrent_runs=req.allow_concurrent_runs,
            code=code,
            configuration=Configuration(parameters=req.parameters),
            schedules=[],
        )
        return self.store.create_document(doc)

    # --- read -------------------------------------------------------------
    def get(self, strategy_id: str) -> StrategyDocument:
        try:
            return self.store.get_document(strategy_id)
        except StrategyNotFoundError as exc:
            raise StrategyServiceError(str(exc)) from exc

    def get_for_user(self, strategy_id: str, principal) -> StrategyDocument:
        """Load a strategy and enforce ownership (admin token sees everything)."""
        doc = self.get(strategy_id)
        ensure_access(principal, doc.owner_id)
        return doc

    def list(self, principal=None, page: int = 1,
             page_size: int = 10, query: Optional[str] = None) -> StrategyListResponse:
        """One page of the caller's strategies, most recently edited first
        (pagination without a deterministic order would show duplicates and
        gaps across pages). ``query`` filters server-side, case-insensitive,
        on name and description — the caller's page of matches."""
        docs = self.store.list_documents()
        if principal is not None:
            # Only the caller's own strategies — the operator account is not
            # given ambient access to everyone's data.
            docs = [d for d in docs if d.owner_id == principal.user_id]
        if query:
            needle = query.strip().lower()
            if needle:
                docs = [d for d in docs
                        if needle in (d.name or "").lower()
                        or needle in (d.description or "").lower()]
        docs.sort(key=lambda d: (d.updated_at or "", d.strategy_id),
                  reverse=True)
        total = len(docs)
        page = max(1, int(page or 1))
        page_size = max(1, min(int(page_size or 10), 200))
        pages = max(1, -(-total // page_size))
        # No clamping: a page beyond the end is EMPTY — the predictable
        # contract (the UI disables its own Prev/Next at the edges).
        slice_start = (page - 1) * page_size
        page_docs = docs[slice_start:slice_start + page_size]
        summaries = [self.to_summary(d) for d in page_docs]
        return StrategyListResponse(strategies=summaries, count=len(summaries),
                                    total=total, page=page,
                                    page_size=page_size, pages=pages)

    def list_unassigned(self) -> List[StrategyDocument]:
        """Strategies that belong to nobody (created before user accounts).

        Only an administrator may see and claim these.
        """
        return [d for d in self.store.list_documents() if not d.owner_id]

    def count_by_owner(self) -> dict:
        """How many strategies each user owns (operator overview)."""
        counts: dict = {}
        for d in self.store.list_documents():
            if d.owner_id:
                counts[d.owner_id] = counts.get(d.owner_id, 0) + 1
        return counts

    def assign_owner(self, strategy_id: str, owner_id: Optional[str]) -> StrategyDocument:
        """Assign a strategy to a user (or unassign it). Administrative action."""
        doc = self.get(strategy_id)
        doc.owner_id = owner_id
        updated = self.store.update_document(doc)
        log.info("strategy %s owner set to %s", strategy_id, owner_id)
        return updated

    # --- update -----------------------------------------------------------
    def update(self, strategy_id: str, patch: StrategyUpdate, if_match_etag: Optional[str] = None) -> StrategyDocument:
        doc = self.get(strategy_id)
        enabled_changed = False
        if patch.name is not None:
            doc.name = patch.name
        if patch.description is not None:
            doc.description = patch.description
        if patch.enabled is not None:
            doc.enabled = patch.enabled
            enabled_changed = True
        if patch.allocation is not None:
            doc.allocation = patch.allocation
        if patch.allocation_changed_at is not None:
            doc.allocation_changed_at = patch.allocation_changed_at
        if patch.allow_concurrent_runs is not None:
            doc.allow_concurrent_runs = patch.allow_concurrent_runs
        if patch.order_broker is not None:
            doc.order_broker = patch.order_broker
        if patch.data_broker is not None:
            doc.data_broker = patch.data_broker
        if patch.configuration is not None:
            doc.configuration = patch.configuration
        updated = self.store.update_document(doc, if_match_etag=if_match_etag)
        # Toggling ``enabled`` changes whether the strategy's schedules are
        # active, so keep the scheduler in sync (reconcile adds/removes jobs).
        if enabled_changed:
            sched = self._get_scheduler()
            if sched is not None:
                sched.reconcile(strategy_id)
        return updated

    # --- delete workflow (spec section 6) ---------------------------------
    def delete(self, strategy_id: str, force_stop: bool = False) -> dict:
        """Deletion workflow.

        1. disable cron schedules
        2. check running / stop if permitted
        3. ensure not managing live positions (guard — never auto-close)
        4. remove local files + venv
        5. delete S3 document

        Never cancels broker orders or closes broker positions automatically.
        """
        doc = self.get(strategy_id)
        steps = []

        # (1) disable schedules
        sched = self._get_scheduler()
        if sched is not None:
            for s in doc.schedules:
                sched.disable_schedule(strategy_id, s.schedule_id)
            sched.reconcile(strategy_id)
        steps.append("schedules_disabled")

        # (2) check running and stop if permitted
        proc = self._get_process_service()
        live_positions_guard = False
        if proc is not None:
            if proc.is_running(strategy_id):
                if force_stop:
                    proc.stop(strategy_id, graceful=True)
                    steps.append("stopped")
                else:
                    raise StrategyServiceError(
                        f"strategy {strategy_id} is running; pass force_stop to stop it first"
                    )
            live_positions_guard = proc.has_live_positions_guard(strategy_id)
            if live_positions_guard:
                log.warning("strategy %s has a live-positions guard; refusing to delete", strategy_id)
                raise StrategyServiceError("strategy manages live positions; resolve broker state before deleting")
        steps.append("live_positions_checked")

        # (4) remove local files + venv
        if proc is not None:
            proc.remove_local_resources(strategy_id)
        steps.append("local_resources_removed")

        # (5) delete S3 document
        self.store.delete_document(strategy_id)
        steps.append("document_deleted")

        log.info("deleted strategy %s steps=%s", strategy_id, steps)
        return {"strategy_id": strategy_id, "steps": steps,
                "live_positions_guard": live_positions_guard}

    # --- helpers ----------------------------------------------------------
    def to_summary(self, doc: StrategyDocument) -> StrategySummary:
        state = self.source_state(doc)
        return StrategySummary(
            strategy_id=doc.strategy_id,
            name=doc.name,
            description=doc.description,
            enabled=doc.enabled,
            deployment_status=doc.deployment.status,
            schedule_count=len(doc.schedules),
            next_scheduled_execution=self._next_execution(doc),
            last_deployed_at=doc.deployment.last_deployed_at,
            updated_at=doc.updated_at,
            # Copy-trading surfaces: the Strategies page toggle reads the
            # REAL state (it defaulted to False before — a published strategy
            # displayed "copy off" while it was live in the Universe).
            copy_trading=doc.copy_trading,
            copied=doc.copied_from is not None,
            allocation=doc.allocation,
            dfa_available=self._dfa_available(doc),
            order_broker=doc.order_broker,
            data_broker=doc.data_broker,
            source_changed=state["source_changed"],
            leader_updated=state["leader_updated"],
        )

    def paper_funds_state(self, doc: StrategyDocument) -> Optional[dict]:
        """A PAPER strategy's funds state, derived from the paper tradebook.

        For a paper broker there is no DFA passbook — the tradebook IS the
        truth (the Funds tab has always rebuilt from it). The strategies
        list reads the same derivation so the two places can never disagree.
        Returns None when the strategy has no fills yet.
        """
        import json
        from app.storage.paper_store import PaperStore
        from app.services.paper_broker_service import (MARGIN_PCT,
                                                       contract_multiplier)
        account = PaperStore(storage=self.store.storage,
                             settings=self.settings).get(
                                 doc.owner_id or "", doc.strategy_id)
        prefix = f"{doc.strategy_id}-"
        since = doc.allocation_changed_at
        fills = [t for t in account.get("trades", [])
                 if str(t.get("tag", "")).startswith(prefix)
                 and (not since or str(t.get("ts", "")) >= since)]
        if not fills:
            return None
        capital = float(doc.allocation or 0.0)
        cash = capital
        held: dict = {}       # symbol -> signed qty
        last_price: dict = {}  # symbol -> latest fill price
        margin_pct = MARGIN_PCT.get("MARGIN", 0.2)

        def _reserved() -> float:
            # The margin the open positions tie up — the SAME number the DFA
            # books (notional × margin pct), so the chart's reserved line
            # matches the Funds tab instead of a flat zero.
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
            # Cash moves by the CONTRACT value (MCX: one lot is 1,250 mmBtu,
            # so a ₹1 move is ₹1,250 per lot), exactly as the paper broker
            # books it.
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
        return {
            "balance": equity[-1]["balance"],
            "reserved": equity[-1]["reserved"],
            "available": equity[-1]["available"],
            "positions": {},
            "equity": equity,
            "needs_reconcile": False,
            "last_folded_date": None,
            "source": "paper-tradebook",
        }

    def _dfa_available(self, doc: StrategyDocument) -> Optional[float]:
        """The funds the list shows: for a PAPER strategy the tradebook-
        derived available (the Funds tab's source); for a live broker the
        passbook's remaining allocation (None when no passbook yet)."""
        import json
        if (doc.order_broker or "") == "paper":
            state = self.paper_funds_state(doc)
            if state is None:
                return None
            return round(float(state["available"]), 2)
        strategy_id = doc.strategy_id
        path = self.settings.dfa_state_path(strategy_id)
        if not path.exists():
            return None
        try:
            state = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        reserved = sum(float(p.get("reserve", 0.0))
                       for p in (state.get("positions") or {}).values())
        return round(float(state.get("balance", 0.0)) - reserved, 2)

    def source_state(self, doc: StrategyDocument) -> Dict[str, bool]:
        """The two update signals the workspace/list surface:
        - ``source_changed``: the SAVED project differs from the deployed
          snapshot (only a real deploy writes the snapshot pointer —
          ``last_deployed_at`` is the deploy signal).
        - ``leader_updated``: for a followed copy, the leader's saved
          project has moved on since the copy was made (the snapshot
          itself is frozen)."""
        source_changed = (
            doc.deployment.last_deployed_at is not None
            and self.store.document_hash(doc) != doc.deployment.source_hash)
        leader_updated = False
        if doc.copied_from is not None:
            try:
                leader = self.store.get_document(doc.copied_from.strategy_id)
                leader_updated = (self.store.document_hash(leader)
                                  != doc.copied_from.source_hash)
            except Exception:  # noqa: BLE001 — leader gone → nothing to pull
                leader_updated = False
        return {"source_changed": source_changed,
                "leader_updated": leader_updated}

    def _next_execution(self, doc: StrategyDocument) -> Optional[str]:
        sched = self._get_scheduler()
        if sched is None:
            return None
        nexts = [sched.next_execution(s) for s in doc.schedules if s.enabled]
        return min([n for n in nexts if n], default=None)

    def _get_scheduler(self):
        try:
            from app.services.scheduler_service import SchedulerService
            # Share this strategy service (and its store) so reconcile() operates
            # on the same documents we are editing.
            return SchedulerService(self.settings, strategy_service=self)
        except Exception:  # noqa: BLE001
            return None

    def _get_process_service(self):
        try:
            from app.services.process_service import ProcessService
            return ProcessService(self.settings)
        except Exception:  # noqa: BLE001
            return None
