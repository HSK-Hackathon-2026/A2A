// Formatting helpers: money (up to 6 decimals), hashes, dates, durations.

export function toNumber(v: unknown): number | null {
  if (v === null || v === undefined || v === "") return null;
  const n = typeof v === "number" ? v : Number(v);
  return Number.isFinite(n) ? n : null;
}

/** Decimal amount with at least `minDecimals` and at most `maxDecimals` fraction digits. */
export function formatAmount(v: unknown, maxDecimals = 6, minDecimals = 2): string {
  const n = toNumber(v);
  if (n === null) return "—";
  const fixed = Math.abs(n).toFixed(maxDecimals);
  const [wholeRaw, fracRaw = ""] = fixed.split(".");
  let frac = fracRaw.replace(/0+$/, "");
  if (frac.length < minDecimals) frac = frac.padEnd(minDecimals, "0");
  const whole = Number(wholeRaw).toLocaleString("en-US");
  const sign = n < 0 && Number(fixed) !== 0 ? "-" : "";
  return `${sign}${whole}${frac ? `.${frac}` : ""}`;
}

export function formatUsd(v: unknown): string {
  const s = formatAmount(v);
  if (s === "—") return s;
  return s.startsWith("-") ? `-$${s.slice(1)}` : `$${s}`;
}

export function truncateMiddle(s: string, head = 6, tail = 4): string {
  if (s.length <= head + tail + 1) return s;
  return `${s.slice(0, head)}…${s.slice(-tail)}`;
}

const dateTimeFmt = new Intl.DateTimeFormat("ko-KR", {
  month: "2-digit",
  day: "2-digit",
  hour: "2-digit",
  minute: "2-digit",
  second: "2-digit",
  hour12: false,
});

const clockFmt = new Intl.DateTimeFormat("ko-KR", { hour: "2-digit", minute: "2-digit", second: "2-digit", hour12: false });

const dateFmt = new Intl.DateTimeFormat("ko-KR", { year: "numeric", month: "2-digit", day: "2-digit" });

function parseDate(iso: string | null | undefined): Date | null {
  if (!iso) return null;
  const d = new Date(iso);
  return Number.isNaN(d.getTime()) ? null : d;
}

export function formatDateTime(iso: string | null | undefined): string {
  const d = parseDate(iso);
  return d ? dateTimeFmt.format(d) : "—";
}

export function formatClock(iso: string | null | undefined): string {
  const d = parseDate(iso);
  return d ? clockFmt.format(d) : "";
}

export function formatDate(iso: string | null | undefined): string {
  const d = parseDate(iso);
  return d ? dateFmt.format(d) : "—";
}

export function timeAgo(iso: string | null | undefined, now = Date.now()): string {
  const d = parseDate(iso);
  if (!d) return "—";
  const sec = Math.round((now - d.getTime()) / 1000);
  if (sec < 10) return "방금";
  if (sec < 60) return `${sec}초 전`;
  const min = Math.floor(sec / 60);
  if (min < 60) return `${min}분 전`;
  const hr = Math.floor(min / 60);
  if (hr < 24) return `${hr}시간 전`;
  const day = Math.floor(hr / 24);
  if (day < 7) return `${day}일 전`;
  return formatDate(iso);
}

export function formatMs(ms: number | null | undefined): string {
  if (ms === null || ms === undefined) return "—";
  if (ms < 1000) return `${Math.round(ms)}ms`;
  return `${(ms / 1000).toFixed(ms < 10_000 ? 1 : 0)}초`;
}

export function formatSeconds(sec: number): string {
  if (sec < 60) return `${sec}초`;
  return `${Math.floor(sec / 60)}분 ${sec % 60}초`;
}

/** 90 → "1분 30초", 3600 → "1시간", 5400 → "1시간 30분". */
export function formatDuration(totalSec: number | null | undefined): string {
  if (totalSec === null || totalSec === undefined || !Number.isFinite(totalSec)) return "—";
  const sec = Math.max(0, Math.round(totalSec));
  if (sec < 60) return `${sec}초`;
  const m = Math.floor(sec / 60);
  const s = sec % 60;
  if (m < 60) return s ? `${m}분 ${s}초` : `${m}분`;
  const h = Math.floor(m / 60);
  const mm = m % 60;
  return mm ? `${h}시간 ${mm}분` : `${h}시간`;
}

export function formatPercent(v: number | null | undefined): string {
  if (v === null || v === undefined) return "—";
  return `${v.toFixed(v >= 99.95 || v === Math.round(v) ? 0 : 1)}%`;
}

export function formatCount(n: number | null | undefined): string {
  if (n === null || n === undefined) return "—";
  return n.toLocaleString("ko-KR");
}

export function prettyJson(v: unknown): string {
  try {
    return JSON.stringify(v, null, 2) ?? String(v);
  } catch {
    return String(v);
  }
}

/** Python tool name used by the MCP server for an installed skill. */
export function skillToolName(agentId: string): string {
  return `skill_${agentId.replace(/-/g, "_")}`;
}

export function usdcBalance(balances: { coin: string; balance: string }[] | undefined | null): string | null {
  if (!balances || balances.length === 0) return null;
  const usdc = balances.find((b) => b.coin.toUpperCase() === "USDC") ?? balances[0];
  return usdc.balance;
}
