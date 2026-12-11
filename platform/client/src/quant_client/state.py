"""Generic strategy state: one JSON file in the strategy's own directory.

Strategies keep their own logic state (the active trade, today's candidates,
…) in a runtime file — never in S3, never in a database (golden rule 1).
This is the atomic read/write plumbing every strategy would otherwise
re-implement::

    from quant_client import StateStore

    state = StateStore("trade_state.json")
    data = state.load({"active_trade": None})   # default when absent
    data["active_trade"] = {...}
    state.save(data)                            # atomic (temp + replace)

The file lives next to the runtime config the platform writes on every
launch (``QUANT_RUNTIME_CONFIG``); a manual run without one falls back to the
current directory.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any, Dict, Optional

__all__ = ["StateStore"]


def _default_dir() -> Path:
    rc = os.environ.get("QUANT_RUNTIME_CONFIG")
    if rc:
        return Path(rc).parent
    return Path.cwd()


class StateStore:
    """One JSON state file, read/written atomically."""

    def __init__(self, filename: str = "state.json",
                 directory: Optional[str] = None):
        self.path = Path(directory or _default_dir()) / filename

    def load(self, default: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        """The stored dict — ``default`` (or ``{}``) when absent/unreadable.

        An unreadable file is reported loudly but does not raise: strategy
        state is recoverable (the next save rewrites it), unlike the DFA
        passbook which refuses to trade on corruption."""
        if not self.path.exists():
            return dict(default or {})
        try:
            with open(self.path, "r", encoding="utf-8") as fh:
                data = json.load(fh)
            return data if isinstance(data, dict) else dict(default or {})
        except (OSError, ValueError) as exc:
            print(f"[StateStore] Failed to read {self.path} ({exc}) — "
                  "using the default state")
            return dict(default or {})

    def save(self, data: Dict[str, Any]) -> None:
        """Write the state atomically: a reader never sees a half-written file."""
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(data, fh, indent=2)
        tmp.replace(self.path)

    def load_json(self, filename: str, fallback: Any = None) -> Any:
        """Read a sibling JSON file (a strategy config like the universe
        list) — the file's directory is this store's directory."""
        for path in (self.path.parent / filename, Path(filename)):
            if path.exists():
                try:
                    with open(path, "r", encoding="utf-8") as fh:
                        return json.load(fh)
                except (OSError, ValueError) as exc:
                    print(f"[StateStore] Failed to parse {path}: {exc}")
        print(f"[StateStore] Could not find {filename} — using the fallback")
        return fallback if fallback is not None else {}
