/**
 * Equity + drawdown chart — a dependency-free SVG.
 *
 * Equity is the passbook's balance over time (one point per fill + the daily
 * reconcile); drawdown is (peak − balance) / peak at each point. Both are
 * normalized to the plot height, with the drawdown drawn as an amber band
 * from the top.
 */
import { fmtIst } from "../lib/time";

export interface EquityPoint {
  ts: string;
  balance: number;
  reserved: number;
  available: number;
}

export function EquityChart({ points, capital }: {
  points: EquityPoint[];
  capital: number | null;
}) {
  if (!points || points.length < 2) {
    return (
      <div className="text-xs text-slate-500 border border-border rounded p-4">
        Not enough history yet — the chart appears after the first trades.
      </div>
    );
  }

  const W = 720;
  const H = 180;
  const PAD = 8;

  const balances = points.map((p) => p.balance);
  const min = Math.min(...balances, capital ?? Infinity);
  const max = Math.max(...balances, capital ?? -Infinity);
  const span = max - min || 1;

  // drawdown % per point
  let peak = -Infinity;
  const dd = points.map((p) => {
    peak = Math.max(peak, p.balance);
    return peak > 0 ? ((peak - p.balance) / peak) * 100 : 0;
  });
  const maxDd = Math.max(...dd, 0.01);

  const x = (i: number) => PAD + (i / (points.length - 1)) * (W - 2 * PAD);
  const yEq = (v: number) => H - PAD - ((v - min) / span) * (H - 2 * PAD);
  const yDd = (v: number) => PAD + (v / maxDd) * (H - 2 * PAD) * 0.45;

  const eqLine = points.map((p, i) => `${x(i)},${yEq(p.balance)}`).join(" ");
  const ddLine = dd.map((v, i) => `${x(i)},${yDd(v)}`).join(" ");
  const ddArea = `${PAD},${PAD} ${ddLine} ${W - PAD},${PAD}`;

  const last = points[points.length - 1];
  const pnl = capital != null ? last.balance - capital : null;
  const pnlPct = capital ? (pnl! / capital) * 100 : null;

  return (
    <div className="border border-border rounded p-3 space-y-2">
      <div className="flex items-center justify-between text-xs">
        <div className="text-slate-400">
          Equity{" "}
          <span className="mono text-slate-200">
            ₹{last.balance.toLocaleString()}
          </span>
          {pnl != null && (
            <span className={pnl >= 0 ? "text-emerald-400" : "text-red-400"}>
              {" "}({pnl >= 0 ? "+" : ""}₹{pnl.toLocaleString()}
              {pnlPct != null ? `, ${pnl >= 0 ? "+" : ""}${pnlPct.toFixed(2)}%` : ""})
            </span>
          )}
        </div>
        <div className="text-slate-500">
          max drawdown <span className="mono text-amber-400">{maxDd.toFixed(2)}%</span>
        </div>
      </div>
      <svg viewBox={`0 0 ${W} ${H}`} className="w-full h-44">
        <polygon points={ddArea} fill="rgba(251,191,36,0.10)" />
        <polyline points={ddLine} fill="none" stroke="#fbbf24"
                  strokeWidth="1" strokeOpacity="0.7" />
        <polyline points={eqLine} fill="none" stroke="#34d399"
                  strokeWidth="1.5" />
        {capital != null && (
          <line x1={PAD} x2={W - PAD} y1={yEq(capital)} y2={yEq(capital)}
                stroke="#64748b" strokeDasharray="4 4" strokeWidth="1" />
        )}
      </svg>
      <div className="flex justify-between text-[10px] text-slate-500">
        <span>{fmtIst(points[0].ts).slice(0, 16)}</span>
        <span className="text-amber-400/70">drawdown %</span>
        <span>{fmtIst(last.ts).slice(0, 16)}</span>
      </div>
    </div>
  );
}
