"""Strategy document and API DTO models (spec sections 5, 6, 7, 9)."""
from __future__ import annotations

import re
from typing import Any, Dict, List, Optional

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from app.models.common import ApiModel, SCHEMA_VERSION

# 5 or 6 field cron (6 = seconds field).
_CRON_FIELD = re.compile(r"^(\*|\d+(-\d+)?)(,\d+(-\d+)?)*/?\d*(\*\d+)?$|^\*$")
_CRON_RE = re.compile(r"^(\S+\s+){4,5}\S+$")
_SCHEDULE_ID_RE = re.compile(r"^SCH-[A-Za-z0-9]+$")
_STRATEGY_ID_RE = re.compile(r"^STR-[A-Za-z0-9]+$")

# The entry point is fixed and NOT user-configurable: every strategy ships a
# ``main.py`` that the generic runner invokes. A per-schedule ``command`` supplies
# the arguments passed to it (see Schedule.command). The platform is otherwise
# agnostic about the rest of the project (golden rule 2).
DEFAULT_ENTRYPOINT = "main.py"


class CodeBlock(ApiModel):
    encoding: str = "base64"
    files: Dict[str, str] = Field(default_factory=dict)

    @field_validator("encoding")
    @classmethod
    def _check_encoding(cls, v: str) -> str:
        if v != "base64":
            raise ValueError("only base64 encoding is supported")
        return v


class Configuration(ApiModel):
    parameters: Dict[str, Any] = Field(default_factory=dict)


class Schedule(ApiModel):
    schedule_id: str = Field(..., pattern=r"^SCH-[A-Za-z0-9]+$")
    name: str
    cron_expression: str
    timezone: str = Field(default="Asia/Kolkata")
    enabled: bool = True
    # Arguments passed to the entry point when this schedule fires. Kept as a
    # single string; the runner splits it into an argument array (no shell) and
    # appends it to the invocation of the fixed entry point (golden rule 6).
    command: str = Field(default="")

    @field_validator("cron_expression")
    @classmethod
    def _check_cron(cls, v: str) -> str:
        if not _CRON_RE.match(v.strip()):
            raise ValueError("invalid cron expression (expected 5 or 6 fields)")
        return v.strip()

    @field_validator("timezone")
    @classmethod
    def _check_tz(cls, v: str) -> str:
        try:
            import zoneinfo

            zoneinfo.ZoneInfo(v)
        except Exception as exc:  # noqa: BLE001
            raise ValueError(f"invalid timezone: {v}") from exc
        return v


class DeploymentStatus(ApiModel):
    status: str = Field(default="not_deployed")  # not_deployed|deployed|failed
    last_deployed_at: Optional[str] = None
    source_hash: Optional[str] = None


class CopiedFrom(ApiModel):
    """Attribution for a strategy created by the Copy-Trading follow flow.

    The follower's copy carries the leader's strategy id + owner (for the
    "update available" badge and Universe follower counts) and the source
    hash it was snapshotted from."""

    strategy_id: str
    owner_id: str
    source_hash: Optional[str] = None
    copied_at: Optional[str] = None


class StrategyDocument(ApiModel):
    """The canonical per-strategy JSON document stored in S3."""

    schema_version: int = SCHEMA_VERSION
    strategy_id: str = Field(..., pattern=r"^STR-[A-Za-z0-9]+$")
    name: str
    description: str = ""
    enabled: bool = True
    # The owning user (user_id). None for documents created before user
    # accounts existed — those stay visible to the admin only.
    owner_id: Optional[str] = None
    # Copy trading: the LEADER opts in here (the strategy appears in the
    # Universe); a FOLLOWER's copy carries `copied_from` instead. Both are
    # optional — ordinary strategies have neither.
    copy_trading: bool = False
    copied_from: Optional[CopiedFrom] = None
    # The strategy's virtual sub-account: the capital (₹) the DFA may commit.
    # Required for ordinary strategies (the API enforces it); a followed copy
    # starts unallocated and cannot arm schedules until the follower sets it.
    allocation: Optional[float] = None
    # Per-strategy override of the platform's ALLOW_CONCURRENT_RUNS default.
    # A multi-leg strategy (e.g. an intraday book plus an overnight book) needs
    # its schedules to fire while another run is alive. The platform default
    # stays false; this opts ONE strategy in, and the UI gates it behind a
    # risk disclaimer because two concurrent runs share one DFA passbook and
    # one state file — the strategy must be written for it.
    allow_concurrent_runs: bool = False
    # The order broker, injected into the runtime config (config["order_broker"]).
    # "paper" = simulated fills; "dhan" = real orders. The Go-live control
    # flips this — never a raw config parameter.
    order_broker: str = "dhan"
    data_broker: str = "fyers"
    # When the allocation last changed: the paper equity chart only folds
    # trades from this point (the old era's book is retired, like the passbook).
    allocation_changed_at: Optional[str] = None
    code: CodeBlock
    configuration: Configuration = Field(default_factory=Configuration)
    schedules: List[Schedule] = Field(default_factory=list)
    deployment: DeploymentStatus = Field(default_factory=DeploymentStatus)
    created_at: Optional[str] = None
    updated_at: Optional[str] = None

    @model_validator(mode="before")
    @classmethod
    def _strip_deprecated_fields(cls, data: Any) -> Any:
        """Drop fields that were de-provisioned after the schema change.

        The entry point is now fixed to ``main.py`` (no longer user-settable),
        and ``runtime`` (python_version / timeout / concurrency) plus
        ``configuration.initial_capital`` are sourced from platform settings
        instead of the document. Because the model forbids extras
        (``extra='forbid'``), a previously-saved S3 document must still load:
        strip the legacy keys here so it validates (spec sections 1, 5).
        """
        if not isinstance(data, dict):
            return data
        code = data.get("code")
        if isinstance(code, dict) and "entrypoint" in code:
            code.pop("entrypoint", None)
        data.pop("runtime", None)
        cfg = data.get("configuration")
        if isinstance(cfg, dict):
            cfg.pop("initial_capital", None)
        return data

    @model_validator(mode="after")
    def _unique_schedule_ids(self) -> "StrategyDocument":
        ids = [s.schedule_id for s in self.schedules]
        if len(ids) != len(set(ids)):
            raise ValueError("schedule_id values must be unique within a strategy")
        return self


# --- API DTOs --------------------------------------------------------------
class StrategyCreate(ApiModel):
    name: str
    description: str = ""
    enabled: bool = True
    # The virtual sub-account's capital (₹). The API requires a positive
    # value for user-created strategies; copies are created internally
    # without one (the follower allocates before arming schedules).
    allocation: Optional[float] = None
    # The order broker: new strategies start on paper; Go-live flips it.
    order_broker: Optional[str] = None
    data_broker: Optional[str] = None
    allow_concurrent_runs: bool = False
    parameters: Dict[str, Any] = Field(default_factory=dict)
    # Optional initial files (relative path -> UTF-8 text). Base64 encoding is
    # performed by the backend. The entry point is fixed to main.py.
    files: Dict[str, str] = Field(default_factory=dict)


class StrategyUpdate(ApiModel):
    name: Optional[str] = None
    description: Optional[str] = None
    enabled: Optional[bool] = None
    allocation: Optional[float] = None
    order_broker: Optional[str] = None
    data_broker: Optional[str] = None
    allocation_changed_at: Optional[str] = None
    allow_concurrent_runs: Optional[bool] = None
    # Configuration (parameters) can be updated in place so a full-document Save
    # persists it. The S3 schema already carries ``configuration``; this only
    # opens it for update (spec 5, 8).
    configuration: Optional[Configuration] = None


class CodeUpdate(ApiModel):
    """Full project save (spec section 8). Relative path -> UTF-8 text.

    The entry point is fixed to ``main.py`` (DEFAULT_ENTRYPOINT), so the client
    no longer sends one.
    """

    files: Dict[str, str] = Field(default_factory=dict)
    # Optional expected document ETag for conditional writes.
    if_match_etag: Optional[str] = None


class RuntimeFileInfo(ApiModel):
    """One file that exists in the strategy directory but is not part of the
    saved project — created by the strategy itself at run time."""

    path: str
    size_bytes: int = 0
    modified_at: Optional[str] = None


class RuntimeFilesResponse(ApiModel):
    strategy_id: str
    files: List[RuntimeFileInfo] = Field(default_factory=list)


class RuntimeFileContent(ApiModel):
    """Content of one runtime file. UTF-8 text when decodable, else base64."""

    strategy_id: str
    path: str
    encoding: str = "utf-8"
    truncated: bool = False
    content: str = ""


class ScheduleCreate(ApiModel):
    name: str
    cron_expression: str
    timezone: str = "Asia/Kolkata"
    enabled: bool = True
    command: str = ""

    @field_validator("cron_expression")
    @classmethod
    def _check_cron(cls, v: str) -> str:
        if not _CRON_RE.match(v.strip()):
            raise ValueError("invalid cron expression")
        return v.strip()


class ScheduleUpdate(ApiModel):
    name: Optional[str] = None
    cron_expression: Optional[str] = None
    timezone: Optional[str] = None
    enabled: Optional[bool] = None
    command: Optional[str] = None

    @field_validator("cron_expression")
    @classmethod
    def _check_cron(cls, v: Optional[str]) -> Optional[str]:
        if v is None:
            return v
        if not _CRON_RE.match(v.strip()):
            raise ValueError("invalid cron expression")
        return v.strip()


class StrategySummary(ApiModel):
    strategy_id: str
    name: str
    description: str
    enabled: bool
    deployment_status: str
    schedule_count: int
    next_scheduled_execution: Optional[str] = None
    last_deployed_at: Optional[str] = None
    updated_at: Optional[str] = None
    # Copy trading surfaces for the list page (the ↻ toggle + the copy badge).
    copy_trading: bool = False
    copied: bool = False
    # The virtual sub-account's capital (None = unallocated: schedules can't arm).
    allocation: Optional[float] = None
    # The passbook's remaining allocation (None when no passbook yet).
    dfa_available: Optional[float] = None
    # The order broker (paper | dhan) and the data broker.
    order_broker: str = "dhan"
    data_broker: str = "fyers"
    # True when the SAVED project differs from the deployed snapshot (the
    # deploy-time source hash no longer matches the current code files) —
    # the list page shows the lime "Update" button for it.
    source_changed: bool = False
    # True for a FOLLOWED COPY when the leader's saved project has moved on
    # since the copy was made — the follower's "pull leader update" button
    # (the frozen snapshot never propagates on its own).
    leader_updated: bool = False


class StrategyListResponse(ApiModel):
    """One page of the caller's strategies (most recently edited first).

    ``count`` is the returned page size (kept for older clients); ``total``
    is the full owned count and ``pages`` the page count."""

    strategies: List[StrategySummary]
    count: int
    total: int = 0
    page: int = 1
    page_size: int = 10
    pages: int = 1
