// One guard decision in full: why it was allowed / blocked / parked (pre-signature checks of the HSP order and the
// spend policy, kept apart), what was signed (EIP-3009 digest, validity) and what HSP / the chain did with it.
import { useEffect, useState, type ReactNode } from "react";
import { Link } from "react-router-dom";
import { delegoChat } from "../../lib/service";
import { api } from "../../api";
import { formatDateTime, formatUsd, timeAgo } from "../../lib/format";
import { usePolling } from "../../lib/hooks";
import { networkName } from "../../lib/chain";
import { useSystem, type ChainRef } from "../../lib/system";
import type { GuardDecision, PaymentHistoryEntry } from "../../types";
import { AddressHash, Hash, OrderId } from "../Hash";
import { Money } from "../Money";
import { DecisionBadge, HspStatusBadge } from "../StatusBadge";
import { Alert, Badge, Button, KV, LinkButton, Modal, Spinner, cx } from "../ui";
import {
  BLOCK_KIND_TITLE,
  blockKindOf,
  blockingViolations,
  signatureLive,
  splitChecks,
  channelLabelOf,
  checksOf,
  counterparty,
  decisionTitle,
  isAwaitingApproval,
  isBlocked,
  chainIdOf,
  isHspPayment,
  isLive,
  isTransferTx,
  refundsOf,
  str,
  txHashOf,
  violationsOf,
} from "./decision";
import { ChannelBadge, ExecBadge, PayOutcomeBadge, TxStatusBadge } from "./GuardBadges";
import { GuardCheckList, ViolationChips } from "./GuardCheckList";
import { GuardPipeline, HspStatusTrack } from "./GuardPipeline";
import { KIND_LABEL, PAYMENT_STATUS_LABEL, PURPOSE_LABEL, labelOf } from "./labels";
import { guardLink } from "./links";

function isHttpUrl(v: string): boolean {
  return /^https?:\/\/\S+$/i.test(v);
}

interface Links {
  /** block-explorer page of a transaction on the payment chain (or `chain` when given) */
  txUrl: (hash: string | null | undefined, chain?: ChainRef) => string | undefined;
}

function useExplorer(): Links {
  const sys = useSystem();
  return { txUrl: (hash, chain) => sys.txUrl(hash, chain ?? "payment") };
}

/** "in 12 min" / "3 min ago" for a deadline. */
function untilText(iso: string | null | undefined): string {
  if (!iso) return "";
  const t = Date.parse(iso);
  if (!Number.isFinite(t)) return "";
  const sec = Math.round((t - Date.now()) / 1000);
  const abs = Math.abs(sec);
  const span = abs >= 3600 ? `${Math.round(abs / 3600)} h` : abs >= 60 ? `${Math.round(abs / 60)} min` : `${abs} s`;
  return sec >= 0 ? `in ${span}` : `${span} ago`;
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

  const transfer = d.kind === "transfer";
  // HSP stops answering about an order once its time is over: such a payment is closed on what the chain shows
  const chainConfirmed = (d.payment as { confirmed_by?: string } | null | undefined)?.confirmed_by === "chain";
  if (isBlocked(d)) {
    const vs = blockingViolations(d);
    const all = vs.length ? vs : violationsOf(d);
    const kind = transfer ? "policy" : blockKindOf(all);
    tone = kind === "signature" ? "warning" : "danger";
    icon = kind === "signature" ? "⏸" : "⛔";
    title = transfer ? "Blocked before signing — not signed" : BLOCK_KIND_TITLE[kind];
    text =
      kind === "signature" ? (
        <>
          One live signature per wallet: an earlier EIP-3009 authorization of this wallet could still be used, so the guard does not sign a
          new one yet. This is not a policy setting — it clears by itself when the chain shows the earlier signature used or it expires.
        </>
      ) : (
        <>
          {all.length} failed {all.length === 1 ? "check" : "checks"}. The custodied key was not used and{" "}
          {transfer ? "no transfer authorization (EIP-3009) was signed" : "no EIP-3009 authorization was signed for the HSP order"}. Nothing
          was submitted to {transfer ? "the chain" : "HSP"}.
        </>
      );
    extra = all.length > 0 && <ViolationChips violations={all} max={8} />;
  } else if (isAwaitingApproval(d)) {
    tone = "warning";
    icon = "✋";
    title = "Waiting for human approval — not signed yet";
    text = "This payment needs a person's approval. Once approved, the guard reads the HSP order again, re-runs the checks and the policy, then signs and submits. The chat agent cannot approve it.";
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
  } else if (d.execution_status === "unconfirmed") {
    tone = "warning";
    icon = "⏳";
    title = transfer ? "Sent — waiting for the chain to confirm" : "Signed and submitted — waiting for HSP to confirm";
    text = (
      <>
        {d.error ? `${d.error} ` : ""}The money may already have moved, so nothing is paid again. The spend stays reserved while the guard keeps
        asking {transfer ? "the chain" : "HSP"}; it becomes executed or failed on its own.
      </>
    );
  } else if (d.execution_status === "manual") {
    tone = "warning";
    icon = "🧾";
    title = "Left to the operator — nothing sent";
    text = d.error ?? "The guard could not send this transfer itself (no payment-chain node, or the token is not on the rail's chain). An operator sends it by hand.";
  } else if (d.execution_status === "failed") {
    tone = "danger";
    icon = "⚠️";
    title = "Passed the checks, but the payment failed";
    text = (
      <>
        {d.error ?? (transfer ? "The transfer was not included on chain." : "HSP did not settle it.")}{" "}
        {signatureLive(d)
          ? "The signature is still valid, so the spend stays reserved until it expires unused."
          : "The reserved spend is released once no signature of it can still be used."}
      </>
    );
  } else if (d.execution_status === "executing") {
    tone = "info";
    icon = "⏳";
    title = transfer ? "Policy passed — signing and sending…" : "Checks passed — signing and submitting to HSP…";
  } else if (d.result === "allow") {
    tone = "success";
    icon = "✅";
    title =
      d.execution_status === "executed"
        ? transfer
          ? "Sent — included on chain"
          : chainConfirmed
            ? "Paid — the chain shows the signed transfer (HSP no longer answers about this order)"
            : "Paid — HSP confirmed the payment on chain"
        : d.signature || d.mandate_hash
          ? "Checks passed — signed with the custodied key and submitted"
          : "Checks passed";
    text = d.replayed ? "Already paid for this batch: the earlier decision is shown, nothing was sent again." : d.approval_id ? "Signed after human approval." : null;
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
  if (!d.signature && !d.mandate_hash && !p && !d.tx_hash && !d.error) return null;
  const chain: ChainRef = chainIdOf(d) ?? d.network ?? "payment";
  return (
    <Section title={d.kind === "transfer" ? "On-chain transfer" : "HSP payment"} meta={<ExecBadge status={d.execution_status} />}>
      {d.kind !== "transfer" && d.pay_outcome && (
        <div className="g-inline">
          <span className="muted small">HSP outcome</span> <PayOutcomeBadge outcome={d.pay_outcome} />
          {d.wait_for && <span className="muted small">· needed {labelOf(PAYMENT_STATUS_LABEL, d.wait_for)}</span>}
        </div>
      )}
      {isHspPayment(p) && (
        <>
          <div className="g-inline">
            <HspStatusBadge status={p.status} />
            {p.status_reason && <span className="muted small">{p.status_reason}</span>}
          </div>
          <HspStatusTrack status={p.status ?? ""} history={p.history} />
          <dl className="kv-grid kv-compact">
            <KV label="tx hash">
              <Hash value={txHashOf(d)} href={d.explorer_url || links.txUrl(txHashOf(d), chain)} label="Transaction" head={10} tail={6} />
            </KV>
            {p.block_number != null && <KV label="Block">#{p.block_number}</KV>}
            {(p.usd_amount || p.pay_amount || p.amount || p.order_amount) && (
              <KV label="Payment amount">
                <Money value={p.usd_amount ?? p.pay_amount ?? p.amount ?? p.order_amount} /> <span className="muted">{p.token ?? d.token ?? ""}</span>
              </KV>
            )}
            {p.payer_address && (
              <KV label="Paid from">
                <AddressHash address={p.payer_address} chain={chain} label="Payer address" />
              </KV>
            )}
            {p.to_pay_address && (
              <KV label="Paid to">
                <AddressHash address={p.to_pay_address} chain={chain} label="Receiving address" />
              </KV>
            )}
            {(p.network || p.chain) && <KV label="Network">{p.network ? networkName(p.network) : p.chain}</KV>}
            {p.gas_fee_advanced !== undefined && <KV label="Gas">{p.gas_fee_advanced ? "Advanced by HSP" : "Paid by the payer"}</KV>}
            {p.completed_at && <KV label="Finalized">{formatDateTime(p.completed_at)}</KV>}
          </dl>
          {p.history && p.history.length > 0 && <HistoryList history={p.history} />}
        </>
      )}
      {isTransferTx(p) && (
        <>
          <div className="g-inline">
            <TxStatusBadge status={str(p.receipt) ?? p.status} />
            {typeof p.confirmations === "number" && p.confirmations > 0 && (
              <span className="muted small">
                {p.confirmations} {p.confirmations === 1 ? "confirmation" : "confirmations"}
              </span>
            )}
          </div>
          <dl className="kv-grid kv-compact">
            <KV label="tx hash">
              <Hash value={txHashOf(d)} href={d.explorer_url || links.txUrl(txHashOf(d), chain)} label="Transaction" head={10} tail={6} />
            </KV>
            {p.block_number != null && <KV label="Block">#{p.block_number}</KV>}
            <KV label="Amount">
              <Money value={d.amount_usd} /> <span className="muted">{p.token ?? d.token ?? ""}</span>
            </KV>
            <KV label="From address">
              <AddressHash address={str(p.authorization?.from) ?? p.from_addr} chain={chain} label="From address" />
            </KV>
            <KV label="To address">
              <AddressHash address={str(p.authorization?.to) ?? p.to_addr ?? d.pay_to} chain={chain} label="To address" />
            </KV>
            {p.sender && (
              <KV label="Sent by">
                <AddressHash address={p.sender} chain={chain} label="Sender (gas payer)" />
              </KV>
            )}
            {p.fail_reason && <KV label="Failure reason">{p.fail_reason}</KV>}
          </dl>
        </>
      )}
      {!p && d.tx_hash && (
        <dl className="kv-grid kv-compact">
          <KV label="tx hash">
            <Hash value={d.tx_hash} href={d.explorer_url || links.txUrl(d.tx_hash)} label="Transaction" head={10} tail={6} />
          </KV>
        </dl>
      )}
      {!p && !d.tx_hash && (d.signature || d.mandate_hash) && !d.error && d.execution_status !== "unconfirmed" && (
        <Spinner size={12} label="Waiting for payment status…" />
      )}
      {d.error && d.execution_status !== "unconfirmed" && d.execution_status !== "manual" && (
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
export function DecisionDetail({ decision: d, onNavigate }: { decision: GuardDecision; onNavigate?: () => void }) {
  const links = useExplorer();
  const { presign, policy: policyChecks } = splitChecks(checksOf(d));
  const expected = d.expected && typeof d.expected === "object" ? d.expected : null;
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
        <div className="g-dd-checks">
          {presign.length > 0 && (
            <Section title="Pre-signature checks · HSP order" meta={`${presign.filter((c) => c.ok).length}/${presign.length} passed`}>
              <p className="muted small g-dd-lead">
                The guard read the order at HSP (get_order · prepare_payment) and checked merchant, recipient, amount, token, the typed data to
                sign and the final payload against what the buyer agreed to.
              </p>
              <GuardCheckList checks={presign} />
            </Section>
          )}
          <Section
            title={presign.length ? "Spend policy" : "Policy checks"}
            meta={policyChecks.length ? `${policyChecks.filter((c) => c.ok).length}/${policyChecks.length} passed` : undefined}
          >
            <GuardCheckList checks={policyChecks} />
          </Section>
        </div>

        <div className="g-dd-side">
          <Section title={d.kind === "transfer" ? "Transfer request" : "HSP order"}>
            <dl className="kv-grid kv-compact">
              <KV label="Merchant">{d.merchant_name ?? "—"}</KV>
              <KV label="Amount">
                <Money value={d.amount_usd} strong /> <span className="muted">{d.token ?? ""}</span>
              </KV>
              <KV label="Pay to">
                <AddressHash address={d.pay_to} chain={d.network ?? "payment"} label="Receiving address" />
              </KV>
              <KV label="Token · network">
                {d.token ?? "—"} · {d.network ? networkName(d.network) : "—"}
              </KV>
              {d.kind !== "transfer" && (
                <KV label="HSP order">
                  <OrderId flowId={d.flow_id} />
                </KV>
              )}
              {d.cart_expiry && (
                <KV label="Order expires">
                  {formatDateTime(d.cart_expiry)} <span className="muted small">({untilText(d.cart_expiry)})</span>
                </KV>
              )}
              {d.cart_mandate_id && (
                <KV label="HSP cart">
                  <Hash value={d.cart_mandate_id} label="Cart ID" head={10} tail={4} />
                </KV>
              )}
              {expected && (
                <KV label="Agreed terms" className="g-kv-wide">
                  <span className="g-break small">
                    {[
                      expected.merchant_name,
                      expected.amount_usd ? formatUsd(expected.amount_usd) : null,
                      expected.coin,
                      expected.network ? networkName(expected.network) : null,
                      expected.pay_to ? `→ ${expected.pay_to.slice(0, 8)}…${expected.pay_to.slice(-4)}` : null,
                    ]
                      .filter(Boolean)
                      .join(" · ")}
                  </span>
                </KV>
              )}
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

          <Section
            title="Wallet signature (EIP-3009)"
            meta={
              d.signed_until ? (
                signatureLive(d) ? (
                  <Badge tone="warning" title="While it is valid, this wallet signs nothing new (one live signature per wallet)">
                    Still valid
                  </Badge>
                ) : (
                  <Badge>Expired</Badge>
                )
              ) : undefined
            }
          >
            {d.signature || d.mandate_hash || d.signed_until || (d.kind === "transfer" && d.payment?.authorization) ? (
              <dl className="kv-grid kv-compact">
                {d.mandate_hash && (
                  <KV label="Signed digest (EIP-712)">
                    <Hash value={d.mandate_hash} label="Signed digest" head={10} tail={6} />
                  </KV>
                )}
                {d.signature && (
                  <KV label="Signature">
                    {/^0x[0-9a-fA-F]+$/.test(d.signature) ? (
                      <Hash value={d.signature} label="Signature" head={10} tail={6} />
                    ) : (
                      <span className="muted">{d.signature}</span>
                    )}
                  </KV>
                )}
                <KV label="Signing wallet">
                  <AddressHash address={d.payer ?? str(d.payment?.authorization?.from)} chain={d.network ?? "payment"} label="Signing wallet address" />
                </KV>
                {d.signed_until && (
                  <KV label="Valid until">
                    {formatDateTime(d.signed_until)} <span className="muted small">({untilText(d.signed_until)})</span>
                  </KV>
                )}
              </dl>
            ) : (
              <p className="g-nosig">
                <span className={cx("g-nosig-tag", !isBlocked(d) && !isAwaitingApproval(d) && "is-pending")}>⊘ Not signed</span>
                <span className="muted small">
                  {isBlocked(d)
                    ? "Refused before signing — the custodied key was not used"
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
  showLogLink = true,
}: {
  id: string | null;
  onClose: () => void;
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
        <DecisionDetail decision={d} onNavigate={onClose} />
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
