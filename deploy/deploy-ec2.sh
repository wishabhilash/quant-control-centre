#!/usr/bin/env bash
# Install a platform release on the EC2 instance.
#
# Run by the GitHub Actions deploy job (over SSH), as root. The script is
# idempotent and self-bootstrapping: it provisions what is missing (service
# user, directories, venv, the admin-token env file), installs the release,
# WRITES/ENABLES the systemd unit, restarts the service and health-checks it.
# The backend's startup reconcile rebuilds the strategy schedule jobs (the
# in-process APScheduler) from S3 — no deploy-side scheduling step is needed.
#
# Everything it touches lives under $APP_DIR/platform — the strategy tree
# ($STRATEGIES_DIR) and the runtime state are NEVER modified.
#
# Usage: deploy-ec2.sh <backend.tar.gz> <frontend-dist.tar.gz>
# Env:   APP_DIR=/opt/quant-control-centre  ENV_FILE=/etc/quant/backend.env
#        RELEASE_SHA=<sha>   DRY_RUN=1 (print actions instead of executing)
# APP_DIR must match PLATFORM_ROOT in the service env — the scheduled runner
# paths are derived from {PLATFORM_ROOT}/platform/backend/scripts/runner.py.
set -euo pipefail

APP_DIR="${APP_DIR:-/opt/quant-control-centre}"
ENV_DIR="${ENV_DIR:-/etc/quant}"
ENV_FILE="${ENV_FILE:-$ENV_DIR/backend.env}"
SERVICE_NAME="${SERVICE_NAME:-quant-backend}"
SERVICE_USER="${SERVICE_USER:-quant}"
SERVICE_GROUP="${SERVICE_GROUP:-quant}"
UNIT_PATH="/etc/systemd/system/$SERVICE_NAME.service"
UNIT_ROOT_DEFAULT="${UNIT_ROOT_DEFAULT:-/opt/quant-control-centre}"
HEALTH_URL="${HEALTH_URL:-http://127.0.0.1:8000/health}"
RELEASE_SHA="${RELEASE_SHA:-unknown}"
DRY_RUN="${DRY_RUN:-0}"
BACKEND_TGZ="${1:?usage: deploy-ec2.sh <backend.tar.gz> <frontend-dist.tar.gz>}"
FRONTEND_TGZ="${2:?usage: deploy-ec2.sh <backend.tar.gz> <frontend-dist.tar.gz>}"

BACKEND_DIR="$APP_DIR/platform/backend"
FRONTEND_DIR="$APP_DIR/platform/frontend"
CLIENT_DIR="$APP_DIR/platform/client"
RUNTIME_DIR="$APP_DIR/runtime"
VENV_DIR="$BACKEND_DIR/venv"
BACKUP_DIR="$APP_DIR/backups"
STAMP="$(date -u +%Y%m%dT%H%M%SZ)"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

log() { printf '[deploy %s] %s\n' "$STAMP" "$*"; }
die() { printf '[deploy %s] ERROR: %s\n' "$STAMP" "$*" >&2; exit 1; }

# The deploy restarts systemd units, creates users and installs packages — it
# must run as root. CI usually SSHes in as an unprivileged user, so re-execute
# ourselves with sudo (non-interactive) when possible.
if [ "$(id -u)" != "0" ] && [ "$DRY_RUN" != "1" ]; then
  if command -v sudo >/dev/null 2>&1 && sudo -n true 2>/dev/null; then
    log "re-executing as root via sudo"
    exec sudo -n env \
      APP_DIR="$APP_DIR" ENV_DIR="$ENV_DIR" ENV_FILE="$ENV_FILE" \
      SERVICE_NAME="$SERVICE_NAME" SERVICE_USER="$SERVICE_USER" \
      SERVICE_GROUP="$SERVICE_GROUP" UNIT_ROOT_DEFAULT="$UNIT_ROOT_DEFAULT" \
      HEALTH_URL="$HEALTH_URL" RELEASE_SHA="$RELEASE_SHA" DRY_RUN="$DRY_RUN" \
      PYENV_ROOT="${PYENV_ROOT:-/opt/pyenv}" PYTHON_VERSION="${PYTHON_VERSION:-3.12}" \
      STRATEGY_PYTHON_VERSION="${STRATEGY_PYTHON_VERSION:-3.12}" \
      bash "$0" "$@"
  fi
  die "must run as root (or with passwordless sudo): the deploy restarts systemd units, creates the service user and installs packages"
fi

# Side-effecting commands go through run(): with DRY_RUN=1 they are printed
# instead of executed (review the flow without touching a host).
run() {
  if [ "$DRY_RUN" = "1" ]; then
    printf '[dry-run] %s\n' "$*"
    return 0
  fi
  "$@"
}

# Shared provisioning library (toolchain + pyenv + Python).
# shellcheck source=deploy/lib/ensure-python.sh
[ -f "$SCRIPT_DIR/lib/ensure-python.sh" ] && . "$SCRIPT_DIR/lib/ensure-python.sh"

[ -f "$BACKEND_TGZ" ] || die "missing $BACKEND_TGZ"
[ -f "$FRONTEND_TGZ" ] || die "missing $FRONTEND_TGZ"

# --- 1. bootstrap the host (idempotent) ------------------------------------
# The service user gets its OWN home (/var/lib/quant), not $APP_DIR: rootless
# podman stores its graph under $HOME/.local/share/containers, and a root-
# owned home breaks it with "mkdir .local: permission denied" (exit 125).
SERVICE_HOME="${SERVICE_HOME:-/var/lib/quant}"
log "ensuring the service user '$SERVICE_USER'"
if ! id -u "$SERVICE_USER" >/dev/null 2>&1; then
  run useradd --system --home-dir "$SERVICE_HOME" --create-home --shell /usr/sbin/nologin "$SERVICE_USER"
  log "created the service user"
fi
# Migrate older installs whose home still points at $APP_DIR.
CURRENT_HOME="$(getent passwd "$SERVICE_USER" | cut -d: -f6)"
if [ "$CURRENT_HOME" != "$SERVICE_HOME" ]; then
  log "moving the service home $CURRENT_HOME -> $SERVICE_HOME"
  # usermod refuses while the user owns running processes — stop the service
  # first (it is restarted and health-checked at the end of the deploy).
  run systemctl stop "$SERVICE_NAME" || true
  run usermod --home "$SERVICE_HOME" "$SERVICE_USER"
fi
run install -d -m 750 -o "$SERVICE_USER" -g "$SERVICE_GROUP" "$SERVICE_HOME"

log "ensuring the directory layout under $APP_DIR"
run install -d -m 755 "$APP_DIR" "$APP_DIR/platform" "$BACKEND_DIR" "$FRONTEND_DIR" \
  "$CLIENT_DIR" "$FRONTEND_DIR/dist" "$RUNTIME_DIR" "$RUNTIME_DIR/locks" "$RUNTIME_DIR/state" "$BACKUP_DIR"
# The service writes locks/state (and, via STRATEGIES_DIR, the strategy logs).
# Only these paths are handed over — the venv stays root-owned and read-only
# for the service (it only executes it), and a recursive chown over a venv
# would walk thousands of files for nothing.
run chown -R "$SERVICE_USER:$SERVICE_GROUP" "$RUNTIME_DIR" || log "WARNING: could not chown $RUNTIME_DIR"

# Container isolation (RUNTIME_ISOLATION=container): podman on EC2, rootless
# under the service account. Idempotent: skip when the binary already exists;
# the rootless mappings (/etc/subuid, /etc/subgid) are what let the `quant`
# user pull and run images without ever becoming root.
if command -v podman >/dev/null 2>&1; then
  log "podman already present: $(podman --version 2>/dev/null || echo '?')"
else
  log "installing podman (container isolation runtime)"
  run dnf install -y podman || run apt-get install -y podman || \
    log "WARNING: podman install failed — " \
    "container isolation will fall back to process mode"
fi
if ! grep -q "^${SERVICE_USER}:" /etc/subuid 2>/dev/null; then
  log "ensuring rootless container mappings for $SERVICE_USER"
  echo "${SERVICE_USER}:100000:65536" >> /etc/subuid || log "WARNING: could not write /etc/subuid"
fi
if ! grep -q "^${SERVICE_USER}:" /etc/subgid 2>/dev/null; then
  echo "${SERVICE_USER}:100000:65536" >> /etc/subgid || log "WARNING: could not write /etc/subgid"
fi
# Linger gives the service user a systemd user session without a login —
# without it podman falls back to the cgroupfs manager (no user session bus),
# and the per-strategy cgroup limits (CONTAINER_MEMORY/CPUS/PIDS) are not
# enforceable on rootless runs.
run loginctl enable-linger "$SERVICE_USER" || log "WARNING: could not enable linger — container cgroup limits may be unenforced"
# Pin rootless podman's RunRoot to the user's runtime dir. The default
# (/tmp/containers-user-<uid>) is unusable inside the backend's unit
# (PrivateTmp) and env plumbing (XDG_RUNTIME_DIR) is fragile across
# subprocess paths — an explicit storage.conf is authoritative.
if [ "$DRY_RUN" != "1" ]; then
  SERVICE_UID="$(id -u "$SERVICE_USER")"
  STORAGE_CONF="$SERVICE_HOME/.config/containers/storage.conf"
  run install -d -m 700 -o "$SERVICE_USER" -g "$SERVICE_GROUP" "$(dirname "$STORAGE_CONF")"
  if [ ! -f "$STORAGE_CONF" ]; then
    printf '[storage]\nrunroot = "/run/user/%s/containers"\n' "$SERVICE_UID" > "$STORAGE_CONF"
    chown "$SERVICE_USER:$SERVICE_GROUP" "$STORAGE_CONF"
    log "pinned rootless RunRoot to /run/user/$SERVICE_UID/containers"
  fi
fi

log "ensuring the Python interpreters"
# The interpreters are checked independently of the platform venv: a venv that
# already exists (built from the system python) must NOT hide the fact that
# pyenv / the strategy Python version are missing — otherwise the strategy
# venvs silently fall back to a source build or fail to be created at all.
# The pyenv shims are put on PATH first: an existing pyenv install must be
# detected instead of provisioning a second one.
export PYENV_ROOT="${PYENV_ROOT:-/opt/pyenv}"
export PATH="$PYENV_ROOT/shims:$PYENV_ROOT/bin:$PATH"
if [ "$DRY_RUN" = "1" ]; then
  log "[dry-run] would ensure pyenv + Python $PYTHON_VERSION (platform) and $STRATEGY_PYTHON_VERSION (strategies)"
else
  if command -v "python${STRATEGY_PYTHON_VERSION}" >/dev/null 2>&1; then
    log "python${STRATEGY_PYTHON_VERSION} present ($(command -v python${STRATEGY_PYTHON_VERSION}))"
  elif [ -x "$PYENV_ROOT/bin/pyenv" ] && \
       "$PYENV_ROOT/bin/pyenv" versions --bare 2>/dev/null | awk -F. 'NF >= 2 {print $1"."$2}' \
         | grep -qx "$STRATEGY_PYTHON_VERSION"; then
    # pyenv has the version but its shims are not on PATH (the root shell does
    # not source /etc/profile.d/pyenv.sh) — fix the PATH instead of reinstalling.
    log "pyenv has Python $STRATEGY_PYTHON_VERSION but its shims are not on PATH"
    ensure_python
  else
    log "python${STRATEGY_PYTHON_VERSION} not found — provisioning pyenv and the Python versions"
    ensure_python
  fi
fi

log "ensuring the platform venv at $VENV_DIR"
if [ -x "$VENV_DIR/bin/python" ]; then
  # A venv built with another Python must be rebuilt — reusing it would
  # silently ignore the configured version.
  VENV_ACTUAL="$("$VENV_DIR/bin/python" --version 2>&1 | awk '{print $2}')"
  VENV_WANTED="${PYTHON_VERSION}"
  case "$VENV_ACTUAL" in
    "$VENV_WANTED"|"$VENV_WANTED".*) : ;;   # same major.minor — keep it
    *)
      log "platform venv uses Python $VENV_ACTUAL but $VENV_WANTED is required — rebuilding it"
      rm -rf "$VENV_DIR"
      ;;
  esac
fi
if [ ! -x "$VENV_DIR/bin/python" ]; then
  # Provision the toolchain + pyenv + Python when they are missing (a fresh
  # instance gets everything it needs from the deploy itself); then build the
  # venv with that interpreter.
  if [ "$DRY_RUN" = "1" ]; then
    log "[dry-run] would create the venv at $VENV_DIR"
  else
    ensure_python
    PYTHON_RESOLVED="$(python_interpreter)" \
      || die "no python3 interpreter found (ensure_python should have installed one)"
    log "creating the venv with $PYTHON_RESOLVED"
    "$PYTHON_RESOLVED" -m venv "$VENV_DIR"
    # Drive pip through the venv's interpreter (see below) so the packages
    # cannot land in the base environment or in ~/.local.
    PIP_USER=0 PYTHONNOUSERSITE=1 "$VENV_DIR/bin/python" -m pip install \
      --disable-pip-version-check -q --upgrade pip setuptools wheel
  fi
else
  log "platform venv already present at $VENV_DIR ($("$VENV_DIR/bin/python" --version 2>&1))"
fi

# Schedules fire from the backend's in-process APScheduler — no system cron
# daemon is involved (or required) any more.

if [ ! -f "$ENV_FILE" ]; then
  log "creating $ENV_FILE with a freshly generated admin token"
  run install -d -m 750 -o root -g "$SERVICE_GROUP" "$ENV_DIR"
  TOKEN="$(openssl rand -hex 32 2>/dev/null || head -c 32 /dev/urandom | od -An -tx1 | tr -d ' \n')"
  SIGNING_SECRET="$(openssl rand -hex 32 2>/dev/null || head -c 32 /dev/urandom | od -An -tx1 | tr -d ' \n')"
  if [ "$DRY_RUN" = "1" ]; then
    log "[dry-run] would write DEV_API_TOKEN to $ENV_FILE (640 root:$SERVICE_GROUP)"
  else
    # The umask is scoped to THIS subshell only. A umask that leaks into the
    # later pip install would create the site-packages unreadable for the
    # service account (mode 700) — the platform would then fail to import
    # uvicorn and crash-loop with "No module named 'uvicorn.main'".
    (
      umask 077
      {
        echo "# Quant Strategy Control Centre — production environment (generated by the deploy)."
        echo "# 640 root:$SERVICE_GROUP — keep it out of git. The admin token below is what the"
        echo "# dashboard sends as 'Bearer <token>' (there is no login screen yet)."
        echo "DEV_API_TOKEN=$TOKEN"
        echo "# HMAC key for the user session tokens (signup/signin). Changing it signs every"
        echo "# user out."
        echo "AUTH_SIGNING_SECRET=$SIGNING_SECRET"
      } > "$ENV_FILE"
    )
    run chown root:"$SERVICE_GROUP" "$ENV_FILE"
    run chmod 640 "$ENV_FILE"
    log "generated a new admin token — read it with: sudo cat $ENV_FILE"
  fi
fi

# Auth sanity check: with AUTH_ENABLED=true the dashboard needs a token, and
# the env file is mode 750 root:quant — a non-root reader can easily mistake
# "permission denied" for "the file does not exist".
if [ -f "$ENV_FILE" ]; then
  if grep -q '^DEV_API_TOKEN=' "$ENV_FILE"; then
    log "admin token configured in $ENV_FILE"
  else
    log "WARNING: $ENV_FILE has no DEV_API_TOKEN — the dashboard will answer 401"
  fi
else
  log "WARNING: $ENV_FILE not found — with AUTH_ENABLED=true every admin request fails"
fi

# --- 2. stage the release ---------------------------------------------------
STAGE="$(mktemp -d)"
trap 'rm -rf "$STAGE"' EXIT
log "staging release $RELEASE_SHA"
mkdir -p "$STAGE/backend" "$STAGE/frontend"
tar -xzf "$BACKEND_TGZ" -C "$STAGE/backend"
tar -xzf "$FRONTEND_TGZ" -C "$STAGE/frontend"

UNIT_TEMPLATE=""
for candidate in "$STAGE/backend/deploy/quant-backend.service" \
                 "$SCRIPT_DIR/systemd/quant-backend.service" \
                 "$BACKEND_DIR/deploy/quant-backend.service"; do
  [ -f "$candidate" ] && UNIT_TEMPLATE="$candidate" && break
done

# --- 3. back up the current release ------------------------------------------
mkdir -p "$BACKUP_DIR"
log "backing up the current release to $BACKUP_DIR/backend-$STAMP.tar.gz"
tar --exclude='venv' --exclude='.venv' --exclude='__pycache__' \
    -czf "$BACKUP_DIR/backend-$STAMP.tar.gz" -C "$BACKEND_DIR" .

# --- 4. install the backend code (venv and .env are preserved) --------------
log "installing backend code into $BACKEND_DIR"
run rsync -a --delete \
  --exclude='venv/' --exclude='.venv/' --exclude='.env' \
  --exclude='client/' \
  --exclude='__pycache__/' --exclude='*.pyc' --exclude='.pytest_cache/' \
  "$STAGE/backend/" "$BACKEND_DIR/"

# The strategy-side tick client (quant-client) ships in the backend artifact as
# a sibling of the backend code; the platform installs it into every strategy
# venv at deploy time (it is not on PyPI). Kept in lockstep with the backend,
# like the vendored broker SDKs — so it is placed on every release. dist/ is
# KEPT: it carries the wheel CI prebuilt (installing a wheel only writes into
# the strategy venv; building from source here is impossible — the installed
# platform tree is read-only for the service account).
log "installing the tick client into $CLIENT_DIR"
run rsync -a --delete \
  --exclude='build/' --exclude='*.egg-info' \
  --exclude='__pycache__/' --exclude='*.pyc' \
  "$STAGE/backend/client/" "$CLIENT_DIR/"

log "installing backend dependencies into the platform venv"
# Drive pip THROUGH the venv's interpreter. `venv/bin/pip` carries a shebang
# that can point at another interpreter (then the packages land in the base
# environment, not the venv), and PIP_USER=1 in the environment would make pip
# install into ~/.local — invisible to the service account.
export PIP_USER=0
export PYTHONNOUSERSITE=1
run "$VENV_DIR/bin/python" -m pip install --disable-pip-version-check -q --no-cache-dir \
  --upgrade -r "$BACKEND_DIR/requirements.txt"

# The service account must be able to READ the venv (it only executes it).
# A restrictive umask during the install would leave site-packages at mode 700
# and the platform would fail to import its dependencies.
run chmod -R a+rX "$VENV_DIR"

# Verify the dependency set BEFORE restarting the service — and verify it AS
# THE SERVICE USER, because that is the account the platform actually runs as.
# An unreadable or half-installed package (e.g. an empty uvicorn/ directory)
# otherwise only shows up as a crash-loop "No module named 'uvicorn.main'".
if [ "$DRY_RUN" != "1" ]; then
  IMPORT_CHECK='import uvicorn.main, fastapi, boto3, croniter, pydantic_settings'
  VENV_CHECK='import sys; sys.exit(0 if sys.prefix == sys.argv[1] else 1)'
  if ! "$VENV_DIR/bin/python" -c "$VENV_CHECK" "$VENV_DIR" 2>/dev/null; then
    die "the interpreter at $VENV_DIR/bin/python is not a venv rooted there — remove $VENV_DIR and re-run"
  fi
  if ! runuser -u "$SERVICE_USER" -- "$VENV_DIR/bin/python" -c "$IMPORT_CHECK" 2>/dev/null; then
    # Rebuild the venv from scratch: repairing a half-installed package set in
    # place is unreliable (this is what broke the service).
    log "dependency verification failed as '$SERVICE_USER' — rebuilding the platform venv"
    rm -rf "$VENV_DIR"
    PYTHON_RESOLVED="$(python_interpreter)" \
      || die "no python3 interpreter found to rebuild the venv with"
    "$PYTHON_RESOLVED" -m venv "$VENV_DIR"
    "$VENV_DIR/bin/python" -m pip install --disable-pip-version-check -q --no-cache-dir \
      --upgrade pip setuptools wheel
    "$VENV_DIR/bin/python" -m pip install --disable-pip-version-check --no-cache-dir -q \
      -r "$BACKEND_DIR/requirements.txt"
    chmod -R a+rX "$VENV_DIR"
    runuser -u "$SERVICE_USER" -- "$VENV_DIR/bin/python" -c "$IMPORT_CHECK" \
      || die "the rebuilt venv is still not importable as '$SERVICE_USER' — check the pip output above"
  fi
  "$VENV_DIR/bin/python" -m pip check >/dev/null 2>&1 || log "WARNING: pip check reported dependency issues"
  log "dependency verification passed (as '$SERVICE_USER')"
fi

# --- 5. install the frontend bundle -----------------------------------------
log "installing the frontend bundle into $FRONTEND_DIR/dist"
run rsync -a --delete "$STAGE/frontend/" "$FRONTEND_DIR/dist/"

# --- 6. write / update the systemd unit ------------------------------------
# The template's install root is rewritten to $APP_DIR, so a custom path works
# without editing the unit by hand. The unit is always written (created on the
# first deploy, refreshed afterwards) and enabled for boot.
[ -n "$UNIT_TEMPLATE" ] || die "no systemd unit template found in the release artifact"
RENDERED="$(mktemp)"
sed -e "s#${UNIT_ROOT_DEFAULT}#${APP_DIR}#g" -e "s#^EnvironmentFile=.*#EnvironmentFile=-${ENV_FILE}#" \
  "$UNIT_TEMPLATE" > "$RENDERED"
# The service home holds rootless podman's graph — it must be in the unit's
# ReadWritePaths (ProtectSystem=strict makes everything else read-only).
sed -i "s#^ReadWritePaths=.*#& ${SERVICE_HOME}#" "$RENDERED"
# XDG_RUNTIME_DIR (rootless podman's RunRoot base) must point at the service
# user's own runtime dir — /run/user/<uid>, created by loginctl enable-linger.
SERVICE_UID="$(id -u "$SERVICE_USER")"
sed -i "s#^Environment=XDG_RUNTIME_DIR=.*#Environment=XDG_RUNTIME_DIR=/run/user/${SERVICE_UID}#" "$RENDERED"
if [ "$DRY_RUN" = "1" ]; then
  log "[dry-run] would write the systemd unit to $UNIT_PATH"
elif cmp -s "$RENDERED" "$UNIT_PATH"; then
  log "systemd unit unchanged"
else
  log "writing the systemd unit to $UNIT_PATH"
  run install -m 644 "$RENDERED" "$UNIT_PATH"
  run systemctl daemon-reload
fi
run systemctl enable "$SERVICE_NAME"

# The strategies volume is referenced by the unit — create it if missing and
# hand it to the service user (the platform marks it platform-owned on first
# use; it must start out empty or already marked). The chown also covers the
# case where the directory ALREADY exists because userdata mounted a dedicated
# data volume at this path (root-owned) — the service user needs it either way.
STRATEGIES_DIR_EFFECTIVE="$(sed -n 's/^Environment=STRATEGIES_DIR=//p' "$RENDERED" | tail -1)"
if [ -n "$STRATEGIES_DIR_EFFECTIVE" ]; then
  if [ ! -d "$STRATEGIES_DIR_EFFECTIVE" ]; then
    log "creating the strategies directory $STRATEGIES_DIR_EFFECTIVE"
    run install -d -m 755 -o "$SERVICE_USER" -g "$SERVICE_GROUP" "$STRATEGIES_DIR_EFFECTIVE"
  else
    log "handing the strategies directory to $SERVICE_USER"
    run chown "$SERVICE_USER:$SERVICE_GROUP" "$STRATEGIES_DIR_EFFECTIVE"
  fi
fi

rm -f "$RENDERED"

# --- 7. record the release ----------------------------------------------------
echo "$RELEASE_SHA" > "$APP_DIR/platform/VERSION"

# --- 8. restart and health-check ----------------------------------------------
log "restarting $SERVICE_NAME"
run systemctl restart "$SERVICE_NAME"
if [ "$DRY_RUN" = "1" ]; then
  log "[dry-run] would poll $HEALTH_URL"
else
  for i in $(seq 1 30); do
    if curl -fsS "$HEALTH_URL" >/dev/null 2>&1; then
      log "health check passed ($HEALTH_URL)"
      break
    fi
    [ "$i" = "30" ] && {
      # Stop the restart storm before failing: a crash-looping unit would keep
      # restarting (and filling the journal) long after this deploy failed.
      log "health check failed — stopping $SERVICE_NAME to avoid a restart loop"
      systemctl stop "$SERVICE_NAME" || true
      die "service did not become healthy after restart — inspect with: journalctl -u $SERVICE_NAME -n 50 --no-pager"
    }
    sleep 1
  done
fi

# (No deploy-side schedule step: on startup the backend itself reconciles the
# strategy schedule jobs from S3 — runner path changes are picked up there.)

log "deployed $RELEASE_SHA successfully (backup: $BACKUP_DIR/backend-$STAMP.tar.gz)"
