"""Application configuration.

All settings are sourced from environment variables so the same storage
abstraction and Boto3 interface works identically in development (LocalStack)
and production (AWS S3). See the spec sections 16 and 17.
"""
from __future__ import annotations

import os
from functools import lru_cache
from pathlib import Path
from typing import List, Optional

from pydantic import Field, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Central configuration for the platform backend."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )

    # --- Environment -------------------------------------------------------
    environment: str = Field(default="development")
    region: str = Field(default="ap-south-1", alias="AWS_REGION")
    s3_bucket: str = Field(default="quant-platform-dev", alias="S3_BUCKET")
    s3_endpoint_url: Optional[str] = Field(default=None, alias="S3_ENDPOINT_URL")
    # Only meaningful for a custom endpoint (LocalStack). In production the
    # client talks to real AWS over TLS and this flag is not applied.
    s3_use_ssl: bool = Field(default=True, alias="S3_USE_SSL")
    # "auto" => path-style for a custom endpoint (LocalStack),
    # virtual-host for real AWS S3. LocalStack requires path-style addressing.
    s3_addressing_style: str = Field(default="auto", alias="S3_ADDRESSING_STYLE")
    # Optional static AWS credentials for local dev / LocalStack only.
    # Production uses the EC2 IAM role; these are intentionally absent.
    aws_access_key_id: Optional[str] = Field(default=None, alias="AWS_ACCESS_KEY_ID")
    aws_secret_access_key: Optional[str] = Field(default=None, alias="AWS_SECRET_ACCESS_KEY")

    # --- Platform filesystem layout (spec section 4) -----------------------
    platform_root: Path = Field(default=Path("/opt/quant"))
    strategies_dir: Optional[Path] = None
    runtime_dir: Optional[Path] = None
    locks_dir: Optional[Path] = None
    state_dir: Optional[Path] = None

    # --- Server / network --------------------------------------------------
    host: str = Field(default="0.0.0.0")
    port: int = Field(default=8000)
    api_base_path: str = Field(default="/api/v1")

    # --- Security ----------------------------------------------------------
    # Static dev credentials for local development only. In production an EC2
    # IAM role is used and auth is enforced via the security module.
    auth_enabled: bool = Field(default=False, alias="AUTH_ENABLED")
    dev_api_token: Optional[str] = Field(default=None, alias="DEV_API_TOKEN")
    # HMAC key for the user session tokens (signup/signin). Unset → a random
    # per-process secret (tokens expire on restart; the platform warns).
    auth_signing_secret: Optional[str] = Field(default=None, alias="AUTH_SIGNING_SECRET")
    # Lifetime of a user session token.
    auth_token_ttl_seconds: int = Field(default=43200, alias="AUTH_TOKEN_TTL_SECONDS")
    allowed_hosts: List[str] = Field(default_factory=lambda: ["*"])
    https_required: bool = Field(default=False, alias="HTTPS_REQUIRED")

    # --- Runtime / process management --------------------------------------
    default_python_version: str = Field(default="3.12")
    default_run_timeout_seconds: int = Field(default=3600)
    process_grace_period_seconds: int = Field(default=30)
    allow_concurrent_runs: bool = Field(default=False)
    # Bound for a strategy's `pip install`: a dependency without a wheel for
    # the strategy's Python version falls back to a source build that can hang
    # for many minutes (or fail). The deploy fails with a clear message
    # instead.
    dependency_install_timeout_seconds: int = Field(default=900)

    # --- ZIP import limits -------------------------------------------------
    max_upload_bytes: int = Field(default=50 * 1024 * 1024)      # 50 MB
    max_upload_files: int = Field(default=5000)
    max_single_file_bytes: int = Field(default=10 * 1024 * 1024)  # 10 MB

    # --- Log handling ------------------------------------------------------
    log_level: str = Field(default="INFO")
    strategy_log_max_bytes: int = Field(default=10 * 1024 * 1024)  # 10 MB bounded log

    # --- Scheduler ---------------------------------------------------------
    default_timezone: str = Field(default="Asia/Kolkata")
    # When True the in-process strategy scheduler never starts: schedules stay
    # stored in S3 but nothing fires (used for local/macOS development and the
    # test suite — the same guarantee the crontab dry-run used to give).
    scheduler_dry_run: bool = Field(default=True, alias="SCHEDULER_DRY_RUN")
    # pyenv root — the shims are added to the cron PATH so the runner can find
    # the strategy interpreters.
    pyenv_root: Path = Field(default=Path("/opt/pyenv"), alias="PYENV_ROOT")

    # --- Broker connections (Dhan) -----------------------------------------
    # Daily regeneration of the Dhan access token, at this hour in
    # default_timezone (08:00 IST). Dhan's tokens expire daily; the TOTP-based
    # regeneration runs before the market opens.
    broker_token_hour: int = Field(default=8, alias="BROKER_TOKEN_HOUR")
    # The daily symbol-master download (public broker CSVs → S3). 08:30 IST:
    # after the 08:00 token rotation, before the 09:15 open.
    symbol_master_hour: int = Field(default=8, alias="SYMBOL_MASTER_HOUR")
    symbol_master_minute: int = Field(default=30, alias="SYMBOL_MASTER_MINUTE")
    # The DFA reconcile job: after the close, fold the day's exact charges
    # into every strategy's passbook and check for drift.
    dfa_reconcile_hour: int = Field(default=15, alias="DFA_RECONCILE_HOUR")
    dfa_reconcile_minute: int = Field(default=45, alias="DFA_RECONCILE_MINUTE")
    # The paper broker: the account's starting cash, and the URL the strategy
    # uses to reach it (process mode vs container mode).
    paper_capital: float = Field(default=1_000_000.0, alias="PAPER_CAPITAL")
    paper_broker_url: str = Field(
        default="http://127.0.0.1:8000/api/v1/paper",
        alias="PAPER_BROKER_URL")
    paper_broker_container_url: str = Field(
        default="http://host.docker.internal:8000/api/v1/paper",
        alias="PAPER_BROKER_CONTAINER_URL")
    # How long the paper broker waits for a first tick after claiming a
    # symbol (it subscribes on demand).
    paper_price_wait_seconds: float = Field(
        default=5.0, alias="PAPER_PRICE_WAIT_SECONDS")
    # Paper must emulate live: ask the connected live broker for its own
    # margin (Dhan's /margincalculator) instead of a flat estimate. Falls back
    # to MARGIN_PCT when no live connection exists.
    paper_use_live_margin: bool = Field(
        default=True, alias="PAPER_USE_LIVE_MARGIN")
    # How many attempts the connect/refresh flow makes when Dhan answers
    # "Invalid TOTP" (each attempt waits for the next 30s TOTP cycle).
    broker_connect_attempts: int = Field(default=3, alias="BROKER_CONNECT_ATTEMPTS")
    # The in-process APScheduler for broker token refreshes. Off for tests.
    broker_scheduler_enabled: bool = Field(default=True, alias="BROKER_SCHEDULER_ENABLED")
    # Prefix for Parameter Store (SSM) entries that hold broker credentials
    # (golden rule 7: broker credentials never live in a strategy document).
    secrets_prefix: str = Field(default="quant-control-centre/brokers",
                                alias="SECRETS_PREFIX")

    # --- Market-data feed (tick data) ---------------------------------------
    # Localhost Redis pub/sub the per-account tick feeds publish to. This is a
    # TRANSIENT bus, not a store (golden rule 1): nothing is persisted, there
    # is no history — the feed stamps every tick and consumers live with gaps.
    redis_url: str = Field(default="redis://localhost:6379/0", alias="REDIS_URL")
    # Symbol cap per account across all subscriptions (a guard rail well below
    # the broker's own limits — Fyers allows 5000; the UI needs nowhere near it).
    tick_max_symbols: int = Field(default=200, alias="TICK_MAX_SYMBOLS")
    # STRATEGY claims expire after this many hours (the dashboard's claims are
    # exempt — they are the operator's standing intent). The rationale: a
    # halted/crashed strategy process cannot unsubscribe, so its claims would
    # linger forever; the TTL assumes a healthy daily lifecycle (the BTST
    # rhythm refreshes its claim at 15:10 and 09:20, an 18 h gap — the default
    # comfortably clears it). Config: TICK_CLAIM_TTL_HOURS.
    tick_claim_ttl_hours: float = Field(default=36.0, alias="TICK_CLAIM_TTL_HOURS")
    # The strategy-side tick client (quant-client) ships inside the deploy
    # artifact — not on PyPI (it is platform-internal and coupled to the feed
    # worker's protocol). The deploy installs this directory into every
    # strategy venv so a strategy can `import quant_client` with nothing in its
    # own requirements. Default: the bundled platform/client, resolved by the
    # deploy service; override with CLIENT_PACKAGE_DIR. None/absent ⇒ skipped.
    client_package_dir: Optional[Path] = Field(default=None, alias="CLIENT_PACKAGE_DIR")

    # Strategy runtime isolation: "process" (per-strategy venv on the host,
    # today's model) or "container" (per-deploy image, run via docker).
    # Dual-mode by design: the runner falls back to process mode when the
    # image or the container runtime is unavailable.
    runtime_isolation: str = Field(default="process", alias="RUNTIME_ISOLATION")
    # Container binary override; docker is auto-detected when unset.
    container_runtime: Optional[str] = Field(default=None, alias="CONTAINER_RUNTIME")
    container_memory: str = Field(default="512m", alias="CONTAINER_MEMORY")
    container_cpus: str = Field(default="1", alias="CONTAINER_CPUS")
    container_pids_limit: int = Field(default=256, alias="CONTAINER_PIDS_LIMIT")
    container_base_image: str = Field(default="quant-base", alias="CONTAINER_BASE_IMAGE")
    # When Redis runs as a container (local dev), put the strategy container
    # on the SAME network and address Redis by its container name — the
    # gateway URLs in the runtime config are rewritten with this alias.
    # Unset → the default bridge + the runtime's magic host name
    # (host.docker.internal / host.containers.internal), which is the EC2
    # shape (Redis is a host service there, not a container).
    container_network: Optional[str] = Field(default=None, alias="CONTAINER_NETWORK")
    container_host_alias: Optional[str] = Field(default=None, alias="CONTAINER_HOST_ALIAS")

    @field_validator("runtime_isolation")
    @classmethod
    def _validate_runtime_isolation(cls, v: str) -> str:
        v = (v or "process").lower()
        if v not in {"process", "container"}:
            raise ValueError("RUNTIME_ISOLATION must be 'process' or 'container'")
        return v

    @field_validator("environment")
    @classmethod
    def _validate_environment(cls, v: str) -> str:
        v = v.lower()
        if v not in {"development", "production", "local", "test"}:
            raise ValueError("environment must be development, production, local or test")
        return v

    @field_validator("s3_addressing_style")
    @classmethod
    def _validate_addressing_style(cls, v: str) -> str:
        v = v.lower()
        if v not in {"auto", "path", "virtual"}:
            raise ValueError("s3_addressing_style must be auto, path or virtual")
        return v

    @model_validator(mode="after")
    def _validate_production_s3(self) -> "Settings":
        """Production talks to real AWS S3 over TLS — never a custom endpoint.

        A dev-style ``S3_ENDPOINT_URL`` (e.g. LocalStack) left in a production
        environment is a copy-paste accident: it is ignored by the S3 client
        (the endpoint is only applied in local environments), so it would
        silently mislead the operator. Fail fast instead.
        """
        if self.environment == "production" and (self.s3_endpoint_url or "").strip():
            raise ValueError(
                "S3_ENDPOINT_URL must be unset in production (real AWS S3 via the "
                "EC2 IAM role); remove it from the environment"
            )
        return self

    @property
    def is_production(self) -> bool:
        return self.environment == "production"

    @property
    def is_local(self) -> bool:
        return self.environment in {"development", "local", "test"}

    def _resolve_dirs(self) -> None:
        """Compute concrete directory paths from platform_root if not explicit."""
        if self.strategies_dir is None:
            self.strategies_dir = self.platform_root / "strategies"
        if self.runtime_dir is None:
            self.runtime_dir = self.platform_root / "runtime"
        if self.locks_dir is None:
            self.locks_dir = self.runtime_dir / "locks"
        if self.state_dir is None:
            self.state_dir = self.runtime_dir / "state"

    def resolved_platform_root(self) -> Path:
        self._resolve_dirs()
        return self.platform_root

    def strategies_dir_path(self) -> Path:
        self._resolve_dirs()
        return self.strategies_dir

    def dfa_state_path(self, strategy_id: str) -> Path:
        """The strategy's DFA passbook (``dfa_state.json``).

        The strategy process writes it next to its runtime config
        (``{strategy_dir}/.venv/share/``) — the one directory a deploy
        preserves (``.venv`` is reserved). The platform must read the SAME
        file: reading the strategy root silently missed every passbook, so
        the Funds tab showed ``reserved ₹0`` while a position was open.
        """
        return (self.strategies_dir_path() / strategy_id
                / ".venv" / "share" / "dfa_state.json")

    def locks_dir_path(self) -> Path:
        self._resolve_dirs()
        return self.locks_dir

    def state_dir_path(self) -> Path:
        self._resolve_dirs()
        return self.state_dir

    def runtime_dir_path(self) -> Path:
        self._resolve_dirs()
        return self.runtime_dir


@lru_cache
def get_settings() -> Settings:
    return Settings()
