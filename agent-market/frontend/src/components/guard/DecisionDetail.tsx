// One guard decision in full: why it was allowed / blocked / parked, what was signed and what happened on-chain.
import { useEffect, useState, type ReactNode } from "react";
import { Link } from "react-router-dom";
import { api } from "../../api";
import { formatDateTime, timeAgo } from "../../lib/format";
import { usePolling } from "../../lib/hooks";
import { useSystem } from "../../lib/system";
import type { GuardDecision, PaymentHistoryEntry } from "../../types";
import { Hash } from "../Hash";
import { Money } from "../Money";
import { DecisionBadge, HspStatusBadge } from "../StatusBadge";
import { Alert, Badge, Button, KV, LinkButton, Modal, Spinner, cx } from "../ui";
import {
  blockingViolations,
  channelLabelOf,
  checksOf,
  counterparty,
  decisionTitle,
  isAwaitingApproval,
  isBlocked,
  isChainTx,
  isGatewayPayment,
  isLive,
  refundsOf,
  str,
  violationsOf,
} from "./decision";
import { ChannelBadge, ExecBadge, TxStatusBadge } from "./GuardBadges";
import { GuardCheckList, ViolationChips } from "./GuardCheckList";
import { GuardPipeline, HspStatusTrack } from "./GuardPipeline";
import { KIND_LABEL, PAYMENT_STATUS_LABEL, PURPOSE_LABEL, labelOf } from "./labels";
import { guardLink } from "./links";

function isHttpUrl(v: string): boolean {
  return /^https?:\/\/\S+$/i.test(v);
}

interface Links {
  flowUrl: (flowId?: string | null) => string;
  /** explorer JSON for a chain tx (sandbox only) */
  txUrl: (hash: string) => string | undefined;
}

function useExplorer(gatewayUrl?: string): Links {
  const sys = useSystem();
  const base = (gatewayUrl || sys.gatewayUrl).replace(/\/+$/, "");
  const sandbox = (sys.system?.hsp.mode ?? "sandbox") === "sandbox";
  return {
    flowUrl: (flowId) => (flowId ? `${base}/flow/${encodeURIComponent(flowId)}` : `${base}/`),
    txUrl: (hash) => (sandbox ? `${base}/sandbox/chain/txs/${encodeURIComponent(hash)}` : undefined),
  };
}

function Section({ title, meta, children, className }: { title: ReactNode; meta?: ReactNode; children: ReactNode; className?: string }) {
  return (
    <section className={cx("g-dd-section", className)}>
      <h3 className="g-dd-title">
        <span>{title}</span>
        {meta && <span className="g-dd-meta">{meta}</span>}
      </h3>
      {children}
    </section>
  );
}

function StateBanner({ d, onNavigate }: { d: GuardDecision; onNavigate?: () => void }) {
  let tone: "danger" | "warning" | "neutral" | "success" | "info";
  let icon: string;
  let title: string;
  let text: ReactNode = null;
  let extra: ReactNode = null;
  const summary = d.summary || null;

  if (isBlocked(d)) {
    const vs = blockingViolations(d);
    const all = vs.length ? vs : violationsOf(d);
    tone = "danger";
    icon = "⛔";
    title = "서명 단계에서 차단 — 서명 없음";
    text = (
      <>
        정책 위반 {all.length}건. 보관 키를 꺼내지 않았고 {d.kind === "transfer" ? "이체 승인(EIP-3009)" : "Payment Mandate(EIP-712)"}에 서명하지
        않았습니다. {d.kind === "transfer" ? "체인" : "HSP Gateway"}에는 아무것도 제출되지 않았습니다.
      </>
    );
    extra = all.length > 0 && <ViolationChips violations={all} max={8} />;
  } else if (isAwaitingApproval(d)) {
    tone = "warning";
    icon = "✋";
    title = "사람 승인 대기 — 아직 서명하지 않음";
    text = "승인 기준을 넘는 결제입니다. 사람이 승인하면 가드가 정책을 다시 검사한 뒤 서명·제출합니다. 대화 에이전트는 승인할 수 없습니다.";
    extra = d.approval_id && (
      <Link className="ext-link" to={guardLink({ tab: "approvals", approval: d.approval_id })} onClick={onNavigate}>
        승인 탭에서 처리 →
      </Link>
    );
  } else if (d.execution_status === "rejected") {
    tone = "neutral";
    icon = "🚫";
    title = "사람이 거절 — 서명 없음";
    text = "승인 요청이 거절되어 지갑 키를 사용하지 않았고 아무것도 제출하지 않았습니다.";
  } else if (d.execution_status === "expired") {
    tone = "neutral";
    icon = "⌛";
    title = "승인 대기 시간 초과 — 서명 없음";
    text = "정해진 시간 안에 승인되지 않아 결제하지 않았습니다.";
  } else if (d.execution_status === "failed") {
    tone = "danger";
    icon = "⚠️";
    title = "정책은 통과했지만 실행 실패";
    text = d.error ?? "Gateway 또는 체인에서 실행되지 않았습니다. 예약된 지출 한도는 해제됩니다.";
  } else if (d.execution_status === "executing") {
    tone = "info";
    icon = "⏳";
    title = "정책 통과 — 서명·제출 진행 중";
  } else if (d.result === "allow") {
    tone = "success";
    icon = "✅";
    title = d.signature ? "정책 통과 — 보관 키로 서명해 제출" : "정책 통과";
    text = d.approval_id ? "사람 승인을 거친 뒤 서명했습니다." : null;
  } else {
    tone = "info";
    icon = "ℹ️";
    title = labelOf({ deny: "차단", approval_required: "승인 필요" }, d.result, "가드 판단");
  }

  return (
    <div className={cx("g-banner", `is-${tone}`)}>
      <span className="g-banner-icon" aria-hidden="true">
        {icon}
      </span>
      <div className="g-banner-body">
        <p className="g-banner-title">{title}</p>
        {text && <p className="g-banner-text">{text}</p>}
        {extra}
        {summary && <p className="g-banner-summary">가드 요약 · {summary}</p>}
      </div>
    </div>
  );
}

function HistoryList({ history }: { history: PaymentHistoryEntry[] }) {
  return (
    <ol className="g-timeline" aria-label="HSP 결제 상태 이력">
      {history.map((h, i) => (
        <li key={`${h.status}-${i}`} className={h.status === "payment-failed" ? "is-fail" : undefined}>
          <span className="g-tl-dot" aria-hidden="true" />
          <span className="g-tl-status">{labelOf(PAYMENT_STATUS_LABEL, h.status)}</span>
          <time className="g-tl-time">{formatDateTime(h.at)}</time>
          {h.reason && <span className="g-tl-reason">{h.reason}</span>}
        </li>
      ))}
    </ol>
  );
}

function ExecutionSection({ d, links }: { d: GuardDecision; links: Links }) {
  const p = d.payment ?? null;
  if (!d.signature && !p && !d.tx_hash && !d.error) return null;
  return (
    <Section title={d.kind === "transfer" ? "온체인 이체" : "HSP 결제"} meta={<ExecBadge status={d.execution_status} />}>
      {isGatewayPayment(p) && (
        <>
          <div className="g-inline">
            <HspStatusBadge status={p.status} />
            {p.status_reason && <span className="muted small">{p.status_reason}</span>}
          </div>
          <HspStatusTrack status={p.status ?? ""} history={p.history} />
          <dl className="kv-grid kv-compact">
            <KV label="tx 해시">
              <Hash value={p.tx_signature ?? d.tx_hash} href={links.flowUrl(d.flow_id)} label="트랜잭션" head={10} tail={6} />
            </KV>
            {p.block_number != null && <KV label="블록">#{p.block_number}</KV>}
            {(p.pay_amount || p.order_amount) && (
              <KV label="결제 금액">
                <Money value={p.pay_amount ?? p.order_amount} /> <span className="muted">{p.token ?? d.token ?? ""}</span>
              </KV>
            )}
            {p.completed_at && <KV label="최종 확정">{formatDateTime(p.completed_at)}</KV>}
          </dl>
          {d.flow_id && (
            <a className="ext-link" href={links.flowUrl(d.flow_id)} target="_blank" rel="noopener noreferrer">
              HSP Gateway 탐색기에서 결제 흐름 보기 <span aria-hidden="true">↗</span>
            </a>
          )}
          {p.history && p.history.length > 0 && <HistoryList history={p.history} />}
        </>
      )}
      {isChainTx(p) && (
        <>
          <div className="g-inline">
            <TxStatusBadge status={p.status} />
            {typeof p.confirmations === "number" && p.confirmations > 0 && <span className="muted small">{p.confirmations} 확인</span>}
          </div>
          <dl className="kv-grid kv-compact">
            <KV label="tx 해시">
              <Hash value={p.hash} href={links.txUrl(p.hash)} label="트랜잭션" head={10} tail={6} />
            </KV>
            {p.block_number != null && <KV label="블록">#{p.block_number}</KV>}
            <KV label="금액">
              {p.value ?? "—"} {p.coin ?? ""}
            </KV>
            <KV label="보낸 주소">
              <Hash value={p.from_addr} label="보낸 주소" />
            </KV>
            <KV label="받는 주소">
              <Hash value={p.to_addr} label="받는 주소" />
            </KV>
            {p.fail_reason && <KV label="실패 사유">{p.fail_reason}</KV>}
          </dl>
        </>
      )}
      {!p && d.tx_hash && (
        <dl className="kv-grid kv-compact">
          <KV label="tx 해시">
            <Hash value={d.tx_hash} href={links.flowUrl(d.flow_id)} label="트랜잭션" head={10} tail={6} />
          </KV>
        </dl>
      )}
      {!p && !d.tx_hash && d.signature && !d.error && <Spinner size={12} label="결제 상태를 기다리는 중…" />}
      {d.error && (
        <Alert tone="danger" title="실행 오류">
          {d.error}
        </Alert>
      )}
    </Section>
  );
}

function renderValue(v: unknown): ReactNode {
  if (v === null || v === undefined || v === "") return <span className="muted">—</span>;
  if (typeof v === "string")
    return isHttpUrl(v) ? (
      <a className="g-break" href={v} target="_blank" rel="noopener noreferrer">
        {v}
      </a>
    ) : (
      <span className="g-break">{v}</span>
    );
  if (typeof v === "number" || typeof v === "boolean") return String(v);
  return <code className="mono-sm">{JSON.stringify(v)}</code>;
}

/** Full decision view (used inside DecisionModal). `onNavigate` closes the modal when a link is followed. */
export function DecisionDetail({ decision: d, gatewayUrl, onNavigate }: { decision: GuardDecision; gatewayUrl?: string; onNavigate?: () => void }) {
  const links = useExplorer(gatewayUrl);
  const checks = checksOf(d);
  const items = Array.isArray(d.items) ? d.items : [];
  const refunds = refundsOf(d);
  const ctx = d.context ?? {};
  const label = str(ctx.label);
  const tool = str(ctx.tool);
  const resource = str(ctx.resource);
  const url = str(ctx.url);
  const title = decisionTitle(d);
  const party = counterparty(d);
  const knownCtx = new Set(["label", "tool", "resource", "url", "refunds", "memo"]);
  const extraCtx = Object.entries(ctx).filter(([k, v]) => !knownCtx.has(k) && v !== null && v !== undefined && v !== "");

  return (
    <div className="g-dd">
      <header className="g-dd-head">
        <div className="g-dd-headline">
          <span className="g-dd-amount">
            <Money value={d.amount_usd} strong /> <span className="g-dd-token">{d.token ?? "USDC"}</span>
          </span>
          <span className="g-dd-what">
            {title}
            {party !== "—" && party !== title && <span className="muted"> → {party}</span>}
          </span>
        </div>
        <div className="g-dd-badges">
          <DecisionBadge result={d.result} />
          <ExecBadge status={d.execution_status} />
          <ChannelBadge channel={d.channel} label={d.channel_label} />
          {d.kind && d.kind !== "payment" && <Badge>{labelOf(KIND_LABEL, d.kind)}</Badge>}
        </div>
        <p className="g-dd-when">
          <time dateTime={d.created_at}>{formatDateTime(d.created_at)}</time> · {timeAgo(d.created_at)}
        </p>
      </header>

      <StateBanner d={d} onNavigate={onNavigate} />
      <GuardPipeline decision={d} />

      <div className="g-dd-grid">
        <Section title="정책 검사" meta={checks.length ? `${checks.filter((c) => c.ok).length}/${checks.length} 통과` : undefined} className="g-dd-checks">
          <GuardCheckList checks={checks} />
        </Section>

        <div className="g-dd-side">
          <Section title={d.kind === "transfer" ? "이체 요청" : "결제 의도 (Cart Mandate)"}>
            <dl className="kv-grid kv-compact">
              <KV label="가맹점">{d.merchant_name ?? "—"}</KV>
              <KV label="금액">
                <Money value={d.amount_usd} strong /> <span className="muted">{d.token ?? ""}</span>
              </KV>
              <KV label="수신 주소 (pay_to)">
                <Hash value={d.pay_to} label="수신 주소" head={8} tail={6} />
              </KV>
              <KV label="토큰 · 네트워크">
                {d.token ?? "—"} · {d.network ?? "—"}
              </KV>
              <KV label="Cart Mandate">
                <Hash value={d.cart_mandate_id} label="Cart Mandate ID" head={10} tail={4} />
              </KV>
              <KV label="HSP flow">
                <Hash value={d.flow_id} href={d.flow_id ? links.flowUrl(d.flow_id) : undefined} label="flow ID" head={10} tail={4} />
              </KV>
              <KV label="대화 세션">
                {d.session_id ? (
                  <Link to={`/chat/${encodeURIComponent(d.session_id)}`} onClick={onNavigate}>
                    {d.session_title || "대화 열기"}
                  </Link>
                ) : (
                  <span className="muted">—</span>
                )}
              </KV>
              <KV label="예산 범위 (scope)">{d.scope_id ? <code className="mono-sm">{d.scope_id}</code> : <span className="muted">—</span>}</KV>
              <KV label="채널">{channelLabelOf(d)}</KV>
              <KV label="에이전트">{d.agent ? <code className="mono-sm">{d.agent}</code> : <span className="muted">—</span>}</KV>
              <KV label="용도">{d.purpose ? labelOf(PURPOSE_LABEL, d.purpose) : <span className="muted">—</span>}</KV>
              {label && <KV label="요청 스킬">{label}</KV>}
              {tool && (
                <KV label="MCP 도구">
                  <code className="mono-sm">{tool}</code>
                </KV>
              )}
              {resource && (
                <KV label="리소스" className="g-kv-wide">
                  {renderValue(resource)}
                </KV>
              )}
              {url && (
                <KV label="요청 URL" className="g-kv-wide">
                  {renderValue(url)}
                </KV>
              )}
              {extraCtx.map(([k, v]) => (
                <KV key={k} label={<code>{k}</code>} className="g-kv-wide">
                  {renderValue(v)}
                </KV>
              ))}
            </dl>
            {items.length > 0 && (
              <table className="g-items">
                <caption className="sr-only">카트 항목</caption>
                <tbody>
                  {items.map((it, i) => (
                    <tr key={`${it.label}-${i}`}>
                      <td>
                        {it.label}
                        {it.fee && <span className="g-fee-tag">수수료</span>}
                      </td>
                      <td className="num">
                        <Money value={it.amount} />
                      </td>
                    </tr>
                  ))}
                  <tr className="g-items-total">
                    <td>결제 금액</td>
                    <td className="num">
                      <Money value={d.amount_usd} strong /> {d.token ?? ""}
                    </td>
                  </tr>
                </tbody>
              </table>
            )}
          </Section>

          <Section title={d.kind === "transfer" ? "지갑 서명 (EIP-3009)" : "지갑 서명 (EIP-712)"}>
            {d.signature ? (
              <dl className="kv-grid kv-compact">
                <KV label="Mandate 해시">
                  <Hash value={d.mandate_hash} label="Mandate 해시" head={10} tail={6} />
                </KV>
                <KV label="서명">
                  <Hash value={d.signature} label="서명" head={10} tail={6} />
                </KV>
                <KV label="서명 지갑">
                  <Hash value={d.payer} label="서명 지갑 주소" head={8} tail={6} />
                </KV>
              </dl>
            ) : (
              <p className="g-nosig">
                <span className={cx("g-nosig-tag", !isBlocked(d) && !isAwaitingApproval(d) && "is-pending")}>⊘ 서명 없음</span>
                <span className="muted small">
                  {isBlocked(d)
                    ? "정책 위반 — 보관 키를 꺼내지 않았습니다"
                    : d.execution_status === "rejected"
                      ? "승인 거절 — 키를 사용하지 않았습니다"
                      : d.execution_status === "expired"
                        ? "승인 시간 초과 — 키를 사용하지 않았습니다"
                        : isAwaitingApproval(d)
                          ? "사람 승인 후에 서명합니다"
                          : "아직 서명 전입니다"}
                </span>
              </p>
            )}
          </Section>

          <ExecutionSection d={d} links={links} />

          {refunds.length > 0 && (
            <Section title="환불" meta={`${refunds.length}건`}>
              <ul className="g-refunds">
                {refunds.map((r, i) => (
                  <li key={`${r.tx_hash}-${i}`}>
                    <span className="g-refund-amount">
                      <span aria-hidden="true">↩️</span> <Money value={r.amount_usd} strong />
                    </span>
                    <Hash value={r.tx_hash} href={r.tx_hash ? links.txUrl(r.tx_hash) : undefined} label="환불 트랜잭션" head={8} tail={6} />
                    <span className="muted small">{formatDateTime(r.at)}</span>
                  </li>
                ))}
              </ul>
              <p className="muted small">검증된 환불은 일일 한도와 세션 예산에 다시 반영됩니다.</p>
            </Section>
          )}

          <Section title="기록">
            <dl className="kv-grid kv-compact">
              <KV label="결정 ID">
                <Hash value={d.id || d.decision_id} label="결정 ID" head={10} tail={4} />
              </KV>
              <KV label="승인 ID">
                {d.approval_id ? (
                  <Link to={guardLink({ tab: "approvals", approval: d.approval_id })} onClick={onNavigate} title="승인 탭에서 보기">
                    <code className="mono-sm">{d.approval_id}</code>
                  </Link>
                ) : (
                  <span className="muted">—</span>
                )}
              </KV>
              <KV label="지갑">{d.wallet_label ?? <span className="muted">—</span>}</KV>
              <KV label="요청 시각">{formatDateTime(d.created_at)}</KV>
              {d.updated_at && d.updated_at !== d.created_at && <KV label="최종 갱신">{formatDateTime(d.updated_at)}</KV>}
            </dl>
          </Section>
        </div>
      </div>
    </div>
  );
}

/** Loads one decision by id (polling while it is still changing) and shows it in a wide modal. */
export function DecisionModal({
  id,
  onClose,
  gatewayUrl,
  showLogLink = true,
}: {
  id: string | null;
  onClose: () => void;
  gatewayUrl?: string;
  /** show a "결정 로그에서 보기" link (off on the guard page itself) */
  showLogLink?: boolean;
}) {
  const [live, setLive] = useState(true);
  const poll = usePolling(() => api.decision(id ?? ""), [id], { interval: live ? 3000 : null, enabled: !!id });
  const data = poll.data;
  const d = data && id && (data.id === id || data.decision_id === id) ? data : null;
  useEffect(() => {
    setLive(d ? isLive(d) : true);
  }, [d]);

  const failed = !d && !!poll.error;
  return (
    <Modal
      open={!!id}
      onClose={onClose}
      className="modal-wide"
      title={
        <span className="g-modal-title">
          <span aria-hidden="true">🛡</span> 가드 판단 상세
          {d && live && (
            <Badge tone="info" dot>
              실시간
            </Badge>
          )}
        </span>
      }
      footer={
        <>
          {showLogLink && id && (
            <LinkButton variant="ghost" to={guardLink({ tab: "decisions", decision: id })} onClick={onClose}>
              결정 로그에서 보기
            </LinkButton>
          )}
          <Button variant="secondary" onClick={onClose}>
            닫기
          </Button>
        </>
      }
    >
      {d ? (
        <DecisionDetail decision={d} gatewayUrl={gatewayUrl} onNavigate={onClose} />
      ) : failed ? (
        <Alert tone="danger" title="가드 결정을 불러오지 못했습니다">
          <p>{poll.error}</p>
          <div>
            <Button size="sm" variant="secondary" onClick={() => void poll.reload()}>
              다시 시도
            </Button>
          </div>
        </Alert>
      ) : (
        <div className="g-modal-loading">
          <Spinner label="가드 결정을 불러오는 중…" />
        </div>
      )}
    </Modal>
  );
}
