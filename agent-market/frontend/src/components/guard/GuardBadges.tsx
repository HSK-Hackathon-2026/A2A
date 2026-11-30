// Small status badges for the spend guard (every state carries a text label, never color alone).
import { Badge, cx } from "../ui";
import { APPROVAL_STATUS, CHANNEL_ICON, CHANNEL_LABEL, EXEC_STATUS, SEVERITY_LABEL, TX_STATUS, infoOf, labelOf } from "./labels";

export function ExecBadge({ status }: { status: string | null | undefined }) {
  if (!status) return <span className="muted">—</span>;
  const s = infoOf(EXEC_STATUS, status);
  return (
    <Badge tone={s.tone} dot title={status}>
      {s.label}
    </Badge>
  );
}

export function ApprovalStatusBadge({ status }: { status: string | null | undefined }) {
  const s = infoOf(APPROVAL_STATUS, status);
  return (
    <Badge tone={s.tone} dot>
      {s.label}
    </Badge>
  );
}

export function TxStatusBadge({ status }: { status: string | null | undefined }) {
  if (!status) return <span className="muted">—</span>;
  const s = infoOf(TX_STATUS, status);
  return (
    <Badge tone={s.tone} dot>
      {s.label}
    </Badge>
  );
}

/** Severity of a failed rule (차단 / 승인 필요 / 정보) or "통과" for a passed one. */
export function SeverityBadge({ severity, passed = false }: { severity: string; passed?: boolean }) {
  if (passed) return <Badge className="g-sev is-pass">통과</Badge>;
  const tone = severity === "block" ? "danger" : severity === "approval" ? "warning" : "neutral";
  return (
    <Badge tone={tone} className="g-sev">
      {labelOf(SEVERITY_LABEL, severity)}
    </Badge>
  );
}

export function ChannelBadge({ channel, label, className }: { channel: string | null | undefined; label?: string | null; className?: string }) {
  const text = label || labelOf(CHANNEL_LABEL, channel, "기타");
  return (
    <span className={cx("g-channel", className)} title={`요청 채널: ${text}`}>
      <span aria-hidden="true">{CHANNEL_ICON[channel ?? ""] ?? "•"}</span>
      {text}
    </span>
  );
}

export function GuardModeBadge({ mode, embedded }: { mode: string | null | undefined; embedded?: boolean }) {
  const live = !!mode && mode !== "sandbox";
  return (
    <span className="g-mode-badges">
      <Badge tone={live ? "success" : "info"} title={`HSP 정산 모드: ${mode ?? "sandbox"}`}>
        {live ? "LIVE" : "SANDBOX"}
      </Badge>
      {embedded !== false && (
        <Badge tone="accent" title="가드는 Agent Market 백엔드 안에서 실행됩니다 (별도 서비스 없음)">
          내장 가드
        </Badge>
      )}
    </span>
  );
}
