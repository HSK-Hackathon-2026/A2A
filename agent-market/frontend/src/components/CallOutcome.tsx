// Final outcome of a paid call: status banner, result, HSP receipt and refund.
import { Link } from "react-router-dom";
import { networkName } from "../lib/chain";
import { formatDateTime, formatMs, timeAgo } from "../lib/format";
import type { CallJob, Credit, Receipt, Refund } from "../types";
import { guardLink } from "./guard/links";
import { AddressHash, OrderId, TxHash } from "./Hash";
import { Money } from "./Money";
import { ResultView } from "./ResultView";
import { CallStatusBadge, HspStatusBadge, refundStatusInfo } from "./StatusBadge";
import { TierBadge } from "./TierBadge";
import { Alert, Badge, Button, KV } from "./ui";

/** The market's error codes for an order it refused (nothing was paid) → what to tell the buyer. */
const ORDER_REFUSED: Record<string, string> = {
  own_agent: "You cannot buy your own agent.",
  payer_mismatch: "This account pays from another wallet. An account pays HSP orders from one wallet only.",
  payer_required: "Name the wallet that pays, or sign in so your account wallet can pay.",
  too_many_open_orders: "You have too many unpaid HSP orders open. Pay or let some of them expire, then try again.",
  hsp_unreachable: "HSP could not be reached just now. Nothing was paid; try again in a moment.",
  hsp_order_refused: "HSP refused to open the order. Nothing was paid.",
  hsp_bad_answer: "HSP's answer had no order in it. Nothing was paid.",
  rail_not_ready: "The market's payment rail is still starting up. Try again in a moment.",
  account_required: "Paid calls need an account: sign in, or send a Bearer API token with the pay scope.",
  not_collected: "HSP reported the payment after the order was closed, so the market refunded it instead of running the agent.",
};

/** The market refused the call before any payment: the seller's price is above its credit tier ceiling. */
function creditCapRefusal(job: CallJob): { credit: Credit | null } | null {
  if (job.status === "over_credit_cap") return { credit: (job.credit as Credit | null | undefined) ?? null };
  if (job.status !== "error" || !job.result || typeof job.result !== "object") return null;
  const body = job.result as { error?: unknown; code?: unknown; credit?: Credit | null };
  if (body.code !== "OVER_CREDIT_CAP" && body.error !== "over_credit_cap") return null;
  return { credit: body.credit ?? null };
}

export function ReceiptView({ receipt }: { receipt: Receipt }) {
  return (
    <div className="receipt">
      <p className="receipt-title">
        <span aria-hidden="true">🧾</span> HSP payment receipt
      </p>
      <dl className="kv-grid">
        <KV label="Amount">
          <Money value={receipt.amount} strong /> <span className="muted">{receipt.token ?? receipt.currency}</span>
        </KV>
        <KV label="Merchant">{receipt.merchant ?? "—"}</KV>
        <KV label="Payer">
          <AddressHash address={receipt.payer} chain={receipt.chain_id ?? "payment"} label="Payer address" />
        </KV>
        <KV label="Pay-to address">
          <AddressHash address={receipt.pay_to} chain={receipt.chain_id ?? "payment"} label="Pay-to address" />
        </KV>
        <KV label="Transaction">
          <TxHash hash={receipt.tx_hash} chain={receipt.chain_id ?? "payment"} url={receipt.explorer_url} />
        </KV>
        <KV label="HSP status">
          <HspStatusBadge status={receipt.status} />
        </KV>
        <KV label="Network">
          {receipt.network ? networkName(receipt.network) : "—"}{" "}
          {(receipt.chain_id ?? receipt.chain) && <span className="muted">(chain {receipt.chain_id ?? receipt.chain})</span>}
        </KV>
        <KV label="Paid at">{formatDateTime(receipt.paid_at)}</KV>
        <KV label="HSP order">
          <OrderId flowId={receipt.flow_id} />
        </KV>
      </dl>
    </div>
  );
}

/** What each refund state means for the buyer (the badge text comes from `REFUND_STATUS`). */
const REFUND_NOTE: Record<string, string> = {
  unconfirmed: "The refund transaction is out; it counts once it is seen in a block. It is never sent twice.",
  approval: "The refund waits for a person to approve it in the Spend Guard.",
  manual:
    "The market holds no key for the address that received the payment, so the operator sends this refund by hand. Nothing more to do on your side.",
};

export function RefundView({ refund }: { refund: Refund }) {
  const info = refundStatusInfo(refund.status);
  const ok = refund.status === "executed";
  const pending = refund.status === "unconfirmed" || refund.status === "approval" || refund.status === "manual";
  const note = refund.note ?? REFUND_NOTE[refund.status ?? ""];
  return (
    <div className={ok ? "refund refund-ok" : pending ? "refund refund-pending" : "refund refund-fail"}>
      <p className="refund-title">
        <span aria-hidden="true">↩️</span> {info.label}
        {refund.amount && (
          <>
            {" "}
            · <Money value={refund.amount} strong />
          </>
        )}
      </p>
      {refund.tx_hash && (
        <p className="refund-tx">
          Refund transaction <TxHash hash={refund.tx_hash} url={refund.explorer_url} label="Refund transaction" />
        </p>
      )}
      {note && <p className="muted small">{note}</p>}
      {refund.reason && <p className="muted small">Reason: {refund.reason}</p>}
      {refund.error && <p className="danger-text small">{refund.error}</p>}
    </div>
  );
}

export function CallOutcome({
  job,
  onCollect,
  collecting,
}: {
  job: CallJob;
  /** `payment_unconfirmed`: ask the market for the result again (never pays twice) */
  onCollect?: () => void;
  collecting?: boolean;
}) {
  if (job.status === "running") return null;
  const amount = job.receipt?.amount;
  const capRefusal = creditCapRefusal(job);
  const capCredit = capRefusal?.credit;
  return (
    <div className={`outcome outcome-${job.status}`}>
      <div className="outcome-head">
        {capRefusal ? (
          <Badge tone="danger" dot>
            Over the seller's price ceiling
          </Badge>
        ) : (
          <CallStatusBadge status={job.status} />
        )}
        {job.status === "succeeded" && (
          <span className="outcome-meta">
            <Money value={amount} strong /> paid · ran in {formatMs(job.duration_ms)}
            {job.quote?.detail && <span className="muted"> · {job.quote.detail}</span>}
          </span>
        )}
      </div>

      {job.status === "succeeded" && <ResultView result={job.result} />}

      {job.status === "agent_failed" && (
        <Alert
          tone="danger"
          title={job.refund?.status === "manual" ? "The agent failed — the operator refunds the payment" : "The agent failed — the payment is refunded"}
        >
          {job.error}
        </Alert>
      )}
      {job.status === "agent_failed" && job.refund && <RefundView refund={job.refund} />}

      {job.status === "blocked" && (
        <Alert
          tone="danger"
          title={job.decision?.execution_status === "rejected" ? "Approval was rejected, so nothing was paid" : "Spend Guard blocked the signature"}
        >
          <p>{job.decision?.summary ?? job.error}</p>
          {job.decision?.violations && job.decision.violations.length > 0 && (
            <p className="code-chips">
              {job.decision.violations.map((v) => (
                <code key={v.code} className={v.severity === "approval" ? "chip-code warn" : "chip-code danger"} title={v.detail}>
                  {v.code}
                </code>
              ))}
            </p>
          )}
          <p className="small">The wallet key did not sign, and no on-chain payment was made.</p>
        </Alert>
      )}
      {job.status === "payment_unconfirmed" && (
        <Alert tone="warning" title="Waiting for HSP to confirm the payment">
          <p>
            The wallet signed and HSP has the payment, but it has not reported it as confirmed yet. The money may already have moved, so do not pay
            again: check the payment and collect the result instead. The market runs the agent once HSP confirms.
          </p>
          {job.error && <p className="muted small">{job.error}</p>}
          {job.invocation_id && (
            <p className="muted small">
              Call <OrderId flowId={job.invocation_id} label="Call ID" />
              {job.decision?.flow_id && (
                <>
                  {" "}
                  · HSP order <OrderId flowId={job.decision.flow_id} />
                </>
              )}
              {job.collected_at && <> · last checked {timeAgo(job.collected_at)}</>}
            </p>
          )}
          {onCollect && (
            <p>
              <Button size="sm" icon="↻" loading={collecting} onClick={onCollect}>
                Check payment and collect the result
              </Button>
            </p>
          )}
        </Alert>
      )}
      {job.status === "approval_timeout" && (
        <Alert tone="danger" title="Nobody approved the payment in time, so nothing was paid">
          {job.error ?? "The approval request was withdrawn."} You can call again and approve it in{" "}
          <Link to={guardLink({ tab: "approvals" })}>Spend Guard · Approvals</Link>.
        </Alert>
      )}
      {job.status === "approval_pending" && (
        <Alert tone="warning" title="Waiting for human approval">
          {job.decision?.summary ?? job.error} — approve it in{" "}
          <Link to={guardLink({ tab: "approvals", approval: job.decision?.approval_id })}>Spend Guard · Approvals</Link> to run the payment.
        </Alert>
      )}
      {job.status === "price_exceeded" && (
        <Alert tone="danger" title="Over your max price, so nothing was paid">
          {job.error}
        </Alert>
      )}
      {capRefusal && (
        <Alert tone="danger" title="Over the seller's price ceiling, so the call was refused before payment">
          {capCredit && !capCredit.exempt && capCredit.max_price_usd ? (
            <p>
              This seller's tier is <TierBadge tier={capCredit.tier} />, so its price ceiling per call is{" "}
              <Money value={capCredit.max_price_usd} strong />. The seller's price for this call is above the ceiling.
            </p>
          ) : (
            <p>{job.error ?? "The price is above the ceiling of the seller's credit tier"}</p>
          )}
          <p className="small">No payment was requested. The wallet key did not sign, and no on-chain payment was made.</p>
        </Alert>
      )}
      {!capRefusal && (job.status === "payment_failed" || job.status === "error") && (
        <Alert
          tone="danger"
          title={
            job.status === "payment_failed"
              ? "HSP payment failed"
              : job.code && ORDER_REFUSED[job.code]
                ? "The order was refused, so nothing was paid"
                : "Call error"
          }
        >
          <p>{(job.code && ORDER_REFUSED[job.code]) ?? job.error ?? "Unknown error"}</p>
          {job.code && ORDER_REFUSED[job.code] && job.error && <p className="muted small">{job.error}</p>}
        </Alert>
      )}
      {job.refund && job.status !== "agent_failed" && <RefundView refund={job.refund} />}

      {job.receipt && (job.status === "succeeded" || job.status === "agent_failed" || job.status === "error") && (
        <ReceiptView receipt={job.receipt} />
      )}
    </div>
  );
}
