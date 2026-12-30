import { useEffect, useRef, useState } from "react";
import { strategiesApi, ticksApi, ticksStreamUrl } from "../api/client";
import { fmtIst } from "../lib/time";
import type { TickEvent } from "../types/strategy";

/**
 * Positions — OPEN (marked to the WebSocket tick stream) and CLOSED (the
 * realized round-trips from each strategy's DFA trade ledger).
 *
 * The Funds tab is the DFA's per-strategy ledger; this panel is the
 * cross-strategy view. Open rows come from `/strategies/positions` (live from
 * the DFA passbook, paper from that strategy's own paper book); closed rows
 * come from `/strategies/closed-trades` (the passbook's EXIT records).
 *
 * Every external value is treated as untrusted: the API can return `[]`, a
 * 403 (operator token has no paper account), or a row missing a field. None of
 * those may crash the panel.
 */

// MCX contract multipliers (units per lot) — mirrors the backend map
// (quant_client.instruments). Gold is quoted per 10 g: GOLD (1 kg) = 100,
// GOLDM (100 g) = 10. Silver per kg: SILVER (30 kg) = 30, SILVERM (5 kg) = 5.
const MULTIPLIERS: Record<string, number> = {
  NATURALGAS: 1250, NATGASMINI: 250, CRUDEOIL: 100, CRUDEOILM: 10,
  GOLD: 100, GOLDM: 10, SILVER: 30, SILVERM: 5, SILVERMIC: 1,
  COPPER: 2500, ZINC: 5000, ALUMINIUM: 5000, LEAD: 5000, NICKEL: 1500,
};

function multiplierOf(symbol: unknown): number {
  if (typeof symbol !== "string" || !symbol) return 1;
  if (!symbol.toUpperCase().startsWith("MCX:")) return 1;
  // NB: JS split's limit is the max ELEMENTS (not splits), so `split(":", 1)`
  // returns ["MCX"] and [1] is undefined. Use 2 to keep the body.
  const body = symbol.split(":", 2)[1].toUpperCase();
  for (const key of Object.keys(MULTIPLIERS).sort((a, b) => b.length - a.length)) {
    if (body.startsWith(key)) return MULTIPLIERS[key];
  }
  return 1;
}

type Mode = "all" | "live" | "paper";
type View = "open" | "closed";

interface Row {
  key: string;
  source: "live" | "paper";
  strategy: string;
  symbol: string;
  qty: number;
  avg_price: number;
}

interface ClosedRow {
  key: string;
  source: "live" | "paper";
  strategy: string;
  ts: string;
  symbol: string;
  qty: number;
  entry: number | null;
  exit: number;
  realized: number | null;
}

function num(v: unknown): number {
  const n = typeof v === "number" ? v : Number(v);
  return Number.isFinite(n) ? n : 0;
}

function str(v: unknown, fallback = ""): string {
  return typeof v === "string" ? v : fallback;
}

/** The tick feed's `instrument.symbol` has no exchange prefix
 *  ("NATURALGAS26DECFUT"); the position's symbol does ("MCX:NATURALGAS26DECFUT").
 *  Match on the body so the LTP lookup hits. */
function tickKey(symbol: string): string {
  const i = symbol.indexOf(":");
  return i >= 0 ? symbol.slice(i + 1) : symbol;
}

function money(v: number): string {
  return `${v >= 0 ? "+" : ""}₹${v.toLocaleString("en-IN", { maximumFractionDigits: 0 })}`;
}

export function PositionsPanel() {
  const [view, setView] = useState<View>("open");
  const [mode, setMode] = useState<Mode>("all");
  const [liveRows, setLiveRows] = useState<Row[]>([]);
  const [paperRows, setPaperRows] = useState<Row[]>([]);
  const [closed, setClosed] = useState<ClosedRow[]>([]);
  const [ltp, setLtp] = useState<Record<string, number>>({});
  const [err, setErr] = useState<string | null>(null);
  const [live, setLive] = useState(false);
  const wsRef = useRef<WebSocket | null>(null);
  const ltpRef = useRef<Record<string, number>>({});

  // 1) load the open positions, then subscribe the union of their symbols
  useEffect(() => {
    let cancelled = false;
    (async () => {
      try {
        // ONE source: /strategies/positions returns every strategy's open
        // positions — live from the DFA passbook, paper from that strategy's
        // own paper book — each row carrying its strategy name.
        const res = await strategiesApi.positions()
          .catch(() => ({ positions: [] }));
        if (cancelled) return;

        const list: any[] = Array.isArray((res as any)?.positions)
          ? (res as any).positions : [];
        const rows: Row[] = list
          .filter((p: any) => p && typeof p.symbol === "string" && p.symbol)
          .map((p: any) => ({
            key: `${str(p.strategy_id)}:${p.symbol}`,
            source: p.broker === "paper" ? ("paper" as const) : ("live" as const),
            strategy: str(p.strategy_name, "—"),
            symbol: p.symbol,
            qty: num(p.qty),
            avg_price: num(p.avg_price),
          }))
          .filter((r) => r.qty !== 0);

        const lr = rows.filter((r) => r.source === "live");
        const pr = rows.filter((r) => r.source === "paper");
        setLiveRows(lr);
        setPaperRows(pr);
        const symbols = Array.from(new Set([...lr, ...pr].map((r) => r.symbol)));
        if (symbols.length) {
          await ticksApi.subscribe("fyers", symbols).catch(() => undefined);
          // Authoritative LTP on load (the GET quotes route, 50 per call) —
          // works even after a backend restart, when the tick snapshot is
          // empty. The live ticks override it as they arrive.
          const q = await ticksApi.quotes(symbols).catch(() => ({ quotes: {} }));
          if (!cancelled && q?.quotes) {
            let changed = false;
            for (const [sym, ltp] of Object.entries(q.quotes)) {
              if (ltp != null) {
                ltpRef.current[tickKey(sym)] = ltp;
                changed = true;
              }
            }
            if (changed) setLtp({ ...ltpRef.current });
          }
        }
      } catch (e: any) {
        if (!cancelled) setErr(e?.message ?? "failed to load positions");
      }
    })();
    return () => { cancelled = true; };
  }, []);

  // 2) the realized trades, loaded when the Closed tab is opened
  useEffect(() => {
    if (view !== "closed") return;
    let cancelled = false;
    (async () => {
      try {
        const res = await strategiesApi.closedTrades();
        if (cancelled) return;
        setClosed((res.trades ?? []).map((t) => ({
          key: `${t.strategy_id}:${t.ts}:${t.symbol}`,
          source: t.broker === "paper" ? ("paper" as const) : ("live" as const),
          strategy: t.strategy_name || "—",
          ts: t.ts,
          symbol: t.symbol,
          qty: num(t.qty),
          entry: t.avg_price == null ? null : num(t.avg_price),
          exit: num(t.price),
          realized: t.realized == null ? null : num(t.realized),
        })));
        setErr(null);
      } catch (e: any) {
        if (!cancelled) setErr(e?.message ?? "failed to load closed trades");
      }
    })();
    return () => { cancelled = true; };
  }, [view]);

  // 3) consume the live tick stream; throttle re-renders to 250 ms
  useEffect(() => {
    const ws = new WebSocket(ticksStreamUrl("fyers"));
    wsRef.current = ws;
    let timer: number | null = null;
    const flush = () => { setLtp({ ...ltpRef.current }); timer = null; };
    ws.onopen = () => setLive(true);
    ws.onclose = () => setLive(false);
    ws.onerror = () => setLive(false);
    ws.onmessage = (ev) => {
      try {
        const data = JSON.parse(ev.data);
        if (data.type !== "tick") return;
        const tick = data as TickEvent;
        const sym = tick.instrument?.symbol;
        if (typeof sym === "string" && sym && tick.ltp != null) {
          ltpRef.current[tickKey(sym)] = tick.ltp;
          if (timer == null) timer = window.setTimeout(flush, 250);
        }
      } catch { /* ignore malformed frames */ }
    };
    return () => {
      if (timer != null) window.clearTimeout(timer);
      ws.close();
      wsRef.current = null;
    };
  }, []);

  // 4) release the claims on unmount
  useEffect(() => {
    return () => {
      const symbols = Array.from(new Set([...liveRows, ...paperRows].map((r) => r.symbol)));
      if (symbols.length) ticksApi.unsubscribe("fyers", symbols).catch(() => undefined);
    };
  }, [liveRows, paperRows]);

  const all = [...liveRows, ...paperRows];
  const shown = mode === "all" ? all : all.filter((r) => r.source === mode);

  const rows = shown.map((r) => {
    const last = ltp[tickKey(r.symbol)];
    const mult = multiplierOf(r.symbol);
    const pts = last != null ? (last - r.avg_price) * Math.sign(r.qty) : null;
    const pnl = pts != null ? pts * Math.abs(r.qty) * mult : null;
    const pct = last != null && r.avg_price !== 0
      ? (last / r.avg_price - 1) * 100 * Math.sign(r.qty) : null;
    return { ...r, last, pts, pnl, pct };
  });
  const totalPnl = rows.reduce((s, r) => s + (r.pnl ?? 0), 0);

  const closedShown = mode === "all" ? closed : closed.filter((r) => r.source === mode);
  const totalRealized = closedShown.reduce((s, r) => s + (r.realized ?? 0), 0);

  const viewTab = (v: View, label: string) => (
    <button
      className={`px-2 py-0.5 rounded text-xs ${view === v ? "bg-white/15 text-white" : "text-slate-400 hover:text-white"}`}
      onClick={() => setView(v)}
    >
      {label}
    </button>
  );

  const tab = (m: Mode, label: string) => (
    <button
      className={`px-2 py-0.5 rounded text-xs ${mode === m ? "bg-white/15 text-white" : "text-slate-400 hover:text-white"}`}
      onClick={() => setMode(m)}
    >
      {label}
    </button>
  );

  return (
    <div className="panel p-4">
      <div className="flex items-center justify-between mb-2">
        <div className="flex items-center gap-3">
          <div className="text-sm font-medium">Positions</div>
          <div className="flex items-center gap-1">
            {viewTab("open", "Open")}
            {viewTab("closed", "Closed")}
          </div>
          <div className="flex items-center gap-1 border-l border-border/50 pl-2">
            {tab("all", "All")}
            {tab("live", "Live")}
            {tab("paper", "Paper")}
          </div>
        </div>
        <div className="flex items-center gap-2 text-xs">
          <span className={`badge ${live ? "badge-ok" : "badge-warn"}`}>
            {live ? "live" : "connecting"}
          </span>
          {view === "open" && rows.length > 0 && (
            <span className={`mono ${totalPnl < 0 ? "text-red-400" : "text-green-400"}`}>
              {rows.length} pos · unrealized {money(totalPnl)}
            </span>
          )}
          {view === "closed" && closedShown.length > 0 && (
            <span className={`mono ${totalRealized < 0 ? "text-red-400" : "text-green-400"}`}>
              {closedShown.length} trade{closedShown.length === 1 ? "" : "s"} · realized {money(totalRealized)}
            </span>
          )}
        </div>
      </div>

      {err && <div className="badge badge-err mb-2">{err}</div>}

      {view === "open" ? (
        rows.length === 0 ? (
          <div className="text-sm text-slate-500">
            No open {mode === "all" ? "" : mode} positions
          </div>
        ) : (
          <table className="w-full text-sm">
            <thead>
              <tr className="text-left text-xs text-slate-400 border-b border-border/50">
                <th className="py-1">Source</th>
                <th className="py-1">Strategy</th>
                <th className="py-1">Symbol</th>
                <th className="py-1 text-right">Qty</th>
                <th className="py-1 text-right">Avg</th>
                <th className="py-1 text-right">LTP</th>
                <th className="py-1 text-right">Pts</th>
                <th className="py-1 text-right">Unrealized</th>
              </tr>
            </thead>
            <tbody>
              {rows.map((r) => (
                <tr key={r.key} className="border-b border-border/30">
                  <td className="py-1">
                    <span className={`badge ${r.source === "live" ? "badge-ok" : "badge-idle"}`}>
                      {r.source}
                    </span>
                  </td>
                  <td className="py-1 text-slate-400">{r.strategy}</td>
                  <td className="py-1 mono">{r.symbol}</td>
                  <td className="py-1 text-right mono">{r.qty}</td>
                  <td className="py-1 text-right mono">{r.avg_price.toFixed(2)}</td>
                  <td className="py-1 text-right mono">{r.last != null ? r.last.toFixed(2) : "—"}</td>
                  <td className={`py-1 text-right mono ${r.pts != null && r.pts < 0 ? "text-red-400" : "text-green-400"}`}>
                    {r.pts != null ? r.pts.toFixed(2) : "—"}
                  </td>
                  <td className={`py-1 text-right mono ${r.pnl != null && r.pnl < 0 ? "text-red-400" : "text-green-400"}`}>
                    {r.pnl != null
                      ? `${money(r.pnl)} (${(r.pct ?? 0).toFixed(2)}%)`
                      : "—"}
                  </td>
                </tr>
              ))}
            </tbody>
            <tfoot>
              <tr className="border-t border-border/50 text-xs">
                <td className="py-1 text-slate-400" colSpan={7}>
                  Total ({rows.length} position{rows.length === 1 ? "" : "s"})
                </td>
                <td className={`py-1 text-right mono ${totalPnl < 0 ? "text-red-400" : "text-green-400"}`}>
                  {money(totalPnl)}
                </td>
              </tr>
            </tfoot>
          </table>
        )
      ) : (
        closedShown.length === 0 ? (
          <div className="text-sm text-slate-500">
            No closed {mode === "all" ? "" : mode} trades today
          </div>
        ) : (
          <table className="w-full text-sm">
            <thead>
              <tr className="text-left text-xs text-slate-400 border-b border-border/50">
                <th className="py-1">Closed</th>
                <th className="py-1">Source</th>
                <th className="py-1">Strategy</th>
                <th className="py-1">Symbol</th>
                <th className="py-1 text-right">Qty</th>
                <th className="py-1 text-right">Entry</th>
                <th className="py-1 text-right">Exit</th>
                <th className="py-1 text-right">Realized</th>
              </tr>
            </thead>
            <tbody>
              {closedShown.map((r) => (
                <tr key={r.key} className="border-b border-border/30">
                  <td className="py-1 mono text-xs text-slate-400">{fmtIst(r.ts)}</td>
                  <td className="py-1">
                    <span className={`badge ${r.source === "live" ? "badge-ok" : "badge-idle"}`}>
                      {r.source}
                    </span>
                  </td>
                  <td className="py-1 text-slate-400">{r.strategy}</td>
                  <td className="py-1 mono">{r.symbol}</td>
                  <td className="py-1 text-right mono">{r.qty}</td>
                  <td className="py-1 text-right mono">{r.entry != null ? r.entry.toFixed(2) : "—"}</td>
                  <td className="py-1 text-right mono">{r.exit.toFixed(2)}</td>
                  <td className={`py-1 text-right mono ${r.realized != null && r.realized < 0 ? "text-red-400" : "text-green-400"}`}>
                    {r.realized != null ? money(r.realized) : "—"}
                  </td>
                </tr>
              ))}
            </tbody>
            <tfoot>
              <tr className="border-t border-border/50 text-xs">
                <td className="py-1 text-slate-400" colSpan={7}>
                  Total ({closedShown.length} trade{closedShown.length === 1 ? "" : "s"})
                </td>
                <td className={`py-1 text-right mono ${totalRealized < 0 ? "text-red-400" : "text-green-400"}`}>
                  {money(totalRealized)}
                </td>
              </tr>
            </tfoot>
          </table>
        )
      )}
      <div className="text-xs text-slate-500 mt-2">
        {view === "open"
          ? "Marked to the live tick feed. The Funds tab stays the realized ledger."
          : "Today's realized round-trips from each strategy's DFA trade ledger (gross of charges; the Funds tab folds them daily)."}
      </div>
    </div>
  );
}
