// Small shared pieces of the guard UI: the read-only note, spend meters and a policy summary.
import type { ReactNode } from "react";
import { formatUsd } from "../../lib/format";
import { toMicro } from "../../lib/pricing";
import type { SpendPolicy } from "../../types";
import { cx } from "../ui";
import { policyValue } from "./decision";

/** Key security point: the chat agent can read the guard but never change it. */
export function AgentReadOnlyNote({ compact = false }: { compact?: boolean }) {
  return (
    <p className={cx("g-readonly", compact && "is-compact")}>
      <span className="g-readonly-icon" aria-hidden="true">
        🔒
      </span>
      <span>
        <strong>대화 에이전트(gemma4)는 가드를 읽기만 합니다.</strong>{" "}
        {compact
          ? "정책 변경·승인·동결은 사람만 이 화면에서 할 수 있습니다."
          : "에이전트는 MCP 로 가드 상태(한도·예산·차단 사유)를 조회할 수 있지만, 정책 변경·결제 승인·지갑 동결은 로그인한 사람이 이 화면에서만 할 수 있습니다."}
      </span>
    </p>
  );
}

function micro(v: string | null | undefined): number | null {
  if (v === null || v === undefined || v === "") return null;
  const s = String(v).trim();
  if (s.startsWith("-")) return 0;
  return toMicro(s);
}

/** Spent vs limit meter: accent → warning (≥ 80%) → danger (≥ 100%), with the figures as text. */
export function SpendMeter({
  label,
  spent,
  limit,
  remaining,
  hint,
  emptyLimitText = "제한 없음",
}: {
  label: ReactNode;
  spent: string | null | undefined;
  limit: string | null | undefined;
  remaining?: string | null;
  hint?: ReactNode;
  emptyLimitText?: string;
}) {
  const s = micro(spent) ?? 0;
  const l = micro(limit);
  const pct = l && l > 0 ? Math.min(100, (s / l) * 100) : s > 0 && l === 0 ? 100 : 0;
  const tone = l !== null && s >= l && (l > 0 || s > 0) ? "is-danger" : pct >= 80 ? "is-warn" : "";
  const restText =
    remaining !== null && remaining !== undefined && remaining !== ""
      ? formatUsd(remaining)
      : l !== null
        ? formatUsd(Math.max(0, l - s) / 1_000_000)
        : null;
  const labelText = typeof label === "string" ? label : "사용률";
  return (
    <div className="g-meter">
      <div className="g-meter-text">
        <span className="g-meter-label">{label}</span>
        <span className="g-meter-figures">
          <strong>{formatUsd(spent ?? "0")}</strong>
          <span className="muted"> / {l !== null ? formatUsd(limit) : emptyLimitText}</span>
        </span>
      </div>
      {l !== null && (
        <div
          className={cx("g-meter-bar", tone)}
          role="meter"
          aria-label={`${labelText} 사용률`}
          aria-valuemin={0}
          aria-valuemax={100}
          aria-valuenow={Math.round(pct)}
          aria-valuetext={`${formatUsd(spent ?? "0")} 사용, 한도 ${formatUsd(limit)}`}
        >
          <span style={{ width: `${Math.max(pct, s > 0 ? 2 : 0)}%` }} />
        </div>
      )}
      {(hint || (l !== null && restText)) && (
        <p className="g-meter-hint">
          {l !== null && restText && (
            <>
              남은 <strong>{restText}</strong>
            </>
          )}
          {hint && (
            <>
              {l !== null && restText ? " · " : ""}
              {hint}
            </>
          )}
        </p>
      )}
    </div>
  );
}

const SUMMARY_FIELDS: { field: keyof SpendPolicy; label: string }[] = [
  { field: "max_per_tx_usd", label: "건당 한도" },
  { field: "require_approval_over_usd", label: "사람 승인" },
  { field: "daily_limit_usd", label: "일일 한도" },
  { field: "monthly_limit_usd", label: "월 한도" },
  { field: "allowed_merchants", label: "허용 가맹점" },
  { field: "velocity_max_tx", label: "결제 빈도" },
];

/** Compact read-only policy table (chat guard panel, wallet page). */
export function PolicySummary({ policy }: { policy: SpendPolicy | null | undefined }) {
  if (!policy) return <p className="muted small">정책을 불러오는 중…</p>;
  return (
    <dl className="g-policy-sum">
      {SUMMARY_FIELDS.map(({ field, label }) => (
        <div key={field}>
          <dt>{label}</dt>
          <dd>
            {field === "velocity_max_tx"
              ? `${policyValue(policy, "velocity_window_sec")}에 ${policyValue(policy, "velocity_max_tx")}`
              : policyValue(policy, field)}
          </dd>
        </div>
      ))}
    </dl>
  );
}
