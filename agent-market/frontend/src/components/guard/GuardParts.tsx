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
        <strong>Delego (gemma4) can only read the guard.</strong>{" "}
        {compact
          ? "Policy changes, approvals and the wallet freeze are for the signed-in human only."
          : "It can look up the guard state (limits, budgets, block reasons) with its read-only spend_guard_status tool, but policy changes, payment approvals and the wallet freeze are for the signed-in human only, on this screen."}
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
  emptyLimitText = "No limit",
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
  const labelText = typeof label === "string" ? label : "Spend";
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
          aria-label={`${labelText} usage`}
          aria-valuemin={0}
          aria-valuemax={100}
          aria-valuenow={Math.round(pct)}
          aria-valuetext={`${formatUsd(spent ?? "0")} used of ${formatUsd(limit)}`}
        >
          <span style={{ width: `${Math.max(pct, s > 0 ? 2 : 0)}%` }} />
        </div>
      )}
      {(hint || (l !== null && restText)) && (
        <p className="g-meter-hint">
          {l !== null && restText && (
            <>
              Remaining <strong>{restText}</strong>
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
  { field: "max_per_tx_usd", label: "Per-transaction limit" },
  { field: "require_approval_over_usd", label: "Human approval" },
  { field: "daily_limit_usd", label: "Daily limit" },
  { field: "monthly_limit_usd", label: "Monthly limit" },
  { field: "allowed_merchants", label: "Allowed merchants" },
  { field: "velocity_max_tx", label: "Payment frequency" },
  { field: "min_seller_tier", label: "Seller tier" },
  { field: "min_seller_score", label: "Seller rating" },
  { field: "new_seller_max_usd", label: "New-seller limit" },
  { field: "min_onchain_reviews", label: "On-chain reviews" },
];

/** Compact read-only policy table (chat guard panel, wallet page). */
export function PolicySummary({ policy }: { policy: SpendPolicy | null | undefined }) {
  if (!policy) return <p className="muted small">Loading policy…</p>;
  return (
    <dl className="g-policy-sum">
      {SUMMARY_FIELDS.map(({ field, label }) => (
        <div key={field}>
          <dt>{label}</dt>
          <dd>
            {field === "velocity_max_tx"
              ? `${policyValue(policy, "velocity_max_tx")} per ${policyValue(policy, "velocity_window_sec")}`
              : field === "min_seller_score" && policy.min_seller_score
                ? `${policyValue(policy, field)} (from ${policyValue(policy, "min_seller_reviews")})`
                : policyValue(policy, field)}
          </dd>
        </div>
      ))}
    </dl>
  );
}
