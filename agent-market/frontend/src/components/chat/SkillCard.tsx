// "스킬 구매 카드": one paid MCP tools/call inside the chat — MandatePay stepper, human approval,
// guard block reasons (with the full guard decision one click away), result preview and the HSP receipt.
import { useState } from "react";
import { Link } from "react-router-dom";
import { errorMessage } from "../../api";
import { formatDateTime, formatMs } from "../../lib/format";
import { useNow } from "../../lib/hooks";
import { toMicro } from "../../lib/pricing";
import { useSystem } from "../../lib/system";
import { useToast } from "../../lib/toast";
import type { MpDecision, MpReceipt, MpViolation, PaymentEvent, PolicyCheck, Receipt } from "../../types";
import { RefundView } from "../CallOutcome";
import { Hash } from "../Hash";
import { Money } from "../Money";
import { PaymentStepper } from "../PaymentStepper";
import { ViolationList } from "../PolicyChecks";
import { ResultView } from "../ResultView";
import { HspStatusBadge } from "../StatusBadge";
import { guardLink } from "../guard/links";
import { Badge, Button, cx, KV } from "../ui";
import { argsPreview, mpStatusInfo, skillStatus, type SkillItem } from "./thread";

export type DecideHandler = (approvalId: string, approve: boolean) => Promise<void>;
export type ShowDecisionHandler = (decisionId: string) => void;

const ICONS: Record<string, string> = {
  "image-gen": "🎨",
  "sketch-image": "✏️",
  translator: "🌐",
  "translator-lite": "💬",
  "web-search": "🔎",
  summarizer: "📝",
  "word-stats": "📊",
  "unit-converter": "📏",
};

const BLOCK_TITLES: Record<string, string> = {
  spend_policy_blocked: "서명 단계에서 차단됨 · 서명 없음",
  blocked: "서명 단계에서 차단됨 · 서명 없음",
  approval_rejected: "사람이 결제를 거절함 · 서명 없음",
  approval_timeout: "승인 대기 시간 초과 · 서명 없음",
  price_exceeded: "가격 상한 초과 · 결제하지 않음",
};

const MODE_LABEL: Record<string, string> = {
  native: "MandatePay native",
  x402: "x402 호환",
  delegated: "delegated",
};

function lastOf(payments: PaymentEvent[], step: string): PaymentEvent | undefined {
  for (let i = payments.length - 1; i >= 0; i--) if (payments[i].step === step) return payments[i];
  return undefined;
}

function toChecks(list: (MpViolation | PolicyCheck)[] | null | undefined): PolicyCheck[] {
  return (list ?? []).map((v) => ({
    code: v.code,
    name: v.name || v.code,
    ok: false,
    severity: v.severity ?? (v.code === "APPROVAL_THRESHOLD" ? "approval" : "block"),
    detail: v.detail ?? "",
  }));
}

/** Guard decision behind this call: final result, then the latest step that carries one, then the approval event. */
function decisionIdOf(item: SkillItem): string | null {
  const fromResult = item.result?.decision?.decisionId;
  if (fromResult) return fromResult;
  for (let i = item.payments.length - 1; i >= 0; i--) {
    const id = item.payments[i].decision_id;
    if (id) return id;
  }
  return item.approval?.decision_id ?? item.legacy?.decision?.decision_id ?? null;
}

function legacyReceipt(r: Receipt | null | undefined): MpReceipt | null {
  if (!r) return null;
  return {
    paymentId: r.payment_id ?? null,
    flowId: r.flow_id ?? null,
    merchant: r.merchant ?? null,
    amountUsd: r.amount,
    asset: r.token ?? null,
    network: r.network ?? null,
    payTo: r.pay_to ?? null,
    payer: r.payer ?? null,
    cartMandateId: r.cart_mandate_id ?? null,
    status: r.status ?? null,
    txHash: r.tx_hash ?? null,
    paidAt: r.paid_at ?? null,
  };
}

function ApprovalPanel({
  item,
  guard,
  onDecide,
}: {
  item: SkillItem;
  guard: PaymentEvent | undefined;
  onDecide?: DecideHandler;
}) {
  const toast = useToast();
  const [busy, setBusy] = useState<"approve" | "reject" | null>(null);
  const [decided, setDecided] = useState<"approve" | "reject" | null>(null);
  const now = useNow(1000);
  const a = item.approval;
  const approvalId = a?.approval_id ?? guard?.approval_id ?? null;
  const amount = a?.amount_usd ?? guard?.amount ?? null;
  const waitSec = a?.wait_sec ?? ((guard as { wait_sec?: number } | undefined)?.wait_sec ?? 180);
  const atMs = a?.at ? Date.parse(a.at) : guard?.at ? Date.parse(guard.at) : NaN;
  const received = a?.receivedAt ?? now;
  const start = Number.isFinite(atMs) && atMs <= received ? atMs : received;
  const left = Math.max(0, Math.round((start + waitSec * 1000 - now) / 1000));
  const pct = waitSec > 0 ? Math.min(100, (left / waitSec) * 100) : 0;

  const decide = async (approve: boolean) => {
    if (!approvalId || !onDecide) return;
    setBusy(approve ? "approve" : "reject");
    try {
      await onDecide(approvalId, approve);
      setDecided(approve ? "approve" : "reject");
      toast.success(approve ? "승인했습니다 — 가드가 서명·정산을 진행합니다" : "거절했습니다 — 지갑 키는 서명하지 않습니다");
    } catch (e) {
      toast.error(errorMessage(e));
    } finally {
      setBusy(null);
    }
  };

  return (
    <div className="flow-box flow-box-approval approval-panel" role="group" aria-label="사람 승인 요청">
      <div className="flow-box-head">
        <span className="flow-box-icon" aria-hidden="true">
          ✋
        </span>
        <div>
          <p className="flow-box-title">
            사람 승인이 필요합니다 {amount && <Money value={amount} strong />}
          </p>
          <p className="flow-box-text">{a?.summary ?? guard?.detail ?? "지출 정책의 승인 기준을 넘는 결제입니다."}</p>
        </div>
      </div>
      <div className="approval-timer" aria-label={`승인 대기 남은 시간 ${left}초`}>
        <span className="approval-timer-bar" aria-hidden="true">
          <span style={{ width: `${pct}%` }} />
        </span>
        <span className="approval-timer-text">
          {left > 0 ? `${Math.floor(left / 60)}:${String(left % 60).padStart(2, "0")} 남음` : "대기 시간 종료 — 결과 확인 중…"}
        </span>
      </div>
      {decided ? (
        <p className="flow-box-note">
          {decided === "approve" ? "승인됨 — 에이전트가 이어서 서명·정산을 진행합니다…" : "거절됨 — 결제 없이 종료됩니다…"}
        </p>
      ) : onDecide && approvalId ? (
        <div className="flow-box-actions">
          <Button variant="success" size="sm" loading={busy === "approve"} disabled={!!busy || left === 0} onClick={() => decide(true)}>
            승인하고 결제
          </Button>
          <Button variant="danger" size="sm" loading={busy === "reject"} disabled={!!busy || left === 0} onClick={() => decide(false)}>
            거절
          </Button>
        </div>
      ) : (
        <p className="flow-box-note">
          <Link to={guardLink({ tab: "approvals", approval: approvalId })}>지출 가드 · 승인</Link> 에서 처리할 수 있습니다.
        </p>
      )}
      <p className="flow-box-meta">
        승인 요청 <Hash value={approvalId} label="승인 ID" head={8} tail={4} /> · 에이전트가 최대 {waitSec}초 기다린 뒤 계속합니다
      </p>
    </div>
  );
}

function BlockedPanel({
  status,
  decision,
  guard,
  error,
  decisionId,
  onShowDecision,
}: {
  status: string;
  decision: MpDecision | null | undefined;
  guard: PaymentEvent | undefined;
  error: string | null | undefined;
  decisionId: string | null;
  onShowDecision?: ShowDecisionHandler;
}) {
  const violations = toChecks(decision?.violations?.length ? decision.violations : guard?.violations);
  return (
    <div className="flow-box flow-box-blocked" role="alert">
      <div className="flow-box-head">
        <span className="flow-box-icon" aria-hidden="true">
          🛡️
        </span>
        <div>
          <p className="flow-box-title">{BLOCK_TITLES[status] ?? "결제되지 않음 · 서명 없음"}</p>
          <p className="flow-box-text">{decision?.summary ?? guard?.detail ?? error ?? "지출 정책 가드가 결제를 허용하지 않았습니다."}</p>
        </div>
      </div>
      {violations.length > 0 && <ViolationList violations={violations} />}
      <p className="flow-box-meta">
        {decisionId && (
          <>
            가드 결정 <Hash value={decisionId} label="결정 ID" head={8} tail={4} /> ·
          </>
        )}{" "}
        지갑 서명 {decision?.signed ? "있음" : "없음"} · 온체인 결제 없음
        {decisionId && onShowDecision && (
          <button type="button" className="link-btn flow-box-link" onClick={() => onShowDecision(decisionId)} aria-haspopup="dialog">
            왜 차단됐나요? →
          </button>
        )}
      </p>
    </div>
  );
}

function ReceiptBox({ receipt, flowFallback }: { receipt: MpReceipt; flowFallback: (flowId?: string | null) => string }) {
  const [open, setOpen] = useState(false);
  const verify = receipt.verifyUrl || (receipt.flowId ? flowFallback(receipt.flowId) : null);
  return (
    <div className="receipt receipt-compact">
      <div className="receipt-line">
        <span className="receipt-title">
          <span aria-hidden="true">🧾</span> HSP 영수증
        </span>
        <Money value={receipt.amountUsd} strong />
        <span className="muted small">{receipt.asset ?? receipt.currency ?? "USDC"}</span>
        <HspStatusBadge status={receipt.status} />
        <span className="receipt-tx">
          tx <Hash value={receipt.txHash} href={verify ?? undefined} label="트랜잭션" head={8} tail={6} />
        </span>
        <button type="button" className="link-btn" aria-expanded={open} onClick={() => setOpen((v) => !v)}>
          {open ? "접기" : "자세히"}
        </button>
      </div>
      {open && (
        <dl className="kv-grid kv-compact">
          <KV label="가맹점">{receipt.merchant ?? "—"}</KV>
          <KV label="결제자">
            <Hash value={receipt.payer} label="결제자 주소" />
          </KV>
          <KV label="수신 주소">
            <Hash value={receipt.payTo} label="수신 주소" />
          </KV>
          <KV label="네트워크">{receipt.network ?? "—"}</KV>
          <KV label="Cart Mandate">
            <Hash value={receipt.cartMandateId} label="Cart Mandate ID" head={10} tail={4} />
          </KV>
          <KV label="HSP payment">
            <Hash value={receipt.paymentId} label="payment ID" head={10} tail={4} />
          </KV>
          <KV label="결제 시각">{formatDateTime(receipt.paidAt)}</KV>
        </dl>
      )}
      {verify && (
        <a className="ext-link" href={verify} target="_blank" rel="noopener noreferrer">
          HSP Gateway 탐색기에서 검증 <span aria-hidden="true">↗</span>
        </a>
      )}
    </div>
  );
}

export function SkillCard({
  item,
  live,
  focused,
  onDecide,
  onInspect,
  onShowDecision,
}: {
  item: SkillItem;
  live: boolean;
  focused?: boolean;
  onDecide?: DecideHandler;
  onInspect?: (callId: string) => void;
  /** opens the guard decision (DecisionDetail) behind this payment */
  onShowDecision?: ShowDecisionHandler;
}) {
  const { flowUrl } = useSystem();
  const status = skillStatus(item, live);
  const info = mpStatusInfo(status);
  const r = item.result;
  const legacy = item.legacy;
  const running = live && !r && !legacy;
  const mandate = lastOf(item.payments, "mandate");
  const guard = lastOf(item.payments, "guard");
  const receipt = r?.receipt ?? legacyReceipt(legacy?.receipt);
  const amount = receipt?.amountUsd ?? mandate?.amount ?? null;
  const agentId = item.agentId ?? legacy?.agent?.id ?? null;
  const icon = legacy?.agent?.icon ?? (agentId ? ICONS[agentId] : undefined) ?? "🧩";
  const name = item.title ?? legacy?.agent?.name ?? agentId ?? item.tool;
  const awaitingApproval = running && guard?.status === "approval";
  const blockedStatus = status in BLOCK_TITLES;
  const decision = r?.decision ?? null;
  const decisionId = decisionIdOf(item);
  const result = r ? (r.status === "succeeded" ? r.result : undefined) : legacy?.status === "succeeded" ? legacy.result : undefined;
  const refund = r?.refund ?? legacy?.refund ?? null;
  const errorText = r && r.status !== "succeeded" && !blockedStatus ? (r.error ?? null) : legacy && legacy.status !== "succeeded" ? legacy.error : null;
  const priceList = item.price?.list ?? [];
  const chosen = mandate?.amount ? toMicro(String(mandate.amount)) : null;
  const kicker = running
    ? awaitingApproval
      ? "사람 승인 대기 · MCP tools/call"
      : "스킬 구매 중 · MCP tools/call"
    : status === "succeeded"
      ? "구매한 스킬"
      : status === "execution_failed" || status === "agent_failed"
        ? "결제 후 실행 실패 · 자동 환불"
        : status === "interrupted"
          ? "중단된 호출"
          : "결제되지 않은 호출";

  return (
    <article className={cx("call-card", "skill-card", `call-${running ? "running" : status}`, focused && "is-focused")} aria-label={`${name} 스킬 구매`}>
      <header className="call-card-head">
        <span className="call-icon" aria-hidden="true">
          {icon}
        </span>
        <div className="call-title">
          <span className="call-kicker">{kicker}</span>
          <span className="call-name">
            {agentId ? <Link to={`/agents/${encodeURIComponent(agentId)}`}>{name}</Link> : <span>{name}</span>}
            {item.tool && <code className="mono-sm muted">{item.tool}</code>}
          </span>
        </div>
        <div className="call-head-right">
          {amount && <Money value={amount} strong />}
          <Badge tone={info.tone} dot>
            {info.label}
          </Badge>
        </div>
      </header>

      {item.args && Object.keys(item.args).length > 0 && (
        <p className="call-input" title={JSON.stringify(item.args)}>
          <span className="muted">입력</span> {argsPreview(item.args)}
        </p>
      )}

      {priceList.length > 0 && (
        <ul className="price-chips" aria-label="스킬 가격표 (수수료 포함)">
          {priceList.map((row, i) => {
            const active = chosen !== null && toMicro(String(row.total)) === chosen;
            return (
              <li key={`${row.label}-${i}`} className={active ? "price-chip active" : "price-chip"} aria-current={active || undefined}>
                <span>{row.label}</span> <Money value={row.total} />
              </li>
            );
          })}
        </ul>
      )}

      <PaymentStepper events={item.payments} running={running} finalStatus={status} compact variant="mcp" hideBoxes />

      {awaitingApproval && <ApprovalPanel item={item} guard={guard} onDecide={onDecide} />}
      {!running && blockedStatus && (
        <BlockedPanel
          status={status}
          decision={decision}
          guard={guard}
          error={r?.error ?? legacy?.error}
          decisionId={decisionId}
          onShowDecision={onShowDecision}
        />
      )}

      {result !== undefined && result !== null && (
        <div className="call-result">
          <ResultView result={result} compact />
        </div>
      )}
      {errorText && <p className="call-error">{errorText}</p>}
      {refund && <RefundView refund={refund} />}
      {receipt?.amountUsd && <ReceiptBox receipt={receipt} flowFallback={flowUrl} />}

      {(r || legacy || onInspect || (decisionId && onShowDecision)) && (
        <footer className="call-card-foot">
          {r?.mode && <Badge tone="accent">{MODE_LABEL[r.mode] ?? r.mode}</Badge>}
          {legacy && <Badge>HTTP x402 (이전 방식)</Badge>}
          {(r?.duration_ms ?? legacy?.duration_ms) != null && <span>실행 {formatMs(r?.duration_ms ?? legacy?.duration_ms)}</span>}
          {r?.settlement?.success !== undefined && (
            <span className="muted">x402 settlement {r.settlement.success ? "success" : "failed"}</span>
          )}
          {(decisionId && onShowDecision) || (onInspect && !legacy) ? (
            <span className="call-foot-actions">
              {decisionId && onShowDecision && (
                <button type="button" className="link-btn" onClick={() => onShowDecision(decisionId)} aria-haspopup="dialog">
                  <span aria-hidden="true">🛡</span> 가드 판단 보기
                </button>
              )}
              {onInspect && !legacy && (
                <button type="button" className="link-btn" onClick={() => onInspect(item.callId)}>
                  프로토콜 로그 보기 →
                </button>
              )}
            </span>
          ) : null}
        </footer>
      )}
    </article>
  );
}
