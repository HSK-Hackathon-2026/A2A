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
  return d.channel_label || labelOf(CHANNEL_LABEL, d.channel, "기타");
}

/** What was bought: the skill/resource label, then the tool, then the merchant. */
export function decisionTitle(d: GuardDecision): string {
  const c = d.context ?? {};
  return str(c.label) ?? str(c.tool) ?? str(c.resource) ?? d.merchant_name ?? (d.kind === "transfer" ? "이체" : "결제");
}

/** Receiving side: the merchant for payments; memo / address for transfers. */
export function counterparty(d: GuardDecision): string {
  if (d.kind === "transfer") return str(d.context?.memo) ?? d.merchant_name ?? "직접 이체";
  return d.merchant_name ?? "—";
}

export type CheckState = "ok" | "fail" | "warn" | "info";

export function checkState(c: PolicyCheck): CheckState {
  if (c.ok) return "ok";
  if (c.severity === "block") return "fail";
  if (c.severity === "approval") return "warn";
  return "info";
}

export const CHECK_STATE_TEXT: Record<CheckState, string> = { ok: "통과", fail: "차단", warn: "승인 필요", info: "정보" };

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
  ok: "완료",
  fail: "중단",
  wait: "대기",
  active: "진행 중",
  skip: "진행 안 됨",
  none: "서명 안 함",
};

/** 요청 → 정책 검사 → 서명 → 제출 → 온체인 */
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
    ? { key: "request", title: "이체 요청", sub: `${formatUsd(d.amount_usd)} → ${counterparty(d)}`, state: "ok" }
    : {
        key: "request",
        title: "결제 요청",
        sub: `${formatUsd(d.amount_usd)}${d.merchant_name ? ` · ${d.merchant_name}` : ""}`,
        state: "ok",
      };

  const nBlock = blockingViolations(d).length || violationsOf(d).length;
  let policy: GuardStep;
  if (blocked) policy = { key: "policy", title: "정책 검사", sub: `위반 ${nBlock}건 → 차단`, state: "fail" };
  else if (d.execution_status === "rejected") policy = { key: "policy", title: "정책 검사", sub: "승인 기준 초과 → 사람이 거절", state: "fail" };
  else if (d.execution_status === "expired") policy = { key: "policy", title: "정책 검사", sub: "승인 대기 시간 초과", state: "fail" };
  else if (awaiting) policy = { key: "policy", title: "정책 검사", sub: "승인 기준 초과 → 사람 승인 대기", state: "wait" };
  else
    policy = {
      key: "policy",
      title: "정책 검사",
      sub: d.approval_id ? "사람 승인 후 통과" : `규칙 ${checksOf(d).length}개 통과`,
      state: "ok",
    };

  const signTitle = transfer ? "지갑 서명 (EIP-3009)" : "지갑 서명 (EIP-712)";
  let sign: GuardStep;
  if (signed) sign = { key: "sign", title: signTitle, sub: "보관 키로 서명", state: "ok" };
  else if (stopped) sign = { key: "sign", title: signTitle, sub: "서명 없음 · 키 미사용", state: "none" };
  else if (awaiting) sign = { key: "sign", title: signTitle, sub: "승인 후 서명", state: "wait" };
  else if (failed) sign = { key: "sign", title: signTitle, sub: "서명 전 실패", state: "fail" };
  else sign = { key: "sign", title: signTitle, sub: executing ? "서명 중" : "—", state: executing ? "active" : "skip" };

  const submitTitle = transfer ? "체인 제출" : "HSP Gateway 제출";
  let submit: GuardStep;
  if (!signed) submit = { key: "submit", title: submitTitle, sub: stopped ? "제출하지 않음" : "대기", state: awaiting ? "wait" : "skip" };
  else if (p || d.tx_hash) submit = { key: "submit", title: submitTitle, sub: transfer ? "transferWithAuthorization" : "pay-mandate 접수", state: "ok" };
  else if (failed) submit = { key: "submit", title: submitTitle, sub: "제출 거부", state: "fail" };
  else submit = { key: "submit", title: submitTitle, sub: "제출 중", state: "active" };

  const chainTitle = "온체인 결과";
  let chain: GuardStep;
  if (isGatewayPayment(p)) {
    const st = p.status ?? "";
    if (st === "payment-failed") chain = { key: "chain", title: chainTitle, sub: p.status_reason || "결제 실패", state: "fail" };
    else if (PAYMENT_SUCCESS.has(st))
      chain = {
        key: "chain",
        title: chainTitle,
        sub: `${labelOf(PAYMENT_STATUS_LABEL, st)}${p.block_number != null ? ` · #${p.block_number}` : ""}`,
        state: "ok",
      };
    else chain = { key: "chain", title: chainTitle, sub: labelOf(PAYMENT_STATUS_LABEL, st), state: "active" };
  } else if (isChainTx(p)) {
    if (p.status === "failed") chain = { key: "chain", title: chainTitle, sub: p.fail_reason ?? "실패", state: "fail" };
    else if (p.status === "included") chain = { key: "chain", title: chainTitle, sub: `블록 #${p.block_number ?? "?"} 포함`, state: "ok" };
    else chain = { key: "chain", title: chainTitle, sub: "블록 대기", state: "active" };
  } else if (signed && failed) chain = { key: "chain", title: chainTitle, sub: d.error ? "실행 실패" : "실패", state: "fail" };
  else if (signed && d.tx_hash && d.execution_status === "executed") chain = { key: "chain", title: chainTitle, sub: "실행 완료", state: "ok" };
  else if (signed) chain = { key: "chain", title: chainTitle, sub: "확인 중", state: "active" };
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
/** Human-readable value of one policy field (used by the rule catalog and summaries). */
export function policyValue(policy: SpendPolicy | null | undefined, field: string): string {
  if (!policy) return "—";
  const v = (policy as unknown as Record<string, unknown>)[field];
  switch (field) {
    case "max_per_tx_usd":
    case "daily_limit_usd":
      return formatUsd(v);
    case "monthly_limit_usd":
      return v ? formatUsd(v) : "제한 없음";
    case "require_approval_over_usd":
      if (v === null || v === undefined || v === "") return "사용 안 함";
      return Number(v) === 0 ? "모든 결제" : `${formatUsd(v)} 초과`;
    case "skill_rules": {
      const rules = (Array.isArray(v) ? v : []) as SkillRule[];
      if (!rules.length) return "없음";
      return rules
        .map((r) => `${r.match === "agent" ? r.value : `${r.value} 카테고리`} ${labelOf(POLICY_ACTION_LABEL, r.action)}${r.max_per_tx_usd ? ` (≤ ${formatUsd(r.max_per_tx_usd)})` : ""}`)
        .join(", ");
    }
    case "default_skill_action":
      return labelOf(POLICY_ACTION_LABEL, typeof v === "string" ? v : "allow");
    case "channel_rules": {
      const entries = Object.entries((v ?? {}) as Record<string, string>);
      return entries.length ? entries.map(([k, a]) => `${labelOf(CHANNEL_LABEL, k)} ${labelOf(POLICY_ACTION_LABEL, a)}`).join(", ") : "모두 허용";
    }
    case "time_window": {
      const w = v as TimeWindow | null | undefined;
      if (!w) return "제한 없음";
      const days = w.weekdays.length === 7 ? "매일" : w.weekdays.join(",") === "0,1,2,3,4" ? "평일" : w.weekdays.map((d) => "월화수목금토일"[d]).join("·");
      const hh = (h: number) => `${String(h).padStart(2, "0")}:00`;
      return `${days} ${hh(w.start_hour)}~${hh(w.end_hour)} (밖: ${w.outside === "approval" ? "승인" : "차단"})`;
    }
    case "min_remaining_sec":
    case "max_cart_ttl_sec":
    case "max_signature_validity_sec":
    case "velocity_window_sec":
      return typeof v === "number" ? formatDuration(v) : "—";
    case "velocity_max_tx":
      return typeof v === "number" ? `${v}건` : "—";
    default:
      if (typeof v === "boolean") return v ? "예" : "아니오";
      if (Array.isArray(v)) return v.length ? v.join(", ") : "제한 없음";
      return v === null || v === undefined || v === "" ? "—" : String(v);
  }
}

export function policyFieldLabel(field: string): string {
  return labelOf(POLICY_FIELD_LABEL, field);
}
