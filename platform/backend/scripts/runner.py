#!/usr/bin/env python3
"""Generic platform runner invoked by the in-process strategy scheduler.

Each scheduled job (APScheduler — see app/services/strategy_scheduler.py)
invokes this script exactly as the system crontab once did::

    /opt/quant/platform/backend/venv/bin/python \
        /opt/quant/platform/backend/scripts/runner.py \
        --strategy-id STR-001 --schedule-id SCH-001 \
        >> /opt/quant/strategies/STR-001/runner.log 2>&1

The runner locates the owning strategy (and, when given, the specific schedule
within it), verifies enable/deploy/schedule state, acquires an OS-level
execution lock, launches the strategy's fixed entry point (``main.py``) with
the strategy's own virtual-environment interpreter, passing the schedule's
``command`` (read from S3 — the source of truth) as arguments, plus a generated
runtime config file, enforces a timeout and releases the lock.
The ``command`` string is split into an argument array (no shell).
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
from pathlib import Path

# Allow running the script without installing the package.
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

# cron(1) used to run this script with an empty-ish environment and a CWD of
# $HOME. The scheduler now inherits the backend process's environment, but the
# script may still be invoked from anywhere (CLI, API subprocess), so
# ``Settings`` gets ``platform/backend/.env`` loaded explicitly from the
# script's own directory.
from dotenv import load_dotenv  # noqa: E402

load_dotenv(Path(__file__).resolve().parents[1] / ".env")

from app.core.config import get_settings  # noqa: E402
from app.services.broker_service import BrokerService  # noqa: E402
from app.services.broker_scheduler import BrokerScheduler  # noqa: E402
from app.services.process_service import ProcessService  # noqa: E402
from app.services.strategy_service import StrategyService  # noqa: E402
from app.storage.broker_store import BrokerStore  # noqa: E402
from app.storage.secret_store import SecretStore  # noqa: E402


def find_schedule(schedule_id: str, strategy_service: StrategyService):
    for doc in strategy_service.store.list_documents():
        for s in doc.schedules:
            if s.schedule_id == schedule_id:
                return doc, s
    return None, None


def log_to_strategy(strategy_id: str, message: str, tag: str = "RUNNER",
                    settings=None) -> None:
    """Append the runner's verdict to the strategy's own log.

    The scheduler's job redirect captures the runner's stdout in
    ``runner.log``, which the dashboard does not show — so a skipped or failed
    run would be invisible. Writing the same line into the strategy's
    ``strategy.log`` (the single bounded log the Logs tab streams, golden
    rule 4) makes every tick observable from the UI.
    """
    try:
        settings = settings or get_settings()
        path = settings.strategies_dir_path() / strategy_id / "strategy.log"
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(
                f"{time.strftime('%Y-%m-%d %H:%M:%S')} | INFO | {tag} | {message}\n"
            )
    except Exception:  # noqa: BLE001 — logging must never break a run
        pass


def main() -> int:
    parser = argparse.ArgumentParser(description="Generic strategy runner (scheduler-invoked).")
    parser.add_argument("--strategy-id", default=None)
    parser.add_argument("--schedule-id", default=None,
                        help="schedule whose state/command governs this run "
                             "(omit for a manual run)")
    parser.add_argument("--manual", action="store_true",
                        help="run manually (no schedule state check)")
    # Optional override for the arguments passed to the entry point. When a
    # schedule is matched, its own ``command`` (from S3) is used unless given.
    parser.add_argument("--command", default=None,
                        help="override the schedule's command (args to the entry point)")
    args = parser.parse_args()

    settings = get_settings()
    strategy_service = StrategyService(settings=settings)

    doc, schedule = None, None
    if args.strategy_id:
        doc = strategy_service.get(args.strategy_id)
        if args.schedule_id and not args.manual:
            # The schedule must be looked up *within* the given strategy:
            # SCH-NNN ids are only unique per strategy, not globally.
            schedule = next(
                (s for s in doc.schedules if s.schedule_id == args.schedule_id), None
            )
    else:
        doc, schedule = find_schedule(args.schedule_id, strategy_service)

    if doc is None:
        message = (f"ERROR: no strategy found for --strategy-id {args.strategy_id} "
                   f"(schedule: {args.schedule_id})")
        print(message)
        if args.strategy_id:
            log_to_strategy(args.strategy_id, message, tag="ERROR", settings=settings)
        return 2
    if args.schedule_id and not args.manual and schedule is None:
        message = (f"ERROR: schedule {args.schedule_id} not found on strategy "
                   f"{doc.strategy_id}")
        print(message)
        log_to_strategy(doc.strategy_id, message, tag="ERROR", settings=settings)
        return 2

    # (3) verify strategy enabled
    if not doc.enabled:
        message = f"SKIP: strategy {doc.strategy_id} is disabled"
        print(message)
        log_to_strategy(doc.strategy_id, message, settings=settings)
        return 0
    # (4) verify deployed
    if doc.deployment.status != "deployed":
        message = f"SKIP: strategy {doc.strategy_id} is not deployed"
        print(message)
        log_to_strategy(doc.strategy_id, message, settings=settings)
        return 0
    # (5) verify schedule enabled
    if schedule is not None and not schedule.enabled:
        message = f"SKIP: schedule {schedule.schedule_id} is disabled"
        print(message)
        log_to_strategy(doc.strategy_id, message, settings=settings)
        return 0

    # The arguments passed to the entry point come from the schedule's ``command``
    # (read from S3 — the source of truth) unless explicitly overridden.
    command = args.command if args.command is not None else (schedule.command if schedule else "")

    # The broker service supplies the owner's (daily-refreshed) access token,
    # which is injected into the runtime config on every launch. It fails
    # open-but-empty, so a Secrets Manager outage can never block a run.
    broker_service = BrokerService(settings, BrokerStore(),
                                   SecretStore(settings), BrokerScheduler(settings))
    # The tick service supplies the owner's enabled market-data feeds (the
    # runtime config's ``data`` section). Same fail-open contract.
    from app.services.tick_service import TickService  # noqa: E402
    from app.services.tick_bus import TickBus  # noqa: E402
    tick_service = TickService(settings, BrokerStore(), broker_service,
                               bus=TickBus(settings))
    # The container service builds/runs per-strategy images when
    # RUNTIME_ISOLATION=container (the runner stays the orchestrator).
    from app.services.container_service import ContainerService  # noqa: E402
    proc = ProcessService(settings, strategy_service, broker_service,
                          tick_service, ContainerService(settings))
    # (6) acquire lock + (7) launch + (10) timeout handled by start().
    try:
        info = proc.start(doc.strategy_id, schedule_id=args.schedule_id if schedule else "manual",
                          command=command)
        message = f"STARTED pid={info.pid} strategy={doc.strategy_id} args={command!r}"
        print(message)
        log_to_strategy(doc.strategy_id, message, settings=settings)
    except Exception as exc:  # noqa: BLE001
        message = f"SKIP/ERROR: {exc}"
        print(message)
        log_to_strategy(doc.strategy_id, message, tag="ERROR", settings=settings)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
