// Visualises the x402 / HSP payment flow of one paid call:
// ① Cart Mandate(402) → ② 지출 정책 검사 → ③ 지갑 서명(EIP-712) → ④ HSP Gateway 온체인 → ⑤ 결과 수신
import { useState } from "react";
import { Link } from "react-router-dom";
import { errorMessage } from "../api";
import { formatClock, formatDateTime } from "../lib/format";
import { useToast } from "../lib/toast";
import type { PaymentEvent, StepKey } from "../types";
import { guardLink } from "./guard/links";
import { Hash, TxHash } from "./Hash";
import { Money } from "./Money";
import { CheckList, ViolationList } from "./PolicyChecks";
import { HspStatusBadge } from "./StatusBadge";
import { Button, cx, KV } from "./ui";

export interface StepDef {
  key: StepKey;
  label: string;
  short: string;
  desc: string;
}

export const PAYMENT_STEPS: StepDef[] = [
  { key: "mandate", label: "Cart Mandate (402)", short: "402", desc: "가맹점이 HTTP 402 와 함께 서명된 Cart Mandate 를 발행합니다" },
  { key: "guard", label: "지출 정책 검사", short: "정책", desc: "지출 가드가 한도·수신자·만료·가맹점 서명을 검사합니다" },
  { key: "sign", label: "지갑 서명 (EIP‑712)", short: "서명", desc: "보관 키로 Payment Mandate 에 EIP-712 서명합니다" },
  { key: "hsp", label: "HSP Gateway 온체인", short: "온체인", desc: "Gateway 가 서명을 검증하고 온체인에서 실행합니다" },
  { key: "result", label: "결과 수신", short: "결과", desc: "X-HSP-Payment 헤더로 재요청해 결과와 영수증을 받습니다" },
];

/** Same five steps as seen by an MCP client using the MandatePay extension (tools/call → payment-required → retry). */
export const MCP_PAYMENT_STEPS: StepDef[] = [
  { key: "mandate", label: "payment-required", short: "402", desc: "tools/call 에 서버가 x402 PaymentRequired + HSP Cart Mandate 로 응답합니다" },
  { key: "guard", label: "지출 정책 가드", short: "가드", desc: "가드가 한도·세션 예산·수신자·만료를 서명 전에 검사합니다" },
  { key: "sign", label: "지갑 서명 (EIP‑712)", short: "서명", desc: "정책을 통과하면 보관 지갑이 Payment Mandate 에 EIP-712 서명합니다" },
  { key: "hsp", label: "HSP 온체인 정산", short: "정산", desc: "HSP Gateway 가 서명을 검증하고 온체인에서 정산합니다" },
  { key: "result", label: "재호출 · 영수증", short: "결과", desc: "_meta 결제 증명과 함께 tools/call 을 재호출해 결과와 HSP 영수증을 받습니다" },
];

export type StepperVariant = "http" | "mcp";

export type NodeState = "pending" | "active" | "done" | "blocked" | "approval" | "failed" | "skipped";

export interface StepView {
  key: StepKey;
  label: string;
  short: string;
  desc: string;
  state: NodeState;
  last?: PaymentEvent;
  events: PaymentEvent[];
}

const STATE_TEXT: Record<NodeState, string> = {
  pending: "대기",
  active: "진행 중",
  done: "완료",
  blocked: "차단",
  approval: "승인 대기",
  failed: "실패",
  skipped: "건너뜀",
};

export function deriveSteps(
  events: PaymentEvent[],
  running: boolean,
  finalStatus?: string,
  steps: StepDef[] = PAYMENT_STEPS,
): StepView[] {
  const views: StepView[] = steps.map((s) => {
    const evs = events.filter((e) => e.step === s.key);
    const last = evs[evs.length - 1];
    let state: NodeState = "pending";
    if (last) state = last.status === "running" ? "active" : (last.status as NodeState);
    return { ...s, events: evs, last, state };
  });
  const halt = views.findIndex((v) => v.state === "blocked" || v.state === "failed");
  if (halt >= 0) {
    for (let i = halt + 1; i < views.length; i++) if (views[i].state === "pending") views[i].state = "skipped";
  } else if (running) {
    if (!views.some((v) => v.state === "active" || v.state === "approval")) {
      const i = views.findIndex((v) => v.state === "pending");
      if (i >= 0) views[i].state = "active";
    }
  } else {
    for (const v of views) {
      if (v.state === "active") v.state = finalStatus === "succeeded" ? "done" : "failed";
      else if (v.state === "pending") v.state = "skipped";
    }
  }
  return views;
}

function NodeGlyph({ state, index }: { state: NodeState; index: number }) {
  switch (state) {
    case "done":
      return <>✓</>;
    case "blocked":
      return <>✕</>;
    case "failed":
      return <>!</>;
    case "approval":
      return <>⏸</>;
    case "skipped":
      return <>–</>;
    case "active":
      return <span className="rail-spin" />;
    default:
      return <>{index + 1}</>;
  }
}

/** Horizontal progress rail (5 nodes). */
export function PaymentRail({ views, size = "md" }: { views: StepView[]; size?: "sm" | "md" }) {
  return (
    <ol className={cx("pay-rail", size === "sm" && "pay-rail-sm")} aria-label="결제 단계">
      {views.map((v, i) => (
        <li
          key={v.key}
          className={cx("rail-step", `is-${v.state}`)}
          aria-current={v.state === "active" || v.state === "approval" ? "step" : undefined}
          title={`${i + 1}. ${v.label} — ${STATE_TEXT[v.state]}`}
        >
          {i > 0 && <span className="rail-line" aria-hidden="true" />}
          <span className="rail-node" aria-hidden="true">
            <NodeGlyph state={v.state} index={i} />
          </span>
          <span className="rail-label">
            <span className="rail-label-long">{v.label}</span>
            <span className="rail-label-short">{v.short}</span>
          </span>
          <span className="sr-only">
            {i + 1}단계 {v.label}: {STATE_TEXT[v.state]}
          </span>
        </li>
      ))}
    </ol>
  );
}

export type ApprovalHandler = (approvalId: string, approve: boolean) => Promise<void>;

function ApprovalBox({ event, onDecide }: { event: PaymentEvent; onDecide?: ApprovalHandler }) {
  const toast = useToast();
  const [busy, setBusy] = useState<"approve" | "reject" | null>(null);
  const [decided, setDecided] = useState<"approve" | "reject" | null>(null);
  const decide = async (approve: boolean) => {
    if (!event.approval_id || !onDecide) return;
    setBusy(approve ? "approve" : "reject");
    try {
      await onDecide(event.approval_id, approve);
      setDecided(approve ? "approve" : "reject");
      toast.success(approve ? "승인했습니다 — 가드가 서명을 진행합니다" : "거절했습니다 — 결제가 차단됩니다");
    } catch (e) {
      toast.error(errorMessage(e));
    } finally {
      setBusy(null);
    }
  };
  return (
    <div className="flow-box flow-box-approval" role="group" aria-label="사람 승인 요청">
      <div className="flow-box-head">
        <span className="flow-box-icon" aria-hidden="true">
          ✋
        </span>
        <div>
          <p className="flow-box-title">사람 승인이 필요합니다</p>
          <p className="flow-box-text">{event.detail || "승인 기준 금액을 넘는 결제입니다."}</p>
        </div>
      </div>
      {onDecide && event.approval_id ? (
        decided ? (
          <p className="flow-box-note">{decided === "approve" ? "승인됨 — 서명·결제를 진행하는 중…" : "거절됨"}</p>
        ) : (
          <div className="flow-box-actions">
            <Button variant="success" size="sm" loading={busy === "approve"} disabled={!!busy} onClick={() => decide(true)}>
              승인하고 결제
            </Button>
            <Button variant="danger" size="sm" loading={busy === "reject"} disabled={!!busy} onClick={() => decide(false)}>
              거절
            </Button>
          </div>
        )
      ) : (
        <p className="flow-box-note">
          <Link to={guardLink({ tab: "approvals", approval: event.approval_id })}>지출 가드 · 승인</Link> 에서 처리할 수 있습니다.
        </p>
      )}
      {event.approval_id && (
        <p className="flow-box-meta">
          승인 요청 <Hash value={event.approval_id} label="승인 ID" head={8} tail={4} />
        </p>
      )}
    </div>
  );
}

function BlockedBox({ event }: { event: PaymentEvent }) {
  const priceCap = event.title.includes("상한");
  const rejected = event.title.includes("거절");
  return (
    <div className="flow-box flow-box-blocked" role="alert">
      <div className="flow-box-head">
        <span className="flow-box-icon" aria-hidden="true">
          🛡️
        </span>
        <div>
          <p className="flow-box-title">
            {priceCap
              ? "클라이언트 가격 상한 초과 — 결제 중단"
              : rejected
                ? "사람이 결제를 거절했습니다 — 지갑 키는 서명하지 않았습니다"
                : "서명 단계에서 차단 — 지갑 키는 서명하지 않았습니다"}
          </p>
          <p className="flow-box-text">{event.detail || event.title}</p>
        </div>
      </div>
      {event.violations && event.violations.length > 0 && <ViolationList violations={event.violations} />}
      {event.decision_id && (
        <p className="flow-box-meta">
          가드 결정 <Hash value={event.decision_id} label="결정 ID" head={8} tail={4} />
        </p>
      )}
    </div>
  );
}

function StepBody({
  view,
  onDecide,
  running,
  variant,
  hideBoxes,
}: {
  view: StepView;
  onDecide?: ApprovalHandler;
  running: boolean;
  variant: StepperVariant;
  hideBoxes: boolean;
}) {
  const e = view.last;
  const mcp = variant === "mcp";
  if (view.state === "skipped") {
    if (view.key === "sign") return <p className="step-note danger-text">서명하지 않음 — 키가 사용되지 않았습니다</p>;
    return <p className="step-note">진행되지 않음</p>;
  }
  if (view.state === "pending") return <p className="step-note">{view.desc}</p>;

  switch (view.key) {
    case "mandate":
      if (!e)
        return <p className="step-note">{mcp ? "tools/call → payment-required 응답 대기 중…" : "가맹점 API 호출 → HTTP 402 응답 대기 중…"}</p>;
      return (
        <>
          <dl className="kv-grid">
            <KV label="결제 금액">
              <Money value={e.amount} strong /> {e.token && <span className="muted">{e.token}</span>}
            </KV>
            <KV label="가맹점">{e.merchant ?? "—"}</KV>
            <KV label="네트워크">{e.network ?? "—"}</KV>
            <KV label="Cart Mandate">
              <Hash value={e.cart_mandate_id} label="Cart Mandate ID" head={10} tail={4} />
            </KV>
            <KV label="HSP flow">
              <TxHash hash={e.flow_id} flowId={e.flow_id} label="flow ID" />
            </KV>
            <KV label="만료">{formatDateTime(e.cart_expiry)}</KV>
          </dl>
          {e.items && e.items.length > 0 && (
            <ul className="cart-items">
              {e.items.map((it, i) => (
                <li key={i}>
                  <span>{it.label}</span>
                  <Money value={it.amount} />
                </li>
              ))}
            </ul>
          )}
        </>
      );
    case "guard":
      if (view.state === "active") return <p className="step-note">지출 가드가 정책 규칙을 검사하고 있습니다…</p>;
      if (view.state === "approval" && e)
        return hideBoxes ? (
          <p className="step-note warning-text">{e.detail ?? "사람 승인 대기"} — 카드의 승인 패널에서 처리하세요</p>
        ) : (
          <ApprovalBox event={e} onDecide={running ? onDecide : undefined} />
        );
      if (view.state === "blocked" && e)
        return hideBoxes ? (
          <p className="step-note danger-text">
            {e.title} — {e.detail ?? "정책 위반"}
          </p>
        ) : (
          <BlockedBox event={e} />
        );
      return (
        <>
          <p className="step-note success-text">{e?.detail ?? "정책 검사 통과"}</p>
          {e?.checks && <CheckList checks={e.checks} />}
        </>
      );
    case "sign":
      if (view.state === "active") return <p className="step-note">보관 키로 Payment Mandate 에 서명하는 중…</p>;
      return (
        <dl className="kv-grid">
          <KV label="결제자 지갑">
            <Hash value={e?.payer} label="결제자 주소" />
          </KV>
          <KV label="Mandate 해시">
            <Hash value={e?.mandate_hash} label="Mandate 해시" head={10} tail={6} />
          </KV>
          <KV label="EIP-712 서명">
            <code className="mono-sm">{e?.signature ?? "—"}</code>
          </KV>
        </dl>
      );
    case "hsp":
      if (view.state === "active") return <p className="step-note">Gateway 가 서명을 검증하고 트랜잭션을 실행하는 중…</p>;
      if (view.state === "failed") return <p className="step-note danger-text">{e?.detail ?? "HSP 결제 실패"}</p>;
      return (
        <dl className="kv-grid">
          <KV label="HSP 상태">
            <HspStatusBadge status={e?.hsp_status} />
          </KV>
          <KV label="트랜잭션">
            <TxHash hash={e?.tx_hash} flowId={e?.flow_id} />
          </KV>
          <KV label="블록">{e?.block_number ?? "—"}</KV>
        </dl>
      );
    case "result":
      if (view.state === "active")
        return (
          <p className="step-note">
            {mcp ? "결제 증명(_meta payment)과 함께 tools/call 재호출 → 스킬 실행 중…" : "결제 확인 → 에이전트 실행 중… (X-HSP-Payment 재요청)"}
          </p>
        );
      if (view.state === "failed")
        return <p className="step-note danger-text">{e?.title ?? "결과 실패"} — 결제 금액은 자동 환불 절차를 밟습니다</p>;
      return (
        <p className="step-note success-text">
          {mcp ? "CallToolResult · 결과와 HSP 영수증(_meta) 수신" : `HTTP ${e?.http_status ?? 200} · 결과와 영수증 수신`}{" "}
          {e?.tx_hash && <TxHash hash={e.tx_hash} />}
        </p>
      );
    default:
      return null;
  }
}

/**
 * Payment stepper for a call. `running` animates the next pending step; `onDecide` enables
 * approve/reject buttons when the guard parks the payment for human approval.
 */
export function PaymentStepper({
  events,
  running,
  finalStatus,
  compact = false,
  onDecide,
  variant = "http",
  hideBoxes = false,
}: {
  events: PaymentEvent[];
  running: boolean;
  finalStatus?: string;
  compact?: boolean;
  onDecide?: ApprovalHandler;
  /** "mcp": labels for MCP tools/call + MandatePay instead of the HTTP 402 flow. */
  variant?: StepperVariant;
  /** Do not render the built-in approval/blocked boxes (the caller shows its own). */
  hideBoxes?: boolean;
}) {
  const [expanded, setExpanded] = useState(false);
  const views = deriveSteps(events, running, finalStatus, variant === "mcp" ? MCP_PAYMENT_STEPS : PAYMENT_STEPS);
  const showDetails = !compact || expanded;
  const guard = views[1];
  const approvalEvent = guard.state === "approval" ? guard.last : undefined;
  const blockedEvent = guard.state === "blocked" ? guard.last : undefined;

  return (
    <div className={cx("stepper", compact && "stepper-compact")}>
      <PaymentRail views={views} size={compact ? "sm" : "md"} />
      {!showDetails && !hideBoxes && approvalEvent && <ApprovalBox event={approvalEvent} onDecide={running ? onDecide : undefined} />}
      {!showDetails && !hideBoxes && blockedEvent && <BlockedBox event={blockedEvent} />}
      {showDetails && (
        <ol className="step-list">
          {views.map((v, i) => (
            <li key={v.key} className={cx("step-item", `is-${v.state}`)}>
              <div className="step-head">
                <span className="step-num" aria-hidden="true">
                  {i + 1}
                </span>
                <span className="step-title">{v.label}</span>
                <span className={cx("step-state", `is-${v.state}`)}>{STATE_TEXT[v.state]}</span>
                {v.last?.at && <time className="step-time">{formatClock(v.last.at)}</time>}
              </div>
              <div className="step-body">
                <StepBody view={v} onDecide={onDecide} running={running} variant={variant} hideBoxes={hideBoxes} />
              </div>
            </li>
          ))}
        </ol>
      )}
      {compact && (
        <button type="button" className="link-btn stepper-toggle" aria-expanded={expanded} onClick={() => setExpanded((x) => !x)}>
          {expanded ? "▾ 결제 단계 접기" : "▸ 결제 단계 자세히"}
        </button>
      )}
    </div>
  );
}
