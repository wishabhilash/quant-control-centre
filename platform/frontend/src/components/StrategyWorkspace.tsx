// Full-page, IDE-style strategy development workspace (spec amendment v1.3).
//
// ONE workspace serves BOTH creating and editing a strategy:
//   • `new-strategy` opens it empty (a starter project).
//   • `strategy` opens the same workspace populated from S3 (via the route id).
//
// Layout (amendment §3): a persistent header and a 4-tab bar (Code /
// Configuration / Schedules / Logs). Only the active tab's body is shown; the
// Code body stays mounted so the Monaco model survives tab switches, and the
// Logs body is lazy-mounted (amendment §8).
//
// All four tabs share a single editing state. "Save" persists the whole
// document (tree + configuration + schedules) to the strategy's single S3 JSON
// object: `strategiesApi.create` for a new strategy, otherwise an ETag-conditional
// `codeApi.save` followed by metadata `strategiesApi.update` and a schedule
// reconcile. "Deploy" saves first (blocking on save failure) then deploys the
// saved project (amendment §2, §8). "Cancel" returns to the list and confirms
// only when unsaved changes exist.
//
// The project tree is entirely user-defined (no fixed main.py structure). Files
// are stored base64-encoded in the S3 document and deployed with their original
// relative paths (golden rule 1, 2).
import { useCallback, useEffect, useRef, useState, type MouseEvent as ReactMouseEvent } from "react";
import { brokersApi, codeApi, copyApi, deployApi, getSession, schedulesApi, strategiesApi, systemApi } from "../api/client";
import { useApp } from "../store";
import {
  filesToTree,
  getContent,
  languageFor,
  treeToFiles,
} from "../lib/project";
import { buildCronPreview, DEFAULT_CRON, DEFAULT_TZ } from "../lib/cron";
import type {
  CopiedFrom,
  DeploymentStatus,
  RuntimeFileInfo,
  TreeNode,
} from "../types/strategy";
import { FileExplorer } from "./FileExplorer";
import { JsonParamsEditor } from "./JsonParamsEditor";
import { MonacoEditor } from "./MonacoEditor";
import { LogsPanel } from "./LogsPanel";
import { TestRunDialog } from "./TestRunDialog";
import { EquityChart } from "./EquityChart";
import { fmtIst } from "../lib/time";

type Tab = "Code" | "Configuration" | "Schedules" | "Funds" | "Logs";
const TABS: Tab[] = ["Configuration", "Code", "Schedules", "Funds", "Logs"];

// A local schedule before it has a server-assigned SCH-NNN id. `serverId` is set
// on save; it is the key we upsert by, so editing preserves the id (amendment §6).
type LocalSchedule = {
  key: string;
  serverId?: string;
  name: string;
  cron_expression: string;
  timezone: string;
  enabled: boolean;
  command: string;
};

// The entry point is fixed to main.py and is NOT user-configurable. A schedule's
// `command` supplies the arguments passed to it.
const ENTRYPOINT = "main.py";

// The starter project — two files, freely renamed, replaced or deleted. It does
// NOT impose a project structure on the user (amendment §4 / golden rule 2).
// `requirements.txt` is installed into the strategy's OWN .venv on deploy
// (deploy_service._install_dependencies); comments are ignored by pip, so a
// blank/commented file deploys cleanly with no dependencies.
// Exported so the Tutorial page can create its example strategy from the very
// same starter (one source of truth for the starter contract).
export const STARTER_FILES: Record<string, string> = {
  "main.py":
    "import json\n" +
    "import os\n" +
    "import sys\n" +
    "\n" +
    "\n" +
    "def run(config):\n" +
    "    # Your strategy logic. `config` merges the strategy's parameters from the\n" +
    "    # Configuration tab with the schedule's CLI args (--key value → config[key]),\n" +
    "    # plus `brokers` (a connected broker's daily token) and `data` (your\n" +
    "    # account's tick gateway, when tick data is enabled) from the Brokers tab.\n" +
    '    print("strategy started", config)\n' +
    "\n" +
    "    # Consume a live tick feed (optional — needs tick data enabled on the\n" +
    "    # Brokers tab). The platform ships 'quant-client' into this venv, so no\n" +
    "    # import or install is needed in your requirements:\n" +
    "    #\n" +
    "    #   from quant_client import TickFeed\n" +
    "    #   feed = TickFeed(config)                 # finds config[\"data\"]\n" +
    "    #   feed.ensure([\"NSE:SBIN-EQ\"])          # subscribe (add-only, idempotent)\n" +
    "    #   for tick in feed.stream(max_age=10):   # raises on a stale/dead feed\n" +
    "    #       print(tick[\"instrument\"][\"symbol\"], tick[\"ltp\"])\n" +
    "    #\n" +
    "    # Trade through the platform's broker session (enter / exit / margin).\n" +
    "    # The order's attribution tag is stamped automatically from\n" +
    "    # config[\"strategy_id\"] — you never supply it:\n" +
    "    #\n" +
    "    #   from quant_client import Broker\n" +
    "    #   from quant_client.brokers import OrderRequest, SIDE_BUY\n" +
    "    #   b = Broker(\"dhan\", config)\n" +
    "    #   b.margin(OrderRequest(symbol=\"NSE:RELIANCE26DECFUT\", side=SIDE_BUY, quantity=1))\n" +
    "    #   b.enter(OrderRequest(symbol=\"NSE:RELIANCE26DECFUT\", side=SIDE_BUY, quantity=1))\n" +
    "\n" +
    "\n" +
    "def load_config():\n" +
    '    """Parameters + broker tokens + the tick gateway + schedule args → one dict."""\n' +
    "    config = {}\n" +
    '    rc = os.environ.get("QUANT_RUNTIME_CONFIG")\n' +
    "    if rc and os.path.exists(rc):\n" +
    "        with open(rc) as f:\n" +
    "            runtime = json.load(f)\n" +
    '        config = runtime.get("configuration", {}).get("parameters", {})\n' +
    "        # The strategy's own id — injected by the platform on every launch.\n" +
    "        # quant_client uses it for tick claims and order attribution (the\n" +
    "        # tag ids on every order), so Broker('dhan', config) needs no extra\n" +
    "        # wiring from you.\n" +
    '        if runtime.get("strategy_id"):\n' +
    '            config["strategy_id"] = runtime["strategy_id"]\n' +
    "        # Broker connections (Brokers tab): access tokens are regenerated daily\n" +
    '        # by the platform, so never hard-code one — always read it from here.\n' +
    '        brokers = runtime.get("brokers", {})\n' +
    "        if brokers:\n" +
    '            config["brokers"] = brokers\n' +
    "        # Tick data (Brokers tab → tick data): your account's market-data\n" +
    "        # gateway (Redis channel + url) the platform injects per launch. Pass\n" +
    "        # this config to quant_client.TickFeed — the strategy never opens a\n" +
    "        # broker socket of its own.\n" +
    '        data = runtime.get("data", {})\n' +
    "        if data:\n" +
    '            config["data"] = data\n' +
    "    argv = sys.argv[1:]\n" +
    "    i = 0\n" +
    "    while i < len(argv):\n" +
    '        if argv[i].startswith("--"):\n' +
    '            key = argv[i][2:]\n' +
    '            if i + 1 < len(argv) and not argv[i + 1].startswith("--"):\n' +
    "                config[key] = argv[i + 1]\n" +
    "                i += 2\n" +
    "            else:\n" +
    "                config[key] = True  # a flag with no value, e.g. --dry-run\n" +
    "                i += 1\n" +
    "        else:\n" +
    "            i += 1\n" +
    "    return config\n" +
    "\n" +
    "\n" +
    'if __name__ == "__main__":\n' +
    "    # The platform executes `python main.py <schedule args>` on every scheduled run.\n" +
    "    run(load_config())\n",
  "requirements.txt":
    "# Strategy Python dependencies.\n" +
    "#\n" +
    "# One requirement per line, e.g. `pandas==2.2.2`. These are installed into\n" +
    "# this strategy's OWN .venv when the strategy is deployed.\n" +
    "#\n" +
    "# NOTE: the tick-data client 'quant_client' is provided by the platform and\n" +
    "# installed into this venv automatically — do NOT add it here. Just import\n" +
    "# it (see main.py's run()). List only your OWN dependencies below.\n" +
    "#\n" +
    "# The defaults below are what quant_client and a typical strategy need:\n" +
    "# requests (HTTP calls), pytz (IST timestamps). 'redis' comes with the\n" +
    "# client itself. Add pandas/numpy/TA-Lib etc. only if you use them.\n" +
    "requests>=2.31\n" +
    "pytz\n",
};

function parseParams(text: string): Record<string, unknown> {
  const t = text.trim();
  if (!t) return {};
  let parsed: unknown;
  try {
    parsed = JSON.parse(t);
  } catch (e) {
    throw new Error("Parameters must be valid JSON: " + (e as Error).message);
  }
  if (parsed === null || typeof parsed !== "object" || Array.isArray(parsed)) {
    throw new Error("Parameters must be a JSON object");
  }
  return parsed as Record<string, unknown>;
}

export function StrategyWorkspace({ id }: { id?: string }) {
  const navigate = useApp((s) => s.navigate);
  const isEdit = Boolean(id);

  // --- header / configuration state (shared by the header + Configuration tab)
  const [name, setName] = useState("");
  const [description, setDescription] = useState("");
  const [enabled, setEnabled] = useState(true);
  // Per-strategy opt-in for overlapping runs (multi-leg strategies). Off by
  // default; enabling it opens a risk disclaimer first.
  const [allowConcurrent, setAllowConcurrent] = useState(false);
  const [showConcurrentWarning, setShowConcurrentWarning] = useState(false);
  const [paramsText, setParamsText] = useState("{}");
  // The virtual sub-account's capital (₹). Required for ordinary strategies;
  // a followed copy starts empty and cannot arm schedules until set.
  const [allocationText, setAllocationText] = useState("");
  const [loadedAllocation, setLoadedAllocation] = useState<number | null>(null);
  // The DFA passbook (read-only): what the strategy may still commit.
  const [funds, setFunds] = useState<{ balance: number; reserved: number;
    available: number; needs_reconcile: boolean;
    last_folded_date: string | null;
    equity: Array<{ ts: string; balance: number; reserved: number;
      available: number }>;
    positions: Record<string, { qty: number; avg_price: number;
      reserve: number }> } | null>(null);
  const [fundsMsg, setFundsMsg] = useState<string | null>(null);
  const [trades, setTrades] = useState<Array<{ tradeId: string; symbol: string;
    side: string; quantity: number; price: number; charges: number;
    ts: string }>>([]);
  const [paperAccount, setPaperAccount] = useState<{ cash: number;
    capital: number; positions: Record<string, { qty: number;
      avg_price: number }> } | null>(null);
  // The order broker (paper | dhan | fyers | …) — injected by the platform,
  // chosen here. Paper is simulated; every other broker is live.
  const [orderBroker, setOrderBroker] = useState<string>(id ? "dhan" : "paper");
  const [brokerChoice, setBrokerChoice] = useState<string>(id ? "dhan" : "paper");
  const [dataBroker, setDataBroker] = useState<string>("fyers");
  const [dataBrokerChoice, setDataBrokerChoice] = useState<string>("fyers");
  const [brokerOptions, setBrokerOptions] = useState<{ broker: string; status: string }[]>([]);

  // --- editor state ---------------------------------------------------------
  const [tree, setTree] = useState<TreeNode>(() => filesToTree(STARTER_FILES));
  const [openTabs, setOpenTabs] = useState<string[]>(["main.py", "requirements.txt"]);
  const [activeTabPath, setActiveTabPath] = useState<string | null>("main.py");
  const [baseline, setBaseline] = useState<Record<string, string>>({});
  const [explorerWidth, setExplorerWidth] = useState(240);
  const fileInput = useRef<HTMLInputElement>(null);

  // --- schedules ------------------------------------------------------------
  const [schedules, setSchedules] = useState<LocalSchedule[]>([]);
  // Master-detail selection: the Schedules tab shows the LIST on the left and
  // the selected schedule's editor on the right. The derived fallback keeps
  // the editor populated: first schedule on load, the next one after a delete.
  const [selectedScheduleKey, setSelectedScheduleKey] = useState<string | null>(null);
  const selectedSchedule =
    schedules.find((s) => s.key === selectedScheduleKey) ?? schedules[0] ?? null;

  // --- persistence / status -------------------------------------------------
  const [strategyId, setStrategyId] = useState<string | null>(id ?? null);
  // Baseline S3 ETag for conditional writes (amendment §8). Refreshed after load
  // and after every save so a stale write surfaces as a 409 conflict.
  const [etag, setEtag] = useState<string | null>(null);
  const [deployment, setDeployment] = useState<DeploymentStatus>({
    status: "not_deployed",
    last_deployed_at: null,
    source_hash: null,
  });
  const [dirty, setDirty] = useState(!id); // a new project has nothing saved yet
  // The header's lime Update button signals: the SAVED project differs from
  // the deployed snapshot (deploy it), or — for a followed copy — the
  // leader has published a newer version (pull + deploy it).
  const [updateState, setUpdateState] = useState({ source_changed: false, leader_updated: false });
  const refreshUpdateState = async (sid: string) => {
    try {
      setUpdateState(await strategiesApi.sourceState(sid));
    } catch {
      /* cosmetic — the badge is advisory */
    }
  };
  const [saveState, setSaveState] = useState<"idle" | "saving" | "saved" | "error">("idle");
  const [saveMsg, setSaveMsg] = useState<string | null>(null);
  const [deployMsg, setDeployMsg] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [showCancel, setShowCancel] = useState(false);

  // --- navigation between tabs ---------------------------------------------
  const [tab, setTab] = useState<Tab>("Code");
  const [logsMounted, setLogsMounted] = useState(false);
  // Copied strategies hide the Code tab: the follower controls runs,
  // schedules and logs — the leader's source stays with them.
  const [copiedFrom, setCopiedFrom] = useState<CopiedFrom | null>(null);
  const visibleTabs = copiedFrom ? TABS.filter((t) => t !== "Code") : TABS;
  // Clamp: if the selection became hidden (a fresh copy loaded), land on Config.
  useEffect(() => {
    if (copiedFrom && tab === "Code") setTab("Configuration");
  }, [copiedFrom, tab]);

  // --- runtime files (read-only) --------------------------------------------
  // Files the strategy wrote into its own directory at run time. Fetched from
  // disk (never stored in S3), listed in the explorer's read-only section and
  // opened in a read-only viewer — never merged into the project tree.
  const [runtimeFiles, setRuntimeFiles] = useState<RuntimeFileInfo[]>([]);
  const [runtimeView, setRuntimeView] = useState<{
    path: string; content: string; binary: boolean; truncated: boolean;
  } | null>(null);

  // Effective runner paths (from platform settings) used in the scheduled
  // preview; falls back to the spec §4 EC2 layout until the API responds.
  const [runnerPaths, setRunnerPaths] = useState<NonNullable<
    Parameters<typeof buildCronPreview>[0]["paths"]
  > | null>(null);
  useEffect(() => {
    let alive = true;
    systemApi.scheduler().then((s) => {
      if (alive && (s.runner_python || s.runner_script || s.strategies_dir)) {
        setRunnerPaths({
          runner_python: s.runner_python,
          runner_script: s.runner_script,
          strategies_dir: s.strategies_dir,
        });
      }
    }).catch(() => { /* preview falls back to the EC2 layout */ });
    return () => { alive = false; };
  }, []);

  // --- load an existing strategy into the shared state ----------------------
  const [loadState, setLoadState] = useState<"loading" | "ready" | "error">(
    id ? "loading" : "ready",
  );
  const [loadErr, setLoadErr] = useState<string | null>(null);

  // The broker options are needed by the Configuration tab for BOTH a new
  // strategy and an existing one — load them on mount, not only with a doc.
  useEffect(() => {
    void brokersApi.list().then((r) => setBrokerOptions(r.brokers))
      .catch(() => {});
  }, []);

  useEffect(() => {
    if (!id) return; // a new strategy starts from the starter project
    let alive = true;
    setLoadState("loading");
    setLoadErr(null);
    (async () => {
      try {
        // Load the document together with its S3 ETag for conditional writes.
        const { doc, etag: et } = await strategiesApi.getWithEtag(id);
        // Copied strategies hide their source: the follower controls the
        // runs, schedules and logs — the leader's IP stays with them. The
        // Code tab is hidden AND the code fetch is skipped entirely: asking
        // for it would only produce a denial (and once logged the user out
        // in a loop). The workspace opens on Configuration instead — with
        // everything else loaded normally.
        setCopiedFrom(doc.copied_from ?? null);
        if (doc.copied_from) {
          if (!alive) return;
          setName(doc.name);
          setDescription(doc.description ?? "");
          setEnabled(doc.enabled);
          setAllowConcurrent(Boolean(doc.allow_concurrent_runs));
          setParamsText(JSON.stringify(doc.configuration.parameters ?? {}, null, 2));
          setAllocationText(doc.allocation != null ? String(doc.allocation) : "");
          setLoadedAllocation(doc.allocation ?? null);
          setOrderBroker(doc.order_broker ?? "dhan");
          setBrokerChoice(doc.order_broker ?? "dhan");
          setDataBroker(doc.data_broker ?? "fyers");
          setDataBrokerChoice(doc.data_broker ?? "fyers");
          void brokersApi.list().then((r) => setBrokerOptions(r.brokers))
            .catch(() => {});
          void strategiesApi.funds(id).then((f) => setFunds(f.state)).catch(() => {});
        void strategiesApi.trades(id).then((t) => setTrades(t.trades)).catch(() => {});
        void strategiesApi.paperAccount(id).then((p) => setPaperAccount(p.paper))
          .catch(() => {});
          void strategiesApi.trades(id).then((t) => setTrades(t.trades)).catch(() => {});
          void strategiesApi.paperAccount(id).then((p) => setPaperAccount(p.paper))
            .catch(() => {});
          setTree({ name: "root", path: "", type: "folder", children: [] });
          setOpenTabs([]);
          setActiveTabPath(null);
          setSchedules(
            doc.schedules.map((s) => ({
              key: s.schedule_id,
              serverId: s.schedule_id,
              name: s.name,
              cron_expression: s.cron_expression,
              timezone: s.timezone,
              enabled: s.enabled,
              command: s.command ?? "",
            })),
          );
          setDeployment(doc.deployment);
          setEtag(et);
          setBaseline({});
          setDirty(false);
          setSaveState("idle");
          setSaveMsg(null);
          setLoadState("ready");
          void refreshUpdateState(id);
          return;
        }
        // The editor tree is decoded text; the S3 store holds base64.
        const code = await codeApi.get(id);
        if (!alive) return;
        // The entry point is fixed to main.py; open it if present, else first file.
        const first = ENTRYPOINT in code.files ? ENTRYPOINT : (Object.keys(code.files)[0] ?? null);
        setName(doc.name);
        setDescription(doc.description ?? "");
        setEnabled(doc.enabled);
        setAllowConcurrent(Boolean(doc.allow_concurrent_runs));
        setParamsText(JSON.stringify(doc.configuration.parameters ?? {}, null, 2));
        setAllocationText(doc.allocation != null ? String(doc.allocation) : "");
        setLoadedAllocation(doc.allocation ?? null);
        setOrderBroker(doc.order_broker ?? "dhan");
        setBrokerChoice(doc.order_broker ?? "dhan");
        setDataBroker(doc.data_broker ?? "fyers");
        setDataBrokerChoice(doc.data_broker ?? "fyers");
        void brokersApi.list().then((r) => setBrokerOptions(r.brokers))
          .catch(() => {});
        void strategiesApi.funds(id).then((f) => setFunds(f.state)).catch(() => {});
        void strategiesApi.trades(id).then((t) => setTrades(t.trades)).catch(() => {});
        void strategiesApi.paperAccount(id).then((p) => setPaperAccount(p.paper))
          .catch(() => {});
        setTree(filesToTree(code.files));
        setOpenTabs(first ? [first] : []);
        setActiveTabPath(first);
        setSchedules(
          doc.schedules.map((s) => ({
            key: s.schedule_id,
            serverId: s.schedule_id,
            name: s.name,
            cron_expression: s.cron_expression,
            timezone: s.timezone,
            enabled: s.enabled,
            command: s.command ?? "",
          })),
        );
        setDeployment(doc.deployment);
        setEtag(et);
        setBaseline(code.files);
        setDirty(false);
        setSaveState("idle");
        setSaveMsg(null);
        setLoadState("ready");
        void refreshUpdateState(id);
      } catch (e) {
        if (!alive) return;
        setLoadErr((e as Error).message ?? "failed to load strategy");
        setLoadState("error");
      }
    })();
    return () => {
      alive = false;
    };
  }, [id]);

  // --- runtime files (read-only) --------------------------------------------
  // Reload the on-disk listing. Best-effort: a failing listing never blocks the
  // workspace (the files live on disk, not in S3 — golden rule 1). If a runtime
  // file is open in the viewer, its content is re-read too — so clicking
  // Save/Deploy (or ⟳, or returning to the Code tab) reloads the editor with
  // the latest run output, no manual page reload needed.
  const refreshRuntimeFiles = useCallback(async (sidOverride?: string) => {
    const sid = sidOverride ?? strategyId;
    if (!sid) {
      setRuntimeFiles([]);
      return;
    }
    try {
      const r = await codeApi.runtimeFiles(sid);
      setRuntimeFiles(r.files);
    } catch {
      /* the list stays as-is; the section refresh button can retry */
    }
    const openPath = runtimeView?.path;
    if (openPath) {
      try {
        const r = await codeApi.readRuntimeFile(sid, openPath);
        setRuntimeView({
          path: openPath,
          content: r.content,
          binary: r.encoding === "base64",
          truncated: r.truncated,
        });
      } catch {
        // The file vanished between runs (e.g. the strategy rewrote its
        // directory) — drop the stale viewer rather than showing dead content.
        setRuntimeView(null);
      }
    }
  }, [strategyId, runtimeView]);

  // Open one runtime file read-only. Text is shown as-is; binary content
  // arrives base64-encoded and is displayed with a marker, still read-only.
  const openRuntimeFile = async (path: string) => {
    if (!strategyId) return;
    try {
      const r = await codeApi.readRuntimeFile(strategyId, path);
      setRuntimeView({
        path,
        content: r.content,
        binary: r.encoding === "base64",
        truncated: r.truncated,
      });
    } catch (e) {
      setRuntimeView(null);
      alert((e as Error).message ?? "Could not read the runtime file");
    }
  };

  // Re-layout Monaco when the Code tab becomes visible again, and lazy-mount the
  // Logs body the first time it is shown (amendment §8, §9). Returning to the
  // Code tab also refreshes the runtime file list — a run may have written new
  // files since it was last shown.
  useEffect(() => {
    if (tab === "Code") {
      window.dispatchEvent(new Event("resize"));
      refreshRuntimeFiles();
    }
    if (tab === "Logs") setLogsMounted(true);
  }, [tab]);

  // Any local edit marks the workspace unsaved and clears the last status.
  const markDirty = () => {
    setDirty(true);
    setSaveState("idle");
    setSaveMsg(null);
    setDeployMsg(null);
  };

  const activeContent = activeTabPath ? getContent(tree, activeTabPath) ?? "" : "";
  const activeLang = activeTabPath ? languageFor(activeTabPath) : "plaintext";
  const isTabDirty = (path: string): boolean =>
    (getContent(tree, path) ?? "") !== (baseline[path] ?? "");

  // --- editor content -------------------------------------------------------
  const setActiveContent = (content: string) => {
    if (!activeTabPath) return;
    setTree((t) => {
      const walk = (n: TreeNode): void => {
        if (n.file?.path === activeTabPath) n.file.content = content;
        n.children?.forEach(walk);
      };
      walk(t);
      return { ...t };
    });
    markDirty();
  };

  // --- file explorer operations --------------------------------------------
  // FileExplorer calls onChange for every mutation (create/rename/delete of
  // files AND folders), so marking dirty in onChange covers folder creation too.
  const handleFileCreated = (path: string) => {
    if (!openTabs.includes(path)) setOpenTabs([...openTabs, path]);
    setActiveTabPath(path);
  };
  const handleFileRenamed = (oldPath: string, newPath: string) => {
    setOpenTabs(openTabs.map((p) => (p === oldPath ? newPath : p)));
    if (activeTabPath === oldPath) setActiveTabPath(newPath);
    setBaseline((b) => {
      const next = { ...b };
      if (oldPath in next) {
        next[newPath] = next[oldPath];
        delete next[oldPath];
      }
      return next;
    });
  };
  const handleFileDeleted = (path: string) => {
    const next = openTabs.filter((p) => p !== path);
    setOpenTabs(next);
    if (activeTabPath === path) setActiveTabPath(next[next.length - 1] ?? null);
    setBaseline((b) => {
      if (!(path in b)) return b;
      const next = { ...b };
      delete next[path];
      return next;
    });
  };
  const closeTab = (path: string) => {
    const next = openTabs.filter((p) => p !== path);
    setOpenTabs(next);
    if (activeTabPath === path) setActiveTabPath(next[next.length - 1] ?? null);
  };

  // --- ZIP upload (amendment §4) -------------------------------------------
  // The server persists the import, so refresh the tree + baseline ETag. Only
  // available for an already-saved strategy (it targets the S3 document).
  const onUpload = async (e: React.ChangeEvent<HTMLInputElement>) => {
    const file = e.target.files?.[0];
    if (!file || !strategyId) return;
    setBusy(true);
    setSaveMsg(null);
    setDeployMsg(null);
    try {
      const res = await codeApi.uploadZip(strategyId, file);
      const code = await codeApi.get(strategyId);
      const refreshed = await strategiesApi.getWithEtag(strategyId);
      setTree(filesToTree(code.files));
      const first = ENTRYPOINT in code.files ? ENTRYPOINT : (Object.keys(code.files)[0] ?? null);
      const kept = openTabs.filter((p) => p in code.files);
      setOpenTabs(kept.length ? kept : (first ? [first] : []));
      setActiveTabPath(activeTabPath && activeTabPath in code.files ? activeTabPath : first);
      setEtag(refreshed.etag);
      setBaseline(code.files);
      setDirty(false);
      setSaveState("saved");
      setSaveMsg(`Imported ${res.file_count} file(s) from ZIP → ${strategyId}`);
    } catch (err) {
      setSaveState("error");
      setSaveMsg((err as Error).message ?? "upload failed");
    } finally {
      setBusy(false);
      if (fileInput.current) fileInput.current.value = "";
    }
  };

  // --- resizable explorer ---------------------------------------------------
  const startResize = (e: ReactMouseEvent<HTMLDivElement>) => {
    e.preventDefault();
    const startX = e.clientX;
    const startW = explorerWidth;
    const onMove = (ev: MouseEvent) => {
      const w = Math.max(160, Math.min(640, startW + (ev.clientX - startX)));
      setExplorerWidth(w);
    };
    const onUp = () => {
      document.removeEventListener("mousemove", onMove);
      document.removeEventListener("mouseup", onUp);
      window.dispatchEvent(new Event("resize")); // re-layout Monaco after a drag
    };
    document.addEventListener("mousemove", onMove);
    document.addEventListener("mouseup", onUp);
  };

  // --- schedules ------------------------------------------------------------
  const addSchedule = () => {
    const key = `s-${Date.now()}-${Math.random().toString(36).slice(2, 7)}`;
    setSchedules((list) => [
      ...list,
      {
        key,
        name: "",
        cron_expression: DEFAULT_CRON,
        timezone: DEFAULT_TZ,
        enabled: true,
        command: "",
      },
    ]);
    setSelectedScheduleKey(key); // master-detail: the new one opens for edit
    markDirty();
  };
  const updateSchedule = (key: string, patch: Partial<LocalSchedule>) => {
    setSchedules((list) => list.map((s) => (s.key === key ? { ...s, ...patch } : s)));
    markDirty();
  };
  const removeSchedule = (key: string) => {
    setSchedules((list) => list.filter((s) => s.key !== key));
    markDirty();
  };

  // --- persistence ----------------------------------------------------------
  // Reconcile the server's schedules with the local list: drop server schedules
  // no longer present locally, then upsert each local schedule by its server id
  // (created ones get a new SCH-NNN). Keeps ids stable on edit (amendment §6).
  const reconcileSchedules = async (sid: string, local: LocalSchedule[]) => {
    const { schedules: server } = await schedulesApi.list(sid);
    const keep = new Set(local.filter((s) => s.serverId).map((s) => s.serverId as string));
    for (const s of server) {
      if (!keep.has(s.schedule_id)) await schedulesApi.remove(sid, s.schedule_id);
    }
    for (const s of local) {
      const body = {
        name: s.name.trim() || "schedule",
        cron_expression: s.cron_expression.trim(),
        timezone: s.timezone.trim() || DEFAULT_TZ,
        enabled: s.enabled,
        command: s.command.trim(),
      };
      if (s.serverId) await schedulesApi.update(sid, s.serverId, body);
      else await schedulesApi.create(sid, body);
    }
  };

  // Persist the WHOLE document (amendment §2, §8). Never generates a new id when
  // editing. The ETag-conditional code write detects concurrent S3 edits.
  const save = async (): Promise<string | null> => {
    setBusy(true);
    setSaveState("saving");
    setSaveMsg(null);
    setDeployMsg(null);
    try {
      const files = treeToFiles(tree);
      // A followed copy hides its source (the follower can neither see nor
      // edit the leader's code) — its tree is empty by design, so the
      // entry-point check must not fire and the code write must be SKIPPED:
      // save persists the follower's OWN configuration + schedules only.
      const isCopy = copiedFrom !== null;
      if (!isCopy && !files[ENTRYPOINT]) {
        throw new Error(`Entry point "${ENTRYPOINT}" must be present in the project`);
      }
      const parameters = parseParams(paramsText);
      // The allocation is the DFA's capital: a strategy cannot save without
      // one (the backend enforces it too — this is the friendly error).
      const allocation = allocationText.trim() === ""
        ? null : Number(allocationText);
      if (allocation === null || !isFinite(allocation) || allocation <= 0) {
        throw new Error("Initial allocation (₹) is required — enter a positive amount");
      }
      if (loadedAllocation !== null && allocation !== loadedAllocation
          && !window.confirm(
            `Change the allocation from ₹${loadedAllocation.toLocaleString()} ` +
            `to ₹${allocation.toLocaleString()}? This archives the current ` +
            "passbook and starts a fresh one at the new capital.")) {
        return null;
      }
      if (brokerChoice !== orderBroker && !window.confirm(
          brokerChoice === "paper"
            ? "Switch to PAPER? This archives the current passbook and starts " +
              "a fresh simulated one."
            : `Go LIVE on ${brokerChoice}? This archives the current passbook, ` +
              "starts a fresh live one at the allocation, and trades REAL money.")) {
        return null;
      }

      let sid = strategyId;
      if (!sid) {
        // New strategy: create its single S3 JSON document.
        const created = await strategiesApi.create({
          name: name.trim() || "Untitled",
          description,
          enabled,
          allocation,
          order_broker: brokerChoice,
          data_broker: dataBrokerChoice,
          allow_concurrent_runs: allowConcurrent,
          parameters,
          files,
        });
        sid = created.strategy_id;
        setStrategyId(sid);
      } else if (isCopy) {
        // Metadata + schedules only — the code (and its S3 write) belongs
        // to the leader; pulling it is the explicit Update flow.
        await strategiesApi.update(sid, {
          name: name.trim() || "Untitled",
          description,
          enabled,
          allocation,
          order_broker: brokerChoice,
          data_broker: dataBrokerChoice,
          allow_concurrent_runs: allowConcurrent,
          configuration: { parameters },
        });
      } else {
        // Existing strategy: ETag-conditional code write, then metadata update.
        await codeApi.save(sid, files, etag ?? undefined);
        await strategiesApi.update(sid, {
          name: name.trim() || "Untitled",
          description,
          enabled,
          allocation,
          order_broker: brokerChoice,
          data_broker: dataBrokerChoice,
          allow_concurrent_runs: allowConcurrent,
          configuration: { parameters },
        });
      }

      await reconcileSchedules(sid, schedules);

      // Refresh the baseline tree + capture the new S3 ETag.
      const refreshed = await strategiesApi.getWithEtag(sid);
      setSchedules(
        refreshed.doc.schedules.map((s) => ({
          key: s.schedule_id,
          serverId: s.schedule_id,
          name: s.name,
          cron_expression: s.cron_expression,
          timezone: s.timezone,
          enabled: s.enabled,
          command: s.command ?? "",
        })),
      );
      setEtag(refreshed.etag);
      setDeployment(refreshed.doc.deployment);
      setOrderBroker(refreshed.doc.order_broker ?? brokerChoice);
      setDataBroker(refreshed.doc.data_broker ?? dataBrokerChoice);
      setLoadedAllocation(refreshed.doc.allocation ?? null);
      // The Funds tab reads runtime state — refresh it after a save so the
      // passbook/chart/tradebook never show the pre-save era.
      void strategiesApi.funds(sid).then((f) => setFunds(f.state)).catch(() => {});
      void strategiesApi.trades(sid).then((t) => setTrades(t.trades)).catch(() => {});
      void strategiesApi.paperAccount(sid).then((p) => setPaperAccount(p.paper))
        .catch(() => {});
      setBaseline(files);
      setDirty(false);
      setSaveState("saved");
      setSaveMsg(
        `Saved ${Object.keys(files).length} file(s), ${refreshed.doc.schedules.length} schedule(s) → ${sid}`,
      );
      // A save/deploy sync may have (re)created the directory — refresh the
      // runtime listing so the read-only section reflects what is on disk.
      void refreshRuntimeFiles(sid);
      return sid;
    } catch (e) {
      const err = e as Error & { status?: number };
      setSaveState("error");
      let msg = err.message ?? "Save failed";
      if (err.status === 409) {
        msg =
          "Concurrent modification: this strategy was changed elsewhere. Reload and re-apply your changes.";
      }
      setSaveMsg(msg);
      return null;
    } finally {
      setBusy(false);
    }
  };

  // Deploy saves pending changes first (blocking on failure), then deploys the
  // saved project — preserving the exact directory structure (amendment §2).
  const deploy = async () => {
    setDeployMsg(null);
    setSaveMsg(null);
    const sid = dirty || !strategyId ? await save() : strategyId;
    if (!sid) {
      setDeployMsg("Deploy skipped: save failed");
      return;
    }
    setBusy(true);
    setDeployMsg("Deploying…");
    try {
      await deployApi.deploy(sid, false);
      const refreshed = await strategiesApi.getWithEtag(sid);
      setDeployment(refreshed.doc.deployment);
      setEtag(refreshed.etag);
      setDeployMsg("Deployed");
      // A run may have written files between deploys; refresh the read-only
      // runtime section right after a deploy too.
      void refreshRuntimeFiles(sid);
      void refreshUpdateState(sid);
    } catch (e) {
      setSaveState("error");
      setDeployMsg((e as Error).message ?? "Deploy failed");
    } finally {
      setBusy(false);
    }
  };

  // Update: one click for a pending update. Own strategies: deploy the
  // saved project. A followed copy: pull the leader's latest project and
  // deploy it (the frozen snapshot never moves on its own — this is the
  // follower's deliberate pull).
  const updateNow = async () => {
    setDeployMsg(null);
    setSaveMsg(null);
    const sid = dirty || !strategyId ? await save() : strategyId;
    if (!sid) {
      setDeployMsg("Update skipped: save failed");
      return;
    }
    setBusy(true);
    setDeployMsg("Updating…");
    try {
      if (copiedFrom) {
        await copyApi.pullLeaderUpdate(sid);
      } else {
        await deployApi.deploy(sid, false);
      }
      const refreshed = await strategiesApi.getWithEtag(sid);
      setDeployment(refreshed.doc.deployment);
      setEtag(refreshed.etag);
      setDeployMsg(copiedFrom ? "Leader update pulled and deployed" : "Deployed");
      // A run may have written files between deploys; refresh the read-only
      // runtime section right after an update too.
      void refreshRuntimeFiles(sid);
      void refreshUpdateState(sid);
    } catch (e) {
      setSaveState("error");
      setDeployMsg((e as Error).message ?? "Update failed");
    } finally {
      setBusy(false);
    }
  };

  // "Test run" opens a dialog where the arguments for this one run can be
  // chosen; the run itself goes through the same path a scheduled run uses.
  const [testRunOpen, setTestRunOpen] = useState(false);
  const [testRunSchedule, setTestRunSchedule] = useState<string | null>(null);
  const openTestRun = (scheduleId?: string | null) => {
    setTestRunSchedule(scheduleId ?? null);
    setTestRunOpen(true);
  };

  // Cancel: never save or deploy. Confirm only when there are unsaved changes.
  const requestCancel = () => {
    if (dirty) {
      setShowCancel(true);
      return;
    }
    navigate({ name: "strategies" });
  };
  const discardChanges = () => {
    setShowCancel(false);
    navigate({ name: "strategies" });
  };

  // --- render ---------------------------------------------------------------
  if (id && loadState === "error") {
    return (
      <div className="flex-1 flex items-center justify-center p-6">
        <span className="badge badge-err">{loadErr}</span>
      </div>
    );
  }
  if (id && loadState === "loading") {
    return <div className="flex-1 flex items-center justify-center text-slate-500">Loading strategy…</div>;
  }

  return (
    <div className="flex-1 flex flex-col min-w-0">
      {/* Persistent header (amendment §2) */}
      <header className="flex items-center gap-3 px-4 py-2 border-b border-border bg-panel/40 shrink-0">
        <button
          className="btn-ghost text-xs"
          onClick={requestCancel}
          title="Return to the strategy list"
        >
          ← Cancel
        </button>
        <input
          className="text-sm font-semibold bg-transparent border-b border-transparent focus:border-accent outline-none flex-1 min-w-0 max-w-xs"
          value={name}
          onChange={(e) => {
            setName(e.target.value);
            markDirty();
          }}
          placeholder="Strategy name"
          aria-label="Strategy name"
        />
        {isEdit && strategyId && (
          <span className="text-xs mono text-slate-400 shrink-0" title="Strategy id">
            {strategyId}
          </span>
        )}

        <div className="ml-auto flex items-center gap-2 shrink-0">
          <StatusBadge saveState={saveState} dirty={dirty} />
          <DeploymentBadge deployment={deployment} deployMsg={deployMsg} />
          {(updateState.source_changed || updateState.leader_updated) && isEdit && strategyId && (
            <button
              className="btn bg-yellow-400 hover:bg-yellow-300 text-slate-900 font-medium text-xs"
              title={copiedFrom
                ? "The author updated their strategy — pull the new version into your copy and deploy it"
                : "Saved code differs from the deployed version — deploy the update"}
              disabled={busy}
              onClick={updateNow}
            >
              {deployMsg === "Updating…" ? "Updating…" : "Update"}
            </button>
          )}
          <button
            className="btn-ghost text-xs"
            onClick={() => openTestRun()}
            disabled={busy || !strategyId}
            title="Run the strategy once, right now, with arguments you choose"
          >
            Test
          </button>
          <button
            className="btn-ghost text-xs"
            onClick={deploy}
            disabled={busy}
            title="Save pending changes, then deploy the saved project"
          >
            {deployMsg === "Deploying…" ? "Deploying…" : "Deploy"}
          </button>
          <button
            className="btn-primary text-xs"
            onClick={save}
            disabled={busy}
            title="Persist the whole document (tree, configuration, schedules)"
          >
            {saveState === "saving" ? "Saving…" : "Save"}
          </button>
        </div>
      </header>

      {/* Tab bar (amendment §3) */}
      <nav className="flex items-center gap-1 px-4 border-b border-border bg-panel/30 shrink-0">
        {visibleTabs.map((t) => (
          <button
            key={t}
            onClick={() => setTab(t)}
            className={`px-3 py-2 text-sm border-b-2 -mb-px ${
              tab === t ? "border-accent text-accent" : "border-transparent text-slate-400 hover:text-white"
            }`}
          >
            {t}
          </button>
        ))}
        <span className="ml-auto text-xs pr-2 shrink-0">
          {dirty ? (
            <span className="text-amber-400">● unsaved changes</span>
          ) : (
            <span className="text-emerald-400">saved</span>
          )}
        </span>
      </nav>

      {/* Tab bodies — only the active one is displayed. The Code body stays
          mounted so the Monaco model survives; the Logs body is lazy-mounted. */}
      <div className="flex-1 min-h-0 relative">
        {/* Code — always mounted */}
        <div className={`absolute inset-0 flex min-h-0 ${tab !== "Code" ? "hidden" : ""}`}>
          {/* File explorer (resizable width, amendment §9) */}
          <div
            style={{ width: explorerWidth }}
            className="shrink-0 border-r border-border bg-panel/30"
          >
            <FileExplorer
              root={tree}
              onChange={(t) => {
                setTree(t);
                markDirty();
              }}
              openPath={runtimeView ? null : activeTabPath}
              onOpen={(p) => {
                setRuntimeView(null);
                setActiveTabPath(p);
              }}
              onFileCreated={handleFileCreated}
              onFileRenamed={handleFileRenamed}
              onFileDeleted={handleFileDeleted}
              runtimeFiles={runtimeFiles}
              onOpenRuntime={openRuntimeFile}
              onRefreshRuntime={() => void refreshRuntimeFiles()}
            />
          </div>

          {/* Resize handle */}
          <div
            onMouseDown={startResize}
            className="w-1 shrink-0 cursor-col-resize hover:bg-accent/40"
            title="Drag to resize the explorer"
          />

          {/* Editor with open-file tabs */}
          <div className="flex-1 flex flex-col min-w-0">
            <div className="flex items-center border-b border-border bg-panel/30 text-xs shrink-0">
              <div className="flex-1 overflow-x-auto flex items-center">
                {openTabs.length === 0 ? (
                  <span className="px-3 py-1.5 text-slate-500">No open files</span>
                ) : (
                  openTabs.map((p) => (
                    <div
                      key={p}
                      className={`flex items-center gap-1 px-3 py-1.5 border-r border-border cursor-pointer whitespace-nowrap ${
                        runtimeView ? "text-slate-400 hover:bg-white/5" : activeTabPath === p ? "bg-accent/15 text-accent" : "text-slate-400 hover:bg-white/5"
                      }`}
                      onClick={() => {
                        setRuntimeView(null);
                        setActiveTabPath(p);
                      }}
                    >
                      <span>{isTabDirty(p) ? "● " : ""}{p.split("/").pop()}</span>
                      <button
                        className="text-slate-500 hover:text-white"
                        title="Close tab"
                        onClick={(e) => {
                          e.stopPropagation();
                          closeTab(p);
                        }}
                      >
                        ×
                      </button>
                    </div>
                  ))
                )}
              </div>
              <label
                className={`flex items-center gap-1 px-3 border-l border-border shrink-0 ${
                  strategyId ? "cursor-pointer hover:bg-white/5" : "text-slate-600 cursor-not-allowed"
                }`}
                title={strategyId ? "Import a project ZIP" : "Save the strategy first to upload a ZIP"}
              >
                <span>⬆ ZIP</span>
                <input
                  type="file"
                  accept=".zip"
                  ref={fileInput}
                  onChange={onUpload}
                  className="hidden"
                  disabled={!strategyId}
                />
              </label>
            </div>

            <div className="flex-1 min-h-0">
              {runtimeView ? (
                // A runtime file is open: read-only viewer with an explicit
                // banner — it is not part of the saved project.
                <div className="h-full flex flex-col min-h-0">
                  <div className="flex items-center gap-2 px-3 py-1 text-xs bg-amber-500/10 text-amber-300 border-b border-border shrink-0">
                    <span>
                      Runtime file — read-only (created by a run, not part of the saved project)
                      {runtimeView.binary ? " · binary (base64 preview)" : ""}
                      {runtimeView.truncated ? " · truncated to 2 MB" : ""}
                    </span>
                    <button
                      className="ml-auto text-slate-400 hover:text-white"
                      title="Close the runtime file"
                      onClick={() => setRuntimeView(null)}
                    >
                      ×
                    </button>
                  </div>
                  <div className="flex-1 min-h-0">
                    <MonacoEditor
                      path={`runtime/${runtimeView.path}`}
                      language={languageFor(runtimeView.path)}
                      value={runtimeView.content}
                      onChange={() => { /* read-only */ }}
                      readOnly
                    />
                  </div>
                </div>
              ) : activeTabPath ? (
                <MonacoEditor
                  path={activeTabPath}
                  language={activeLang}
                  value={activeContent}
                  onChange={setActiveContent}
                />
              ) : (
                <div className="p-6 text-slate-500 text-sm">
                  Select or create a file to start editing.
                </div>
              )}
            </div>

            <div className="border-t border-border px-3 py-1 text-xs text-slate-500 flex items-center gap-3 shrink-0">
              <span className="mono">{strategyId ?? "unsaved"}</span>
              <span>·</span>
              <span>{Object.keys(treeToFiles(tree)).length} file(s)</span>
              <span>·</span>
              <span>{schedules.length} schedule(s)</span>
              <span className="ml-auto">
                {dirty ? (
                  <span className="text-amber-400">● unsaved</span>
                ) : (
                  <span className="text-emerald-400">saved</span>
                )}
              </span>
            </div>
          </div>
        </div>

        {/* Configuration — always mounted (state is shared at the top level) */}
        <div className={`absolute inset-0 overflow-auto ${tab !== "Configuration" ? "hidden" : ""}`}>
          <div className="p-6 max-w-4xl space-y-5">
            <div className="grid grid-cols-1 md:grid-cols-2 gap-4">
              <label className="block text-sm">
                <span className="text-xs text-slate-400">Strategy name</span>
                <input
                  className="w-full mt-1"
                  value={name}
                  onChange={(e) => {
                    setName(e.target.value);
                    markDirty();
                  }}
                />
              </label>
              <label className="block text-sm">
                <span className="text-xs text-slate-400">
                  Initial allocation (₹) — the virtual sub-account's capital
                </span>
                <input
                  className="w-full mt-1"
                  type="number"
                  min="1"
                  step="1000"
                  placeholder="e.g. 200000"
                  value={allocationText}
                  onChange={(e) => {
                    setAllocationText(e.target.value);
                    markDirty();
                  }}
                />
              </label>
              {funds && (
                <div className="md:col-span-2 text-xs text-slate-400 border border-border rounded p-3 space-y-1">
                  <div>
                    Available now:{" "}
                    <span className="mono text-slate-200">
                      ₹{funds.available.toLocaleString()}
                    </span>
                    {" · "}balance ₹{funds.balance.toLocaleString()}
                    {" · "}reserved ₹{funds.reserved.toLocaleString()}
                    {funds.last_folded_date && (
                      <span className="text-slate-500">
                        {" · "}charges folded through {funds.last_folded_date}
                      </span>
                    )}
                  </div>
                  {funds.needs_reconcile && (
                    <div className="text-amber-400">
                      ⚠ This passbook needs reconciliation — trading is
                      blocked until it is resolved.
                    </div>
                  )}
                </div>
              )}
            <div className="md:col-span-2 border border-border rounded p-3">
              <label className="flex items-start gap-3 cursor-pointer">
                <input
                  type="checkbox"
                  className="mt-0.5"
                  checked={allowConcurrent}
                  disabled={busy}
                  onChange={(e) => {
                    if (e.target.checked) {
                      setShowConcurrentWarning(true);
                    } else {
                      setAllowConcurrent(false);
                      markDirty();
                    }
                  }}
                />
                <span className="text-sm">
                  <span className="text-slate-200">Allow simultaneous cron triggers</span>
                  <span className="block text-xs text-slate-400 mt-0.5">
                    Let this strategy&apos;s schedules fire while another run is
                    still alive. Needed for multi-leg strategies (an intraday
                    book plus an overnight book). Off by default — the platform
                    normally refuses a second run.
                  </span>
                  {allowConcurrent && (
                    <span className="block text-xs text-amber-400 mt-1">
                      ⚠ Enabled — overlapping runs share one DFA passbook and one
                      state file.
                    </span>
                  )}
                </span>
              </label>
            </div>
            <div className="md:col-span-2 border border-border rounded p-3 space-y-3">
              <div className="grid grid-cols-1 md:grid-cols-2 gap-3">
                <label className="block text-sm">
                  <span className="text-xs text-slate-400">
                    Order broker{" "}
                    <span className={`mono ${orderBroker === "paper" ? "text-amber-400" : "text-emerald-400"}`}>
                      (now: {orderBroker})
                    </span>
                  </span>
                  <select
                    className="w-full mt-1 text-xs"
                    value={brokerChoice}
                    disabled={busy}
                    onChange={(e) => {
                      setBrokerChoice(e.target.value);
                      markDirty();
                    }}
                  >
                    <option value="paper">paper — simulated (no capital at risk)</option>
                    {brokerOptions.filter((b) => b.broker !== "paper").map((b) => (
                      <option key={b.broker} value={b.broker}
                              disabled={b.status !== "connected"}>
                        {b.broker} — live
                        {b.status === "connected" ? "" : " (not connected)"}
                      </option>
                    ))}
                  </select>
                </label>
                <label className="block text-sm">
                  <span className="text-xs text-slate-400">
                    Data broker{" "}
                    <span className="mono text-slate-300">(now: {dataBroker})</span>
                  </span>
                  <select
                    className="w-full mt-1 text-xs"
                    value={dataBrokerChoice}
                    disabled={busy}
                    onChange={(e) => {
                      setDataBrokerChoice(e.target.value);
                      markDirty();
                    }}
                  >
                    {brokerOptions.filter((b) => b.broker !== "paper").map((b) => (
                      <option key={b.broker} value={b.broker}
                              disabled={b.status !== "connected"}>
                        {b.broker}
                        {b.status === "connected" ? "" : " (not connected)"}
                      </option>
                    ))}
                  </select>
                </label>
              </div>
            </div>
              <label className="md:col-span-2 flex items-center gap-2 text-sm">
                <input
                  type="checkbox"
                  checked={enabled}
                  onChange={(e) => {
                    setEnabled(e.target.checked);
                    markDirty();
                  }}
                />
                Enabled (activate schedules on save)
              </label>
              <label className="block text-sm md:col-span-2">
                <span className="text-xs text-slate-400">Description</span>
                <textarea
                  className="w-full mt-1"
                  rows={3}
                  value={description}
                  onChange={(e) => {
                    setDescription(e.target.value);
                    markDirty();
                  }}
                />
              </label>
              {/* Not a <label>: Monaco's hidden input textarea is the label's
                  first labelable control, and the label's focus-stealing
                  activation on every click breaks Monaco's editing. */}
              <div className="block text-sm md:col-span-2">
                <span className="text-xs text-slate-400">Strategy parameters (JSON object)</span>
                <div className="mt-1">
                  <JsonParamsEditor value={paramsText} onChange={(v) => { setParamsText(v); markDirty(); }} />
                </div>
                <span className="block mt-1 text-[11px] leading-relaxed text-slate-500">
                  This JSON object is what your strategy&apos;s{" "}
                  <span className="mono">run(config)</span> receives. On every run the
                  platform writes{" "}
                  <span className="mono">{"{strategy_dir}/.venv/share/runtime_config.json"}</span>{" "}
                  and points the process at it via{" "}
                  <span className="mono">$QUANT_RUNTIME_CONFIG</span>:
                  <span className="block mono text-slate-400 mt-1">
                    {`{"strategy_id": "STR-001", "configuration": {"parameters": ${paramsText.trim() || "{}"}}, "runtime": {…}, "schedules": […], "kill_switch": false}`}
                  </span>
                  The starter&apos;s <span className="mono">load_config()</span> reads{" "}
                  <span className="mono">configuration.parameters</span> from it and then
                  merges the schedule&apos;s <span className="mono">Args</span> on top (
                  <span className="mono">--slot 0301</span> →{" "}
                  <span className="mono">config["slot"] == "0301"</span>), so{" "}
                  <strong>schedule Args win</strong> over a parameter with the same key.
                  Saving is enough — the file is regenerated on the next run, no redeploy
                  needed.
                </span>
              </div>
            </div>
          </div>
        </div>

        {/* Schedules — always mounted; the editor fills the tab's full width (§9) */}
        {/* Funds — the DFA passbook (read-only; the allocation itself is a
            Configuration setting). */}
        <div className={`absolute inset-0 overflow-auto ${tab !== "Funds" ? "hidden" : ""}`}>
          <div className="p-6 max-w-4xl space-y-4">
            <div>
              <h2 className="text-sm font-medium">Virtual sub-account (DFA)</h2>
              <p className="text-xs text-slate-500 mt-1">
                The strategy&apos;s slice of the shared broker account. Every
                entry is gated on the broker&apos;s own margin verdict against
                the available amount; exits release their reserve. Charges are
                folded by the daily reconcile.
              </p>
            </div>
            {!funds ? (
              <div className="text-xs text-slate-500">
                No passbook yet — it is created on the first entry.
              </div>
            ) : (
              <>
                <div className="grid grid-cols-2 md:grid-cols-4 gap-3">
                  {[
                    ["Allocation", allocationText ? `₹${Number(allocationText).toLocaleString()}` : "—"],
                    ["Available", `₹${funds.available.toLocaleString()}`],
                    ["Balance", `₹${funds.balance.toLocaleString()}`],
                    ["Reserved", `₹${funds.reserved.toLocaleString()}`],
                  ].map(([label, value]) => (
                    <div key={label} className="border border-border rounded p-3">
                      <div className="text-[11px] text-slate-500">{label}</div>
                      <div className="mono text-sm mt-1">{value}</div>
                    </div>
                  ))}
                </div>
                <div className="text-xs text-slate-500">
                  Charges folded through{" "}
                  <span className="mono">{funds.last_folded_date ?? "—"}</span>
                  {funds.balance != null && allocationText && (
                    <span className="ml-3">
                      Realized P&amp;L:{" "}
                      <span className={funds.balance - Number(allocationText) >= 0
                        ? "text-emerald-400" : "text-red-400"}>
                        {funds.balance - Number(allocationText) >= 0 ? "+" : ""}
                        ₹{(funds.balance - Number(allocationText)).toLocaleString()}
                        {" "}({(((funds.balance - Number(allocationText))
                          / Number(allocationText)) * 100).toFixed(2)}%)
                      </span>
                    </span>
                  )}
                </div>
                <EquityChart points={funds.equity ?? []}
                             capital={allocationText ? Number(allocationText) : null} />
                {funds.needs_reconcile && (
                  <div className="border border-amber-700 rounded p-3 text-xs text-amber-400 space-y-2">
                    <div>
                      ⚠ This passbook needs reconciliation — trading is blocked
                      until it is resolved.
                    </div>
                    <div className="flex gap-2">
                      <button className="btn-ghost text-xs" disabled={busy}
                              onClick={async () => {
                                setBusy(true);
                                setFundsMsg(null);
                                try {
                                  const r = await strategiesApi.reconcileFunds(strategyId!);
                                  setFundsMsg(`reconcile: ${r.status}` +
                                    (r.charges_folded ? ` (charges ₹${r.charges_folded})` : ""));
                                  const f = await strategiesApi.funds(strategyId!);
                                  setFunds(f.state);
                                } catch (e: any) {
                                  setFundsMsg(e?.message ?? "reconcile failed");
                                } finally {
                                  setBusy(false);
                                }
                              }}>
                        Reconcile now
                      </button>
                      {getSession()?.operator && (
                        <button className="btn-ghost text-xs" disabled={busy}
                                onClick={async () => {
                                  setBusy(true);
                                  setFundsMsg(null);
                                  try {
                                    await strategiesApi.clearReconcileFlag(strategyId!);
                                    const f = await strategiesApi.funds(strategyId!);
                                    setFunds(f.state);
                                    setFundsMsg("flag cleared");
                                  } catch (e: any) {
                                    setFundsMsg(e?.message ?? "clear failed");
                                  } finally {
                                    setBusy(false);
                                  }
                                }}>
                          Clear flag (operator)
                        </button>
                      )}
                    </div>
                  </div>
                )}
                <div className="border border-border rounded p-3 flex items-start justify-between gap-4">
                  <div className="text-xs text-slate-500">
                    <span className="text-slate-300">Reset the passbook.</span>{" "}
                    Archives the current balance, positions and equity history;
                    the next run starts from the allocation again. Refused while
                    a position is open or the strategy is running.
                  </div>
                  <button className="btn-ghost text-xs shrink-0" disabled={busy}
                          onClick={async () => {
                            if (!window.confirm(
                              "Reset the DFA passbook? The current balance, " +
                              "positions and equity history are archived and " +
                              "the next run starts from the allocation.")) return;
                            setBusy(true);
                            setFundsMsg(null);
                            const run = async (force: boolean) => {
                              const r = await strategiesApi.resetDfa(strategyId!, force);
                              setFundsMsg(`passbook archived (${r.archived}) — ` +
                                "the next run starts from the allocation");
                              const f = await strategiesApi.funds(strategyId!);
                              setFunds(f.state);
                            };
                            try {
                              await run(false);
                            } catch (e: any) {
                              const msg = e?.message ?? "reset failed";
                              if (msg.includes("position is open") &&
                                  window.confirm(
                                    `${msg}\n\nForce-reset the PAPER passbook? ` +
                                    "The open position is dropped from the book " +
                                    "(the broker is not touched).")) {
                                try {
                                  await run(true);
                                } catch (e2: any) {
                                  setFundsMsg(e2?.message ?? "reset failed");
                                }
                              } else {
                                setFundsMsg(msg);
                              }
                            } finally {
                              setBusy(false);
                            }
                          }}>
                    Reset DFA
                  </button>
                </div>
              </>
            )}
            {fundsMsg && <div className="text-xs text-slate-400">{fundsMsg}</div>}
            {trades.length > 0 && (
            <div className="panel overflow-hidden">
              <div className="text-xs text-slate-400 px-3 pt-2">Tradebook</div>
              <table className="w-full text-sm">
                <thead className="text-slate-400 text-xs border-b border-border">
                  <tr>
                    <th className="text-left p-2">Time</th>
                    <th className="text-left p-2">Symbol</th>
                    <th className="text-left p-2">Side</th>
                    <th className="text-left p-2">Qty</th>
                    <th className="text-left p-2">Price</th>
                    <th className="text-left p-2">Charges</th>
                  </tr>
                </thead>
                <tbody>
                  {trades.slice().reverse().map((t) => (
                    <tr key={t.tradeId} className="border-b border-border/50">
                      <td className="p-2 mono text-xs">
                        {t.ts.replace("T", " ").slice(0, 19)}
                      </td>
                      <td className="p-2 mono text-xs">{t.symbol}</td>
                      <td className={`p-2 text-xs ${t.side === "BUY"
                        ? "text-emerald-400" : "text-red-400"}`}>{t.side}</td>
                      <td className="p-2 mono">{t.quantity}</td>
                      <td className="p-2 mono">{t.price}</td>
                      <td className="p-2 mono text-xs">₹{t.charges}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
            )}
          </div>
        </div>

        <div className={`absolute inset-0 overflow-auto ${tab !== "Schedules" ? "hidden" : ""}`}>
          <div className="p-6 w-full">
            <div className="flex items-start justify-between mb-3 gap-4">
              <div>
                <h3 className="text-sm font-medium">Schedules</h3>
                <p className="text-xs text-slate-500">
                  Each enabled schedule registers a trigger (in the backend's in-process
                  scheduler) that runs the generic runner with a
                  unique <span className="mono">--schedule-id</span>. The runner invokes the fixed
                  entry point <span className="mono">main.py</span> in the strategy's own venv,
                  passing the schedule's <span className="mono">Command</span> as arguments (split
                  into an argument array — no shell). Default timezone{" "}
                  <span className="mono">{DEFAULT_TZ}</span>. A schedule keeps its id when you edit it.
                </p>
              </div>
              <button className="btn-ghost text-xs shrink-0" onClick={addSchedule}>
                + Add schedule
              </button>
            </div>
            {!enabled && (
              <div className="mb-3 rounded border border-amber-500/40 bg-amber-500/10 px-3 py-2 text-xs text-amber-300">
                This strategy is <strong>disabled</strong> — its schedules are not
                registered with the scheduler, so nothing will run. Enable it in
                the Configuration tab (or with <span className="mono">Enable</span> on the
                strategy list) to arm the schedule triggers.
              </div>
            )}
            {schedules.length > 0 && enabled && schedules.every((s) => !s.enabled) && (
              <div className="mb-3 rounded border border-amber-500/40 bg-amber-500/10 px-3 py-2 text-xs text-amber-300">
                Every schedule is disabled — no trigger is registered until at least one is
                enabled.
              </div>
            )}
            {/* Master-detail: the LIST on the left (always visible, compact),
                the selected schedule's editor on the right (fills the space). */}
            <div className="flex gap-4 items-start">
              {/* --- the list (30% of the tab) --- */}
              <div className="w-[30%] shrink-0 space-y-2">
                {schedules.length === 0 && (
                  <div className="text-xs text-slate-500 px-1">
                    No schedules yet. Add one to schedule a run.
                  </div>
                )}
                <div className="space-y-1.5">
                  {schedules.map((s) => {
                    const selected = selectedSchedule?.key === s.key;
                    return (
                      <button
                        key={s.key}
                        className={`w-full text-left px-3 py-2 rounded border transition-colors ${
                          selected
                            ? "border-accent bg-accent/10"
                            : "border-border hover:border-slate-600"
                        }`}
                        onClick={() => setSelectedScheduleKey(s.key)}
                      >
                        <div className="flex items-center justify-between gap-2">
                          <span className="text-xs font-medium truncate">
                            {s.name || "Untitled"}
                          </span>
                          <span
                            className={`text-[10px] shrink-0 ${
                              s.enabled ? "text-emerald-400" : "text-slate-500"
                            }`}
                          >
                            {s.enabled ? "on" : "off"}
                          </span>
                        </div>
                        <div className="mono text-[11px] text-slate-500 truncate">
                          {s.serverId ?? "new"} · {s.cron_expression}
                        </div>
                      </button>
                    );
                  })}
                </div>
              </div>

              {/* --- the editor (the other 70%) --- */}
              <div className="flex-1 min-w-0">
                {selectedSchedule ? (
                  <div className="border border-border rounded-lg p-3 space-y-3">
                    <div className="flex items-center justify-between">
                      <span className="mono text-xs text-slate-400">
                        {selectedSchedule.serverId ?? "new · assigned on save"}
                      </span>
                      {/* test runs live in the header's Test button (the same
                          dialog, with a schedule dropdown) — the editor only
                          carries the destructive action. */}
                      <button
                        className="text-xs text-red-400 hover:text-red-300"
                        onClick={() => removeSchedule(selectedSchedule.key)}
                      >
                        delete
                      </button>
                    </div>
                    <div className="grid grid-cols-1 md:grid-cols-2 gap-3">
                      <label className="block text-sm">
                        <span className="text-xs text-slate-400">Name</span>
                        <input
                          className="w-full mt-1"
                          value={selectedSchedule.name}
                          placeholder="Morning execution"
                          onChange={(e) => updateSchedule(selectedSchedule.key, { name: e.target.value })}
                        />
                      </label>
                      <label className="block text-sm">
                        <span className="text-xs text-slate-400">Cron expression</span>
                        <input
                          className="w-full mt-1 mono"
                          value={selectedSchedule.cron_expression}
                          placeholder={DEFAULT_CRON}
                          onChange={(e) => updateSchedule(selectedSchedule.key, { cron_expression: e.target.value })}
                        />
                      </label>
                      <label className="block text-sm">
                        <span className="text-xs text-slate-400">Timezone</span>
                        <input
                          className="w-full mt-1 mono"
                          value={selectedSchedule.timezone}
                          placeholder={DEFAULT_TZ}
                          onChange={(e) => updateSchedule(selectedSchedule.key, { timezone: e.target.value })}
                        />
                      </label>
                      <label className="block text-sm">
                        <span className="text-xs text-slate-400">
                          Args <span className="text-slate-500">(args passed to main.py, optional)</span>
                        </span>
                        <input
                          className="w-full mt-1 mono"
                          value={selectedSchedule.command}
                          placeholder="--mode backtest --date 2024-01-01"
                          onChange={(e) => updateSchedule(selectedSchedule.key, { command: e.target.value })}
                        />
                      </label>
                      <label className="flex items-center gap-2 text-sm">
                        <input
                          type="checkbox"
                          checked={selectedSchedule.enabled}
                          onChange={(e) => updateSchedule(selectedSchedule.key, { enabled: e.target.checked })}
                        />
                        Enabled
                      </label>
                      {/* Live preview of the command this schedule runs when it
                          fires (mirrors strategy_scheduler.run_schedule). */}
                      <ScheduleCronPreview schedule={selectedSchedule} strategyId={strategyId} paths={runnerPaths} />
                    </div>
                  </div>
                ) : (
                  <div className="border border-border rounded-lg p-6 text-xs text-slate-500">
                    Select a schedule on the left to edit it — or add a new one.
                  </div>
                )}
              </div>
            </div>
          </div>
        </div>

        {/* Logs — lazy-mounted on first activation */}
        {logsMounted && (
          <div className={`absolute inset-0 ${tab !== "Logs" ? "hidden" : ""}`}>
            <LogsPanel id={strategyId} />
          </div>
        )}
      </div>

      {/* Test run — run once, now, with the arguments you type. */}
      {testRunOpen && strategyId && (
        <TestRunDialog
          strategyId={strategyId}
          schedules={schedules
            .filter((s) => s.serverId)
            .map((s) => ({
              schedule_id: s.serverId as string,
              name: s.name,
              command: s.command,
              enabled: s.enabled,
            }))}
          initialScheduleId={testRunSchedule}
          onClose={() => setTestRunOpen(false)}
        />
      )}

      {/* Save / deploy status line */}
      {(saveMsg || deployMsg) && (
        <div className="border-t border-border px-4 py-1.5 text-xs shrink-0">
          <span className={saveState === "error" ? "text-red-400" : "text-slate-300"}>
            {saveMsg || deployMsg}
          </span>
        </div>
      )}

      {/* Simultaneous-triggers disclaimer — shown before the switch turns on */}
      {showConcurrentWarning && (
        <div
          className="fixed inset-0 bg-black/60 flex items-center justify-center z-50"
          onClick={() => setShowConcurrentWarning(false)}
        >
          <div className="panel p-5 w-[540px]" onClick={(e) => e.stopPropagation()}>
            <h2 className="font-semibold mb-2 text-amber-400">
              Allow simultaneous cron triggers?
            </h2>
            <div className="text-sm text-slate-300 space-y-2 mb-4">
              <p>
                This lets two runs of{" "}
                <span className="mono">{name || "this strategy"}</span> execute at
                the same time. The platform normally refuses a second run while
                one is alive.
              </p>
              <p className="text-slate-400">Risks you are accepting:</p>
              <ul className="list-disc pl-5 text-slate-400 space-y-1">
                <li>
                  Both runs share <strong>one DFA passbook</strong> — the margin
                  gate reads and writes the same file, so two entries can both
                  pass a check only one should.
                </li>
                <li>
                  Both runs share <strong>one state file</strong> — a write from
                  one can overwrite the other&apos;s position record.
                </li>
                <li>
                  A hung run no longer blocks the next trigger, so a duplicate
                  position can open silently.
                </li>
                <li>
                  Only enable this if the strategy is written for it: each leg
                  must own its own state key and its own margin budget.
                </li>
              </ul>
            </div>
            <div className="flex justify-end gap-2">
              <button
                className="btn-ghost text-xs"
                onClick={() => setShowConcurrentWarning(false)}
              >
                Cancel
              </button>
              <button
                className="btn-danger text-xs"
                onClick={() => {
                  setAllowConcurrent(true);
                  setShowConcurrentWarning(false);
                  markDirty();
                }}
              >
                I understand — enable
              </button>
            </div>
          </div>
        </div>
      )}

      {/* Cancel confirmation — shown only when there are unsaved changes */}
      {showCancel && (
        <div
          className="fixed inset-0 bg-black/60 flex items-center justify-center z-50"
          onClick={() => setShowCancel(false)}
        >
          <div className="panel p-5 w-[420px]" onClick={(e) => e.stopPropagation()}>
            <h2 className="font-semibold mb-2">Unsaved changes</h2>
            <p className="text-sm text-slate-400 mb-4">
              This strategy has unsaved changes. Discarding will return to the list without saving or
              deploying.
            </p>
            <div className="flex justify-end gap-2">
              <button className="btn-ghost text-xs" onClick={() => setShowCancel(false)}>
                Keep editing
              </button>
              <button className="btn-danger text-xs" onClick={discardChanges}>
                Discard changes
              </button>
            </div>
          </div>
        </div>
      )}
    </div>
  );
}

// --- sub-components ---------------------------------------------------------

// Live preview of what this schedule runs: the scheduler's job command (stage 1)
// and the strategy launch it triggers (stage 2). Mirrors StrategyScheduler.run_schedule
// (see lib/cron.ts): the args are not part of the command — the runner reads them
// from S3 at fire time and appends them to the fixed main.py entry point.
function ScheduleCronPreview({ schedule, strategyId, paths }: {
  schedule: LocalSchedule;
  strategyId: string | null;
  paths: { runner_python?: string | null; runner_script?: string | null; strategies_dir?: string | null } | null;
}) {
  const preview = buildCronPreview({
    strategyId,
    scheduleId: schedule.serverId,
    cronExpression: schedule.cron_expression,
    timezone: schedule.timezone,
    command: schedule.command,
    paths: paths ?? undefined,
  });
  // Upcoming runs (like EventBridge's next occurrences): the server resolves
  // the expression with croniter, in the schedule's timezone. Debounced so
  // typing does not spam the API.
  const [runs, setRuns] = useState<string[] | null>(null);
  const [cronError, setCronError] = useState<string | null>(null);
  useEffect(() => {
    const cron = schedule.cron_expression.trim();
    const tz = schedule.timezone.trim();
    if (!cron) {
      setRuns(null);
      setCronError(null);
      return;
    }
    let alive = true;
    const timer = setTimeout(() => {
      systemApi
        .cronPreview(cron, tz, 5)
        .then((res) => {
          if (!alive) return;
          setRuns(res.runs);
          setCronError(null);
        })
        .catch((e) => {
          if (!alive) return;
          setRuns(null);
          setCronError((e as Error).message ?? "invalid cron expression");
        });
    }, 350);
    return () => {
      alive = false;
      clearTimeout(timer);
    };
  }, [schedule.cron_expression, schedule.timezone]);

  return (
    <div className="md:col-span-2 rounded border border-border bg-black/30 px-2.5 py-2">
      <div className="text-[10px] uppercase tracking-wider text-slate-500">
        Scheduled run — {schedule.cron_expression.trim() || DEFAULT_CRON} ({schedule.timezone.trim() || DEFAULT_TZ})
      </div>
      <code className="block mt-1 text-[11px] mono leading-relaxed text-slate-300 break-all whitespace-pre-wrap">
        {preview.line}
      </code>
      <div className="mt-1 text-[11px] text-slate-500">
        ↳ runner then launches (strategy's own venv){" "}
        <span className="mono text-slate-400">{preview.runs}</span>
      </div>
      {cronError && (
        <div className="mt-1 text-[11px] text-red-400">Invalid cron expression: {cronError}</div>
      )}
      {runs && runs.length > 0 && (
        <div className="mt-1.5 text-[11px] text-slate-500">
          <span className="uppercase tracking-wider text-[10px] text-slate-600">Next runs</span>
          <ul className="mt-0.5 space-y-0.5">
            {runs.map((r) => (
              <li key={r} className="mono text-slate-400">
                {new Date(r).toLocaleString(undefined, {
                  weekday: "short",
                  day: "2-digit",
                  month: "short",
                  hour: "2-digit",
                  minute: "2-digit",
                  hour12: true, // AM/PM — matches how schedules are read aloud
                })}
              </li>
            ))}
          </ul>
        </div>
      )}
    </div>
  );
}

function StatusBadge({ saveState, dirty }: { saveState: string; dirty: boolean }) {
  if (saveState === "error") return <span className="badge badge-err">Save failed</span>;
  if (saveState === "saving") return <span className="badge badge-warn">Saving…</span>;
  if (saveState === "saved" && !dirty) return <span className="badge badge-ok">Saved</span>;
  if (dirty) return <span className="text-xs text-amber-400">unsaved</span>;
  return <span className="text-xs text-slate-500">—</span>;
}

function DeploymentBadge({
  deployment,
  deployMsg,
}: {
  deployment: DeploymentStatus;
  deployMsg: string | null;
}) {
  const tone =
    deployment.status === "deployed" ? "ok" : deployment.status === "failed" ? "err" : "idle";
  return (
    <span className={`badge badge-${tone}`} title={deployMsg ?? "deployment status"}>
      {deployment.status}
    </span>
  );
}
