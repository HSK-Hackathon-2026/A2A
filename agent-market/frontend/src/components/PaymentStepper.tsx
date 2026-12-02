// Visualises the payment of one paid call on the HSP MCP rail:
// ① HSP order (402) → ② pre-signature checks · spend policy → ③ wallet signature (EIP-3009) → ④ HSP submit · on-chain
// → ⑤ redeem · result. The step ids (mandate, guard, sign, hsp, result) are historical; the labels carry the meaning.
import { useState } from "react";
import { Link } from "react-router-dom";
import { errorMessage } from "../api";
import { networkName } from "../lib/chain";
import { formatClock, formatDateTime } from "../lib/format";
import { useToast } from "../lib/toast";
import type { PaymentEvent, PolicyCheck, StepKey } from "../types";
import { BLOCK_KIND_TITLE, blockKindOf } from "./guard/decision";
import { guardLink } from "./guard/links";
import { AddressHash, Hash, OrderId, TxHash } from "./Hash";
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

/** The five labels, the same on every channel (the descriptions say how the channel carries each step). */
export const STEP_LABELS: Record<StepKey, { label: string; short: string }> = {
  mandate: { label: "HSP order", short: "Order" },
  guard: { label: "Pre-signature checks · spend policy", short: "Checks" },
  sign: { label: "Wallet signature", short: "Sign" },
  hsp: { label: "HSP submit · on-chain", short: "On chain" },
  result: { label: "Redeem · result", short: "Result" },
};

function steps(desc: Record<StepKey, string>): StepDef[] {
  return (Object.keys(STEP_LABELS) as StepKey[]).map((key) => ({ key, ...STEP_LABELS[key], desc: desc[key] }));
}

/** Web console / HTTP: invoke answers 402 with the HSP order; the retry with X-HSP-Payment redeems it. */
export const PAYMENT_STEPS: StepDef[] = steps({
  mandate: "The market opens an HSP order for this call and answers HTTP 402 with it",
  guard: "The Spend Guard reads the order at HSP and runs the pre-signature checks and your spend policy",
  sign: "Your wallet signs an EIP-3009 authorization for exactly this order",
  hsp: "HSP submits the payment and it settles on the payment chain",
  result: "The market checks the payment with HSP, runs the agent once and returns the result and receipt",
});

/** MCP client with the MandatePay extension (tools/call → payment-required with the HSP order → retry). */
export const MCP_PAYMENT_STEPS: StepDef[] = steps({
  mandate: "The server answers tools/call with payment-required carrying the HSP order",
  guard: "The Spend Guard reads the order at HSP and runs the pre-signature checks and the spend policy",
  sign: "If everything passes, the wallet signs an EIP-3009 authorization for exactly this order",
  hsp: "HSP submits the payment and it settles on the payment chain",
  result: "Retries tools/call with the payment id; the market redeems it and returns the result and receipt",
});

/** Task delegated over A2A (message/send → input-required + payment-required → payment-submitted). */
export const A2A_PAYMENT_STEPS: StepDef[] = steps({
  mandate: "The A2A task turns input-required with payment-required carrying the HSP order",
  guard: "Delego's Spend Guard reads the order at HSP and runs the pre-signature checks and the spend policy",
  sign: "If everything passes, the wallet signs an EIP-3009 authorization for exactly this order",
  hsp: "HSP submits the payment and it settles on the payment chain",
  result: "payment-submitted reaches the same task; the market redeems it and the agent completes the task",
});

export type StepperVariant = "http" | "mcp" | "a2a";

/** `unconfirmed`: HSP has not confirmed the payment yet (the money may have moved; never pay again). */
export type NodeState = "pending" | "active" | "done" | "blocked" | "approval" | "failed" | "skipped" | "unconfirmed";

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
  pending: "Pending",
  active: "In progress",
  done: "Done",
  blocked: "Blocked",
  approval: "Awaiting approval",
  failed: "Failed",
  skipped: "Skipped",
  unconfirmed: "Not confirmed yet",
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
      if (v.state === "active")
        v.state = finalStatus === "succeeded" ? "done" : finalStatus === "payment_unconfirmed" ? "unconfirmed" : "failed";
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
    case "unconfirmed":
      return <>…</>;
    case "active":
      return <span className="rail-spin" />;
    default:
      return <>{index + 1}</>;
  }
}

/** Horizontal progress rail (5 nodes). */
export function PaymentRail({ views, size = "md" }: { views: StepView[]; size?: "sm" | "md" }) {
  return (
    <ol className={cx("pay-rail", size === "sm" && "pay-rail-sm")} aria-label="Payment steps">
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
            Step {i + 1}, {v.label}: {STATE_TEXT[v.state]}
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
      toast.success(approve ? "Approved — the guard will sign the payment" : "Rejected — the payment is blocked");
    } catch (e) {
      toast.error(errorMessage(e));
    } finally {
      setBusy(null);
    }
  };
  return (
    <div className="flow-box flow-box-approval" role="group" aria-label="Human approval request">
      <div className="flow-box-head">
        <span className="flow-box-icon" aria-hidden="true">
          ✋
        </span>
        <div>
          <p className="flow-box-title">Human approval required</p>
          <p className="flow-box-text">{event.detail || "This payment is over the approval threshold."}</p>
        </div>
      </div>
      {onDecide && event.approval_id ? (
        decided ? (
          <p className="flow-box-note">{decided === "approve" ? "Approved — signing and paying…" : "Rejected"}</p>
        ) : (
          <div className="flow-box-actions">
            <Button variant="success" size="sm" loading={busy === "approve"} disabled={!!busy} onClick={() => decide(true)}>
              Approve and pay
            </Button>
            <Button variant="danger" size="sm" loading={busy === "reject"} disabled={!!busy} onClick={() => decide(false)}>
              Reject
            </Button>
          </div>
        )
      ) : (
        <p className="flow-box-note">
          Handle it in <Link to={guardLink({ tab: "approvals", approval: event.approval_id })}>Spend Guard · Approvals</Link>.
        </p>
      )}
      {event.approval_id && (
        <p className="flow-box-meta">
          Approval request <Hash value={event.approval_id} label="Approval ID" head={8} tail={4} />
        </p>
      )}
    </div>
  );
}

/** Title of a refusal before signing, from the step title and the codes that failed. */
function blockedTitle(event: Pick<PaymentEvent, "title" | "violations">): string {
  if (/price cap/i.test(event.title)) return "Over the client's max price — payment stopped";
  if (/timed out/i.test(event.title)) return "Approval timed out — the wallet key did not sign";
  if (/rejected/i.test(event.title)) return "A person rejected the payment — the wallet key did not sign";
  return BLOCK_KIND_TITLE[blockKindOf(event.violations as PolicyCheck[] | null | undefined)];
}

function BlockedBox({ event }: { event: PaymentEvent }) {
  return (
    <div className="flow-box flow-box-blocked" role="alert">
      <div className="flow-box-head">
        <span className="flow-box-icon" aria-hidden="true">
          🛡️
        </span>
        <div>
          <p className="flow-box-title">{blockedTitle(event)}</p>
          <p className="flow-box-text">{event.detail || event.title}</p>
        </div>
      </div>
      {event.violations && event.violations.length > 0 && <ViolationList violations={event.violations} />}
      {event.decision_id && (
        <p className="flow-box-meta">
          Guard decision <Hash value={event.decision_id} label="Decision ID" head={8} tail={4} />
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
  const a2a = variant === "a2a";
  if (view.state === "skipped") {
    if (view.key === "sign") return <p className="step-note danger-text">Not signed — the key was not used</p>;
    return <p className="step-note">Not run</p>;
  }
  if (view.state === "pending") return <p className="step-note">{view.desc}</p>;

  switch (view.key) {
    case "mandate":
      if (!e)
        return (
          <p className="step-note">
            {a2a
              ? "A2A message/send → waiting for payment-required with the HSP order…"
              : mcp
                ? "tools/call → waiting for payment-required with the HSP order…"
                : "Calling the market → waiting for HTTP 402 with the HSP order…"}
          </p>
        );
      return (
        <>
          <dl className="kv-grid">
            <KV label="Amount">
              <Money value={e.amount} strong /> {e.token && <span className="muted">{e.token}</span>}
            </KV>
            <KV label="Merchant">{e.merchant ?? "—"}</KV>
            <KV label="Network">{e.network ? networkName(e.network) : "—"}</KV>
            <KV label="Pay to">
              <AddressHash address={e.pay_to} chain={e.chain_id ?? "payment"} label="Receiving address" />
            </KV>
            <KV label="HSP order">
              <OrderId flowId={e.flow_id} />
            </KV>
            <KV label="Expires">{formatDateTime(e.expires_at ?? e.cart_expiry)}</KV>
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
      if (view.state === "active")
        return <p className="step-note">Reading the HSP order and running the pre-signature checks and your spend policy…</p>;
      if (view.state === "approval" && e)
        return hideBoxes ? (
          <p className="step-note warning-text">{e.detail ?? "Waiting for human approval"} — use the approval panel on the card</p>
        ) : (
          <ApprovalBox event={e} onDecide={running ? onDecide : undefined} />
        );
      if (view.state === "blocked" && e)
        return hideBoxes ? (
          <p className="step-note danger-text">
            {e.title} — {e.detail ?? "Policy violation"}
          </p>
        ) : (
          <BlockedBox event={e} />
        );
      if (view.state === "failed")
        return <p className="step-note danger-text">{e?.detail ?? e?.title ?? "The payment could not be started"} — nothing was signed</p>;
      return (
        <>
          <p className="step-note success-text">{e?.detail ?? "Pre-signature checks and spend policy passed"}</p>
          {e?.checks && <CheckList checks={e.checks} />}
        </>
      );
    case "sign":
      if (view.state === "active") return <p className="step-note">Signing the EIP-3009 authorization for this order…</p>;
      return (
        <dl className="kv-grid">
          <KV label="Paying wallet">
            <AddressHash address={e?.payer} label="Payer address" />
          </KV>
          <KV label="Signed digest">
            <Hash value={e?.mandate_hash} label="Signed digest" head={10} tail={6} />
          </KV>
          <KV label="Valid until">{formatDateTime(e?.valid_until)}</KV>
          {e?.signature && (
            <KV label="Signature">
              <code className="mono-sm">{e.signature}</code>
            </KV>
          )}
        </dl>
      );
    case "hsp":
      if (view.state === "active") return <p className="step-note">HSP is submitting the payment and waiting for it on chain…</p>;
      if (view.state === "failed") return <p className="step-note danger-text">{e?.detail ?? "HSP payment failed"}</p>;
      return (
        <>
          {view.state === "unconfirmed" && (
            <p className="step-note warning-text">
              {e?.detail ?? "HSP has not confirmed the payment yet"} — the money may have moved. Do not pay again.
            </p>
          )}
          <dl className="kv-grid">
            <KV label="HSP status">
              <HspStatusBadge status={e?.hsp_status} />
            </KV>
            <KV label="Transaction">
              <TxHash hash={e?.tx_hash} chain={e?.chain_id ?? "payment"} url={e?.explorer_url} />
            </KV>
            <KV label="HSP order">
              <OrderId flowId={e?.flow_id} />
            </KV>
          </dl>
        </>
      );
    case "result":
      if (view.state === "active")
        return (
          <p className="step-note">
            {a2a
              ? "Sending payment-submitted to the same task → the market redeems the payment → agent running…"
              : mcp
                ? "Retrying tools/call with the payment id → the market redeems the payment → agent running…"
                : "Payment confirmed → the market redeems it → agent running…"}
          </p>
        );
      if (view.state === "unconfirmed")
        return (
          <p className="step-note warning-text">
            {e?.detail ?? "Result not collected yet"} — ask for the result again later; it is never paid twice
          </p>
        );
      if (view.state === "failed")
        return <p className="step-note danger-text">{e?.title ?? "Result failed"} — the payment is refunded (see the refund below)</p>;
      return (
        <p className="step-note success-text">
          {a2a
            ? "Task completed · result and receipt received"
            : mcp
              ? "CallToolResult · result and receipt (_meta) received"
              : `HTTP ${e?.http_status ?? 200} · result and receipt received`}{" "}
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
  /** "a2a" / "mcp": step descriptions for an A2A task or MCP tools/call (MandatePay) instead of HTTP 402. */
  variant?: StepperVariant;
  /** Do not render the built-in approval/blocked boxes (the caller shows its own). */
  hideBoxes?: boolean;
}) {
  const [expanded, setExpanded] = useState(false);
  const steps = variant === "a2a" ? A2A_PAYMENT_STEPS : variant === "mcp" ? MCP_PAYMENT_STEPS : PAYMENT_STEPS;
  const views = deriveSteps(events, running, finalStatus, steps);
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
          {expanded ? "▾ Hide payment steps" : "▸ Show payment steps"}
        </button>
      )}
    </div>
  );
}
