/**
 * IST formatting for platform timestamps.
 *
 * The platform stores UTC ISO strings; the dashboard shows IST (Asia/Kolkata,
 * UTC+5:30, no DST). One helper so every surface renders the same way.
 */

const IST_OFFSET_MS = 5.5 * 3600 * 1000;

function pad(n: number): string {
  return String(n).padStart(2, "0");
}

/** "2026-12-15T14:18:22Z" → "2026-12-15T19:48:22+05:30" (ISO, IST offset). */
export function fmtIstIso(iso: string | null | undefined): string {
  if (!iso) return "—";
  const d = new Date(iso);
  if (isNaN(d.getTime())) return iso;
  const t = new Date(d.getTime() + IST_OFFSET_MS);
  return `${t.getUTCFullYear()}-${pad(t.getUTCMonth() + 1)}-${pad(t.getUTCDate())}`
    + `T${pad(t.getUTCHours())}:${pad(t.getUTCMinutes())}:${pad(t.getUTCSeconds())}`
    + "+05:30";
}

/** "2026-12-15T14:18:22Z" → "2026-12-15 19:48:22" (readable, IST). */
export function fmtIst(iso: string | null | undefined): string {
  if (!iso) return "—";
  const d = new Date(iso);
  if (isNaN(d.getTime())) return iso;
  const t = new Date(d.getTime() + IST_OFFSET_MS);
  return `${t.getUTCFullYear()}-${pad(t.getUTCMonth() + 1)}-${pad(t.getUTCDate())}`
    + ` ${pad(t.getUTCHours())}:${pad(t.getUTCMinutes())}:${pad(t.getUTCSeconds())}`;
}
