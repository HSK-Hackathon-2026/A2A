// Final outcome of a paid call: status banner, result, HSP receipt and refund.
import { Link } from "react-router-dom";
import { formatDateTime, formatMs } from "../lib/format";
import type { CallJob, Credit, Receipt, Refund } from "../types";
import { guardLink } from "./guard/links";
import { FlowLink, Hash, TxHash } from "./Hash";
import { Money } from "./Money";
import { ResultView } from "./ResultView";
import { CallStatusBadge, HspStatusBadge } from "./StatusBadge";
import { TierBadge } from "./TierBadge";
import { Alert, Badge, KV } from "./ui";

/** The market refused the call before any payment: the seller's price is above its credit tier ceiling. */
function creditCapRefusal(job: CallJob): { credit: Credit | null } | null {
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
          <Hash value={receipt.payer} label="Payer address" />
        </KV>
        <KV label="Pay-to address">
          <Hash value={receipt.pay_to} label="Pay-to address" />
        </KV>
        <KV label="Transaction">
          <TxHash hash={receipt.tx_hash} flowId={receipt.flow_id} />
        </KV>
        <KV label="HSP status">
          <HspStatusBadge status={receipt.status} />
        </KV>
        <KV label="Network">
          {receipt.network ?? "—"} {receipt.chain && <span className="muted">({receipt.chain})</span>}
        </KV>
        <KV label="Paid at">{formatDateTime(receipt.paid_at)}</KV>
      </dl>
      <FlowLink flowId={receipt.flow_id}>View the payment flow in the HSP Gateway explorer</FlowLink>
    </div>
  );
}

export function RefundView({ refund }: { refund: Refund }) {
  const ok = refund.status === "executed";
  return (
    <div className={ok ? "refund refund-ok" : "refund refund-fail"}>
      <p className="refund-title">
        <span aria-hidden="true">↩️</span> {ok ? "Refunded automatically" : `Refund ${refund.status ?? "failed"}`}
        {refund.amount && (
          <>
            {" "}
            · <Money value={refund.amount} strong />
          </>
        )}
      </p>
      {refund.tx_hash && (
        <p className="refund-tx">
          Refund transaction <TxHash hash={refund.tx_hash} label="Refund transaction" />
        </p>
      )}
      {refund.error && <p className="danger-text small">{refund.error}</p>}
    </div>
  );
}

export function CallOutcome({ job }: { job: CallJob }) {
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
        <Alert tone="danger" title="The agent failed — the payment is refunded automatically">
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
      {job.status === "approval_pending" && (
        <Alert tone="warning" title="Waiting for human approval">
          {job.decision?.summary ?? job.error} — approve it in{" "}
          <Link to={guardLink({ tab: "approvals", approval: job.decision?.approval_id })}>Spend Guard · Approvals</Link> to run the payment.
        </Alert>
      )}
      {job.status === "price_exceeded" && (
        <Alert tone="danger" title="Price cap exceeded, so nothing was paid">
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
        <Alert tone="danger" title={job.status === "payment_failed" ? "HSP payment failed" : "Call error"}>
          {job.error ?? "Unknown error"}
        </Alert>
      )}

      {job.receipt && (job.status === "succeeded" || job.status === "agent_failed") && <ReceiptView receipt={job.receipt} />}
    </div>
  );
}
