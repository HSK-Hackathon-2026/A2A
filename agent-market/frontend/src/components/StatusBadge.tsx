import type { AgentKind, CallStatus } from "../types";
import { Badge, type Tone } from "./ui";

const CALL_STATUS: Record<CallStatus, { label: string; tone: Tone }> = {
  running: { label: "In progress", tone: "info" },
  succeeded: { label: "Succeeded", tone: "success" },
  blocked: { label: "Blocked before signing", tone: "danger" },
  approval_pending: { label: "Awaiting approval", tone: "warning" },
  approval_timeout: { label: "Approval timed out", tone: "danger" },
  // the refund may be automatic or left to the operator: the refund line says which
  agent_failed: { label: "Agent failed", tone: "danger" },
  price_exceeded: { label: "Over max price", tone: "danger" },
  payment_failed: { label: "Payment failed", tone: "danger" },
  payment_unconfirmed: { label: "Waiting for HSP", tone: "warning" },
  over_credit_cap: { label: "Over the seller's price ceiling", tone: "danger" },
  error: { label: "Error", tone: "danger" },
  free: { label: "Free", tone: "neutral" },
};

export function callStatusInfo(status: string): { label: string; tone: Tone } {
  return CALL_STATUS[status as CallStatus] ?? { label: status, tone: "neutral" };
}

export function CallStatusBadge({ status }: { status: string }) {
  const s = callStatusInfo(status);
  return (
    <Badge tone={s.tone} dot>
      {s.label}
    </Badge>
  );
}

const INVOCATION_STATUS: Record<string, { label: string; tone: Tone }> = {
  succeeded: { label: "Succeeded", tone: "success" },
  running: { label: "Running", tone: "info" },
  failed: { label: "Failed", tone: "danger" },
  refunded: { label: "Refunded", tone: "warning" },
  refund_failed: { label: "Refund failed", tone: "danger" },
  payment_required: { label: "Awaiting payment", tone: "neutral" },
  /** paid at HSP but nobody collected the result; the operator refunds it */
  unredeemed: { label: "Paid · not collected", tone: "warning" },
  expired: { label: "Order expired", tone: "neutral" },
};

export function InvocationStatusBadge({ status }: { status: string }) {
  const s = INVOCATION_STATUS[status] ?? { label: status, tone: "neutral" as Tone };
  return (
    <Badge tone={s.tone} dot>
      {s.label}
    </Badge>
  );
}

const DECISION: Record<string, { label: string; tone: Tone }> = {
  allow: { label: "Allowed", tone: "success" },
  deny: { label: "Blocked", tone: "danger" },
  approval_required: { label: "Approval required", tone: "warning" },
};

export function DecisionBadge({ result }: { result: string | null | undefined }) {
  const s = DECISION[result ?? ""] ?? { label: result ?? "—", tone: "neutral" as Tone };
  return (
    <Badge tone={s.tone} dot>
      {s.label}
    </Badge>
  );
}

const HSP_STATUS: Record<string, { label: string; tone: Tone }> = {
  "payment-required": { label: "Awaiting payment", tone: "neutral" },
  "payment-submitted": { label: "Submitted", tone: "info" },
  "payment-verified": { label: "Signature verified", tone: "info" },
  "payment-processing": { label: "Processing", tone: "info" },
  "payment-included": { label: "In block", tone: "success" },
  "payment-safe": { label: "Safe", tone: "success" },
  "payment-finalized": { label: "Finalized", tone: "success" },
  "payment-failed": { label: "Failed", tone: "danger" },
};

export function HspStatusBadge({ status }: { status: string | null | undefined }) {
  if (!status) return <span className="muted">—</span>;
  const s = HSP_STATUS[status] ?? { label: status, tone: "neutral" as Tone };
  return (
    <Badge tone={s.tone} title={status}>
      {s.label}
      <span className="badge-sub">{status}</span>
    </Badge>
  );
}

const KIND: Record<AgentKind, { label: string; tone: Tone; title: string }> = {
  builtin: { label: "Built-in", tone: "accent", title: "Built-in market agent" },
  python: { label: "Python", tone: "info", title: "Uploaded Python code · runs in an isolated sandbox" },
  http: { label: "API", tone: "warning", title: "Provider HTTP endpoint (HMAC-signed calls)" },
};

export function KindBadge({ kind }: { kind: string }) {
  const s = KIND[kind as AgentKind] ?? { label: kind, tone: "neutral" as Tone, title: kind };
  return (
    <Badge tone={s.tone} title={s.title}>
      {s.label}
    </Badge>
  );
}

const SETTLEMENT_STATUS: Record<string, { label: string; tone: Tone }> = {
  executed: { label: "Paid out", tone: "success" },
  blocked: { label: "Blocked by guard", tone: "danger" },
  failed: { label: "Failed · not sent", tone: "danger" },
  rejected: { label: "Rejected", tone: "neutral" },
  approval: { label: "Awaiting approval", tone: "warning" },
  awaiting_approval: { label: "Awaiting approval", tone: "warning" },
  /** sent; no receipt seen yet (never re-sent) */
  unconfirmed: { label: "Sent · not confirmed", tone: "warning" },
  /** the guard gave no answer: the operator checks and resolves it */
  unknown: { label: "Outcome unknown", tone: "warning" },
  manual: { label: "Left to the operator", tone: "warning" },
};

/** Settlement statuses the operator can resolve by hand (sent / not sent). */
export const SETTLEMENT_OPEN = new Set(["approval", "unknown", "unconfirmed"]);

export function SettlementBadge({ status }: { status: string }) {
  const s = SETTLEMENT_STATUS[status] ?? { label: status, tone: "warning" as Tone };
  return (
    <Badge tone={s.tone} dot title={status}>
      {s.label}
    </Badge>
  );
}

export const REFUND_STATUS: Record<string, { label: string; tone: Tone }> = {
  executed: { label: "Refunded automatically", tone: "success" },
  unconfirmed: { label: "Refund sent · not confirmed", tone: "warning" },
  approval: { label: "Refund awaiting approval", tone: "warning" },
  /** the market holds no key for the receiving address (or no node): the operator refunds by hand */
  manual: { label: "Refund handled by the operator", tone: "warning" },
  failed: { label: "Refund failed", tone: "danger" },
};

export function refundStatusInfo(status: string | null | undefined): { label: string; tone: Tone } {
  return REFUND_STATUS[status ?? ""] ?? { label: status ? `Refund ${status}` : "Refund", tone: "danger" };
}

export function RefundBadge({ status }: { status: string | null | undefined }) {
  const s = refundStatusInfo(status);
  return (
    <Badge tone={s.tone} dot title={status ?? undefined}>
      {s.label}
    </Badge>
  );
}

/** The channel a call came in through (`client` on invocation rows). */
export const CLIENT_LABEL: Record<string, string> = {
  web: "Web console",
  a2a: "A2A",
  mcp: "MCP",
  openai: "OpenAI API",
  api: "HTTP API",
};
