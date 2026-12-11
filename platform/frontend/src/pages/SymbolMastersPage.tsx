/**
 * Symbol Masters — the brokers' daily instrument files, straight from S3.
 *
 * Each broker's master is downloaded by the platform once a day (08:30 IST)
 * and stored in the bucket; strategies translate platform symbols to broker
 * ids from it. This page is the window onto those files: what's stored, when,
 * how big — with a download and (for the operator) a manual re-run of the job.
 */
import { useEffect, useState } from "react";
import { getSession, systemApi } from "../api/client";

interface MasterInfo {
  broker: string;
  key: string | null;
  date: string | null;
  size_bytes: number | null;
  updated_at: string | null;
}

function fmtSize(bytes: number | null): string {
  if (bytes == null) return "—";
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(0)} KB`;
  return `${(bytes / (1024 * 1024)).toFixed(1)} MB`;
}

function fmtResult(r: { broker: string; status: string; rows?: number;
                        error?: string }): string {
  if (r.status === "updated" || r.status === "built") {
    return `${r.broker}: ${r.status} (${r.rows?.toLocaleString()} rows)`;
  }
  return `${r.broker}: kept previous — ${r.error ?? "failed"}`;
}

function fmtWhen(iso: string | null): string {
  if (!iso) return "—";
  const d = new Date(iso);
  return isNaN(d.getTime()) ? iso : d.toLocaleString();
}

export function SymbolMastersPage() {
  const [brokers, setBrokers] = useState<MasterInfo[]>([]);
  const [skill, setSkill] = useState<{ name: string; version: string | null;
    size_bytes: number | null; updated_at: string | null } | null>(null);
  const [err, setErr] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [msg, setMsg] = useState<string | null>(null);
  const isOperator = getSession()?.operator === true;

  const load = async () => {
    try {
      const [masters, sk] = await Promise.all([
        systemApi.symbolMasters(), systemApi.skillArtifact()]);
      setBrokers(masters.brokers);
      setSkill(sk);
      setErr(null);
    } catch (e: any) {
      setErr(e?.message ?? "failed to load");
    }
  };
  useEffect(() => { void load(); }, []);

  const download = async (broker: string) => {
    setBusy(true);
    try {
      const res = await systemApi.downloadSymbolMaster(broker);
      const blob = await res.blob();
      const url = URL.createObjectURL(blob);
      const a = document.createElement("a");
      a.href = url;
      a.download = `symbol-master-${broker}.csv.gz`;
      a.click();
      URL.revokeObjectURL(url);
      setMsg(null);
    } catch (e: any) {
      setErr(e?.message ?? "download failed");
    } finally {
      setBusy(false);
    }
  };

  const downloadSkill = async () => {
    setBusy(true);
    try {
      const res = await systemApi.downloadSkillArtifact();
      const blob = await res.blob();
      const url = URL.createObjectURL(blob);
      const a = document.createElement("a");
      a.href = url;
      a.download = "quant-client-SKILL.md";
      a.click();
      URL.revokeObjectURL(url);
    } catch (e: any) {
      setErr(e?.message ?? "download failed");
    } finally {
      setBusy(false);
    }
  };

  const refreshNow = async () => {
    setBusy(true);
    setMsg("Downloading from the brokers…");
    try {
      const parts: string[] = [];
      for (const m of brokers) {
        const r = await systemApi.refreshSymbolMaster(m.broker);
        parts.push(fmtResult(r));
      }
      setMsg(parts.join(" · "));
      await load();
    } catch (e: any) {
      setMsg(null);
      setErr(e?.message ?? "refresh failed");
    } finally {
      setBusy(false);
    }
  };

  const refreshOne = async (broker: string) => {
    setBusy(true);
    setMsg(`Re-downloading ${broker}'s master…`);
    try {
      const r = await systemApi.refreshSymbolMaster(broker);
      setMsg(fmtResult(r));
      await load();
    } catch (e: any) {
      setMsg(null);
      setErr(e?.message ?? "refresh failed");
    } finally {
      setBusy(false);
    }
  };

  return (
    <div className="space-y-4">
      <div className="flex justify-between items-center">
        <h1 className="text-xl font-semibold">Artifacts</h1>
        <div className="flex gap-2">
          {isOperator && (
            <button className="btn-ghost" disabled={busy} onClick={refreshNow}>
              Download now
            </button>
          )}
          <button className="btn-ghost" onClick={load}>Refresh</button>
        </div>
      </div>

      <p className="text-xs text-slate-500">
        The consolidated quant symbol master — every instrument with its
        Fyers symbol (platform notation) mapped to the Dhan equivalent.
        Built daily at 08:30 IST from the brokers' public masters and stored
        in S3 as <span className="mono">.csv.gz</span>; strategies translate
        symbols from the newest file. If a build fails, the previous day's
        file keeps serving.
      </p>

      {err && <div className="badge badge-err">{err}</div>}
      {msg && <div className="text-xs text-slate-400">{msg}</div>}

      <div className="panel overflow-hidden">
        <table className="w-full text-sm">
          <thead className="text-slate-400 text-xs border-b border-border">
            <tr>
              <th className="text-left p-2">Broker</th>
              <th className="text-left p-2">Date</th>
              <th className="text-left p-2">Updated</th>
              <th className="text-left p-2">Size</th>
              <th className="text-left p-2">S3 key</th>
              <th className="text-right p-2">Action</th>
            </tr>
          </thead>
          <tbody>
            {brokers.map((m) => (
              <tr key={m.broker} className="border-b border-border/50 hover:bg-white/5">
                <td className="p-2">{m.broker}</td>
                <td className="p-2 mono">{m.date ?? "—"}</td>
                <td className="p-2 mono text-xs">{fmtWhen(m.updated_at)}</td>
                <td className="p-2 mono">{fmtSize(m.size_bytes)}</td>
                <td className="p-2 mono text-xs text-slate-500">{m.key ?? "—"}</td>
                <td className="p-2 text-right whitespace-nowrap">
                  <button
                    className="btn-ghost text-xs"
                    disabled={busy}
                    title="Re-download from the broker and recreate the file in S3"
                    onClick={() => refreshOne(m.broker)}
                  >
                    ↻ Refresh
                  </button>{" "}
                  <button
                    className="btn-ghost text-xs"
                    disabled={busy || !m.key}
                    onClick={() => download(m.broker)}
                  >
                    Download
                  </button>
                </td>
              </tr>
            ))}
            {brokers.length === 0 && (
              <tr><td colSpan={5} className="p-4 text-center text-slate-500">
                No symbol masters stored yet
              </td></tr>
            )}
          </tbody>
        </table>
      </div>

      {/* The quant-client skill: how to write a strategy against the lib. */}
      <div className="panel p-4 space-y-2">
        <div className="flex items-center justify-between">
          <div>
            <div className="text-sm font-medium">Quant Client Skill</div>
            <div className="text-xs text-slate-500">
              How to write a strategy with <span className="mono">quant_client</span>
              {" "}— tick feed, broker session (enter / exit / margin), symbols,
              errors, examples.
            </div>
          </div>
          <button className="btn-ghost text-xs" disabled={busy || !skill?.size_bytes}
                  onClick={downloadSkill}>
            Download SKILL.md
          </button>
        </div>
        <div className="text-xs text-slate-500">
          version <span className="mono">{skill?.version ?? "—"}</span>
          {" · "}{fmtSize(skill?.size_bytes ?? null)}
          {" · updated "}{fmtWhen(skill?.updated_at ?? null)}
        </div>
      </div>
    </div>
  );
}
