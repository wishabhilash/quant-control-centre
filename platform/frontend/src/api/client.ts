// Typed API client. The backend lives under /api/v1 (spec section 14).
// Incoming server responses are validated at runtime where it matters
// (spec section 15), since compile-time types alone do not validate data.

import type {
  AccountInfo,
  CopyFollowInfo,
  UniverseEntry,
  AdminUser,
  BrokerListResponse,
  BrokerInfo,
  BrokerName,
  BrokerStatus,
  CodeBlock,
  CopiedFrom,
  CreateStrategyInput,
  DhanEnableInput,
  FyersEnableInput,
  HealthResponse,
  PasswordResetResponse,
  PublicUser,
  RuntimeStatus,
  Schedule,
  SchedulerStatus,
  StrategyDocument,
  StrategyListResponse,
  StrategySummary,
  StorageStatus,
  TickFeedStatus,
} from "../types/strategy";

const BASE = "/api/v1";

/**
 * Fired when the API answers 401/403 — the session token is missing, expired
 * or wrong. The app listens for it and shows the sign-in screen.
 */
export const AUTH_REQUIRED_EVENT = "api:auth-required";

const SESSION_KEY = "api_session";
const TOKEN_KEY = "api_token"; // legacy key (operator token)

export interface Session {
  token: string;
  user: PublicUser;
  /** True for the operator session (an empty token — the local/dev case). */
  operator: boolean;
}

function readSession(): Session | null {
  const raw = localStorage.getItem(SESSION_KEY);
  if (raw) {
    try {
      return JSON.parse(raw) as Session;
    } catch {
      /* fall through to the legacy key */
    }
  }
  // A token stored by an earlier build → treat it as an operator session.
  const legacy = localStorage.getItem(TOKEN_KEY);
  if (legacy) {
    return {
      token: legacy,
      user: { user_id: "admin", full_name: "Operator", mobile: "" },
      operator: true,
    };
  }
  return null;
}

function token(): string {
  return readSession()?.token ?? "";
}

export function getApiToken(): string {
  return token();
}

/** The current session (null when signed out). */
export function getSession(): Session | null {
  return readSession();
}

export function isSignedIn(): boolean {
  return readSession() !== null;
}

/** The signed-in user (or null). */
export function getCurrentUser(): PublicUser | null {
  return readSession()?.user ?? null;
}

/** Store the session (sign in / sign up). An empty token = the operator. */
export function setSession(t: string, user: PublicUser, operator = false): void {
  localStorage.setItem(SESSION_KEY, JSON.stringify({ token: t, user, operator }));
}

/** Store the admin/operator token (sign in as operator). */
export function setApiToken(value: string): void {
  const v = value.trim();
  localStorage.setItem(
    SESSION_KEY,
    JSON.stringify({
      token: v,
      user: { user_id: "admin", full_name: "Operator", mobile: "" },
      operator: true,
    }),
  );
}

/** Forget the session (sign out). */
export function clearApiToken(): void {
  localStorage.removeItem(SESSION_KEY);
  localStorage.removeItem(TOKEN_KEY);
}

function notifyAuthRequired(): void {
  if (typeof window !== "undefined") {
    window.dispatchEvent(new CustomEvent(AUTH_REQUIRED_EVENT));
  }
}

async function request<T>(path: string, init: RequestInit = {}): Promise<T> {
  const headers = new Headers(init.headers);
  headers.set("Content-Type", "application/json");
  // The ambient session token is only a DEFAULT: a caller that passed its own
  // Authorization header (e.g. verifying a candidate operator token before
  // sign-in) must keep it — a stale stored session would otherwise silently
  // replace the token the user just pasted.
  if (!headers.has("Authorization")) {
    const t = token();
    if (t) headers.set("Authorization", `Bearer ${t}`);
  }
  const res = await fetch(BASE + path, { ...init, headers });
  if (res.status === 204) return undefined as unknown as T;
  if (!res.ok) {
    let detail = res.statusText;
    try {
      const body = await res.json();
      detail = typeof body.detail === "string" ? body.detail : JSON.stringify(body.detail ?? body);
    } catch {
      /* ignore */
    }
    if (res.status === 401 || res.status === 403) notifyAuthRequired();
    throw new ApiError(res.status, detail);
  }
  return (await res.json()) as T;
}

export class ApiError extends Error {
  constructor(public status: number, message: string) {
    super(message);
    this.name = "ApiError";
  }
}

// --- Auth ------------------------------------------------------------------
export interface AuthResponse {
  token: string;
  user: PublicUser;
  /** The operator session (an empty token — the local development case). */
  operator?: boolean;
}

export const authApi = {
  signup: (body: { full_name: string; mobile: string; password: string }) =>
    request<AuthResponse>(`/auth/signup`, { method: "POST", body: JSON.stringify(body) }),
  signin: (body: { mobile: string; password: string }) =>
    request<AuthResponse>(`/auth/signin`, { method: "POST", body: JSON.stringify(body) }),
  me: () => request<PublicUser>(`/auth/me`),
  /** The signed-in user's own account (Account Settings) — never the hash. */
  account: () => request<AccountInfo>(`/auth/account`),
  /** Verify a candidate operator token (used before signing in with it). */
  meWithToken: (token: string) => {
    const headers: Record<string, string> = {};
    if (token.trim()) headers.Authorization = `Bearer ${token.trim()}`;
    return request<PublicUser>(`/auth/me`, { headers });
  },
  /** Swap the signed-in user's password; returns a fresh token. A wrong *current*
   *  password answers 400 (not 401) so it does not kick the user to sign-in. */
  changePassword: (body: { current_password: string; new_password: string }) =>
    request<AuthResponse>(`/auth/change-password`, {
      method: "POST",
      body: JSON.stringify(body),
    }),
  // --- Notifications (Settings page > Notifications tab) -------------------
  /** The saved Telegram settings (token/chat_id/enabled). */
  notifications: () =>
    request<{ telegram_token: string | null; telegram_chat_id: string | null;
              telegram_enabled: boolean }>(`/auth/notifications`),
  /** Save the Telegram settings for the signed-in customer. */
  saveNotifications: (body: {
    telegram_token: string | null; telegram_chat_id: string | null;
    telegram_enabled: boolean }) =>
    request<{ telegram_token: string | null; telegram_chat_id: string | null;
              telegram_enabled: boolean }>(`/auth/notifications`, {
      method: "PUT",
      body: JSON.stringify(body),
    }),
  /** Dispatch a test message with the saved settings; returns the verdict. */
  testNotifications: () =>
    request<{ sent: boolean; detail: string }>(`/auth/notifications/test`,
                                               { method: "POST" }),
  /** Whether this deployment requires a session token. */
  status: () => request<{ auth_enabled: boolean; signup_enabled: boolean }>(`/auth/status`),
};

export const adminApi = {
  /** The platform's user accounts (operator token only). */
  users: () => request<AdminUser[]>(`/admin/users`),
  /** Strategies that belong to nobody (created before user accounts). */
  unassignedStrategies: () => request<StrategySummary[]>(`/admin/strategies/unassigned`),
  /** Assign a strategy to a user by mobile number (or null to unassign). */
  assign: (strategyId: string, mobile: string | null) =>
    request<{ strategy_id: string; owner_id: string | null }>(
      `/admin/strategies/${strategyId}/assign`,
      { method: "POST", body: JSON.stringify({ mobile }) },
    ),
  /** Suspend a user account (instant — kills every session token at once). */
  block: (userId: string) =>
    request<AdminUser>(`/admin/users/${userId}/block`, { method: "POST" }),
  /** Restore a suspended account. */
  unblock: (userId: string) =>
    request<AdminUser>(`/admin/users/${userId}/unblock`, { method: "POST" }),
  /** Set a new password for a user (operator only). Returns the new password
   *  once, for the operator to hand over out-of-band (e.g. WhatsApp). */
  resetPassword: (userId: string, newPassword: string) =>
    request<PasswordResetResponse>(`/admin/users/${userId}/reset-password`, {
      method: "POST",
      body: JSON.stringify({ new_password: newPassword }),
    }),
};

// --- Brokers ----------------------------------------------------------------
/** Enable any supported broker: credentials are stored in Parameter Store
 *  (SSM SecureString); the backend then connects in the background (202) —
 *  poll `list` for the outcome. */
export const brokersApi = {
  list: () => request<BrokerListResponse>(`/brokers`),
  enable: (
    broker: BrokerName,
    body: DhanEnableInput | FyersEnableInput,
  ) =>
    request<{ broker: string; status: BrokerStatus }>(
      `/brokers/${broker}/enable`,
      { method: "POST", body: JSON.stringify(body) },
    ),
  /** Retry a failed connection with the already-stored credentials. */
  retry: (broker: BrokerName) =>
    request<{ broker: string; status: BrokerStatus }>(
      `/brokers/${broker}/retry`,
      { method: "POST" },
    ),
  /** Force a token rotation NOW (the 08:00 job, on demand). 202 → poll the
   *  list until last_token_at advances or last_error appears. Failure keeps
   *  the connection: the previous token stays stored until the broker
   *  expires it, and the tick feed rebuilds within its credentials-cache
   *  TTL on its own. */
  rotate: (broker: BrokerName) =>
    request<{ broker: string; status: string }>(
      `/brokers/${broker}/rotate`,
      { method: "POST" },
    ),
  /** Disconnect: credentials, token, schedule and record are removed. */
  disable: (broker: BrokerName) =>
    request<{ disabled: boolean }>(`/brokers/${broker}/disable`,
      { method: "POST" }),
};

// --- Tick data (per-account market-data feed) --------------------------------
/** The account's tick feed: enable/disable, subscribe/unsubscribe symbols
 *  (Fyers notation, e.g. "NSE:SBIN-EQ") and read the live status. Ticks
 *  themselves stream over the WebSocket (`ticksStreamUrl`) like logs do. */
export const ticksApi = {
  status: (broker: BrokerName) =>
    request<TickFeedStatus>(`/brokers/${broker}/ticks/status`),
  enable: (broker: BrokerName) =>
    request<TickFeedStatus>(`/brokers/${broker}/ticks/enable`,
      { method: "POST" }),
  disable: (broker: BrokerName) =>
    request<TickFeedStatus>(`/brokers/${broker}/ticks/disable`,
      { method: "POST" }),
  subscribe: (broker: BrokerName, symbols: string[]) =>
    request<TickFeedStatus>(`/brokers/${broker}/ticks/subscribe`,
      { method: "POST", body: JSON.stringify({ symbols }) }),
  unsubscribe: (broker: BrokerName, symbols: string[]) =>
    request<TickFeedStatus>(`/brokers/${broker}/ticks/unsubscribe`,
      { method: "POST", body: JSON.stringify({ symbols }) }),
  /** The LTP for a list of symbols via Fyers' GET quotes route (50 per call).
   *  Authoritative on page load, even after a backend restart. */
  quotes: (symbols: string[]) =>
    request<{ quotes: Record<string, number> }>(`/brokers/fyers/quotes`,
      { method: "POST", body: JSON.stringify({ symbols }) }),
};

/** The tick stream WebSocket URL for a broker (token rides the query string —
 *  browsers cannot set headers on a WebSocket handshake). */
export function ticksStreamUrl(broker: BrokerName): string {
  const proto = window.location.protocol === "https:" ? "wss:" : "ws:";
  return `${proto}//${window.location.host}${BASE}/brokers/${broker}/ticks/stream` +
    `?token=${encodeURIComponent(token())}`;
}

// --- Paper broker (the platform's simulated broker) --------------------------
export const paperApi = {
  /** The signed-in user's paper books — one per strategy. */
  account: () =>
    request<{ user_id: string; capital: number;
      accounts: Array<{ strategy_id: string; strategy_name: string;
        cash: number; capital: number;
        positions: Record<string, { qty: number; avg_price: number }>;
        trades: Array<{ tradeId: string; tag: string; symbol: string;
          side: string; quantity: number; price: number; charges: number;
          ts: string }> }> }>(`/paper/account`),
};

// --- Copy trading (the compliant "run the algo for the follower" model) ------
export const copyApi = {
  /** Strategies enabled for copy trading across accounts (minus your own).
   *  Server-side search + pagination: query matches name/owner/description. */
  universe: (params: { query?: string; page?: number; page_size?: number } = {}) =>
    request<{ universe: UniverseEntry[]; total: number; page: number;
              page_size: number; pages: number }>(
      `/copy-trading/universe?${new URLSearchParams({
        ...(params.query ? { query: params.query } : {}),
        ...(params.page ? { page: String(params.page) } : {}),
        ...(params.page_size ? { page_size: String(params.page_size) } : {}),
      })}`),
  /** The LEADER opts a strategy in (or out) of the Universe. */
  setCopyTrading: (id: string, enabled: boolean) =>
    request<{ strategy_id: string; copy_trading: boolean }>(
      `/strategies/${id}/copy-trading`,
      { method: "POST", body: JSON.stringify({ enabled }) },
    ),
  /** Follow = the platform creates YOUR OWN copy (disabled; you deploy,
   *  schedule and control it — the leader's code is never shown). */
  follow: (id: string) =>
    request<CopyFollowInfo>(`/strategies/${id}/follow`, { method: "POST" }),
  /** A FOLLOWER pulls the leader's latest project into their copy and
   *  deploys it — one click. The frozen snapshot never moves on its own. */
  pullLeaderUpdate: (id: string) =>
    request(`/strategies/${id}/pull-leader-update`, { method: "POST" }),
  /** The caller's followed strategies (their copies), with leader
   *  attribution and live status. */
  mine: () =>
    request<{ mine: CopyFollowInfo[] }>(`/copy-trading/mine`),
};

// --- Strategies -----------------------------------------------------------
export const strategiesApi = {
  list: (params: { page?: number; page_size?: number; query?: string } = {}) =>
    request<StrategyListResponse>(
      `/strategies?${new URLSearchParams({
        ...(params.page ? { page: String(params.page) } : {}),
        ...(params.page_size ? { page_size: String(params.page_size) } : {}),
        ...(params.query ? { query: params.query } : {}),
      })}`),
  get: (id: string) => request<StrategyDocument>(`/strategies/${id}`),
  /** Open positions across the caller's strategies (from the DFA passbooks). */
  positions: () =>
    request<{ positions: Array<{ strategy_id: string; strategy_name: string;
      broker: string; symbol: string; qty: number; avg_price: number;
      reserve: number }> }>(`/strategies/positions`),
  /** Today's realized trades across the caller's strategies (the DFA trade ledger). */
  closedTrades: () =>
    request<{ trades: Array<{ strategy_id: string; strategy_name: string;
      broker: string; ts: string; symbol: string; qty: number;
      price: number; avg_price: number | null;
      realized: number | null }>; date?: string }>(`/strategies/closed-trades`),
  /** The workspace header's update signals: saved-vs-deployed divergence
   *  and, for a followed copy, whether the leader has published changes. */
  reconcileFunds: (id: string) =>
    request<{ strategy_id: string; status: string; charges_folded?: number;
      fills?: number; drift?: Record<string, unknown>; error?: string }>(
      `/strategies/${id}/reconcile`, { method: "POST" }),
  clearReconcileFlag: (id: string) =>
    request<{ strategy_id: string; needs_reconcile: boolean }>(
      `/strategies/${id}/funds/clear-reconcile`, { method: "POST" }),
  resetDfa: (id: string, force = false) =>
    request<{ strategy_id: string; reset: boolean; archived: string }>(
      `/strategies/${id}/dfa/reset${force ? "?force=true" : ""}`,
      { method: "POST" }),
  funds: (id: string) =>
    request<{ strategy_id: string; allocation: number | null;
      state: { balance: number; reserved: number; available: number;
        positions: Record<string, { qty: number; avg_price: number;
          reserve: number }>;
        equity: Array<{ ts: string; balance: number; reserved: number;
          available: number }>;
        needs_reconcile: boolean; last_folded_date: string | null } | null;
      error?: string }>(`/strategies/${id}/funds`),
  trades: (id: string) =>
    request<{ strategy_id: string; trades: Array<{
      tradeId: string; orderId: string; tag: string; symbol: string;
      side: string; quantity: number; price: number; charges: number;
      ts: string }> }>(`/strategies/${id}/trades`),
  paperAccount: (id: string) =>
    request<{ strategy_id: string; paper: { cash: number; capital: number;
      positions: Record<string, { qty: number; avg_price: number }> } | null }>(
      `/strategies/${id}/paper-account`),
  sourceState: (id: string) =>
    request<{ source_changed: boolean; leader_updated: boolean }>(
      `/strategies/${id}/source-state`),
  // Load the document together with its S3 ETag so the workspace can use
  // conditional (If-Match) writes to detect concurrent edits (spec 8).
  getWithEtag: async (
    id: string
  ): Promise<{ doc: StrategyDocument; etag: string | null }> => {
    const headers = new Headers();
    const t = token();
    if (t) headers.set("Authorization", `Bearer ${t}`);
    const res = await fetch(BASE + `/strategies/${id}`, { headers });
    if (!res.ok) {
      let detail = res.statusText;
      try {
        const body = await res.json();
        detail = typeof body.detail === "string" ? body.detail : JSON.stringify(body.detail ?? body);
      } catch {
        /* ignore */
      }
      if (res.status === 401 || res.status === 403) notifyAuthRequired();
      throw new ApiError(res.status, detail);
    }
    const doc = (await res.json()) as StrategyDocument;
    return { doc, etag: res.headers.get("ETag") };
  },
  create: (body: CreateStrategyInput) =>
    request<StrategyDocument>(`/strategies`, {
      method: "POST",
      body: JSON.stringify(body),
    }),
  update: (id: string, body: Partial<StrategyDocument>) =>
    request<StrategyDocument>(`/strategies/${id}`, {
      method: "PUT",
      body: JSON.stringify(body),
    }),
  remove: (id: string, forceStop = false) =>
    request(`/strategies/${id}?force_stop=${forceStop}`, { method: "DELETE" }),
};

// --- Code -----------------------------------------------------------------
export const codeApi = {
  get: (id: string) =>
    request<{ strategy_id: string; entrypoint: string; files: Record<string, string>; encoding: string }>(
      `/strategies/${id}/code`
    ),
  save: (id: string, files: Record<string, string>, ifMatchEtag?: string) =>
    request<{ entrypoint: string; files: string[] }>(`/strategies/${id}/code`, {
      method: "PUT",
      body: JSON.stringify({ files, if_match_etag: ifMatchEtag }),
    }),
  uploadZip: (id: string, file: File) =>
    fetch(BASE + `/strategies/${id}/upload`, {
      method: "POST",
      headers: token() ? { Authorization: `Bearer ${token()}` } : {},
      body: file,
    }).then((r) => {
      if (!r.ok) throw new ApiError(r.status, "upload failed");
      return r.json();
    }),
  // Runtime files (read-only): what the strategy wrote into its own directory.
  runtimeFiles: (id: string) =>
    request<{ strategy_id: string; files: { path: string; size_bytes: number; modified_at?: string | null }[] }>(
      `/strategies/${id}/runtime-files`
    ),
  readRuntimeFile: (id: string, path: string) =>
    request<{ strategy_id: string; path: string; encoding: string; truncated: boolean; content: string }>(
      // Encode each segment but keep "/" so the backend's {rel_path:path}
      // parameter still sees the nested path.
      `/strategies/${id}/runtime-files/${path.split("/").map(encodeURIComponent).join("/")}`
    ),
};

// --- Deployment / schedule control --------------------------------------------
// start/stop enable/disable the strategy's schedules; only the scheduled
// runner launches a strategy run (the platform never runs it directly).
export const deployApi = {
  deploy: (id: string, waitIfRunning = false) =>
    request(`/strategies/${id}/deploy?wait_if_running=${waitIfRunning}`, { method: "POST" }),
  status: (id: string) => request<RuntimeStatus>(`/strategies/${id}/status`),
  start: (id: string) => request(`/strategies/${id}/start`, { method: "POST" }),
  stop: (id: string) => request(`/strategies/${id}/stop`, { method: "POST" }),
  restart: (id: string) => request(`/strategies/${id}/restart`, { method: "POST" }),
  /**
   * Halt the CURRENT run (SIGTERM → grace → SIGKILL). Deliberately distinct
   * from stop(): halt kills the live process but leaves the schedules alone,
   * and never cancels broker orders. 409 when nothing is running.
   */
  halt: (id: string) =>
    request<{ strategy_id: string; stopped: boolean; signal?: string }>(
      `/strategies/${id}/halt`, { method: "POST" },
    ),
  /**
   * Trigger a run now through the same path a scheduled run uses. Returns the
   * runner's verdict (STARTED / SKIP / ERROR) so a failed run is visible
   * immediately instead of only in runner.log.
   */
  runNow: (id: string, opts: { schedule_id?: string; args?: string } = {}) =>
    request<{
      strategy_id: string;
      schedule_id: string | null;
      manual: boolean;
      args: string;
      exit_code: number;
      output: string;
    }>(
      `/strategies/${id}/run`,
      { method: "POST", body: JSON.stringify(opts) },
    ),
};

// --- Schedules ------------------------------------------------------------
export const schedulesApi = {
  list: (id: string) => request<{ schedules: Schedule[] }>(`/strategies/${id}/schedules`),
  create: (id: string, body: Omit<Schedule, "schedule_id">) =>
    request<Schedule>(`/strategies/${id}/schedules`, { method: "POST", body: JSON.stringify(body) }),
  update: (id: string, sid: string, body: Partial<Schedule>) =>
    request<Schedule>(`/strategies/${id}/schedules/${sid}`, { method: "PUT", body: JSON.stringify(body) }),
  remove: (id: string, sid: string) =>
    request(`/strategies/${id}/schedules/${sid}`, { method: "DELETE" }),
  enable: (id: string, sid: string) =>
    request<Schedule>(`/strategies/${id}/schedules/${sid}/enable`, { method: "POST" }),
  disable: (id: string, sid: string) =>
    request(`/strategies/${id}/schedules/${sid}/disable`, { method: "POST" }),
};

// --- Logs -----------------------------------------------------------------
export const logsApi = {
  get: (id: string, opts: { tail?: number; since?: number; level?: string; search?: string } = {}) => {
    const q = new URLSearchParams();
    if (opts.tail) q.set("tail", String(opts.tail));
    if (opts.since !== undefined) q.set("since", String(opts.since));
    if (opts.level) q.set("level", opts.level);
    if (opts.search) q.set("search", opts.search);
    return request<{ lines: string[]; next_offset: number; total_lines: number }>(
      `/strategies/${id}/logs?${q.toString()}`
    );
  },
  downloadUrl: (id: string) => `${BASE}/strategies/${id}/logs/download`,  streamUrl: (id: string) => {
    const base = (import.meta.env.VITE_WS_BASE as string) || `ws://${location.host}`;
    // Browsers cannot set headers on a WebSocket handshake, so the session
    // token travels as a query parameter (the backend applies the same
    // ownership checks to the stream).
    const t = token();
    const qs = t ? `?token=${encodeURIComponent(t)}` : "";
    return `${base}/api/v1/strategies/${id}/logs/stream${qs}`;
  },
};

// --- System ---------------------------------------------------------------
export const systemApi = {
  health: () => request<HealthResponse>(`/system/health`),
  storage: () => request<StorageStatus>(`/system/storage`),
  symbolMasters: () =>
    request<{ brokers: Array<{ broker: string; key: string | null;
      date: string | null; size_bytes: number | null;
      updated_at: string | null }> }>(
      `/system/symbol-masters`),
  skillArtifact: () =>
    request<{ name: string; version: string | null;
      size_bytes: number | null; updated_at: string | null }>(
      `/system/artifacts/skill`),
  downloadSkillArtifact: async () => {
    const res = await fetch(`${BASE}/system/artifacts/skill/download`,
      { headers: token() ? { Authorization: `Bearer ${token()}` } : {} });
    if (!res.ok) throw new ApiError(res.status, await res.text());
    return res;
  },
  refreshSymbolMaster: (broker: string) =>
    request<{ broker: string; status: string; key: string;
      rows?: number; error?: string }>(
      `/system/symbol-masters/${broker}/refresh`, { method: "POST" }),
  /** Download the newest master as a blob (auth header attached). */
  downloadSymbolMaster: async (broker: string) => {
    const res = await fetch(
      `${BASE}/system/symbol-masters/${broker}/download`,
      { headers: token() ? { Authorization: `Bearer ${token()}` } : {} });
    if (!res.ok) throw new ApiError(res.status, await res.text());
    return res;
  },
  scheduler: () => request<SchedulerStatus>(`/system/scheduler`),
  /** The upcoming fire times of a cron expression (before it is saved). */
  cronPreview: (cron: string, timezone: string, count = 5) =>
    request<{ cron: string; timezone: string; runs: string[] }>(
      `/system/scheduler/preview?cron=${encodeURIComponent(cron)}` +
      `&timezone=${encodeURIComponent(timezone)}&count=${count}`,
    ),
};
