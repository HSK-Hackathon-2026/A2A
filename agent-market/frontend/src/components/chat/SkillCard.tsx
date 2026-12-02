// "Delegation card": one task Delego delegated to an AgentPort agent over A2A (or a paid MCP tools/call in older
// conversations) — the seller's tier, the whole pipeline of the delegation, one step at a time (the model's pick → seller
// inspection → HSP order → pre-signature checks · spend policy → wallet signature → HSP submit → redeem → verify ·
// review), human approval, refusal reasons (with the full guard decision one click away), the result, the HSP
// receipt with its explorer link, and the review Delego wrote for the purchase.
import { useState } from "react";
import { Link } from "react-router-dom";
import { ApiError, api, errorMessage } from "../../api";
import { networkName } from "../../lib/chain";
import { formatDateTime, formatMs } from "../../lib/format";
import { useNow } from "../../lib/hooks";
import { toMicro } from "../../lib/pricing";
import { useSystem, type ChainRef } from "../../lib/system";
import { useToast } from "../../lib/toast";
import type { MpDecision, MpReceipt, MpViolation, PaymentEvent, PolicyCheck, Receipt, RedeemResult, ReviewOnchain } from "../../types";
import { RefundView } from "../CallOutcome";
import { AddressHash, Hash, OrderId, TxHash } from "../Hash";
import { Money } from "../Money";
import { PaymentStepper, type PipelineInfo, type StepProgress } from "../PaymentStepper";
import { ViolationList } from "../PolicyChecks";
import { ResultView } from "../ResultView";
import { OnchainState, ReviewForm, ReviewSourceBadge, Stars } from "../Reviews";
import { HspStatusBadge } from "../StatusBadge";
import { TierBadge } from "../TierBadge";
import { BLOCK_KIND_TITLE, blockKindOf, splitChecks } from "../guard/decision";
import { guardLink } from "../guard/links";
import { Badge, Button, cx, KV } from "../ui";
import { REVIEW_STATUS, argsPreview, creditFacts, creditView, mpStatusInfo, skillStatus, type CreditView, type SkillItem } from "./thread";

export type DecideHandler = (approvalId: string, approve: boolean) => Promise<void>;

/** Where, among the eight steps of a delegation (A2A_PIPELINE_STEPS), the ones are whose output this card shows. */
const AT = { checks: 3, result: 6, review: 7 } as const;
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
  spend_policy_blocked: "Blocked before signing · not signed",
  blocked: "Blocked before signing · not signed",
  approval_rejected: "Payment rejected by a person · not signed",
  approval_timeout: "Approval timed out · not signed",
  price_exceeded: "Over the max price · not paid",
  over_credit_cap: "Over the seller's price ceiling · no order opened",
};

/** Statuses whose block title depends on which checks failed (seller rules, pre-signature checks, policy, …). */
const BY_CODES = new Set(["spend_policy_blocked", "blocked"]);

const MODE_LABEL: Record<string, string> = {
  native: "MandatePay native",
  x402: "x402-compatible",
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
    chainId: r.chain_id ?? null,
    explorerUrl: r.explorer_url ?? null,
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
      toast.success(approve ? "Approved — the guard will sign and settle" : "Rejected — the wallet key will not sign");
    } catch (e) {
      toast.error(errorMessage(e));
    } finally {
      setBusy(null);
    }
  };

  return (
    <div className="flow-box flow-box-approval approval-panel" role="group" aria-label="Human approval request">
      <div className="flow-box-head">
        <span className="flow-box-icon" aria-hidden="true">
          ✋
        </span>
        <div>
          <p className="flow-box-title">
            Human approval needed {amount && <Money value={amount} strong />}
          </p>
          <p className="flow-box-text">{a?.summary ?? guard?.detail ?? "This payment is over the spend policy's approval threshold."}</p>
        </div>
      </div>
      <div className="approval-timer" aria-label={`Time left to approve: ${left} seconds`}>
        <span className="approval-timer-bar" aria-hidden="true">
          <span style={{ width: `${pct}%` }} />
        </span>
        <span className="approval-timer-text">
          {left > 0 ? `${Math.floor(left / 60)}:${String(left % 60).padStart(2, "0")} left` : "Wait time over — checking the result…"}
        </span>
      </div>
      {decided ? (
        <p className="flow-box-note">
          {decided === "approve" ? "Approved — the agent continues with signing and settlement…" : "Rejected — ending without payment…"}
        </p>
      ) : onDecide && approvalId ? (
        <div className="flow-box-actions">
          <Button variant="success" size="sm" loading={busy === "approve"} disabled={!!busy || left === 0} onClick={() => decide(true)}>
            Approve and pay
          </Button>
          <Button variant="danger" size="sm" loading={busy === "reject"} disabled={!!busy || left === 0} onClick={() => decide(false)}>
            Reject
          </Button>
        </div>
      ) : (
        <p className="flow-box-note">
          You can handle it in <Link to={guardLink({ tab: "approvals", approval: approvalId })}>Spend Guard · approvals</Link>.
        </p>
      )}
      <p className="flow-box-meta">
        Approval request <Hash value={approvalId} label="Approval ID" head={8} tail={4} /> · the agent waits up to {waitSec}s, then continues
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
  credit,
  onShowDecision,
}: {
  status: string;
  decision: MpDecision | null | undefined;
  guard: PaymentEvent | undefined;
  error: string | null | undefined;
  decisionId: string | null;
  credit: CreditView | null;
  onShowDecision?: ShowDecisionHandler;
}) {
  const violations = toChecks(decision?.violations?.length ? decision.violations : guard?.violations);
  const kind = BY_CODES.has(status) ? blockKindOf(violations) : null;
  const title = kind ? BLOCK_KIND_TITLE[kind] : (BLOCK_TITLES[status] ?? "Not paid · not signed");
  const sellerRefusal = kind === "seller" || status === "over_credit_cap";
  return (
    <div className="flow-box flow-box-blocked" role="alert">
      <div className="flow-box-head">
        <span className="flow-box-icon" aria-hidden="true">
          🛡️
        </span>
        <div>
          <p className="flow-box-title">{title}</p>
          <p className="flow-box-text">{decision?.summary ?? guard?.detail ?? error ?? "The Spend Guard did not allow this payment."}</p>
        </div>
      </div>
      {sellerRefusal && credit && (
        <p className="call-credit-line">
          <span className="muted">Seller</span> <TierBadge tier={credit.tier} seeded={credit.seeded} />
          {creditFacts(credit) && <span className="muted small">{creditFacts(credit)}</span>}
          {credit.ceiling && (
            <span className="muted small">
              · price ceiling <Money value={credit.ceiling} /> per call
            </span>
          )}
        </p>
      )}
      {kind === "signature" && (
        <p className="flow-box-note">
          One live signature per wallet: Delego signs again once HSP settles the earlier payment or its signature expires. Nothing to change in
          your policy.
        </p>
      )}
      {violations.length > 0 && <ViolationList violations={violations} />}
      <p className="flow-box-meta">
        {decisionId && (
          <>
            Guard decision <Hash value={decisionId} label="Decision ID" head={8} tail={4} /> ·
          </>
        )}{" "}
        {status === "over_credit_cap" ? "No HSP order was opened · nothing signed" : <>Wallet signature: {decision?.signed ? "yes" : "none"} · no on-chain payment</>}
        {decisionId && onShowDecision && (
          <button type="button" className="link-btn flow-box-link" onClick={() => onShowDecision(decisionId)} aria-haspopup="dialog">
            Why was it blocked? →
          </button>
        )}
      </p>
    </div>
  );
}

function ReceiptBox({ receipt, txUrl }: { receipt: MpReceipt; txUrl: (hash: string | null | undefined, chain?: ChainRef) => string | undefined }) {
  const [open, setOpen] = useState(false);
  const verify = receipt.verifyUrl || receipt.explorerUrl || txUrl(receipt.txHash, receipt.chainId) || null;
  return (
    <div className="receipt receipt-compact">
      <div className="receipt-line">
        <span className="receipt-title">
          <span aria-hidden="true">🧾</span> HSP receipt
        </span>
        <Money value={receipt.amountUsd} strong />
        <span className="muted small">{receipt.asset ?? receipt.currency ?? "USDC"}</span>
        <HspStatusBadge status={receipt.status} />
        <span className="receipt-tx">
          tx <Hash value={receipt.txHash} href={verify ?? undefined} label="Transaction" head={8} tail={6} />
        </span>
        <button type="button" className="link-btn" aria-expanded={open} onClick={() => setOpen((v) => !v)}>
          {open ? "Less" : "Details"}
        </button>
      </div>
      {open && (
        <dl className="kv-grid kv-compact">
          <KV label="Merchant">{receipt.merchant ?? "—"}</KV>
          <KV label="Payer">
            <AddressHash address={receipt.payer} chain={receipt.chainId ?? "payment"} label="Payer address" />
          </KV>
          <KV label="Pay to">
            <AddressHash address={receipt.payTo} chain={receipt.chainId ?? "payment"} label="Receiving address" />
          </KV>
          <KV label="Network">
            {receipt.network ? networkName(receipt.network) : "—"}
            {receipt.chainId ? <span className="muted"> · chain {receipt.chainId}</span> : null}
          </KV>
          <KV label="HSP order">
            <OrderId flowId={receipt.flowId} />
          </KV>
          <KV label="Market call">
            <Hash value={receipt.paymentId} label="Call ID" head={10} tail={4} />
          </KV>
          <KV label="Paid at">{formatDateTime(receipt.paidAt)}</KV>
        </dl>
      )}
      {verify && (
        <a className="ext-link" href={verify} target="_blank" rel="noopener noreferrer">
          View on the block explorer <span aria-hidden="true">↗</span>
        </a>
      )}
    </div>
  );
}

/** One line under the stepper: how many pre-signature checks and spend-policy rules the payment passed. */
function ChecksLine({ guard }: { guard: PaymentEvent | undefined }) {
  const { presign, policy } = splitChecks(guard?.checks);
  if (!presign.length && !policy.length) return null;
  const part = (label: string, list: PolicyCheck[]) => {
    if (!list.length) return null;
    const failed = list.filter((c) => !c.ok && c.severity === "block").length;
    const warn = list.filter((c) => !c.ok && c.severity === "approval").length;
    const passed = list.filter((c) => c.ok).length;
    const tone = failed ? "danger" : warn ? "warning" : "success";
    return (
      <Badge tone={tone} title={list.filter((c) => !c.ok).map((c) => `${c.code}: ${c.detail}`).join("\n") || `${label}: all passed`}>
        {label} {passed}/{list.length}
      </Badge>
    );
  };
  return (
    <p className="call-checks" aria-label="Checks before signing">
      <span className="muted small">Before signing</span>
      {part("Pre-signature checks", presign)}
      {part("Spend policy", policy)}
    </p>
  );
}

/** HSP has not confirmed the payment yet: it may have moved, so Delego never pays again. The buyer can ask the
 *  market to check with HSP and collect the result (POST /api/v1/invocations/{id}/redeem — never pays). */
function UnconfirmedPanel({ item, invocationId }: { item: SkillItem; invocationId: string | null }) {
  const toast = useToast();
  const [busy, setBusy] = useState(false);
  const [collected, setCollected] = useState<RedeemResult | null>(null);
  const [note, setNote] = useState<string | null>(null);
  const hsp = lastOf(item.payments, "hsp");
  const mandate = lastOf(item.payments, "mandate");
  const flowId = hsp?.flow_id ?? mandate?.flow_id ?? item.result?.receipt?.flowId ?? null;
  const tx = hsp?.tx_hash ?? item.result?.receipt?.txHash ?? null;

  const collect = async () => {
    if (!invocationId) return;
    setBusy(true);
    setNote(null);
    try {
      const res = await api.redeem(invocationId);
      setCollected(res);
      toast.success("HSP confirmed the payment — result collected");
    } catch (e) {
      const d = e instanceof ApiError && e.detail && typeof e.detail === "object" ? (e.detail as Record<string, unknown>) : null;
      if (d?.error === "payment_not_confirmed") {
        setNote(`HSP has not confirmed it yet${typeof d.hsp_status === "string" ? ` (${d.hsp_status})` : ""} — check again in a moment.`);
      } else if (d?.error === "not_collected") {
        setNote("The market already refunded this call because nobody collected it in time.");
      } else {
        toast.error(errorMessage(e));
      }
    } finally {
      setBusy(false);
    }
  };

  return (
    <div className="flow-box flow-box-pending" role="status">
      <div className="flow-box-head">
        <span className="flow-box-icon" aria-hidden="true">
          ⏳
        </span>
        <div>
          <p className="flow-box-title">Waiting for HSP to confirm the payment</p>
          <p className="flow-box-text">
            The payment was signed and submitted, but HSP has not confirmed it yet. The money may already have moved, so Delego does not buy
            again — the Spend Guard keeps asking HSP and the spend stays reserved until it does.
          </p>
        </div>
      </div>
      <dl className="kv-grid kv-compact">
        <KV label="HSP status">{hsp?.hsp_status ? <HspStatusBadge status={hsp.hsp_status} /> : <span className="muted">Not reported yet</span>}</KV>
        <KV label="Transaction">
          <TxHash hash={tx} chain={hsp?.chain_id ?? "payment"} url={hsp?.explorer_url} />
        </KV>
        <KV label="HSP order">
          <OrderId flowId={flowId} />
        </KV>
        {invocationId && (
          <KV label="Market call">
            <Hash value={invocationId} label="Call ID" head={10} tail={4} />
          </KV>
        )}
      </dl>
      {collected ? (
        <div className="call-result">
          <ResultView result={collected.result} compact />
        </div>
      ) : invocationId ? (
        <div className="flow-box-actions">
          <Button size="sm" variant="secondary" loading={busy} onClick={() => void collect()}>
            Check payment and get the result
          </Button>
          {note && <span className="small muted">{note}</span>}
        </div>
      ) : null}
    </div>
  );
}

type ReviewShown = {
  score?: number | null;
  reason?: string | null;
  status?: string | null;
  source?: string | null;
  onchain?: ReviewOnchain | null;
  error?: string | null;
};

/** The review of this purchase: written by Delego (source "agent"), or by the person from this card. */
function ReviewBox({
  item,
  status,
  invocationId,
  awaited = false,
}: {
  item: SkillItem;
  status: string;
  invocationId: string | null;
  /** the run is still going on: Delego may yet review this purchase itself */
  awaited?: boolean;
}) {
  const [mine, setMine] = useState<ReviewShown | null>(null);
  const [open, setOpen] = useState(false);
  const review: ReviewShown | null = mine ?? (item.review as ReviewShown | null) ?? (item.result?.review as ReviewShown | null) ?? null;

  if (!review) {
    if (status !== "succeeded" || !invocationId || awaited) return null;
    return (
      <div className="call-review call-review-empty">
        {open ? (
          <ReviewForm invocationId={invocationId} onSubmitted={(r) => setMine({ ...r, source: r.source ?? "human" })} />
        ) : (
          <button type="button" className="link-btn" onClick={() => setOpen(true)}>
            <span aria-hidden="true">☆</span> Rate this result
          </button>
        )}
      </div>
    );
  }
  const st = review.status ?? "recorded";
  const info = REVIEW_STATUS[st];
  return (
    <div className={cx("call-review", `call-review-${st}`)} aria-label="Review of this purchase">
      <div className="call-review-head">
        <span className="call-review-title">{review.source === "agent" ? "Delego's review" : "Review"}</span>
        {typeof review.score === "number" && <Stars score={review.score} />}
        <ReviewSourceBadge source={review.source ?? "agent"} />
        {st !== "recorded" && info && <Badge tone={info.tone}>{info.label}</Badge>}
        <OnchainState onchain={review.onchain ?? null} />
      </div>
      {review.reason && <p className="call-review-reason">{review.reason}</p>}
      {st === "rejected" && review.error && <p className="small danger-text">{review.error}</p>}
      {st === "held" && <p className="small muted">Held for the operator: it counts for the seller's tier once accepted.</p>}
    </div>
  );
}

/** Where the review of a purchase is kept, in words (the badge on the review box says the same). */
function reviewPlace(onchain: ReviewOnchain | null | undefined): string {
  if (!onchain) return "kept in the market's record";
  if (onchain.status === "recorded") return "attested on chain";
  if (onchain.status === "market_only") return "kept in the market's record (paid from a wallet the market holds, so it is not written on chain)";
  return "kept in the market's record, its on-chain record not written yet";
}

/** The stages around the payment of an A2A delegation, from what the chat events said (PaymentStepper's pipeline
 *  view): how the agent was picked, whether its seller was inspected or refused, and the review of the result. */
function pipelineOf(item: SkillItem, name: string, status: string, running: boolean, live: boolean, credit: CreditView | null): PipelineInfo {
  const r = item.result;
  const standing = credit
    ? credit.exempt
      ? "run by AgentPort"
      : [credit.tier ? "tier " + credit.tier : null, creditFacts(credit) || null].filter(Boolean).join(" · ") || null
    : null;
  const from = item.price?.from ?? null;
  const to = item.price?.to ?? null;
  const price = from ? (to && to !== from ? "$" + from + " to $" + to + " per call" : "$" + from + " per call") : null;

  // refused before any HSP order: only the owner's seller rules stop a purchase there
  const bySellerRules = !running && (status === "spend_policy_blocked" || status === "blocked") && item.payments.length === 0;
  let inspect: PipelineInfo["inspect"];
  if (bySellerRules) {
    inspect = { state: "blocked", note: r?.error ?? r?.decision?.summary ?? "Refused by your seller rules before any order was opened" };
  } else if (item.inspection?.ok) {
    // what the look read (seller_info): the seller's name and its reviews, then what kind of seller it is
    const rec = item.inspection.record;
    const read = [
      rec?.seller ? "seller " + rec.seller : null,
      rec?.price ?? null,
      typeof rec?.reviews === "number" ? rec.reviews + (rec.reviews === 1 ? " review" : " reviews") + (rec.average ? ", average " + rec.average : "") : null,
    ].filter(Boolean);
    inspect = {
      state: "done",
      note:
        "seller_info read before buying" +
        (read.length ? ": " + read.join(" · ") : "") +
        " · description, input schema and sample input" +
        (credit?.exempt
          ? " · run by AgentPort itself (PLATFORM: no price ceiling or payout hold, so your seller rules do not apply)"
          : (rec?.onchain ? " · on-chain review record" : "") + (standing ? " · " + standing : "") + " · your seller rules allow it"),
    };
  } else if (credit?.exempt) {
    inspect = { state: "skipped", note: "Run by AgentPort (PLATFORM) · no seller_info look was recorded for this purchase (a conversation from before Delego inspected these agents too)" };
  } else {
    inspect = { state: "skipped", note: "No seller_info look at this seller was recorded in this request" };
  }

  const noOrder =
    !running && status === "over_credit_cap" ? (r?.error ?? "The price is over this seller's tier ceiling: the market opened no HSP order") : null;

  const review = (item.review ?? r?.review ?? null) as ReviewShown | null;
  let verdict: PipelineInfo["review"];
  if (review) {
    const st = review.status ?? "recorded";
    const score = typeof review.score === "number" ? review.score : null;
    const said = { check: item.reviewCheck, score, reason: review.reason ?? null };
    if (st === "recorded") {
      // a seller AgentPort runs itself has no tier to earn: its reviews are its record, nothing more
      const effect =
        score !== null && score <= 2
          ? "a score of 2 or less keeps the seller's payout for this call back"
          : credit?.exempt
            ? "it stays on the agent's record"
            : "it counts toward the seller's tier";
      verdict = { state: "done", note: "Result checked · review " + (score ?? "?") + "/5 " + reviewPlace(review.onchain) + " · " + effect, ...said };
    } else if (st === "held") {
      verdict = { state: "unconfirmed", note: "Result checked · the review is held for the operator and counts once accepted", ...said };
    } else {
      verdict = { state: "failed", note: "The review was not stored" + (review.error ? ": " + review.error : ""), ...said };
    }
  } else if (status === "succeeded") {
    verdict = live
      ? { state: "active", note: "Delego is checking the result against your request before it reviews the purchase…" }
      : { state: "skipped", note: "No review was left for this purchase" };
  } else if (running) {
    verdict = { state: "pending", note: "" };
  } else {
    verdict = { state: "skipped", note: "Nothing to review: the purchase did not complete" };
  }

  return { pick: { agent: name, by: item.pick?.by ?? null, listed: item.pick?.listed ?? null, price, seller: standing }, inspect, noOrder, review: verdict };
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
  const { txUrl } = useSystem();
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
  const unconfirmed = !running && status === "payment_unconfirmed";
  const credit = creditView(item.credit ?? r?.credit);
  const invocationId = r?.invocation_id ?? legacy?.invocation_id ?? lastOf(item.payments, "result")?.invocation_id ?? lastOf(item.payments, "mandate")?.invocation_id ?? null;
  const decision = r?.decision ?? null;
  const decisionId = decisionIdOf(item);
  const result = r ? (r.status === "succeeded" ? r.result : undefined) : legacy?.status === "succeeded" ? legacy.result : undefined;
  const refund = r?.refund ?? legacy?.refund ?? null;
  const errorText = r && r.status !== "succeeded" && !blockedStatus && !unconfirmed ? (r.error ?? null) : legacy && legacy.status !== "succeeded" ? legacy.error : null;
  const priceList = item.price?.list ?? [];
  const chosen = mandate?.amount ? toMicro(String(mandate.amount)) : null;
  const viaA2a = item.protocol === "a2a";
  const channel = viaA2a ? "A2A message/send" : "MCP tools/call";
  const kicker = running
    ? awaitingApproval
      ? `Awaiting human approval · ${channel}`
      : viaA2a
        ? `Delegating to the agent · ${channel}`
        : `Calling a paid agent · ${channel}`
    : status === "succeeded"
      ? viaA2a
        ? "A2A delegation complete"
        : "Paid agent call"
      : status === "execution_failed" || status === "agent_failed"
        ? "Failed after payment · refund below"
        : status === "payment_unconfirmed"
          ? "Paid · waiting for HSP to confirm"
          : status === "interrupted"
          ? "Interrupted delegation"
          : "Unpaid delegation";
  const taskId = item.result?.a2a?.taskId ?? null;
  const pipeline = viaA2a ? pipelineOf(item, name, status, running, live, credit) : undefined;
  // A delegation met while its run is going on is followed one step at a time (the step panel), and what a step
  // produced appears once the panel has reached that step: the checks, a refusal or an approval request, the
  // result with its receipt, the review. A saved delegation shows everything at once.
  const [followed] = useState(live);
  const [progress, setProgress] = useState<StepProgress | null>(null);
  const gated = followed && !!pipeline;
  const reached = (step: number) => !gated || (progress !== null && progress.shown >= step);
  const settled = !gated || (progress !== null && progress.shown >= progress.target);
  const catchingUp = !running && !settled; // the outcome is known, the panel is still on its way to it
  const headInfo = catchingUp ? mpStatusInfo("running") : info;
  const stepper = (
    <PaymentStepper
      events={item.payments}
      running={running}
      finalStatus={status}
      compact
      variant={viaA2a ? "a2a" : "mcp"}
      hideBoxes
      pipeline={pipeline}
      live={live}
      onProgress={setProgress}
    />
  );

  return (
    <article className={cx("call-card", "skill-card", `call-${running || catchingUp ? "running" : status}`, focused && "is-focused")} aria-label={`${name} ${viaA2a ? "A2A delegation" : "paid agent call"}`}>
      <header className="call-card-head">
        <span className="call-icon" aria-hidden="true">
          {icon}
        </span>
        <div className="call-title">
          <span className="call-kicker">{catchingUp ? `Delegating to the agent · ${channel}` : kicker}</span>
          <span className="call-name">
            {agentId ? <Link to={`/agents/${encodeURIComponent(agentId)}`}>{name}</Link> : <span>{name}</span>}
            {credit?.tier && <TierBadge tier={credit.tier} seeded={credit.seeded} className="call-tier" />}
            {item.tool && <code className="mono-sm muted">{item.tool}</code>}
            {taskId && (
              <code className="mono-sm muted" title="A2A task id (look it up with tasks/get)">
                {taskId}
              </code>
            )}
          </span>
        </div>
        <div className="call-head-right">
          {amount && <Money value={amount} strong />}
          <Badge tone={headInfo.tone} dot>
            {headInfo.label}
          </Badge>
        </div>
      </header>

      {item.args && Object.keys(item.args).length > 0 && (
        <p className="call-input" title={JSON.stringify(item.args)}>
          <span className="muted">Input</span> {argsPreview(item.args)}
        </p>
      )}

      {priceList.length > 0 && (
        <ul className="price-chips" aria-label="Agent price list (fees included)">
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

      {/* a paid MCP call of an older conversation keeps its five-step rail here, above what the steps produced */}
      {!pipeline && stepper}
      {reached(AT.checks) && <ChecksLine guard={guard} />}

      {awaitingApproval && settled && <ApprovalPanel item={item} guard={guard} onDecide={onDecide} />}
      {!running && settled && blockedStatus && (
        <BlockedPanel
          status={status}
          decision={decision}
          guard={guard}
          error={r?.error ?? legacy?.error}
          decisionId={decisionId}
          credit={credit}
          onShowDecision={onShowDecision}
        />
      )}
      {unconfirmed && settled && <UnconfirmedPanel item={item} invocationId={invocationId} />}

      {reached(AT.result) && result !== undefined && result !== null && (
        <div className="call-result">
          <ResultView result={result} compact />
        </div>
      )}
      {settled && errorText && <p className="call-error">{errorText}</p>}
      {settled && refund && <RefundView refund={refund} />}
      {reached(AT.result) && receipt?.amountUsd && <ReceiptBox receipt={receipt} txUrl={txUrl} />}
      {!running && reached(AT.review) && <ReviewBox item={item} status={status} invocationId={invocationId} awaited={live} />}

      {/* The step panel of a delegation comes last, under whatever its steps have produced so far: each new piece
          (the checks, an approval request or a refusal, the result, the receipt, the review) appears above it and
          moves it down, so the step being worked on stays next to the newest thing on the card, and in view while
          the conversation follows its end. */}
      {pipeline && stepper}

      {(r || legacy || onInspect || (decisionId && onShowDecision)) && (
        <footer className="call-card-foot">
          {r?.mode && <Badge tone="accent">{MODE_LABEL[r.mode] ?? r.mode}</Badge>}
          {legacy && <Badge>HTTP x402 (legacy)</Badge>}
          {(r?.duration_ms ?? legacy?.duration_ms) != null && <span>Ran in {formatMs(r?.duration_ms ?? legacy?.duration_ms)}</span>}
          {r?.settlement?.success !== undefined && (
            <span className="muted">x402 settlement {r.settlement.success ? "success" : "failed"}</span>
          )}
          {(decisionId && onShowDecision) || (onInspect && !legacy) ? (
            <span className="call-foot-actions">
              {decisionId && onShowDecision && (
                <button type="button" className="link-btn" onClick={() => onShowDecision(decisionId)} aria-haspopup="dialog">
                  <span aria-hidden="true">🛡</span> View guard decision
                </button>
              )}
              {onInspect && !legacy && (
                <button type="button" className="link-btn" onClick={() => onInspect(item.callId)}>
                  View protocol log →
                </button>
              )}
            </span>
          ) : null}
        </footer>
      )}
    </article>
  );
}
