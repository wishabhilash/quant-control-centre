/**
 * Paper account — the paper broker's books, ONE PER STRATEGY.
 *
 * The paper broker exists to evaluate a strategy, so two paper strategies
 * never share a book: each has its own cash, positions and tradebook. This
 * page lists them all, so you can see exactly what each strategy did.
 */
import { useEffect, useState } from "react";
import { paperApi } from "../api/client";
import { useApp } from "../store";
import { fmtIst } from "../lib/time";

interface PaperBook {
  strategy_id: string;
  strategy_name: string;
  cash: number;
  capital: number;
  positions: Record<string, { qty: number; avg_price: number }>;
  trades: Array<{
    tradeId: string;
    tag: string;
    symbol: string;
    side: string;
    quantity: number;
    price: number;
    charges: number;
    ts: string;
  }>;
}

interface PaperAccounts {
  user_id: string;
  capital: number;
  accounts: PaperBook[];
}

export function PaperAccountPage() {
  const navigate = useApp((s) => s.navigate);
  const [data, setData] = useState<PaperAccounts | null>(null);
  const [err, setErr] = useState<string | null>(null);

  const load = async () => {
    try {
      setData(await paperApi.account());
      setErr(null);
    } catch (e: any) {
      setErr(e?.message ?? "failed to load the paper accounts");
    }
  };
  useEffect(() => { void load(); }, []);

  return (
    <div className="space-y-4">
      <div className="flex items-center gap-3">
        <button className="btn-ghost text-xs" onClick={() => navigate({ name: "brokers" })}>
          ← Brokers
        </button>
        <h1 className="text-xl font-semibold">Paper Account</h1>
        <button className="btn-ghost text-xs ml-auto" onClick={load}>Refresh</button>
      </div>
      <p className="text-xs text-slate-500">
        The paper broker&apos;s books — one per strategy. Simulated fills at the
        platform&apos;s live LTP, charges per fill, no capital at risk. Two paper
        strategies never net against each other.
      </p>

      {err && <div className="badge badge-err">{err}</div>}

      {data && data.accounts.length === 0 && (
        <div className="text-xs text-slate-500">
          No paper strategies yet — set a strategy&apos;s order broker to
          <span className="mono"> paper</span> in its Configuration tab.
        </div>
      )}

      {data?.accounts.map((account) => (
        <div key={account.strategy_id} className="space-y-3">
          <div className="flex items-baseline gap-2">
            <h2 className="text-sm font-medium">{account.strategy_name}</h2>
            <span className="mono text-[11px] text-slate-500">
              {account.strategy_id}
            </span>
          </div>

          <div className="grid grid-cols-2 md:grid-cols-3 gap-3">
            <div className="border border-border rounded p-3">
              <div className="text-[11px] text-slate-500">Cash</div>
              <div className="mono text-sm mt-1">₹{account.cash.toLocaleString()}</div>
            </div>
            <div className="border border-border rounded p-3">
              <div className="text-[11px] text-slate-500">Starting capital</div>
              <div className="mono text-sm mt-1">₹{account.capital.toLocaleString()}</div>
            </div>
            <div className="border border-border rounded p-3">
              <div className="text-[11px] text-slate-500">Open positions</div>
              <div className="mono text-sm mt-1">
                {Object.keys(account.positions).length}
              </div>
            </div>
          </div>

          <div className="panel overflow-hidden">
            <div className="text-xs text-slate-400 px-3 pt-2">Positions</div>
            <table className="w-full text-sm">
              <thead className="text-slate-400 text-xs border-b border-border">
                <tr>
                  <th className="text-left p-2">Symbol</th>
                  <th className="text-left p-2">Qty</th>
                  <th className="text-left p-2">Avg price</th>
                </tr>
              </thead>
              <tbody>
                {Object.entries(account.positions).map(([symbol, p]) => (
                  <tr key={symbol} className="border-b border-border/50">
                    <td className="p-2 mono text-xs">{symbol}</td>
                    <td className="p-2 mono">{p.qty}</td>
                    <td className="p-2 mono">{p.avg_price}</td>
                  </tr>
                ))}
                {Object.keys(account.positions).length === 0 && (
                  <tr><td colSpan={3} className="p-4 text-center text-slate-500">
                    No open positions
                  </td></tr>
                )}
              </tbody>
            </table>
          </div>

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
                {account.trades.map((t) => (
                  <tr key={t.tradeId} className="border-b border-border/50">
                    <td className="p-2 mono text-xs">{fmtIst(t.ts)}</td>
                    <td className="p-2 mono text-xs">{t.symbol}</td>
                    <td className={`p-2 text-xs ${t.side === "BUY"
                      ? "text-emerald-400" : "text-red-400"}`}>{t.side}</td>
                    <td className="p-2 mono">{t.quantity}</td>
                    <td className="p-2 mono">{t.price}</td>
                    <td className="p-2 mono text-xs">₹{t.charges}</td>
                  </tr>
                ))}
                {account.trades.length === 0 && (
                  <tr><td colSpan={6} className="p-4 text-center text-slate-500">
                    No trades yet
                  </td></tr>
                )}
              </tbody>
            </table>
          </div>
        </div>
      ))}
    </div>
  );
}
