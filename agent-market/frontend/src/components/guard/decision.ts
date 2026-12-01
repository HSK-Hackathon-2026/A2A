// Helpers for reading guard decision records (tolerant of fields the backend may not send yet).
import type { GuardDecision, GuardPayment, GuardRefundEntry, PolicyCheck, SkillRule, SpendPolicy, TimeWindow } from "../../types";
import { formatDuration, formatUsd } from "../../lib/format";
import {
  CHANNEL_LABEL,
  PAYMENT_STATUS_LABEL,
  PAYMENT_SUCCESS,
  POLICY_ACTION_LABEL,
  POLICY_FIELD_LABEL,
  VIOLATION_LABEL,
  labelOf,
} from "./labels";

export function str(v: unknown): string | null {
  if (typeof v === "string" && v) return v;
  if (typeof v === "number" && Number.isFinite(v)) return String(v);
  return null;
}

/** Denied at the signing step: no key use, no signature, nothing submitted. */
export function isBlocked(d: GuardDecision): boolean {
  return d.result === "deny" || d.execution_status === "blocked";
}

export function isAwaitingApproval(d: GuardDecision): boolean {
  return d.execution_status === "awaiting_approval" || d.execution_status === "pending_approval";
}

/** Stopped by a human (rejected) or by the approval window running out. */
export function isStoppedByHuman(d: GuardDecision): boolean {
  return d.execution_status === "rejected" || d.execution_status === "expired";
}

export function violationsOf(d: GuardDecision): PolicyCheck[] {
  return Array.isArray(d.violations) ? d.violations : [];
}

export function checksOf(d: GuardDecision): PolicyCheck[] {
  return Array.isArray(d.checks) ? d.checks : [];
}

export function blockingViolations(d: GuardDecision): PolicyCheck[] {
  return violationsOf(d).filter((v) => v.severity === "block");
}

/** Violations that are not informational (block + approval). */
export function activeViolations(d: GuardDecision): PolicyCheck[] {
  return violationsOf(d).filter((v) => v.severity !== "info");
}

export function violationName(v: { code: string; name?: string | null }): string {
  return v.name && v.name !== v.code ? v.name : labelOf(VIOLATION_LABEL, v.code);
}

export function isGatewayPayment(p: GuardPayment | null | undefined): p is GuardPayment & { status: string } {
  return !!p && typeof p.status === "string" && p.status.startsWith("payment-");
}

export function isChainTx(p: GuardPayment | null | undefined): p is GuardPayment & { hash: string } {
  return !!p && typeof p.hash === "string" && !isGatewayPayment(p);
}

export function paymentStatusOf(d: GuardDecision): string | null {
  const p = d.payment;
  return p && typeof p.status === "string" ? p.status : null;
}

export function refundsOf(d: GuardDecision): GuardRefundEntry[] {
  const r = d.context?.refunds;
  return Array.isArray(r) ? r.filter((x) => x && typeof x === "object") : [];
}

export function channelLabelOf(d: Pick<GuardDecision, "channel" | "channel_label">): string {
  return d.channel_label || labelOf(CHANNEL_LABEL, d.channel, "Other");
}

/** What was bought: the skill/resource label, then the tool, then the merchant. */
export function decisionTitle(d: GuardDecision): string {
  const c = d.context ?? {};
  return str(c.label) ?? str(c.tool) ?? str(c.resource) ?? d.merchant_name ?? (d.kind === "transfer" ? "Transfer" : "Payment");
}

/** Receiving side: the merchant for payments; memo / address for transfers. */
export function counterparty(d: GuardDecision): string {
  if (d.kind === "transfer") return str(d.context?.memo) ?? d.merchant_name ?? "Direct transfer";
  return d.merchant_name ?? "—";
}

export type CheckState = "ok" | "fail" | "warn" | "info";

export function checkState(c: PolicyCheck): CheckState {
  if (c.ok) return "ok";
  if (c.severity === "block") return "fail";
  if (c.severity === "approval") return "warn";
  return "info";
}

export const CHECK_STATE_TEXT: Record<CheckState, string> = { ok: "Passed", fail: "Blocked", warn: "Needs approval", info: "Info" };

// ------------------------------------------------------------------ signing pipeline
/** ok: done · fail: stopped here · wait: parked · active: in progress · skip: not reached · none: deliberately not signed */
export type StepState = "ok" | "fail" | "wait" | "active" | "skip" | "none";

export interface GuardStep {
  key: "request" | "policy" | "sign" | "submit" | "chain";
  title: string;
  sub: string;
  state: StepState;
}

export const STEP_STATE_TEXT: Record<StepState, string> = {
  ok: "Done",
  fail: "Stopped",
  wait: "Waiting",
  active: "In progress",
  skip: "Not reached",
  none: "Not signed",
};

/** request → policy check → signature → submission → on chain */
export function guardSteps(d: GuardDecision): GuardStep[] {
  const blocked = isBlocked(d);
  const stoppedByHuman = isStoppedByHuman(d);
  const awaiting = isAwaitingApproval(d);
  const failed = d.execution_status === "failed";
  const executing = d.execution_status === "executing";
  const transfer = d.kind === "transfer";
  const stopped = blocked || stoppedByHuman;
  const p = d.payment ?? null;
  const signed = !!d.signature;

  const request: GuardStep = transfer
    ? { key: "request", title: "Transfer request", sub: `${formatUsd(d.amount_usd)} → ${counterparty(d)}`, state: "ok" }
    : {
        key: "request",
        title: "Payment request",
        sub: `${formatUsd(d.amount_usd)}${d.merchant_name ? ` · ${d.merchant_name}` : ""}`,
        state: "ok",
      };

  const nBlock = blockingViolations(d).length || violationsOf(d).length;
  let policy: GuardStep;
  if (blocked) policy = { key: "policy", title: "Policy check", sub: `${nBlock} ${nBlock === 1 ? "violation" : "violations"} → blocked`, state: "fail" };
  else if (d.execution_status === "rejected") policy = { key: "policy", title: "Policy check", sub: "Over approval threshold → rejected by a human", state: "fail" };
  else if (d.execution_status === "expired") policy = { key: "policy", title: "Policy check", sub: "Approval timed out", state: "fail" };
  else if (awaiting) policy = { key: "policy", title: "Policy check", sub: "Over approval threshold → awaiting human approval", state: "wait" };
  else
    policy = {
      key: "policy",
      title: "Policy check",
      sub: d.approval_id ? "Passed after human approval" : `${checksOf(d).length} ${checksOf(d).length === 1 ? "rule" : "rules"} passed`,
      state: "ok",
    };

  const signTitle = transfer ? "Wallet signature (EIP-3009)" : "Wallet signature (EIP-712)";
  let sign: GuardStep;
  if (signed) sign = { key: "sign", title: signTitle, sub: "Signed with the stored key", state: "ok" };
  else if (stopped) sign = { key: "sign", title: signTitle, sub: "No signature · key not used", state: "none" };
  else if (awaiting) sign = { key: "sign", title: signTitle, sub: "Signs after approval", state: "wait" };
  else if (failed) sign = { key: "sign", title: signTitle, sub: "Failed before signing", state: "fail" };
  else sign = { key: "sign", title: signTitle, sub: executing ? "Signing…" : "—", state: executing ? "active" : "skip" };

  const submitTitle = transfer ? "Chain submission" : "HSP Gateway submission";
  let submit: GuardStep;
  if (!signed) submit = { key: "submit", title: submitTitle, sub: stopped ? "Not submitted" : "Waiting", state: awaiting ? "wait" : "skip" };
  else if (p || d.tx_hash) submit = { key: "submit", title: submitTitle, sub: transfer ? "transferWithAuthorization" : "pay-mandate accepted", state: "ok" };
  else if (failed) submit = { key: "submit", title: submitTitle, sub: "Submission rejected", state: "fail" };
  else submit = { key: "submit", title: submitTitle, sub: "Submitting…", state: "active" };

  const chainTitle = "On-chain result";
  let chain: GuardStep;
  if (isGatewayPayment(p)) {
    const st = p.status ?? "";
    if (st === "payment-failed") chain = { key: "chain", title: chainTitle, sub: p.status_reason || "Payment failed", state: "fail" };
    else if (PAYMENT_SUCCESS.has(st))
      chain = {
        key: "chain",
        title: chainTitle,
        sub: `${labelOf(PAYMENT_STATUS_LABEL, st)}${p.block_number != null ? ` · #${p.block_number}` : ""}`,
        state: "ok",
      };
    else chain = { key: "chain", title: chainTitle, sub: labelOf(PAYMENT_STATUS_LABEL, st), state: "active" };
  } else if (isChainTx(p)) {
    if (p.status === "failed") chain = { key: "chain", title: chainTitle, sub: p.fail_reason ?? "Failed", state: "fail" };
    else if (p.status === "included") chain = { key: "chain", title: chainTitle, sub: `Included in block #${p.block_number ?? "?"}`, state: "ok" };
    else chain = { key: "chain", title: chainTitle, sub: "Awaiting a block", state: "active" };
  } else if (signed && failed) chain = { key: "chain", title: chainTitle, sub: d.error ? "Execution failed" : "Failed", state: "fail" };
  else if (signed && d.tx_hash && d.execution_status === "executed") chain = { key: "chain", title: chainTitle, sub: "Executed", state: "ok" };
  else if (signed) chain = { key: "chain", title: chainTitle, sub: "Confirming…", state: "active" };
  else chain = { key: "chain", title: chainTitle, sub: "—", state: awaiting ? "wait" : "skip" };

  return [request, policy, sign, submit, chain];
}

/** Decision still changing (worth polling). */
export function isLive(d: GuardDecision): boolean {
  if (d.execution_status === "executing" || isAwaitingApproval(d)) return true;
  const st = paymentStatusOf(d);
  if (st && st.startsWith("payment-") && st !== "payment-failed" && st !== "payment-finalized") return true;
  return !!d.signature && !d.payment && !d.tx_hash && !d.error && d.execution_status !== "failed";
}

// ------------------------------------------------------------------ policy values
const WEEKDAY_SHORT = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"];

/** Human-readable value of one policy field (used by the rule catalog and summaries). */
export function policyValue(policy: SpendPolicy | null | undefined, field: string): string {
  if (!policy) return "—";
  const v = (policy as unknown as Record<string, unknown>)[field];
  switch (field) {
    case "max_per_tx_usd":
    case "daily_limit_usd":
      return formatUsd(v);
    case "monthly_limit_usd":
      return v ? formatUsd(v) : "No limit";
    case "require_approval_over_usd":
      if (v === null || v === undefined || v === "") return "Off";
      return Number(v) === 0 ? "Every payment" : `Over ${formatUsd(v)}`;
    case "skill_rules": {
      const rules = (Array.isArray(v) ? v : []) as SkillRule[];
      if (!rules.length) return "None";
      return rules
        .map((r) => `${r.match === "agent" ? r.value : `${r.value} category`}: ${labelOf(POLICY_ACTION_LABEL, r.action)}${r.max_per_tx_usd ? ` (≤ ${formatUsd(r.max_per_tx_usd)})` : ""}`)
        .join(", ");
    }
    case "default_skill_action":
      return labelOf(POLICY_ACTION_LABEL, typeof v === "string" ? v : "allow");
    case "channel_rules": {
      const entries = Object.entries((v ?? {}) as Record<string, string>);
      return entries.length ? entries.map(([k, a]) => `${labelOf(CHANNEL_LABEL, k)}: ${labelOf(POLICY_ACTION_LABEL, a)}`).join(", ") : "All allowed";
    }
    case "time_window": {
      const w = v as TimeWindow | null | undefined;
      if (!w) return "Any time";
      const days = w.weekdays.length === 7 ? "Every day" : w.weekdays.join(",") === "0,1,2,3,4" ? "Mon–Fri" : w.weekdays.map((d) => WEEKDAY_SHORT[d]).join(", ");
      const hh = (h: number) => `${String(h).padStart(2, "0")}:00`;
      const off = w.tz_offset_hours ?? 9;
      const tz = off === 9 ? "KST" : `UTC${off < 0 ? "-" : "+"}${Math.abs(off)}`;
      return `${days} ${hh(w.start_hour)}–${hh(w.end_hour)} ${tz} (outside: ${w.outside === "approval" ? "approval" : "block"})`;
    }
    case "min_remaining_sec":
    case "max_cart_ttl_sec":
    case "max_signature_validity_sec":
    case "velocity_window_sec":
      return typeof v === "number" ? formatDuration(v) : "—";
    case "velocity_max_tx":
      return typeof v === "number" ? `${v} ${v === 1 ? "payment" : "payments"}` : "—";
    default:
      if (typeof v === "boolean") return v ? "Yes" : "No";
      if (Array.isArray(v)) return v.length ? v.join(", ") : "No restriction";
      return v === null || v === undefined || v === "" ? "—" : String(v);
  }
}

export function policyFieldLabel(field: string): string {
  return labelOf(POLICY_FIELD_LABEL, field);
}
