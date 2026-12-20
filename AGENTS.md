# AGENTS.md

Operating guide for coding agents working in this repository.
**Quant Strategy Control Centre** — a web-based control centre to manage, edit,
deploy, schedule and monitor algorithmic trading strategies.

> This project's code, comments and tests reference a "Technical Specification
> v1.2" by section number (spec §4, §7, §10, §13, §14, §16 …). When a comment or
> test cites a section, treat it as the source of intent — preserve that behaviour
> and keep the section citation when you edit the surrounding code.
> The frontend strategy workspace UI is governed by specification amendment
> v1.3 (one full-page, 4-tab create+edit workspace). The v1.2 section
> references above still hold for everything else.

---

## 1. Golden rules (do not break these)

These invariants are load-bearing. Violating any one silently corrupts the
platform or a live trading account.

1. **S3 is the single source of truth.** Each strategy is *one JSON document* at
   `strategies/{strategy_id}.json`. All project source files are
   **Base64-encoded** inside `code.files` (spec §5, §8). There is **no
   database, no GitHub, no git-based versioning, no execution-history store** —
   do not introduce one.
2. **Monaco defines the project; the platform is agnostic** about filenames,
   file types and directory structure. The *one* fixed point is the entry
   point: every strategy ships a `main.py` that the runner invokes; it is not
   user-configurable (a schedule's `command` supplies its arguments). Beyond that
   entry point, never assume a fixed layout inside a strategy project.
3. **Independent Python venv per strategy.** Each strategy runs with its *own*
   interpreter at `{strategy_dir}/.venv/bin/python`. Never run a strategy from the
   platform's own venv.
4. **One bounded `strategy.log` per strategy**, streamed live over WebSocket
   (spec §13). Never add a second log sink or let a strategy write its own.
5. **Deployment is a synchronisation, not a copy.** The deployed project must
   become an exact mirror of the saved Monaco project — stale *project* files
   are removed so removed source can never resurrect — *excluding*
   platform-managed resources (`.venv/`, `strategy.log`, `strategy.pid`) and
   **runtime files** the strategy wrote at run time (tracked via
   `.venv/share/deploy_manifest.json`, see §4).
6. **Strategy code is untrusted input.** The platform enforces safe ZIP
   extraction, argument-array execution (no shell), a non-root user and
   restricted permissions. A venv + non-root user **is not a sandbox** — do not
   relax any of the ZIP/path checks (see §6).
7. **Secrets are never stored in a strategy document** (spec §16). Broker
   credentials come from **AWS SSM Parameter Store** (``SecureString``,
   free — Secrets Manager would bill per secret); platform AWS credentials come
   from the **EC2 IAM role** (no static keys in production).
8. **Live strategies do not auto-resume after EC2 loss** (spec §18, §22). Broker
   reconciliation and explicit authorisation are required. Preserve this.

---

## 2. Repository layout

```
platform/
  backend/              FastAPI app + services + storage + runner + tests
    app/
      main.py            create_app(); wires routers, CORS, static frontend
      api/               strategies · code · deploy · schedules · logs · system · deps
      core/              config (Settings) · logging · paths · security
      models/            common · strategy · system   (Pydantic v2 DTOs)
      services/          code · deploy · log · process · scheduler · strategy
      brokers/           broker adapters: base · dhan · fyers (+ registry)
      storage/           s3 (Boto3 wrapper) · strategy_store (JSON doc store)
    scripts/runner.py    generic scheduled/manual entry point (spec §10, §11)
    deploy/container/    Basefile: the strategy-container base image (built
                         once per Python version by ContainerService)
    tests/               offline pytest suite (in-memory / fake S3)
    requirements.txt  pytest.ini
  client/               quant-client: the strategy-side tick-feed lib (a wheel
                        built and shipped in the deploy artifact, NOT on PyPI)
    src/quant_client/    the importable package (TickFeed + control-channel wire)
    tests/               its own offline pytest suite (fake Redis client)
    pyproject.toml
  frontend/             React + TypeScript + Vite + Tailwind + Monaco + zustand
    src/
      api/client.ts      typed fetch client (base /api/v1)
      components/        Dashboard · FileExplorer · MonacoEditor · LogsPanel · StrategyList · StrategyWorkspace · Sidebar
      pages/SystemSettings.tsx
      lib/cron.ts  project.ts  store.ts (zustand)  types/strategy.ts
deploy/
  systemd/quant-backend.service  example unit (env vars, no .env)
  lib/ensure-python.sh            shared: toolchain + pyenv + Python provisioning
  bootstrap-ec2.sh               one-time Amazon Linux bootstrap (optional)
  deploy-ec2.sh                 instance-side installer (used by CI)
runtime/                platform runtime: locks/ · state/ · scheduler job stores (SQLite)
strategies/             per-strategy projects, .venv, strategy.log (created at runtime)
scripts/ensure_localstack_bucket.py
Makefile
.env.development  .env.production.example
```

On EC2 the filesystem mirrors spec §4 `/opt/quant/` (`PLATFORM_ROOT`, default
`/opt/quant`), parameterised by `PLATFORM_ROOT`. The strategies root can be
pointed at a dedicated data volume via `STRATEGIES_DIR` (recommended in
production, e.g. `/var/lib/quant/strategies`, outside the platform code tree).
**Directory ownership**: the platform writes only into a strategies root or
strategy directory carrying its `.quant-managed` marker (created when the
platform first creates the directory). A pre-existing directory without the
marker is refused — deploy/delete/reconcile fail with a clear error instead of
overwriting foreign content or disk leftovers under a reused `STR-NNN` id. To
adopt an existing directory deliberately, place the marker file in it. The
`runtime/` and `strategies/` trees at the repo root are the *local* equivalents.

---

## 3. Getting it running (local)

Requires Node ≥ 18, Python ≥ 3.11 (3.12 recommended) and Docker (LocalStack).
The scheduler is **dry-run by default** (`SCHEDULER_DRY_RUN=true`), so local work
never fires a scheduled run: schedules stay stored in the strategy documents,
but the in-process scheduler does not start.

```bash
make localstack          # start LocalStack (:4566) + create bucket quant-platform-dev
# `make backend` auto-creates platform/backend/.env (via `make env`);
# or: cp .env.development platform/backend/.env

cd platform/backend
python3 -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt
make backend             # uvicorn :8000 (RELOAD=0 to disable --reload)

cd platform/frontend
npm install
make frontend            # vite :5173, proxies /api and /system -> :8000
# open http://localhost:5173
```

API docs: `http://localhost:8000/api/v1/docs`. Health: `/api/v1/system/health`.

### Make targets

| Target | Purpose |
|---|---|
| `make localstack` / `make localstack-down` | Start/stop LocalStack + create dev bucket (volume preserved) |
| `make env` | Ensure `platform/backend/.env` exists (from `.env.development`; idempotent) |
| `make backend` / `make frontend` | Run the services |
| `make build` | Build frontend → `platform/frontend/dist` (isolated `.npm-cache`) |
| `make lock` | Regenerate `package-lock.json` (commit it for reproducible `npm ci`) |
| `make test` | Backend pytest suite |
| `make lint` | Frontend typecheck (`tsc --noEmit`) |
| `make clean` | Remove caches + build artefacts |
| `make help` | List all targets |

### User accounts & authentication

- **Users live in the same S3 bucket as the strategies** — one document per user
  at `users/{mobile}.json` (the mobile number is the username). No new data
  store (golden rule 1); the documents carry a salted PBKDF2-HMAC-SHA256 hash
  (200k iterations) — the plain password is never stored or logged.
- **Endpoints**: `POST /auth/signup` (full name + mobile + password),
  `POST /auth/signin` (mobile + password), `GET /auth/me`. They return a
  compact **HMAC-signed session token** (`payload.signature`, 12 h TTL) that the
  dashboard sends as `Authorization: Bearer <token>`.
- **Every strategy belongs to a user** (`StrategyDocument.owner_id`): the list
  is filtered by the caller and the single-strategy routes (code, deploy,
  schedules, logs) enforce ownership → **403** for another user's strategy.
  **The operator's token is NOT a bypass**: administrative access to user data
  is an explicit, audited action, not an ambient capability. Documents created
  before user accounts existed (`owner_id=None`) belong to nobody and can only
  be **claimed** by an administrator (`GET /admin/strategies/unassigned`,
  `POST /admin/strategies/{id}/assign`, operator token only — a user token gets
  403). Every assignment is logged.
- **An operator can block a user** (suspend their account). A user document
  carries a `status` (`active` | `blocked`, default `active`); blocking is the
  fast "stop this account now" switch. It is **instant** on two fronts: a
  sign-in is refused, and every session token the account holds stops verifying
  at once — the token check re-reads the user document (S3 is the source of
  truth, golden rule 1), so there is no waiting for the token to expire. The
  operator action is logged (`blocked_at` / `blocked_by`). Endpoints:
  `POST /admin/users/{id}/block`, `POST /admin/users/{id}/unblock` (operator
  token only — a user token gets 403). **Caveat:** blocking stops the *account*,
  not the box — a blocked user's scheduled jobs keep firing until their
  schedules are separately disabled (or the account's strategies are taken
  down); that decoupling is by design (golden rule 8: schedules are the only
  trigger and a run is never auto-killed).
- **Passwords change or reset — no email or SMS is ever sent.** Two mechanisms:
  a **user changes their own** password (`POST /auth/change-password`, user
  token) by supplying their *current* password as the proof of identity; or an
  **operator resets it** for a user (`POST /admin/users/{id}/reset-password`,
  operator token — they don't know the old one). Either way the new password is
  re-hashed, stored on the user document, and a `password_changed_at` timestamp
  is stamped. **That timestamp is what signs out every *other* session at once:**
  the token now carries an issued-at (`iat`), and the verification check rejects
  any token whose `iat` predates `password_changed_at` — the same instant,
  S3-backed invalidation mechanism as blocking (a token issued in the *same*
  second survives; a negligible, documented edge). A self-change returns a
  *fresh* token so the user's own tab stays signed in while the others die; an
  operator reset returns the new password **once** in the response, for the
  operator to hand over out-of-band (e.g. WhatsApp) — it is never logged. **A
  wrong *current* password is a 400, not a 401:** a 401 would fire the frontend's
  `AUTH_REQUIRED_EVENT` and kick the user to the sign-in screen, so the in-place
  error is a 400. No minimum length (only the existing non-empty check).
- **The surfaces split by role:** a *user* sees **Account Settings**
  (`GET /auth/account`) — their own info plus the self change-password form; the
  *operator* sees **System Settings** (infrastructure health). In the sidebar,
  Account Settings is `userOnly`, System Settings + Users are `operatorOnly` — a
  user never sees the infrastructure view, an operator never sees a user's own
  account surface.
- **The admin token (`DEV_API_TOKEN`)** is the operator's break-glass credential:
  it reaches the platform's own endpoints (health, storage, scheduler) and the
  admin routes, but **not** another user's strategies. The dashboard's sign-in
  screen has an *"Operator? Sign in with a token"* mode for it.
- **A stale user token is a 401, never a silent operator.** A presented Bearer
  token that does not verify (expired, or signed by a previous process) is
  rejected even where authentication is disabled — the dashboard then shows the
  sign-in screen for a fresh session. (Regression guard: the silent fallback
  once let a stale session act as `admin` while the UI still showed the user's
  name, which connected a broker under the wrong account.) In development set
  a fixed `AUTH_SIGNING_SECRET` in `platform/backend/.env` so tokens survive
  backend restarts; production always has one (changing it signs every user out).
- **Operators cannot connect brokers.** The broker routes operate on the
  caller's user account; the operator principal gets **400** ("brokers belong
  to a user account — sign in as the user"). Sign in as the user to connect a
  broker on their behalf — an explicit, audited action, never an ambient one.
- **Secrets**: `AUTH_SIGNING_SECRET` (HMAC key for session tokens) and
  `DEV_API_TOKEN` live in `/etc/quant/backend.env` (640 root:quant), generated
  by the deploy. Changing the signing secret signs every user out.
- **Broker connections (Brokers tab)**: a user connects a broker (currently
  **Dhan** and **Fyers**) once; the platform stores the credentials in **AWS SSM Parameter
  Store** as ``SecureString`` parameters under ``SECRETS_PREFIX``
  (LocalStack in development) — free, unlike Secrets Manager — never in an S3
  document or a strategy project (golden rule 7), and never logs them. On
  enable the backend stores the secret, then generates the access token with
  the broker's flow, retrying while the broker rejects the TOTP (each retry
  waits for the next 30 s TOTP cycle — up to `BROKER_CONNECT_ATTEMPTS`,
  ~90 s). **Dhan**: `auth.dhan.co/app/generateAccessToken` with TOTP + PIN.
  **Fyers**: the headless login chain (`api-t2.fyers.in/vagator/v2/` — login
  OTP → verify TOTP → verify PIN → request the app auth code via a **308**
  response) then the auth-code exchange at
  `api-t1.fyers.in/api/v3/validate-authcode` with
  `appIdHash = sha256(client_id:secret_key)` — done with plain requests, so
  the platform venv needs no broker SDK. The endpoints answer **202
  connecting** and the dashboard polls until `connected`/`failed`. The token is
  then regenerated **daily at `BROKER_TOKEN_HOUR` (default 08:00 IST)** by an
  in-process **APScheduler** (BackgroundScheduler + SQLite job store under
  `runtime/broker_scheduler.sqlite3` — the SQLite file is the scheduler's own
  bookkeeping, not a platform data store; connection state stays in S3 at
  `brokers/{user_id}/{broker}.json`, non-secret metadata only). A refresh
  failure keeps the connection and surfaces the error; startup reconcile
  re-arms jobs for connected users and fails attempts a restart interrupted.
  Endpoints: `GET /brokers`, `POST /brokers/{broker}/enable|retry|disable`
  (`{broker}` = `dhan` | `fyers`; the caller's own connections only), and
  `POST /brokers/{broker}/rotate` — the manual token rotation (the ↻ button:
  the 08:00 job on demand, 202 + the dashboard polls the list until
  `last_token_at` advances or a `token rotation failed:` error appears on the
  card; a rotation FAILURE KEEPS THE CONNECTION — the previous token stays
  stored until the broker expires it — and the tick feed rebuilds within its
  credentials-cache TTL on its own). A
  strategy reads `config["brokers"]["<broker>"]["access_token"]`; several
  brokers may be connected at once. Production IAM needs
  `ssm:PutParameter|GetParameter|DeleteParameter|GetParametersByPath|DescribeParameters`
  on the `SECRETS_PREFIX/*` parameter paths (``SecureString`` uses the
  default ``aws/ssm`` KMS key — free, and no explicit ``kms:`` permission is
  needed since SSM's AWS-managed key policy covers it).
   **KMS budget note**: every SecureString read decrypts via KMS
   (~20k requests/month free tier) — so the tick feed worker polls the
   broker document's `last_token_at` stamp (plain S3) and reads SSM ONLY
   when that stamp changes; polling the secret itself on any interval
   burned the whole monthly KMS allowance in ~a day.
   **Each broker's protocol lives in its own adapter** (`app/brokers/`):
   `BrokerService` is broker-agnostic orchestration (enable/retry/disable,
   the background attempt thread, the scheduled refresh,
   `runtime_credentials`); URLs, request shapes, retry rules and the
   secrets-hygiene logging live in `app/brokers/dhan.py` / `fyers.py` behind
   the `ADAPTERS` registry. **Adding a broker = one new adapter module + one
   `ADAPTERS` entry + one `BrokerName` literal** (a test guards the
   registry↔literal sync) **+ its enable/secret DTOs in
   `app/models/broker.py` + the frontend's enable form** —
   `broker_service.py` and the API route table never change.
- **Tick data (per-account market-data feed — Fyers only for now)**: a user
  can enable a live feed for a connected broker account. One feed worker
  (`FyersTickFeed` thread in `app/services/tick_service.py`) owns **one
  broker data socket per user+broker account**, subscribes the desired
  symbol set and publishes normalized ticks (the unified tick contract, v1 —
  `ts_exchange` + `ts_gateway` on every tick; missing fields are `null`,
  never zeros) to a **transient Redis pub/sub** channel
  `ticks:{user_id}:{broker}` (`REDIS_URL`, default `redis://localhost:6379/0`).
  The bus persists nothing (golden rule 1: it is a bus, not a store) — the
  only durable state is the desired subscription set, which lives on the
  broker connection document (`brokers/{user_id}/{broker}.json` → `tick:`),
  so startup reconcile re-arms enabled feeds from S3. The feed worker also
  rebuilds its socket when the daily 08:00 token refresh rotates the token.
  Endpoints (generic over `{broker}`, gated by `TICK_FEEDS` in
  `tick_service.py` — Dhan joins by adding its worker, the routes do not
  change): `GET/POST /brokers/{broker}/ticks/status|enable|disable` and
  `POST .../ticks/subscribe|unsubscribe` (Fyers notation, e.g.
  `NSE:SBIN-EQ`), plus the live **WebSocket**
  `/brokers/{broker}/ticks/stream?token=…` (the logs-stream pattern: token in
  the query string, browser-side only; the page auto-reconnects with a capped
  backoff). **WebSocket handshakes authenticate via the query token at the
  router guards too**: browsers cannot set headers on an upgrade, so
  `get_current_user`/`require_auth` accept `?token=…` when (and only when) the
  ASGI scope is `websocket` — REST stays header-only so tokens never leak into
  access logs (regression: the tick stream 401'd on every prod handshake,
  header-less by nature, while working locally where auth is off). The UI lives at the Fyers broker card
  (click while connected) → the tick-data page (subscribe/unsubscribe chips +
  a live tail like the Logs tab). The **Fyers data-socket SDK is vendored**
  under `app/brokers/_vendor/fyers/` (MIT, 3.2.1) — its PyPI pins are hostile
  (`asyncio==3.4.3` shadows stdlib asyncio); `requirements.txt` gained only
  `websocket-client` and `redis`. Depth (`DepthUpdate`) is a later tier;
  v0 streams `SymbolUpdate` (LTP, OHLCV, top-of-book on Fyers).
  Disabling the broker connection stops its feed (an account's feed cannot
  outlive its broker credentials).
  - **Strategy-side consumption = the `quant-client` lib, not raw Redis.**
    A strategy never opens a broker socket or talks Redis plumbing itself; it
    uses `platform/client/` (the `quant_client` package), which the deploy
    installs into **every** strategy venv (golden rule 3) — it is shipped in
    the deploy artifact as a sibling of the backend (`$APP_DIR/platform/
    client`), NOT on PyPI, because it is platform-internal and coupled to the
    feed worker's protocol. Usage: `from quant_client import TickFeed; feed =
    TickFeed(config); feed.ensure([...]); for tick in feed.stream(max_age=10)`.
    `ensure()` is idempotent: it publishes a subscribe request on a control
    channel `ticks:{user}:{broker}:control`; the feed worker answers with an
    `ack` frame on the *data* channel carrying the last tick per symbol (a
    snapshot, so a strategy joining mid-session has current state).
    `unsubscribe(symbols)` is its twin — the worker RELEASES the consumer's
    claim (the strategy-side context manager unsubscribes what it ensured on
    exit, e.g. the BTST strategy dropping its contract the moment the
    position closes). Claims are a REGISTRY (`symbol → consumer → claimed_at`
    on the broker document): the dashboard claims under ``dashboard``, a
    strategy under its ``strategy_id``; the socket subscribes the UNION and
    drops a symbol only when its LAST claim goes — two strategies sharing a
    symbol keep it alive for each other until both let go. The tick page
    shows provenance per chip, and its ✕ removes only the dashboard's
    claim. `stream(max_age=N)` is staleness-enforced — a tick older than N s,
    or a liveness gap past the heartbeat cadence, raises `TickStaleError`
    (the "never trade on a dead feed" rule, enforced in the lib once). The
    runner injects the gateway as the runtime config's `data` section (see
    §4); the starter template's
    `load_config()` merges it, so `TickFeed(config)` discovers it. **A live
    tick strategy runs all day** — raise `DEFAULT_RUN_TIMEOUT_SECONDS` for the
    shape, and stop it with **halt** (§8: the Logs tab's ■ Halt run button),
    never by relying on the session ending.
- The live **log WebSocket** carries the token as a query parameter (browsers
  cannot set headers on a handshake) and applies the same ownership check.

---

## 4. Architecture

```
Frontend (React/TS/Vite/Monaco) ──REST/WS──▶ Backend (FastAPI/Pydantic/Boto3)
   services · api · storage │ one JSON doc / strategy ▼
                    Amazon S3 / LocalStack : strategies/*.json

EC2 runtime (the deploy root follows the repo name; the spec §4 layout is the same shape):
  /opt/quant-control-centre/platform/backend     /opt/quant-control-centre/platform/frontend
  /var/lib/quant-control-centre/strategies/STR-00x/{ project files, .venv, strategy.log }
  /opt/quant-control-centre/runtime/{ locks, state, scheduler job stores (SQLite) }
```

### Backend
- **App assembly**: `app/main.py::create_app()` builds the FastAPI app and mounts
  every router under `settings.api_base_path` (default `/api/v1`). The module
  exposes `app = create_app()`. Serve the built frontend via `StaticFiles` when
  `platform/frontend/dist` exists.
- **Config**: `app/core/config.py::Settings` is **100% environment-driven** so the
  same Boto3 abstraction works against LocalStack (dev) and AWS S3 (prod).
  `get_settings()` is `@lru_cache`-d — it is a process singleton.
- **Storage**: `S3Storage` (thin Boto3 wrapper) + `StrategyStore` (JSON document
  store). Object key = `strategies/{strategy_id}.json`; writes use **AES256
  server-side encryption** and **ETag conditional writes** for idempotency /
  no-silent-overwrite.
- **Dependency injection**: service singletons live in `app/api/deps.py`
  (`@lru_cache`). Services accept `settings: Settings | None = None` and fall back
  to `get_settings()`.
- **Runtime files** (`code_service.list_runtime_files` / `read_runtime_file`,
  `GET /strategies/{id}/runtime-files` + `GET .../runtime-files/{rel_path:path}`):
  files a strategy wrote into **its own directory** at run time (state JSON,
  downloaded data, …). They are **read-only** and **never part of the S3
  project** — listing/reading never promotes them into `code.files` (golden
  rule 1). Exclusion policy: `strategy.log`, `runner.log`, `strategy.pid`, any
  `*.log` at any depth and any dot-hidden entry/component (`.venv` pruned from
  the walk) are never listed or readable. Reads are jailed to the strategy
  directory (`normalize_relative_path` + `is_reserved` + symlink resolution),
  capped at 2 MB per read (`truncated` flag; binary content comes back
  base64). `ValueError` → 400, `FileNotFoundError` → 404. **Deploys preserve
  runtime files**: `_sync_into` deletes only files recorded in the previous
  deploy's manifest (`.venv/share/deploy_manifest.json`) that the current
  project no longer contains — stale project files — and keeps everything else
  on disk (run state survives; removed source cannot resurrect). With no
  manifest (first deploy after this change) nothing outside the project is
  deleted; empty directories left behind are pruned.
- **Routers**: `strategies` (CRUD), `code` (get/save/ZIP upload), `deploy`
  (deploy/start/stop/restart/status — *start/stop/restart are schedule* operations:
  they enable/disable the strategy's schedules; the platform never launches or
  kills a process itself), `schedules` (CRUD + enable/disable),
  `logs` (tail/download/WebSocket stream), `system` (health/storage/scheduler).
  Every admin router is wrapped in `Depends(require_auth)`.
- **Public liveness probe**: `GET /health` (and `/healthz`) at the app root is
  unauthenticated and cheap — no S3/scheduler/filesystem calls — for load
  balancers, systemd/ELB checks and the CI health check. The richer
  storage/scheduler health view stays authenticated at
  `{api_base_path}/system/health`.
- **Runner** (`scripts/runner.py`): generic, invoked by the in-process strategy
  scheduler (APScheduler — the platform's *only* way to run a strategy on a
  schedule), keyed by the owning `--strategy-id` and `--schedule-id` (schedule
  ids are only unique per strategy). Verifies
  enabled/deployed/schedule state, acquires the OS lock, launches the
  strategy's own venv interpreter with a generated runtime config, and enforces
  the timeout. Its output lands in the strategy's own
  `{strategies}/{strategy_id}/runner.log` — never a shared log sink.

### Frontend
- **Stack**: React 18 + TypeScript 5.7 + Vite 6 + Tailwind 3 + Monaco
  (`@monaco-editor/react`) + zustand 4.
- `src/api/client.ts` — single typed fetch client; base `/api/v1`; Bearer token
  from `localStorage`; throws `ApiError`. **Responses are validated at runtime**,
  not just at compile time.
- `src/types/strategy.ts` mirrors the backend Pydantic models — keep the two in
  sync when a model field changes.
- `src/store.ts` — zustand store (navigation + current strategy).
- Dev server (:5173) proxies `/api` and `/system` to `API_PROXY_TARGET`
  (default `http://localhost:8000`); in prod the built frontend is served by the
  same host as the API.
- **Strategy workspace** (`src/components/StrategyWorkspace.tsx`, spec amendment
  v1.3) is a single full-page IDE workspace used for **both** creating and
  editing: one component, two routes. `+ New strategy` opens it empty via the
  `new-strategy` route; opening an existing strategy opens the **same** workspace
  populated via the `strategy` route (id = `route.id`). There is no creation
  modal, no separate edit page and no separate scheduling page.
- **Persistent header + a 4-tab bar** (only the active tab's body renders):
  **Code** — a resizable Monaco file explorer on the left and the Monaco editor
  (multiple open-file tabs, unsaved-change dots, create/rename/delete files and
  nested folders, ZIP upload) filling the rest; a separate collapsible
  **"Runtime files"** section at the bottom of the explorer lists files the
  strategy wrote into its own directory at run time (logs/pid/hidden excluded)
  — refreshed on load, on tab switch, after save/deploy and via a ⟳ button;
  opening one shows it in a **read-only** Monaco viewer with an amber banner
  (never merged into the project tree, never saved into S3); **Configuration** — name ·
  description · an *enabled* toggle (activate schedules on save) · an
  **Allow simultaneous cron triggers** toggle (per-strategy opt-in for
  overlapping runs — see below) · parameters; the entry Python version is no
  longer user-editable here (the entry point is fixed to `main.py`; it comes
  from platform settings); **Schedules** — multiple independent
  cron schedules, each with a unique `SCH-NNN` id, name, cron expression,
  timezone (default `Asia/Kolkata`), an optional `command` (arguments passed to
  the entry point, split into an argument array — no shell), a live preview of
  the scheduled command (the runner invocation the in-process APScheduler
  executes, plus the runner's second-stage launch command on the strategy's own
  venv) and an enabled toggle (add / edit / delete / enable-disable, ids
  preserved on edit); the schedule
  editor also shows the **next runs** of the expression (server-side croniter,
  `GET /system/scheduler/preview`) — like EventBridge's next occurrences, which
  makes day-of-week surprises visible (`1-5` = Mon–Fri, so it skips weekends);
  **Logs** — the single `strategy.log`: the panel **polls** it every 3 s
  (incremental fetch from the last offset), with auto-scroll, search, level
  filters, a **Refresh** button for an on-demand reload and a download. (The
  WebSocket stream endpoint still exists for API consumers.)
- **One shared editing state** backs every tab; switching tabs never discards
  changes — the Code body stays mounted (the Monaco model survives; a `resize`
  event re-lays-out the editor when the Code tab is shown) and the Logs body is
  lazy-mounted. The unsaved indicator covers changes in *all* tabs, and **Save**
  persists the whole document (tree + configuration + schedules) into the
  strategy's single S3 JSON object: `strategiesApi.create` for a new strategy,
  otherwise an **ETag-conditional** `codeApi.save(id, files, etag)`
  (a mismatch → 409 "modified elsewhere") followed by metadata
  `strategiesApi.update` and a `schedulesApi.*` reconcile (drop removed, upsert by
  server id). **Deploy** saves first (blocking if the save fails) then
  `deployApi.deploy`, preserving the exact directory structure. **Cancel** returns
  to the strategy list and prompts "Discard changes / Keep editing" only when
  unsaved changes exist; it never saves or deploys. `StrategyDetail` and
  `components/tabs/` are removed.

### Data model (key identifiers & enums)
- **Strategy ID**: `STR-NNN` (3-digit, zero-padded, sequential).
- **Schedule ID**: `SCH-NNN`.
- **Deployment status**: `not_deployed | deployed | failed`.
- **Runtime states**: `not_deployed | stopped | running | failed | disabled`.
- **Entry point**: fixed to `main.py` (`DEFAULT_ENTRYPOINT`); not stored per
  strategy and not user-configurable. The strategy's own venv interpreter runs it.
- **Schedule `command`**: an optional string of arguments passed to the entry
  point when the schedule fires; the runner splits it into an argument array (no
  shell — golden rule 6) and appends it to the `main.py` invocation.
- **Runtime values** (Python version, run timeout, concurrency) come from platform
  **settings**, not the strategy document; the generated runtime config carries
  them for the running process.
- **Cron expressions**: 5- or 6-field expression (6 = leading seconds field);
  default timezone `Asia/Kolkata`; default region `ap-south-1`. Each schedule's
  timezone is applied by its APScheduler trigger (explicit, independent of the
  host clock). The trigger conversion also translates cron's day-of-week
  numbering (0/7=Sunday) into APScheduler's (0=Monday) — see
  `strategy_scheduler.cron_trigger`.
- **Runtime config** is written to `{strategy_dir}/.venv/share/runtime_config.json`
  — it is **not** part of the user's Monaco project and must never be persisted
  into the S3 document. On **every launch** it also carries a `brokers` section
  with the strategy owner's connected broker credentials (Dhan and/or Fyers:
  `client_id` + the daily-refreshed `access_token` + `generated_at` each; `{}` when
  no broker is connected or Parameter Store is unreachable — a broken Parameter
  Manager stops the token, never the run). The starter template's
  `load_config()` merges it, so a strategy reads
  `config["brokers"]["dhan"]["access_token"]`; strategies must never hard-code
  a token (it expires daily). The **runner** constructs its own
  `BrokerService` (`scripts/runner.py`) — it runs in a separate process from
  the API, so the injection must be wired there too (a source-level test
  guards this). On **every launch** it also carries a `data` section with the
  owner's enabled tick feeds (per-account market-data gateway): a strategy
  with a Fyers tick feed enabled reads
  `config["data"]["gateway"]["fyers"]["channel"]` (+ `url`, `transport`,
  `subscriptions`) and consumes the feed over the localhost Redis pub/sub —
  `{}` when no feed is enabled or the provider fails (the injection must
  never block a run). The **runner** constructs its own `TickService` next to
  its `BrokerService` for this — same separate-process wiring. The starter
  template's `load_config()` merges this `data` section next to `brokers`, so a
  strategy hands `config` straight to `quant_client.TickFeed(config)` — the lib
  is auto-installed into the venv (see §3), never listed in the strategy's own
  requirements.

---

## 5. Conventions

### Python
- Start every module with `from __future__ import annotations` and a module
  docstring (often a spec section reference). Keep both.
- **Type hints throughout.** Pydantic **v2** for models and `Settings`.
- Each service owns a dedicated exception (`CodeError`, `DeployError`,
  `ProcessServiceError`, `StrategyServiceError`, `S3Error`) and the **API layer**
  maps these to HTTP status codes. Services raise domain errors; they do not raise
  `HTTPException`.
- Services are constructed with `settings=None` / `store=None` fallbacks so tests
  can inject fixtures.
- Use the platform's logger (`app/core/logging.py::get_logger`), not `print`
  (except the runner, which logs to stdout for the scheduled job's capture).
- Prefer argument-array `subprocess` calls over `shell=True` (no interpolation).

### API
- Base path `/api/v1`. Keep routes under the router `prefix`
  (`/strategies`, `/system`). Conditional writes carry an ETag
  (`if_match_etag`).
- Interactive docs: `/api/v1/docs`.

### Frontend
- TypeScript strict; run `make lint` (`tsc --noEmit`) before committing.
- Keep `src/types/strategy.ts` aligned with `app/models/strategy.py`.
- Build output goes to `platform/frontend/dist`; `make lock` to refresh
  `package-lock.json`.

---

## 6. Security & safety (critical for a trading platform)

- **Safe ZIP extraction** (`code_service.import_zip` + `core/paths.py`) rejects:
  path traversal (`..`), absolute paths, symlinks (checked via `external_attr`
  unix mode), non-regular files, reserved-resource collisions, and exceeds
  `max_upload_bytes` (50 MB) / `max_upload_files` (5000) / `max_single_file_bytes`
  (10 MB). **Do not weaken any of these.**
- **Reserved resources** (`core/paths.py::RESERVED_TOP_LEVEL`): `.venv`,
  `strategy.log`, `strategy.pid` — a user project can never overwrite or delete
  them. Preserve `assert_safe_path` / `is_reserved` usage everywhere paths enter.
- **Execution**: dedicated non-root user, argument-array commands, per-strategy
  venv, OS-level execution lock (`runtime/locks/{id}.lock`) preventing duplicate
  runs, bounded `strategy.log` (10 MB), enforced run timeout
  (`SIGTERM` → grace → `SIGKILL` on the process group).
- **Auth** (`core/security.py`): `require_auth` enforces a Bearer token when
  `AUTH_ENABLED`; `ensure_production_https` rejects non-HTTPS in production.
  Production uses the EC2 IAM role — **never hard-code AWS credentials.**
- **Kill switch** (`process_service.set_kill_switch`): blocks new order
  submissions via a local guard flag; it never auto-cancels broker orders.
- **Virtual sub-accounts (the DFA)**: every strategy carries an `allocation`
  (₹) — its slice of the shared broker account (Indian brokers have no real
  sub-accounts). The API requires a positive allocation on create and on the
  first save of a legacy document; followed copies are born unallocated and
  **cannot arm schedules** until the follower allocates (reconcile skips
  unallocated strategies). The runner injects `config["allocation"]`; the
  quant-client broker session gates `enter` on the broker's own margin
  verdict (`/margincalculator`) against `available = balance − reserves`,
  refuses with `AllocationExceeded`, and releases the reserve + folds the
  realized P&L on `exit`. The passbook is `dfa_state.json` in the strategy
  directory (runtime file, golden rule 1); charges are folded by the daily
  reconcile from the broker's trade history (correlationId attribution).
- **Strategy container isolation (dual-mode, `RUNTIME_ISOLATION=process|container`)**:
  when `container`, each deploy builds a per-strategy OCI image (base image
  `python:{ver}-slim` from `deploy/container/Basefile`, requirements layered
  before the project, smoke-tested by importing the entry point INSIDE the
  image) and the runner launches it via **docker** (the only supported
  runtime; `CONTAINER_RUNTIME` may point at a specific binary). The
  container gets ONLY: its own strategy directory (RW), the runtime config
  (RO), a curated env (`QUANT_RUNTIME_CONFIG` — the backend's systemd secrets
  no longer inherit into strategy processes), the default bridge network (no
  host loopback), and cgroup limits (memory/cpus/pids). Every container
  precondition missing (no runtime, no image) falls back to process mode —
  a run is never blocked on the toolchain. Halts/timeouts stop containers
  **by name** (`<runtime> stop -t <grace>`); the pid-based kill remains the
  hard fallback. Docker must be installed and running on the host.

---

## 7. Testing

- Backend: `make test` (offline; `tests/conftest.py` provides `FakeS3`, a
  temp-dir `settings`, `store` and `strategy_service`). Tests run with
  `ENVIRONMENT=test` and `SCHEDULER_DRY_RUN=true`.
- Add coverage per spec §19: storage, editor/project, deployment, scheduling,
  runtime, logging and **security behaviour** (ZIP/path rejection, ETag
  conditional write, lock, timeout, kill switch).
- Tests never touch real AWS — keep them on the in-memory / fake S3 path.

---

## 8. Deployment / scheduling flow (how pieces fit)

- **Deploy** (`deploy_service.deploy`, spec §10): block if running (unless
  `wait_if_running`), validate entrypoint + paths, compute source hash, stage into
  a temp dir, `py_compile` every `.py`, create/refresh the venv, install
  dependencies, **smoke-test import the entry point — a failure (or timeout)
  fails the deploy** (an unimportable strategy would fail on every scheduled
  tick), then sync into the live dir, reconcile schedules, and mark `deployed` with the
  source hash. **Staging guarantees the live project is untouched on failure.**
  When `RUNTIME_ISOLATION=container`, the deploy additionally builds the
  per-deploy strategy image from the staged project and smoke-tests the entry
  point inside it (fail-open: a failed build logs and the runs fall back to
  process isolation).
  The sync is origin-aware: files recorded in the previous deploy's manifest
  (`.venv/share/deploy_manifest.json`) that the current project dropped are
  deleted (stale project files); files the strategy wrote at run time are
  preserved — see §4 runtime files.
- **Deploy progress is visible.** Every step (staging, venv creation, full pip
  stdout/stderr, smoke test, sync, reconcile, final status) is written to the
  strategy's own `strategy.log` tagged `DEPLOY` / `ERROR` — the single log the
  Logs tab tails (golden rule 4: never a second log sink).
- **Strategy schedules live in the in-process APScheduler** (see §4 above and
  `app/services/strategy_scheduler.py`). No system cron daemon is involved:
  the trigger, job store and misfire handling are the backend's own, so a
  deploy is just a service restart — the startup reconcile rebuilds every job
  from S3.
- **Schedule reconcile** (`scheduler_service.reconcile`): diffs the desired job
  set (enabled schedules of enabled strategies) against the scheduler's job
  store, removing stale jobs and upserting current ones, and pre-creating each
  strategy's directory so the runner's log redirect can't fail. A schedule
  with an unparseable cron expression is *skipped* (reported in the result),
  never allowed to break the rest. In dry-run nothing is registered. Every
  schedule change (create/update/delete/enable/disable), every strategy
  enable/disable and every deploy triggers a reconcile (scoped to the
  affected strategy); the startup reconcile is a full sync from S3.
- **Start/stop are schedule operations** (`deploy.py` → `SchedulerService`, spec
  §14): *start* enables the strategy's schedules and *stop* disables them —
  both reconcile the scheduler's jobs. The platform never launches or kills a
  process itself.
- **Halt kills the CURRENT run — the one explicit kill path**
  (`POST /strategies/{id}/halt` → `ProcessService.stop`): SIGTERM to the
  process group → the grace period → SIGKILL. It exists because long-running
  strategies (a live tick consumer runs through the whole session) otherwise
  have no way to stop from the dashboard. Halt is always user-initiated
  (nothing in the platform halts a run on its own — spec §18/§22 hold), it
  leaves the schedules untouched (use `stop` for those), never cancels broker
  orders, and logs a `HALT` verdict into the strategy's own log. Halt also
  RELEASES the strategy's tick claims (its data subscriptions die with the
  process — the user stopped the strategy now; the feed worker's drift check
  unsubscribes the symbols within ~60 s). The UI shows
  the live state and a **■ Halt run** button in the Logs tab header (polled
  alongside the log). A not-running strategy answers **409**.
- **Run trigger is schedule-only.** The two-stage chain: APScheduler job →
  platform runner
  (`scripts/runner.py`, platform venv — it needs the platform's code for S3
  state checks, locking and timeouts) → the strategy's own venv interpreter
  running `main.py` with the schedule's args. The runner is the only thing that
  launches and (on timeout) kills a run: verify state → lock → launch own venv
  interpreter → write state JSON → enforce timeout. Its own stdout lands in the
  strategy's `runner.log` (the job body appends it, exactly like the old cron
  redirect).
  `process_service.runtime_status` still derives `running` from a live PID, and
  `set_kill_switch` blocks new orders (it never auto-cancels broker orders).

---

## 9. Checklist before finishing a change

- [ ] Preserve the golden rules in §1 (esp. S3-as-truth, untrusted-code checks).
- [ ] `make test` passes (offline); new security path has a test.
- [ ] `make lint` passes (frontend) and edited Python is type-consistent.
- [ ] If a model field changed: update **both** `app/models/strategy.py` and
      `src/types/strategy.ts`.
- [ ] No static AWS credentials, no secret in a strategy document, no new log
      sink, no new data store.
- [ ] Strategy start/stop/restart reconcile the schedule jobs — no direct process
      launch or kill; the scheduled runner is the only trigger.
- [ ] If the scheduled command changed (`strategy_scheduler.run_schedule`,
      `runner_paths`): update the frontend mirror `src/lib/cron.ts`
      (and its `GET /system/scheduler` path fields) in the same change.
- [ ] Keep spec-section citations and module docstrings when editing.
- [ ] Strategy create+edit use the single full-page `StrategyWorkspace`
      (4 tabs: Code / Configuration / Schedules / Logs); no modal, no
      separate edit or scheduling page, no fixed main.py structure.

---

## 10. Gotchas

- **`get_settings()` is cached** — it won't pick up env changes within a running
  process; restart uvicorn (or reload) after editing `.env`.
- **Scheduler dry-run** is the local default; a "successful" local reconcile
  registers nothing — schedules stay stored in S3 and the in-process scheduler
  never starts, so nothing fires.
- **LocalStack settings must not leak into production.** `S3_ENDPOINT_URL`
  and `S3_USE_SSL` only apply to local environments; production always uses
  real AWS S3 over TLS (IAM role). `S3_ENDPOINT_URL` set while
  `ENVIRONMENT=production` is a startup error, not a silent no-op.
- **Ownership marker `.quant-managed`.** The strategies root and every strategy
  directory must carry it before the platform writes or deletes anything.
  `ensure_managed_dir` / `ensure_managed_strategies_root` (`core/paths.py`)
  create+mark or refuse; deploy, delete and reconcile all funnel through them.
  The marker is in `RESERVED_TOP_LEVEL`, so a user project can neither forge it
  nor have a deploy sync delete it. Adopting an existing directory on purpose =
  place the marker in it manually.
- **Day-of-week numbering differs between cron and APScheduler.** cron (and
  croniter, the preview) number days **0/7=Sunday … 6=Saturday**; APScheduler
  numbers them **0=Monday … 6=Sunday**. `strategy_scheduler.cron_trigger`
  translates the field (and accepts 7=Sunday) — never pass a cron day-of-week
  expression straight into `CronTrigger` (a raw "1-5" would fire Tue–Sat).
- **Concurrency is a platform default with a per-strategy opt-in.** The
  platform refuses a second run while one is alive (`ALLOW_CONCURRENT_RUNS`,
  `is_running()`). A multi-leg strategy (an intraday book plus an overnight
  book) needs its legs on independent schedules, so the strategy document
  carries `allow_concurrent_runs`; `ProcessService.start()` ORs it with the
  platform setting. The Configuration tab gates the switch behind a modal that
  spells out the risk: two concurrent runs share **one DFA passbook** and
  **one state file**, so the strategy must be written for it (each leg owns its
  own state key and its own margin budget). Never enable it for a
  single-position strategy — the duplicate-entry guard is the only thing
  stopping a second position.
- **Stop ≠ kill.** `stop`/`disable` only deregister the strategy's schedule
  jobs; a run
  already in progress (fired by a prior tick) finishes on its own — it is never
  auto-killed and never auto-closes broker positions (spec §18/§22). To halt an
  in-flight run deliberately, use the **halt** endpoint (or the Logs tab's
  ■ Halt run button — see §8): SIGTERM → grace → SIGKILL, schedules untouched.
  The **kill switch** is the third tool: it blocks new *orders* while the run
  keeps living (it is read at launch via the runtime config, so a run must be
  launched after the switch is set — or the strategy polls its state file).
- **Runner paths follow `PLATFORM_ROOT`.** The scheduled jobs run
  `scheduler_service.runner_paths()` (spec §4 layout under `PLATFORM_ROOT`,
  `venv` with a `.venv` fallback), not hard-coded `/opt/quant`. The frontend
  preview fetches these paths from `GET /system/scheduler`.
- **Binary ZIP assets** are stored as `"\x00BINARY\x00" + base64(...)` — a
  deliberate marker; do not "clean it up" into plain base64.
- **`.npm-cache/`** exists so a root-owned `~/.npm` (a known npm bug) can't break
  the build; build via `make build`, not a bare `npm run build`.
- **`.env` must live in `platform/backend/`** (the CWD of `make backend`); `Settings` loads `.env` relative to CWD, so a repo-root `.env` is ignored. `make backend` now auto-provisions it via the `env` target, but if the backend is started by hand, run `make env` first. Without it the backend falls back to real AWS S3 with the placeholder `localstack`/`testpass` creds and fails with `InvalidAccessKeyId` (not a LocalStack problem).
- **The scheduled runner loads `.env` itself.** The job subprocess inherits the
  backend's environment, but `scripts/runner.py` may also be invoked by hand
  (CLI, API subprocess), so it explicitly loads
  `platform/backend/.env` (absolute path from its own location) before reading
  settings — otherwise it could hit real AWS with placeholder creds and every
  tick would die with `InvalidAccessKeyId`.
- **A strategy's `main.py` is executed as a script** — defining `run(config)`
  without calling it does nothing on a tick. The starter template ships the
  contract: an `if __name__ == "__main__":` block invoking
  `run(load_config())`, where `load_config()` merges the Configuration-tab
  parameters (from the runtime config at `QUANT_RUNTIME_CONFIG`) with the
  schedule's CLI args (`--key value` → `config[key]`, valueless flags →
  `True`).
- Directory is spelled **"centre"** (British) on disk; the product name uses the
  same spelling. Keep it consistent.

- **Schedule-card preview is a frontend mirror.**
  `platform/frontend/src/lib/cron.ts` re-implements
  `strategy_scheduler.run_schedule` / `runner_paths` (per-strategy
  `runner.log`; runner paths come from `GET /system/scheduler`, falling back to
  the spec §4 `/opt/quant` layout) so the preview shows the exact command the
  scheduler executes — keep the two in sync if the backend job body changes.

- **A dependency on a WebSocket route must take `HTTPConnection`, not
  `Request`.** Starlette's `Request` asserts its scope is `http`, so a guard
  annotated `request: Request` that runs on a websocket route (e.g. the
  router-level auth dependency) **500s on every handshake** once it is
  reached. FastAPI injects `HTTPConnection` (the common base of
  `Request`/`WebSocket`) on both route types — `scope` and `query_params`
  live on it. The auth guards in `core/security.py` use this to accept the
  WS query token (§3).
- **Two different logs.** A scheduled run produces *runner.log* (the runner's own
  `STARTED/SKIP/ERROR` stdout, appended by the scheduler's job body) and
  *strategy.log* (the strategy process's stdout/stderr, written by
  `process_service._launch`). A strategy's `print()` goes to `strategy.log`,
  never to `runner.log`.

- **Editor tree is decoded; the S3 store is base64.** Build the Monaco project
  tree from `codeApi.get(id)` (UTF-8 text), never from `doc.code.files` (raw
  base64); after a Save the local baseline is the decoded tree. Saves are
  ETag-conditional: `GET /strategies/{id}` returns the S3 ETag as a response
  header and `codeApi.save(id, files, etag)` is the
  conflict-detected write — never generate a new strategy id when editing.

---

## 11. Production deployment (env vars, no `.env`)

- **No `.env` file in production.** `Settings` is environment-driven and reads
  **real environment variables first**; `platform/backend/.env` is an optional
  dev convenience (CWD-relative) and is never deployed. Do not put secrets in
  env files either — AWS access comes from the **EC2 IAM role** (golden rule 7).
  Reference unit: `deploy/systemd/quant-backend.service` (all configuration as
  `Environment=` lines; `S3_ENDPOINT_URL` must be **unset** in prod so boto3
  talks to real AWS).
- **`S3_ENDPOINT_URL` / `S3_USE_SSL` are LocalStack-only settings.** The S3
  client applies a custom endpoint (and `use_ssl`) only in local environments
  (`ENVIRONMENT=development|local|test`); in production it always uses real AWS
  over TLS with the IAM role. A leftover dev endpoint would be *ignored* — so
  the platform now refuses to start when `ENVIRONMENT=production` and
  `S3_ENDPOINT_URL` is set, instead of silently misleading the operator.
- **One service runs the dashboard.** The backend serves the built frontend
  (`platform/frontend/dist`) via `StaticFiles`, so dashboard and API share an
  origin — no separate frontend host, no runtime env in the browser bundle.
- **Behind a TLS-terminating proxy, start uvicorn with
  `--proxy-headers --forwarded-allow-ips=<proxy ip>`.** `HTTPS_REQUIRED=true`
  checks `request.url.scheme`; without forwarded-proto handling uvicorn sees
  `http` behind nginx and every request fails with 503.
- **Auth**: `AUTH_ENABLED=true` requires `DEV_API_TOKEN` to be set — without it
  every admin request fails with "no admin credential configured" (500). The
  dashboard sends `Bearer <token>` read from `localStorage["api_token"]`; there
  is no login screen (a real login/RBAC is a Phase 6 item), so the token is
  entered in the browser once.
- **Redis must run on the box** for tick data (`REDIS_URL`,
  `redis://localhost:6379/0`): a plain `redis-server` systemd unit (bind
  127.0.0.1, persistence off — the bus is transient by design). Without it the
  feed workers still run; publishing degrades to gaps and stream sockets
  surface `bus unavailable` instead of dying.
- **Scheduled jobs inherit the service's environment.** The APScheduler runs
  inside the backend process, so the systemd unit's `Environment=` lines (and
  `/etc/quant/backend.env`) reach the runner subprocess directly — the whole
  crontab `SHELL=/ PATH=/ ENVIRONMENT=…` preamble machinery is gone. Do not
  start a second scheduler process (e.g. a script calling `reconcile`) next to
  the service: two schedulers would fight over the SQLite job store.
- **Filesystem**: strategies live on a dedicated data volume
  (`STRATEGIES_DIR=/var/lib/quant-control-centre/strategies`, outside the
  platform code tree); `runtime/` (locks, state, scheduler job stores) stays
  under `PLATFORM_ROOT=/opt/quant-control-centre`. Both are subject to the
  `.quant-managed` ownership guard (§2). The install root follows the repo
  name (**"centre"** spelling, §10) — change it in the service env file *and*
  the CI `APP_DIR` variable together; the deploy script rewrites the systemd
  unit's paths to `APP_DIR` automatically.
- **After changing any env var: restart the service** — `get_settings()` is
  cached for the process lifetime.

### Production env matrix (EC2 + IAM role)

| Variable | Prod value | Notes |
|---|---|---|
| `ENVIRONMENT` | `production` | disables LocalStack fallbacks; enables auth/HTTPS guards |
| `AWS_REGION` | `ap-south-1` | must match the bucket region |
| `S3_BUCKET` | `quant-platform-prod` | the strategy-document bucket |
| `S3_ENDPOINT_URL` / `S3_USE_SSL` / `S3_ADDRESSING_STYLE` | **unset** | prod ⇒ real AWS, TLS, virtual-host style |
| `AWS_ACCESS_KEY_ID` / `AWS_SECRET_ACCESS_KEY` | **unset** | the EC2 IAM role provides credentials |
| `PLATFORM_ROOT` | `/opt/quant-control-centre` | platform code + `runtime/` (locks, state, scheduler job stores) |
| `STRATEGIES_DIR` | `/var/lib/quant-control-centre/strategies` | dedicated volume, outside the code tree |
| `AUTH_ENABLED` / `DEV_API_TOKEN` | `true` / strong secret | without the token every admin request 500s; the operator's break-glass credential |
| `AUTH_SIGNING_SECRET` | strong secret | HMAC key for the user session tokens (in `/etc/quant/backend.env`); changing it signs every user out |
| `SECRETS_PREFIX` | `quant-control-centre/brokers` | SSM **Parameter Store** path prefix holding broker credentials (Dhan/Fyers TOTP keys / PINs / client ids) as `SecureString` — free; the IAM role needs put/get/delete on it |
| `BROKER_TOKEN_HOUR` / `BROKER_CONNECT_ATTEMPTS` / `BROKER_SCHEDULER_ENABLED` | `8` / `3` / `true` | Dhan & Fyers token refresh at 08:00 IST; TOTP retries per attempt; the in-process APScheduler |
| `REDIS_URL` | `redis://localhost:6379/0` | localhost pub/sub the tick feeds publish to (transient bus — no persistence, no history; nothing else in the platform uses Redis) |
| `RUNTIME_ISOLATION` / `CONTAINER_RUNTIME` | `process` / unset | `container` = strategies run in per-deploy OCI images (docker only; `CONTAINER_RUNTIME` overrides the binary). Every precondition missing falls back to `process` — never blocks a run |
| `CONTAINER_MEMORY` / `CONTAINER_CPUS` / `CONTAINER_PIDS_LIMIT` | `512m` / `1` / `256` | per-strategy container cgroup limits |
| `TICK_MAX_SYMBOLS` | `200` | per-account subscription cap across a feed's symbols |
| `HTTPS_REQUIRED` | `true` | requires uvicorn `--proxy-headers` behind nginx |
| `SCHEDULER_DRY_RUN` | `false` | start the in-process strategy scheduler (APScheduler) and register the jobs |
| `DEFAULT_TIMEZONE` | `Asia/Kolkata` | default for new schedules |
| `DEFAULT_PYTHON_VERSION` | `3.12` | the version used for the **per-strategy venvs** (and the platform's own venv) — broker SDKs (fyers-apiv3, dhanhq) pin dependencies whose wheels only exist for the older versions; on 3.14 pip builds aiohttp from source (slow, often failing). pyenv manages the interpreter (`pyenv global`). |
| `DEFAULT_RUN_TIMEOUT_SECONDS` / `PROCESS_GRACE_PERIOD_SECONDS` | `3600` / `30` | run cap, SIGTERM→grace→SIGKILL |
| `ALLOW_CONCURRENT_RUNS` | `false` | platform default: one run per strategy. A strategy document may opt in with `allow_concurrent_runs: true` (Configuration tab, behind a risk disclaimer) — needed by multi-leg strategies whose legs must fire on independent schedules |
| `LOG_LEVEL` | `INFO` | platform log |

IAM role needs only `s3:ListBucket` on the bucket and
`s3:GetObject|s3:PutObject|s3:DeleteObject` on `bucket/*`, plus
`ssm:PutParameter|GetParameter|DeleteParameter|GetParametersByPath|DescribeParameters`
on `SECRETS_PREFIX/*` (broker credentials — SSM Parameter Store, free;
`SecureString` decrypts through the default `aws/ssm` KMS key, which SSM's
key policy allows without explicit `kms:` permissions). Keep the admin
token in a root-owned systemd `EnvironmentFile=` (chmod 600), not in the unit
or the repo.

---

## 12. CI/CD (GitHub Actions → EC2)

- **Python is provisioned on demand.** `deploy/lib/ensure-python.sh` (shared by
  the deploy and the bootstrap) checks the state and acts only when needed:
  build toolchain via dnf/yum → pyenv via the **official installer**
  (`https://pyenv.run`, fetched to a file first rather than piped into bash,
  with a git-clone fallback) into `/opt/pyenv` (shared, world-readable) →
  `pyenv install --skip-existing 3.14` → `pyenv global 3.14` →
  `/etc/profile.d/pyenv.sh`. (No cron/cronie setup: strategy schedules fire
  from the backend's in-process APScheduler.) The deploy calls it whenever the platform venv is missing, so **a fresh
  instance needs no manual step** — the first CI deploy provisions everything.
  The service does not inherit a login shell's PATH, so the systemd unit sets
  `PATH` (with `/opt/pyenv/shims`), `PYENV_ROOT` and
  `DEFAULT_PYTHON_VERSION=3.14` so the service can build per-strategy venvs
  with the right interpreter.
- **`deploy/bootstrap-ec2.sh`** — optional explicit one-time run (Amazon
  Linux, as root): the same Python provisioning plus the `quant` service user
  and the directory layout (`$APP_DIR`, `$STRATEGIES_DIR`, `runtime/`).
  Idempotent; `DRY_RUN=1` prints the plan.
- **One pipeline: `.github/workflows/ci-deploy.yml`** — a single workflow with
  two jobs:
  - **`gate`** — backend pytest (offline, fake S3 — no secrets needed) +
    frontend `typecheck` + production `build`, then packages
    `backend.tar.gz` (code + the systemd unit; excludes venv/`.env`) and
    `frontend-dist.tar.gz` and uploads them as an artifact. The backend
    artifact also carries the strategy-side **`quant-client`** lib (as a
    `client/` sibling of the backend code, with the **wheel CI prebuilds** in
    `client/dist/` — pip's in-place build must write egg-info into the
    package dir, and the installed platform tree is read-only for the
    service account, so the instance installs the prebuilt wheel instead of
    ever building there). `deploy-ec2.sh` places it at
    `$APP_DIR/platform/client` in lockstep with the backend, and the deploy
    installs it into every strategy venv.
  - **`deploy`** — `needs: gate` (a failing test can never reach the server)
    and `if: github.event_name != 'pull_request'`; downloads the artifact,
    uploads it over SSH (host key **pinned**), runs `deploy/deploy-ec2.sh` on
    the instance, then health-checks. Uses `environment: production` for
    reviewers and scoped secrets.
  - Triggers: pull requests → gate only; push to `main` → gate then deploy;
    `workflow_dispatch` → gate then deploy with an optional release tag.
- **`deploy/deploy-ec2.sh`** (instance-side): **idempotent and
  self-bootstrapping** — it provisions what is missing (the `quant` service
  user, the directory layout, the platform venv, and `/etc/quant/backend.env`
  with a freshly generated `DEV_API_TOKEN` at 640 root:quant), installs the
  release, **writes/refreshes the systemd unit** (`quant-backend.service`,
  paths rewritten to `APP_DIR`, `EnvironmentFile=-/etc/quant/backend.env`),
  `systemctl enable`s it for boot, restarts it, and health-checks
  `GET /health` — the backend's startup reconcile then rebuilds the strategy
  schedule jobs from S3 (no deploy-side scheduling step).
  Run it with `DRY_RUN=1` to print the plan instead of executing it.
  Every deploy also keeps the previous release at
  `$APP_DIR/backups/backend-<stamp>.tar.gz` (rollback material).
- **What the pipeline never touches**: `$STRATEGIES_DIR` (strategy projects,
  venvs, logs) and `runtime/` state — only `$APP_DIR/platform` is replaced.
  Running strategies are unaffected by a deploy (they execute from the data
  volume).
- **Required GitHub secrets**: `EC2_HOST`, `EC2_USER`, `EC2_SSH_KEY`
  (deploy-key private key), `EC2_KNOWN_HOSTS` (pinned host key). No AWS keys
  in GitHub — the instance's IAM role talks to S3.
- **Least privilege on the instance**: the deploy needs root (it restarts the
  systemd unit, creates the service user and installs packages). Grant it for
  *just* the deploy script in `/etc/sudoers.d/quant-deploy`:
  `deploy ALL=(ALL) NOPASSWD: /bin/bash /tmp/deploy/deploy-ec2.sh`
  (the script also re-executes itself with `sudo -n` when run by hand as an
  unprivileged user). For a stricter posture use AWS OIDC → IAM role → SSM
  instead of SSH keys (no inbound port 22 at all).
- **Rollback**: `tar -xzf $APP_DIR/backups/backend-<stamp>.tar.gz -C
  $APP_DIR/platform/backend && systemctl restart quant-backend`.
