/**
 * Paper account — the paper broker's books for the signed-in user.
 *
 * Reached by clicking the Paper card on the Brokers page (like the Fyers
 * tick page). Shows the account's cash, open positions and the tradebook;
 * every trade carries the strategy tag that placed it.
 */
import { useEffect, useState } from "react";
import { paperApi } from "../api/client";
import { useApp } from "../store";

interface PaperAccount {
  user_id: string;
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

export function PaperAccountPage() {
  const navigate = useApp((s) => s.navigate);
  const [account, setAccount] = useState<PaperAccount | null>(null);
  const [err, setErr] = useState<string | null>(null);

  const load = async () => {
    try {
      setAccount(await paperApi.account());
      setErr(null);
    } catch (e: any) {
      setErr(e?.message ?? "failed to load the paper account");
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
        The paper broker&apos;s books: simulated fills at the platform&apos;s
        live LTP, charges per fill, and every trade tagged with the strategy
        that placed it. No capital at risk.
      </p>

      {err && <div className="badge badge-err">{err}</div>}

      {account && (
        <>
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
                  <th className="text-left p-2">Strategy</th>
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
                    <td className="p-2 mono text-xs">
                      {t.ts.replace("T", " ").slice(0, 19)}
                    </td>
                    <td className="p-2 mono text-xs text-slate-400">
                      {t.tag.split("-").slice(0, 2).join("-") || "—"}
                    </td>
                    <td className="p-2 mono text-xs">{t.symbol}</td>
                    <td className={`p-2 text-xs ${t.side === "BUY"
                      ? "text-emerald-400" : "text-red-400"}`}>{t.side}</td>
                    <td className="p-2 mono">{t.quantity}</td>
                    <td className="p-2 mono">{t.price}</td>
                    <td className="p-2 mono text-xs">₹{t.charges}</td>
                  </tr>
                ))}
                {account.trades.length === 0 && (
                  <tr><td colSpan={7} className="p-4 text-center text-slate-500">
                    No trades yet
                  </td></tr>
                )}
              </tbody>
            </table>
          </div>
        </>
      )}
    </div>
  );
}
