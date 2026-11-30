import type { AgentKind, CallStatus } from "../types";
import { Badge, type Tone } from "./ui";

const CALL_STATUS: Record<CallStatus, { label: string; tone: Tone }> = {
  running: { label: "진행 중", tone: "info" },
  succeeded: { label: "성공", tone: "success" },
  blocked: { label: "가드 차단", tone: "danger" },
  approval_pending: { label: "승인 대기", tone: "warning" },
  agent_failed: { label: "실행 실패·환불", tone: "danger" },
  price_exceeded: { label: "가격 상한 초과", tone: "danger" },
  payment_failed: { label: "결제 실패", tone: "danger" },
  error: { label: "오류", tone: "danger" },
  free: { label: "무료", tone: "neutral" },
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
  succeeded: { label: "성공", tone: "success" },
  running: { label: "실행 중", tone: "info" },
  failed: { label: "실패", tone: "danger" },
  refunded: { label: "환불 완료", tone: "warning" },
  refund_failed: { label: "환불 실패", tone: "danger" },
  payment_required: { label: "결제 대기", tone: "neutral" },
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
  allow: { label: "허용", tone: "success" },
  deny: { label: "차단", tone: "danger" },
  approval_required: { label: "승인 필요", tone: "warning" },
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
  "payment-required": { label: "결제 대기", tone: "neutral" },
  "payment-submitted": { label: "제출됨", tone: "info" },
  "payment-verified": { label: "서명 검증", tone: "info" },
  "payment-processing": { label: "처리 중", tone: "info" },
  "payment-included": { label: "블록 포함", tone: "success" },
  "payment-safe": { label: "안전 확정", tone: "success" },
  "payment-finalized": { label: "최종 확정", tone: "success" },
  "payment-failed": { label: "실패", tone: "danger" },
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
  executed: { label: "실행됨", tone: "success" },
  blocked: { label: "서명 차단", tone: "danger" },
  pending: { label: "대기", tone: "warning" },
  pending_approval: { label: "승인 대기", tone: "warning" },
  rejected: { label: "거절됨", tone: "danger" },
  failed: { label: "실패", tone: "danger" },
  not_executed: { label: "미실행", tone: "neutral" },
};

export function ExecutionBadge({ status }: { status: string | null | undefined }) {
  if (!status) return <span className="muted">—</span>;
  const s = EXECUTION[status] ?? { label: status, tone: "neutral" as Tone };
  return <Badge tone={s.tone}>{s.label}</Badge>;
}

const KIND: Record<AgentKind, { label: string; tone: Tone; title: string }> = {
  builtin: { label: "기본", tone: "accent", title: "마켓 기본 제공 에이전트" },
  python: { label: "Python", tone: "info", title: "업로드된 Python 코드 · 격리 샌드박스 실행" },
  http: { label: "API", tone: "warning", title: "공급자 HTTP 엔드포인트 (HMAC 서명 호출)" },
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
  const label = status === "executed" ? "지급 완료" : status === "blocked" ? "가드 차단" : status === "failed" ? "실패" : status;
  return (
    <Badge tone={tone} dot>
      {label}
    </Badge>
  );
}
