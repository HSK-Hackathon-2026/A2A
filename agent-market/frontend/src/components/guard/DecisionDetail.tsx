// One guard decision in full: why it was allowed / blocked / parked, what was signed and what happened on-chain.
import { useEffect, useState, type ReactNode } from "react";
import { Link } from "react-router-dom";
import { delegoChat } from "../../lib/service";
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
    title = "Blocked at signing — not signed";
    text = (
      <>
        Policy violations: {all.length}. The custodied key was not used and the{" "}
        {d.kind === "transfer" ? "transfer authorization (EIP-3009)" : "Payment Mandate (EIP-712)"} was not signed. Nothing was submitted to{" "}
        {d.kind === "transfer" ? "the chain" : "HSP Gateway"}.
      </>
    );
    extra = all.length > 0 && <ViolationChips violations={all} max={8} />;
  } else if (isAwaitingApproval(d)) {
    tone = "warning";
    icon = "✋";
    title = "Waiting for human approval — not signed yet";
    text = "This payment is over the approval threshold. Once a person approves, the guard re-checks the policy, then signs and submits. The chat agent cannot approve it.";
    extra = d.approval_id && (
      <Link className="ext-link" to={guardLink({ tab: "approvals", approval: d.approval_id })} onClick={onNavigate}>
        Handle it in the Approvals tab →
      </Link>
    );
  } else if (d.execution_status === "rejected") {
    tone = "neutral";
    icon = "🚫";
    title = "Rejected by a person — not signed";
    text = "The approval request was rejected, so the wallet key was not used and nothing was submitted.";
  } else if (d.execution_status === "expired") {
    tone = "neutral";
    icon = "⌛";
    title = "Approval timed out — not signed";
    text = "It was not approved in time, so no payment was made.";
  } else if (d.execution_status === "failed") {
    tone = "danger";
    icon = "⚠️";
    title = "Passed the policy, but execution failed";
    text = d.error ?? "It was not executed by the Gateway or on chain. The reserved spend is released.";
  } else if (d.execution_status === "executing") {
    tone = "info";
    icon = "⏳";
    title = "Policy passed — signing and submitting…";
  } else if (d.result === "allow") {
    tone = "success";
    icon = "✅";
    title = d.signature ? "Policy passed — signed with the custodied key and submitted" : "Policy passed";
    text = d.approval_id ? "Signed after human approval." : null;
  } else {
    tone = "info";
    icon = "ℹ️";
    title = labelOf({ deny: "Blocked", approval_required: "Approval required" }, d.result, "Guard decision");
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
        {summary && <p className="g-banner-summary">Guard summary · {summary}</p>}
      </div>
    </div>
  );
}

function HistoryList({ history }: { history: PaymentHistoryEntry[] }) {
  return (
    <ol className="g-timeline" aria-label="HSP payment status history">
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
    <Section title={d.kind === "transfer" ? "On-chain transfer" : "HSP payment"} meta={<ExecBadge status={d.execution_status} />}>
      {isGatewayPayment(p) && (
        <>
          <div className="g-inline">
            <HspStatusBadge status={p.status} />
            {p.status_reason && <span className="muted small">{p.status_reason}</span>}
          </div>
          <HspStatusTrack status={p.status ?? ""} history={p.history} />
          <dl className="kv-grid kv-compact">
            <KV label="tx hash">
              <Hash value={p.tx_signature ?? d.tx_hash} href={links.flowUrl(d.flow_id)} label="Transaction" head={10} tail={6} />
            </KV>
            {p.block_number != null && <KV label="Block">#{p.block_number}</KV>}
            {(p.pay_amount || p.order_amount) && (
              <KV label="Payment amount">
                <Money value={p.pay_amount ?? p.order_amount} /> <span className="muted">{p.token ?? d.token ?? ""}</span>
              </KV>
            )}
            {p.completed_at && <KV label="Finalized">{formatDateTime(p.completed_at)}</KV>}
          </dl>
          {d.flow_id && (
            <a className="ext-link" href={links.flowUrl(d.flow_id)} target="_blank" rel="noopener noreferrer">
              View the payment flow in the HSP Gateway explorer <span aria-hidden="true">↗</span>
            </a>
          )}
          {p.history && p.history.length > 0 && <HistoryList history={p.history} />}
        </>
      )}
      {isChainTx(p) && (
        <>
          <div className="g-inline">
            <TxStatusBadge status={p.status} />
            {typeof p.confirmations === "number" && p.confirmations > 0 && (
              <span className="muted small">
                {p.confirmations} {p.confirmations === 1 ? "confirmation" : "confirmations"}
              </span>
            )}
          </div>
          <dl className="kv-grid kv-compact">
            <KV label="tx hash">
              <Hash value={p.hash} href={links.txUrl(p.hash)} label="Transaction" head={10} tail={6} />
            </KV>
            {p.block_number != null && <KV label="Block">#{p.block_number}</KV>}
            <KV label="Amount">
              {p.value ?? "—"} {p.coin ?? ""}
            </KV>
            <KV label="From address">
              <Hash value={p.from_addr} label="From address" />
            </KV>
            <KV label="To address">
              <Hash value={p.to_addr} label="To address" />
            </KV>
            {p.fail_reason && <KV label="Failure reason">{p.fail_reason}</KV>}
          </dl>
        </>
      )}
      {!p && d.tx_hash && (
        <dl className="kv-grid kv-compact">
          <KV label="tx hash">
            <Hash value={d.tx_hash} href={links.flowUrl(d.flow_id)} label="Transaction" head={10} tail={6} />
          </KV>
        </dl>
      )}
      {!p && !d.tx_hash && d.signature && !d.error && <Spinner size={12} label="Waiting for payment status…" />}
      {d.error && (
        <Alert tone="danger" title="Execution error">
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
        <Section title="Policy checks" meta={checks.length ? `${checks.filter((c) => c.ok).length}/${checks.length} passed` : undefined} className="g-dd-checks">
          <GuardCheckList checks={checks} />
        </Section>

        <div className="g-dd-side">
          <Section title={d.kind === "transfer" ? "Transfer request" : "Payment intent (Cart Mandate)"}>
            <dl className="kv-grid kv-compact">
              <KV label="Merchant">{d.merchant_name ?? "—"}</KV>
              <KV label="Amount">
                <Money value={d.amount_usd} strong /> <span className="muted">{d.token ?? ""}</span>
              </KV>
              <KV label="Recipient address (pay_to)">
                <Hash value={d.pay_to} label="Recipient address" head={8} tail={6} />
              </KV>
              <KV label="Token · network">
                {d.token ?? "—"} · {d.network ?? "—"}
              </KV>
              <KV label="Cart Mandate">
                <Hash value={d.cart_mandate_id} label="Cart Mandate ID" head={10} tail={4} />
              </KV>
              <KV label="HSP flow">
                <Hash value={d.flow_id} href={d.flow_id ? links.flowUrl(d.flow_id) : undefined} label="flow ID" head={10} tail={4} />
              </KV>
              <KV label="Conversation">
                {d.session_id ? (
                  <Link to={delegoChat(d.session_id)} onClick={onNavigate}>
                    {d.session_title || "Open conversation"}
                  </Link>
                ) : (
                  <span className="muted">—</span>
                )}
              </KV>
              <KV label="Budget scope">{d.scope_id ? <code className="mono-sm">{d.scope_id}</code> : <span className="muted">—</span>}</KV>
              <KV label="Channel">{channelLabelOf(d)}</KV>
              <KV label="Agent">{d.agent ? <code className="mono-sm">{d.agent}</code> : <span className="muted">—</span>}</KV>
              <KV label="Purpose">{d.purpose ? labelOf(PURPOSE_LABEL, d.purpose) : <span className="muted">—</span>}</KV>
              {label && <KV label="Requested agent">{label}</KV>}
              {tool && (
                <KV label="MCP tool">
                  <code className="mono-sm">{tool}</code>
                </KV>
              )}
              {resource && (
                <KV label="Resource" className="g-kv-wide">
                  {renderValue(resource)}
                </KV>
              )}
              {url && (
                <KV label="Request URL" className="g-kv-wide">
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
                <caption className="sr-only">Cart items</caption>
                <tbody>
                  {items.map((it, i) => (
                    <tr key={`${it.label}-${i}`}>
                      <td>
                        {it.label}
                        {it.fee && <span className="g-fee-tag">Fee</span>}
                      </td>
                      <td className="num">
                        <Money value={it.amount} />
                      </td>
                    </tr>
                  ))}
                  <tr className="g-items-total">
                    <td>Total</td>
                    <td className="num">
                      <Money value={d.amount_usd} strong /> {d.token ?? ""}
                    </td>
                  </tr>
                </tbody>
              </table>
            )}
          </Section>

          <Section title={d.kind === "transfer" ? "Wallet signature (EIP-3009)" : "Wallet signature (EIP-712)"}>
            {d.signature ? (
              <dl className="kv-grid kv-compact">
                <KV label="Mandate hash">
                  <Hash value={d.mandate_hash} label="Mandate hash" head={10} tail={6} />
                </KV>
                <KV label="Signature">
                  <Hash value={d.signature} label="Signature" head={10} tail={6} />
                </KV>
                <KV label="Signing wallet">
                  <Hash value={d.payer} label="Signing wallet address" head={8} tail={6} />
                </KV>
              </dl>
            ) : (
              <p className="g-nosig">
                <span className={cx("g-nosig-tag", !isBlocked(d) && !isAwaitingApproval(d) && "is-pending")}>⊘ Not signed</span>
                <span className="muted small">
                  {isBlocked(d)
                    ? "Policy violation — the custodied key was not used"
                    : d.execution_status === "rejected"
                      ? "Approval rejected — the key was not used"
                      : d.execution_status === "expired"
                        ? "Approval timed out — the key was not used"
                        : isAwaitingApproval(d)
                          ? "Signs after human approval"
                          : "Not signed yet"}
                </span>
              </p>
            )}
          </Section>

          <ExecutionSection d={d} links={links} />

          {refunds.length > 0 && (
            <Section title="Refunds" meta={`${refunds.length}`}>
              <ul className="g-refunds">
                {refunds.map((r, i) => (
                  <li key={`${r.tx_hash}-${i}`}>
                    <span className="g-refund-amount">
                      <span aria-hidden="true">↩️</span> <Money value={r.amount_usd} strong />
                    </span>
                    <Hash value={r.tx_hash} href={r.tx_hash ? links.txUrl(r.tx_hash) : undefined} label="Refund transaction" head={8} tail={6} />
                    <span className="muted small">{formatDateTime(r.at)}</span>
                  </li>
                ))}
              </ul>
              <p className="muted small">Verified refunds are credited back to the daily limit and the conversation budget.</p>
            </Section>
          )}

          <Section title="Record">
            <dl className="kv-grid kv-compact">
              <KV label="Decision ID">
                <Hash value={d.id || d.decision_id} label="Decision ID" head={10} tail={4} />
              </KV>
              <KV label="Approval ID">
                {d.approval_id ? (
                  <Link to={guardLink({ tab: "approvals", approval: d.approval_id })} onClick={onNavigate} title="View in the Approvals tab">
                    <code className="mono-sm">{d.approval_id}</code>
                  </Link>
                ) : (
                  <span className="muted">—</span>
                )}
              </KV>
              <KV label="Wallet">{d.wallet_label ?? <span className="muted">—</span>}</KV>
              <KV label="Requested at">{formatDateTime(d.created_at)}</KV>
              {d.updated_at && d.updated_at !== d.created_at && <KV label="Last updated">{formatDateTime(d.updated_at)}</KV>}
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
  /** show a "View in decision log" link (off on the guard page itself) */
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
          <span aria-hidden="true">🛡</span> Guard decision details
          {d && live && (
            <Badge tone="info" dot>
              Live
            </Badge>
          )}
        </span>
      }
      footer={
        <>
          {showLogLink && id && (
            <LinkButton variant="ghost" to={guardLink({ tab: "decisions", decision: id })} onClick={onClose}>
              View in decision log
            </LinkButton>
          )}
          <Button variant="secondary" onClick={onClose}>
            Close
          </Button>
        </>
      }
    >
      {d ? (
        <DecisionDetail decision={d} gatewayUrl={gatewayUrl} onNavigate={onClose} />
      ) : failed ? (
        <Alert tone="danger" title="Couldn't load the guard decision">
          <p>{poll.error}</p>
          <div>
            <Button size="sm" variant="secondary" onClick={() => void poll.reload()}>
              Retry
            </Button>
          </div>
        </Alert>
      ) : (
        <div className="g-modal-loading">
          <Spinner label="Loading guard decision…" />
        </div>
      )}
    </Modal>
  );
}
