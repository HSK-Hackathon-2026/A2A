import type { AgentKind, CallStatus } from "../types";
import { Badge, type Tone } from "./ui";

const CALL_STATUS: Record<CallStatus, { label: string; tone: Tone }> = {
  running: { label: "In progress", tone: "info" },
  succeeded: { label: "Succeeded", tone: "success" },
  blocked: { label: "Blocked by guard", tone: "danger" },
  approval_pending: { label: "Awaiting approval", tone: "warning" },
  agent_failed: { label: "Failed · refunded", tone: "danger" },
  price_exceeded: { label: "Price cap exceeded", tone: "danger" },
  payment_failed: { label: "Payment failed", tone: "danger" },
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

const EXECUTION: Record<string, { label: string; tone: Tone }> = {
  executed: { label: "Executed", tone: "success" },
  blocked: { label: "Signing blocked", tone: "danger" },
  pending: { label: "Pending", tone: "warning" },
  pending_approval: { label: "Awaiting approval", tone: "warning" },
  rejected: { label: "Rejected", tone: "danger" },
  failed: { label: "Failed", tone: "danger" },
  not_executed: { label: "Not executed", tone: "neutral" },
};

export function ExecutionBadge({ status }: { status: string | null | undefined }) {
  if (!status) return <span className="muted">—</span>;
  const s = EXECUTION[status] ?? { label: status, tone: "neutral" as Tone };
  return <Badge tone={s.tone}>{s.label}</Badge>;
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

export function SettlementBadge({ status }: { status: string }) {
  const tone: Tone = status === "executed" ? "success" : status === "blocked" || status === "failed" ? "danger" : "warning";
  const label = status === "executed" ? "Paid out" : status === "blocked" ? "Blocked by guard" : status === "failed" ? "Failed" : status;
  return (
    <Badge tone={tone} dot>
      {label}
    </Badge>
  );
}
