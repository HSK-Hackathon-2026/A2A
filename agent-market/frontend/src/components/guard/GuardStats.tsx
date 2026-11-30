// Guard statistics: KPI tiles, allow / approval / block split, violation-code ranking, per-channel breakdown.
// Status colors always ship with a text label and the figures (never color alone).
import type { ReactNode } from "react";
import { Link } from "react-router-dom";
import { formatCount, formatUsd, timeAgo } from "../../lib/format";
import type { GuardChannelStat, GuardStats, ViolationCount } from "../../types";
import { EmptyState, cx } from "../ui";
import { CHANNEL_ICON, VIOLATION_LABEL, labelOf } from "./labels";

function pct(part: number, whole: number): string {
  if (!whole) return "0%";
  const v = (part / whole) * 100;
  return `${v >= 10 || v === 0 ? v.toFixed(0) : v.toFixed(1)}%`;
}

type KpiTone = "neutral" | "success" | "danger" | "warning" | "accent";

export function Kpi({
  label,
  value,
  sub,
  tone = "neutral",
  icon,
  to,
}: {
  label: string;
  value: ReactNode;
  sub?: ReactNode;
  tone?: KpiTone;
  icon: string;
  to?: string;
}) {
  const body = (
    <>
      <span className="g-kpi-top">
        <span className="g-kpi-label">{label}</span>
        <span className="g-kpi-icon" aria-hidden="true">
          {icon}
        </span>
      </span>
      <span className="g-kpi-value">{value}</span>
      {sub && <span className="g-kpi-sub">{sub}</span>}
    </>
  );
  return to ? (
    <Link to={to} className={cx("g-kpi", `is-${tone}`, "is-link")}>
      {body}
    </Link>
  ) : (
    <div className={cx("g-kpi", `is-${tone}`)}>{body}</div>
  );
}

/** Six headline tiles; `links` maps a tile to a guard-page URL. */
export function GuardKpis({
  stats,
  links = {},
}: {
  stats: GuardStats;
  links?: Partial<Record<"decisions" | "allow" | "deny" | "approvals", string>>;
}) {
  const n = (v: number | null | undefined) => (typeof v === "number" ? v : 0);
  return (
    <div className="g-kpis">
      <Kpi
        label="총 결정"
        icon="🧾"
        value={formatCount(n(stats.decisions))}
        sub={stats.last_decision_at ? `마지막 결정 ${timeAgo(stats.last_decision_at)}` : "아직 결정이 없습니다"}
        to={links.decisions}
      />
      <Kpi
        label="허용"
        icon="✓"
        tone="success"
        value={formatCount(n(stats.allowed))}
        sub={
          n(stats.approved) > 0
            ? `사람 승인 후 ${formatCount(n(stats.approved))}건 포함 · 실패 ${formatCount(n(stats.failed))}`
            : `실행 완료 ${formatCount(n(stats.executed))} · 실패 ${formatCount(n(stats.failed))}`
        }
        to={links.allow}
      />
      <Kpi
        label="차단"
        icon="⛔"
        tone="danger"
        value={formatCount(n(stats.blocked))}
        sub={`차단율 ${pct(n(stats.blocked), n(stats.decisions))} · 서명 없음`}
        to={links.deny}
      />
      <Kpi
        label="승인 대기"
        icon="✋"
        tone="warning"
        value={formatCount(n(stats.pending_approvals))}
        sub={`누적 승인 요청 ${formatCount(n(stats.approval_requests ?? stats.approvals))}건 · 승인 ${formatCount(n(stats.approved))}`}
        to={links.approvals}
      />
      <Kpi
        label="집행액"
        icon="💸"
        tone="accent"
        value={formatUsd(stats.spent_usd ?? "0")}
        sub={stats.refunded_usd && Number(stats.refunded_usd) > 0 ? `실행 완료 합계 · 환불 ${formatUsd(stats.refunded_usd)}` : "실행 완료된 결제 합계"}
      />
      <Kpi label="차단액" icon="🛡" tone="danger" value={formatUsd(stats.blocked_usd ?? "0")} sub="서명 단계에서 막은 금액" />
    </div>
  );
}

const SEGMENTS = [
  { key: "allowed", label: "허용", cls: "is-allow" },
  { key: "approvals", label: "승인 필요", cls: "is-approval" },
  { key: "blocked", label: "차단", cls: "is-block" },
] as const;

/** Thin segmented bar (part-to-whole) + legend that carries the figures. */
export function DecisionSplit({ allowed, approvals, blocked, compact = false }: { allowed: number; approvals: number; blocked: number; compact?: boolean }) {
  const values = { allowed, approvals, blocked };
  const total = allowed + approvals + blocked;
  return (
    <div className={cx("g-split", compact && "is-compact")}>
      {/* the legend below carries every figure for assistive tech; the bar is a visual duplicate */}
      <div className={cx("g-segbar", !total && "is-empty")} aria-hidden="true">
        {SEGMENTS.filter((s) => values[s.key] > 0).map((s) => (
          <span
            key={s.key}
            className={cx("g-seg", s.cls)}
            style={{ flexGrow: values[s.key] }}
            title={`${s.label} ${formatCount(values[s.key])}건 · ${pct(values[s.key], total)}`}
          />
        ))}
      </div>
      <ul className="g-legend" aria-label="결정 분포">
        {SEGMENTS.map((s) => (
          <li key={s.key}>
            <i className={cx("g-swatch", s.cls)} aria-hidden="true" />
            <span>{s.label}</span>
            <strong>{formatCount(values[s.key])}</strong>
            <span className="sr-only">건</span>
            {total > 0 && <span className="muted">{pct(values[s.key], total)}</span>}
          </li>
        ))}
      </ul>
    </div>
  );
}

/** Ranked horizontal bars of violation codes (one series, value at the tip). The long tail folds into "기타". */
export function ViolationBars({ data, max = 8 }: { data: ViolationCount[]; max?: number }) {
  const byCode = new Map<string, { code: string; name: string; count: number }>();
  for (const r of data ?? []) {
    if (!r || !r.code) continue;
    const prev = byCode.get(r.code);
    byCode.set(r.code, { code: r.code, name: prev?.name || r.name || labelOf(VIOLATION_LABEL, r.code), count: (prev?.count ?? 0) + (r.count || 0) });
  }
  const sorted = [...byCode.values()].filter((r) => r.count > 0).sort((a, b) => b.count - a.count || a.code.localeCompare(b.code));
  if (!sorted.length) {
    return <EmptyState compact icon="🛡" title="차단된 위반이 없습니다" description="정책 위반으로 서명이 거부되면 위반 코드별 빈도가 여기에 쌓입니다." />;
  }
  const head = sorted.slice(0, max);
  const rest = sorted.slice(max);
  const rows = rest.length ? [...head, { code: "", name: `기타 ${rest.length}종`, count: rest.reduce((s, r) => s + r.count, 0) }] : head;
  const total = sorted.reduce((s, r) => s + r.count, 0);
  const top = Math.max(...rows.map((r) => r.count), 1);
  return (
    <div className="g-vbars">
      <ul className="g-vbar-list" aria-label="위반 코드별 차단 횟수">
        {rows.map((r) => {
          const tip = `${r.name}${r.code ? ` (${r.code})` : ""} — ${formatCount(r.count)}건 · ${pct(r.count, total)}`;
          return (
            <li className="g-vbar-row" key={r.code || "other"} title={tip}>
              <span className="g-vbar-label">
                <span className="g-vbar-name">{r.name}</span>
                {r.code && <code className="g-vbar-code">{r.code}</code>}
              </span>
              <span className="g-vbar-track">
                <span className="g-vbar" style={{ width: `calc((100% - 44px) * ${(r.count / top).toFixed(4)})` }} aria-hidden="true" />
                <span className="g-vbar-value">
                  {formatCount(r.count)}
                  <span className="sr-only">건 ({pct(r.count, total)})</span>
                </span>
              </span>
            </li>
          );
        })}
      </ul>
      <p className="g-vbars-foot">총 {formatCount(total)}건 · 한 결정에 여러 위반이 있을 수 있습니다</p>
    </div>
  );
}

/** Per-channel breakdown: where payments come from (chat, MCP, OpenAI-compatible API, web, HTTP API). */
export function ChannelBreakdown({ channels, onSelect }: { channels: GuardChannelStat[]; onSelect?: (channel: string) => void }) {
  const rows = (channels ?? []).filter((c) => c && c.decisions > 0).sort((a, b) => b.decisions - a.decisions);
  if (!rows.length) {
    return <EmptyState compact icon="🔌" title="아직 채널별 기록이 없습니다" description="대화·MCP·API 로 결제를 요청하면 채널별로 집계됩니다." />;
  }
  return (
    <>
      <ul className="g-legend g-legend-inline" aria-label="분포 막대 범례">
        {SEGMENTS.map((s) => (
          <li key={s.key}>
            <i className={cx("g-swatch", s.cls)} aria-hidden="true" />
            <span>{s.label}</span>
          </li>
        ))}
      </ul>
      <div className="table-wrap">
        <table className="table g-channel-table">
          <caption className="sr-only">채널별 결정 분포와 집행액</caption>
          <thead>
            <tr>
              <th scope="col">채널</th>
              <th scope="col" className="num">
                결정
              </th>
              <th scope="col">분포</th>
              <th scope="col" className="num">
                허용
              </th>
              <th scope="col" className="num">
                승인
              </th>
              <th scope="col" className="num">
                차단
              </th>
              <th scope="col" className="num">
                집행액
              </th>
            </tr>
          </thead>
          <tbody>
            {rows.map((c) => (
              <tr key={c.channel}>
                <th scope="row">
                  {onSelect ? (
                    <button type="button" className="g-link-btn" onClick={() => onSelect(c.channel)} title="이 채널의 결정 로그 보기">
                      <span aria-hidden="true">{CHANNEL_ICON[c.channel] ?? "•"}</span> {c.label || c.channel}
                    </button>
                  ) : (
                    <>
                      <span aria-hidden="true">{CHANNEL_ICON[c.channel] ?? "•"}</span> {c.label || c.channel}
                    </>
                  )}
                </th>
                <td className="num">{formatCount(c.decisions)}</td>
                <td className="g-cell-bar">
                  <div
                    className="g-segbar is-thin"
                    role="img"
                    aria-label={`허용 ${c.allowed}건, 승인 필요 ${c.approvals}건, 차단 ${c.blocked}건`}
                  >
                    {c.allowed > 0 && <span className="g-seg is-allow" style={{ flexGrow: c.allowed }} />}
                    {c.approvals > 0 && <span className="g-seg is-approval" style={{ flexGrow: c.approvals }} />}
                    {c.blocked > 0 && <span className="g-seg is-block" style={{ flexGrow: c.blocked }} />}
                  </div>
                </td>
                <td className="num">{formatCount(c.allowed)}</td>
                <td className="num">{formatCount(c.approvals)}</td>
                <td className="num">{c.blocked ? <strong className="danger-text">{formatCount(c.blocked)}</strong> : 0}</td>
                <td className="num">{formatUsd(c.spent_usd ?? "0")}</td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    </>
  );
}
