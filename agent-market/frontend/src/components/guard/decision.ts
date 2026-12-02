// Helpers for reading guard decision records (tolerant of fields the backend may not send yet).
import type { GuardDecision, GuardPayment, GuardRefundEntry, PolicyCheck, SkillRule, SpendPolicy, TimeWindow } from "../../types";
import { formatDuration, formatUsd } from "../../lib/format";
import {
  CHANNEL_LABEL,
  PAYMENT_STATUS_LABEL,
  PAYMENT_SUCCESS,
  POLICY_ACTION_LABEL,
  POLICY_FIELD_LABEL,
  PRESIGN_CODES,
  SELLER_RULE_CODES,
  SELLER_TIER_LABEL,
  SIGNATURE_HOLD_CODES,
  TX_STATUS,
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

/** HSP's record of a payment (`query_payment`: status payment-…). */
export function isHspPayment(p: GuardPayment | null | undefined): p is GuardPayment & { status: string } {
  return !!p && p.kind !== "transfer" && typeof p.status === "string" && p.status.startsWith("payment-");
}

/** The guard's own on-chain transfer (refund / settlement / payout: transferWithAuthorization). */
export function isTransferTx(p: GuardPayment | null | undefined): p is GuardPayment & { kind: "transfer" } {
  return !!p && (p.kind === "transfer" || (typeof p.hash === "string" && !isHspPayment(p)));
}

/** Transaction hash of a decision: the decision's own, HSP's tx_signature, or the transfer's. */
export function txHashOf(d: GuardDecision): string | null {
  const p = d.payment;
  return d.tx_hash || str(p?.tx_signature) || str(p?.tx_hash) || str(p?.hash) || null;
}

/** Chain id of a decision's payment (CAIP-2 "eip155:11155111" on HSP records, `chain_id` on transfers). */
export function chainIdOf(d: GuardDecision): number | null {
  const p = d.payment;
  if (typeof p?.chain_id === "number") return p.chain_id;
  const m = typeof p?.chain === "string" ? /^eip155:(\d+)$/i.exec(p.chain) : null;
  return m ? Number(m[1]) : null;
}

/** Live signature this decision made (EIP-3009 authorizations stay valid until `signed_until`). */
export function signatureLive(d: GuardDecision, now = Date.now()): boolean {
  if (!d.signed_until) return false;
  const t = Date.parse(d.signed_until);
  return Number.isFinite(t) && t > now;
}

/** Why a payment was refused before signing, from the failed codes (most specific first). */
export type BlockKind = "frozen" | "tools" | "signature" | "seller" | "presign" | "policy";

export const BLOCK_KIND_TITLE: Record<BlockKind, string> = {
  frozen: "Wallet frozen — the wallet key did not sign",
  tools: "HSP MCP tools changed — payments paused until a person reviews them",
  signature: "An earlier signature of this wallet is still open — not signed yet",
  seller: "The seller does not meet your seller rules — the wallet key did not sign",
  presign: "Pre-signature checks failed — the wallet key did not sign",
  policy: "Blocked by your spend policy — the wallet key did not sign",
};

export function blockKindOf(violations: { code: string; ok?: boolean; severity?: string }[] | null | undefined): BlockKind {
  const codes = (violations ?? []).filter((v) => !v.ok && v.severity !== "info").map((v) => v.code);
  if (codes.includes("WALLET_FROZEN")) return "frozen";
  if (codes.includes("TOOLS_PINNED")) return "tools";
  if (codes.some((c) => SIGNATURE_HOLD_CODES.has(c))) return "signature";
  if (codes.some((c) => SELLER_RULE_CODES.has(c))) return "seller";
  if (codes.some((c) => PRESIGN_CODES.has(c))) return "presign";
  return "policy";
}

/** Pre-signature checks (HSP order, quote, typed data, final payload) vs spend-policy rules of a check list. */
export function splitChecks(checks: PolicyCheck[] | null | undefined): { presign: PolicyCheck[]; policy: PolicyCheck[] } {
  const presign: PolicyCheck[] = [];
  const policy: PolicyCheck[] = [];
  for (const c of checks ?? []) (PRESIGN_CODES.has(c.code) ? presign : policy).push(c);
  return { presign, policy };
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

/** HSP order → pre-signature checks + policy → signature → HSP submit (or chain submission) → on chain */
export function guardSteps(d: GuardDecision): GuardStep[] {
  const blocked = isBlocked(d);
  const stoppedByHuman = isStoppedByHuman(d);
  const awaiting = isAwaitingApproval(d);
  const failed = d.execution_status === "failed";
  const executing = d.execution_status === "executing";
  const unconfirmed = d.execution_status === "unconfirmed";
  const manual = d.execution_status === "manual";
  const transfer = d.kind === "transfer";
  const stopped = blocked || stoppedByHuman;
  const p = d.payment ?? null;
  // HSP rail payments record the signed digest (mandate_hash) and a deadline, not the signature itself
  const signed = !!d.signature || !!d.mandate_hash || !!d.signed_until || (transfer && !!p?.authorization);
  const tx = txHashOf(d);

  const request: GuardStep = transfer
    ? { key: "request", title: "Transfer request", sub: `${formatUsd(d.amount_usd)} → ${counterparty(d)}`, state: "ok" }
    : {
        key: "request",
        title: "HSP order",
        sub: `${formatUsd(d.amount_usd)}${d.merchant_name ? ` · ${d.merchant_name}` : ""}`,
        state: "ok",
      };

  const policyTitle = transfer ? "Policy check" : "Pre-signature checks · policy";
  const nBlock = blockingViolations(d).length || violationsOf(d).length;
  let policy: GuardStep;
  if (blocked)
    policy = {
      key: "policy",
      title: policyTitle,
      sub:
        blockKindOf(violationsOf(d)) === "signature"
          ? "An earlier signature is still open → not signed yet"
          : `${nBlock} ${nBlock === 1 ? "violation" : "violations"} → blocked`,
      state: "fail",
    };
  else if (d.execution_status === "rejected") policy = { key: "policy", title: policyTitle, sub: "Over approval threshold → rejected by a human", state: "fail" };
  else if (d.execution_status === "expired") policy = { key: "policy", title: policyTitle, sub: "Approval timed out", state: "fail" };
  else if (awaiting) policy = { key: "policy", title: policyTitle, sub: "Over approval threshold → awaiting human approval", state: "wait" };
  else
    policy = {
      key: "policy",
      title: policyTitle,
      sub: d.approval_id ? "Passed after human approval" : `${checksOf(d).length} ${checksOf(d).length === 1 ? "check" : "checks"} passed`,
      state: "ok",
    };

  const signTitle = "Wallet signature (EIP-3009)";
  let sign: GuardStep;
  if (signed) sign = { key: "sign", title: signTitle, sub: "Signed with the stored key", state: "ok" };
  else if (stopped) sign = { key: "sign", title: signTitle, sub: "No signature · key not used", state: "none" };
  else if (awaiting) sign = { key: "sign", title: signTitle, sub: "Signs after approval", state: "wait" };
  else if (manual) sign = { key: "sign", title: signTitle, sub: "Not signed · left to the operator", state: "none" };
  else if (failed) sign = { key: "sign", title: signTitle, sub: "Failed before signing", state: "fail" };
  else sign = { key: "sign", title: signTitle, sub: executing ? "Signing…" : "—", state: executing ? "active" : "skip" };

  const submitTitle = transfer ? "Chain submission" : "HSP submit";
  let submit: GuardStep;
  if (!signed) submit = { key: "submit", title: submitTitle, sub: stopped || manual ? "Not submitted" : "Waiting", state: awaiting ? "wait" : "skip" };
  else if (p || tx) submit = { key: "submit", title: submitTitle, sub: transfer ? "transferWithAuthorization" : "Payment submitted to HSP", state: "ok" };
  else if (failed) submit = { key: "submit", title: submitTitle, sub: "Submission rejected", state: "fail" };
  else if (unconfirmed) submit = { key: "submit", title: submitTitle, sub: "Submitted · no answer yet", state: "wait" };
  else submit = { key: "submit", title: submitTitle, sub: "Submitting…", state: "active" };

  const chainTitle = "On-chain result";
  let chain: GuardStep;
  if (isHspPayment(p)) {
    const st = p.status ?? "";
    if (st === "payment-failed") chain = { key: "chain", title: chainTitle, sub: p.status_reason || "Payment failed", state: "fail" };
    else if (PAYMENT_SUCCESS.has(st))
      chain = {
        key: "chain",
        title: chainTitle,
        sub: `${labelOf(PAYMENT_STATUS_LABEL, st)}${p.block_number != null ? ` · #${p.block_number}` : ""}`,
        state: "ok",
      };
    else chain = { key: "chain", title: chainTitle, sub: labelOf(PAYMENT_STATUS_LABEL, st), state: unconfirmed ? "wait" : "active" };
  } else if (isTransferTx(p)) {
    const r = str(p.receipt) ?? str(p.status) ?? "";
    if (r === "included" || r === "used_by_another_transaction")
      chain = { key: "chain", title: chainTitle, sub: TX_STATUS[r]?.label ?? "Included in a block", state: "ok" };
    else if (r === "reverted" || r === "expired" || r === "failed" || failed)
      chain = { key: "chain", title: chainTitle, sub: TX_STATUS[r]?.label ?? str(p.fail_reason) ?? "Failed", state: "fail" };
    else chain = { key: "chain", title: chainTitle, sub: "Awaiting a block", state: unconfirmed ? "wait" : "active" };
  } else if (signed && failed) chain = { key: "chain", title: chainTitle, sub: d.error ? "Execution failed" : "Failed", state: "fail" };
  else if (signed && tx && d.execution_status === "executed") chain = { key: "chain", title: chainTitle, sub: "Executed", state: "ok" };
  else if (signed && unconfirmed) chain = { key: "chain", title: chainTitle, sub: "Waiting for HSP to confirm", state: "wait" };
  else if (signed) chain = { key: "chain", title: chainTitle, sub: "Confirming…", state: "active" };
  else chain = { key: "chain", title: chainTitle, sub: "—", state: awaiting ? "wait" : "skip" };

  return [request, policy, sign, submit, chain];
}

/** Decision still changing (worth polling). */
export function isLive(d: GuardDecision): boolean {
  if (d.execution_status === "executing" || d.execution_status === "unconfirmed" || isAwaitingApproval(d)) return true;
  const st = paymentStatusOf(d);
  if (st && st.startsWith("payment-") && st !== "payment-failed" && st !== "payment-finalized") return true;
  return !!d.signature && !d.payment && !d.tx_hash && !d.error && d.execution_status !== "failed" && d.execution_status !== "manual";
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
    case "min_seller_tier":
      return typeof v === "string" && v ? `${labelOf(SELLER_TIER_LABEL, v)} or better` : "Any tier";
    case "min_seller_score":
      return v === null || v === undefined || v === "" ? "Off" : `${String(v)} / 5`;
    case "min_seller_reviews":
      return typeof v === "number" ? `${v} ${v === 1 ? "review" : "reviews"}` : "—";
    case "new_seller_max_usd":
      return v === null || v === undefined || v === "" ? "Off" : formatUsd(v);
    case "min_onchain_reviews":
      return typeof v === "number" && v > 0 ? `${v} ${v === 1 ? "review" : "reviews"} on chain` : "Off";
    default:
      if (typeof v === "boolean") return v ? "Yes" : "No";
      if (Array.isArray(v)) return v.length ? v.join(", ") : "No restriction";
      return v === null || v === undefined || v === "" ? "—" : String(v);
  }
}

export function policyFieldLabel(field: string): string {
  return labelOf(POLICY_FIELD_LABEL, field);
}
