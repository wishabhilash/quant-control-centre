"""System health endpoints (spec section 14)."""
from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, status

from app import __version__
from app.api.deps import get_log_service, get_process_service, get_scheduler_service, get_store
from app.core.config import Settings, get_settings
from app.core.security import require_auth
from app.models.system import HealthResponse, SchedulerStatus, StorageStatus
from app.services.log_service import LogService
from app.services.process_service import ProcessService
from app.services.scheduler_service import SchedulerService
from app.storage.strategy_store import StrategyStore

router = APIRouter(prefix="/system", tags=["system"], dependencies=[Depends(require_auth)])


@router.get("/health", response_model=HealthResponse)
def health(settings: Settings = Depends(get_settings)) -> HealthResponse:
    return HealthResponse(status="ok", environment=settings.environment, version=__version__,
                          checks={"s3": "configured", "scheduler": "ok"})


@router.get("/storage", response_model=StorageStatus)
def storage(store: StrategyStore = Depends(get_store),
            settings: Settings = Depends(get_settings)) -> StorageStatus:
    reachable = store.storage.check_connectivity()
    return StorageStatus(reachable=reachable, bucket=settings.s3_bucket, region=settings.region,
                        endpoint_url=settings.s3_endpoint_url,
                        detail="ok" if reachable else "unreachable")


@router.get("/scheduler/preview")
def scheduler_preview(cron: str, timezone: str | None = None, count: int = 5,
                      svc: SchedulerService = Depends(get_scheduler_service)) -> dict:
    """Preview the upcoming runs of a cron expression (before it is saved).

    Like AWS EventBridge's "next occurrences" list: the editor shows what a
    cron expression actually means (including the day-of-week surprises —
    ``1-5`` is Monday–Friday, so it never fires on a weekend).
    """
    try:
        runs = svc.upcoming(cron, timezone, count)
    except ValueError as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(exc))
    return {"cron": cron, "timezone": timezone or svc.settings.default_timezone,
            "runs": runs}


@router.get("/scheduler", response_model=SchedulerStatus)
def scheduler(svc: SchedulerService = Depends(get_scheduler_service),
              settings: Settings = Depends(get_settings)) -> SchedulerStatus:
    enabled = svc.collect_enabled_schedules()
    runner_python, runner_script = svc.runner_paths()
    sched = svc.strategy_scheduler
    active = sched.enabled and not settings.scheduler_dry_run
    scheduled = svc.scheduled_overview()
    # Explain the scheduler state: dry-run keeps schedules stored in S3 but
    # fires nothing; when active, the last reconcile outcome is summarised.
    if not active:
        detail = "dry-run (schedules stay in S3; the in-process scheduler is not running)"
    else:
        last = svc.last_reconcile or {}
        detail = f"APScheduler running — {len(scheduled)} job(s) scheduled"
        skipped = last.get("skipped") or []
        if skipped:
            detail += (f"; {len(skipped)} schedule(s) skipped: invalid cron "
                       f"({', '.join(s.get('schedule_id', '?') for s in skipped)})")
        elif last:
            detail += (f"; last reconcile: {last.get('added', 0)} added, "
                       f"{last.get('removed', 0)} removed")
    return SchedulerStatus(active=active,
                           mode="apscheduler" if active else "dry_run",
                           managed_schedule_count=len(enabled),
                           scheduled_jobs=len(scheduled),
                           job_store=str(sched.job_store_path) if active else None,
                           runner_python=runner_python,
                           runner_script=runner_script,
                           strategies_dir=str(settings.strategies_dir_path()),
                           detail=detail)


# --- symbol masters ----------------------------------------------------------
@router.get("/symbol-masters")
def symbol_masters(settings: Settings = Depends(get_settings),
                   store: StrategyStore = Depends(get_store)) -> dict:
    """The CONSOLIDATED quant symbol master — the only file strategies use.

    The raw per-broker vendor masters stay in S3 as the job's inputs (and
    the audit trail); they are not surfaced here."""
    from app.services.symbol_master_service import SymbolMasterService

    svc = SymbolMasterService(settings, storage=store.storage)
    info = svc.latest_info("quant") or {"broker": "quant", "key": None,
                                        "date": None, "size_bytes": None,
                                        "updated_at": None}
    return {"brokers": [info]}


@router.get("/symbol-masters/{broker}/download")
def download_symbol_master(broker: str,
                           settings: Settings = Depends(get_settings),
                           store: StrategyStore = Depends(get_store)):
    """The newest master's bytes (the browser downloads it as a .csv.gz)."""
    from fastapi import Response
    from app.services.symbol_master_service import SymbolMasterService

    svc = SymbolMasterService(settings, storage=store.storage)
    body = svc.get_body(broker)
    if body is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND,
                            f"no symbol master stored for {broker!r}")
    key = svc.latest_key(broker)
    filename = (key or f"symbol-master-{broker}").rsplit("/", 1)[-1]
    return Response(content=body, media_type="application/gzip",
                    headers={"Content-Disposition":
                             f'attachment; filename="{filename}"'})


@router.post("/symbol-masters/{broker}/refresh")
def refresh_symbol_master(broker: str,
                          settings: Settings = Depends(get_settings),
                          store: StrategyStore = Depends(get_store)) -> dict:
    """Re-download and recreate ONE broker's master right now (the row's ↻).
    Public data, authenticated callers only — the job itself needs no
    credentials, and a failure never touches the stored object.

    ``quant`` is the CONSOLIDATED master: it is not downloaded, it is built
    from the two broker masters — so its refresh re-downloads both, then
    rebuilds the join."""
    from app.services.symbol_master_service import (SymbolMasterError,
                                                    SymbolMasterService)

    svc = SymbolMasterService(settings, storage=store.storage)
    try:
        if broker == "quant":
            svc.refresh_all()
            return svc.build_quant_master()
        result = svc.refresh(broker)
    except SymbolMasterError as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(exc)) from exc
    if result.get("status") != "updated":
        raise HTTPException(status.HTTP_502_BAD_GATEWAY,
                            result.get("error", "download failed"))
    return result


# --- the quant-client skill (a repo artifact, not an S3 object) --------------
def _client_dir():
    """The bundled quant-client directory (same resolution as the deploy)."""
    from pathlib import Path
    from app.core.config import get_settings as _gs
    s = _gs()
    if s.client_package_dir is not None:
        return Path(s.client_package_dir)
    return Path(__file__).resolve().parents[3] / "client"


def _skill_info() -> dict:
    import re
    from pathlib import Path
    client = _client_dir()
    skill = client / "SKILL.md"
    version = None
    pyproject = client / "pyproject.toml"
    if pyproject.exists():
        m = re.search(r'^version\s*=\s*"([^"]+)"', pyproject.read_text(),
                      re.MULTILINE)
        version = m.group(1) if m else None
    if not skill.exists():
        return {"name": "quant-client-skill", "version": version,
                "size_bytes": None, "updated_at": None}
    st = skill.stat()
    import datetime as dt
    return {"name": "quant-client-skill", "version": version,
            "size_bytes": st.st_size,
            "updated_at": dt.datetime.fromtimestamp(
                st.st_mtime, dt.timezone.utc).isoformat()}


@router.get("/artifacts/skill")
def skill_artifact() -> dict:
    """The quant-client strategy skill (SKILL.md) — versioned with the lib."""
    return _skill_info()


@router.get("/artifacts/skill/download")
def download_skill_artifact():
    """The skill document as a markdown download."""
    from fastapi import Response
    skill = _client_dir() / "SKILL.md"
    if not skill.exists():
        raise HTTPException(status.HTTP_404_NOT_FOUND,
                            "SKILL.md not found in the client package")
    return Response(content=skill.read_bytes(), media_type="text/markdown",
                    headers={"Content-Disposition":
                             'attachment; filename="quant-client-SKILL.md"'})
