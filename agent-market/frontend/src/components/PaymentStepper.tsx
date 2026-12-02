// Visualises the x402 / HSP payment flow of one paid call:
// ① Cart Mandate (402) → ② spend policy check → ③ wallet signature (EIP-712) → ④ HSP Gateway on chain → ⑤ result received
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
  { key: "mandate", label: "Cart Mandate (402)", short: "402", desc: "The merchant returns HTTP 402 with a signed Cart Mandate" },
  { key: "guard", label: "Spend policy check", short: "Policy", desc: "Spend Guard checks limits, recipient, expiry and the merchant signature" },
  { key: "sign", label: "Wallet signature (EIP‑712)", short: "Sign", desc: "The custodial key signs the Payment Mandate (EIP-712)" },
  { key: "hsp", label: "HSP Gateway on chain", short: "On chain", desc: "The Gateway verifies the signature and executes on chain" },
  { key: "result", label: "Result received", short: "Result", desc: "Retries with the X-HSP-Payment header to get the result and receipt" },
];

/** Same five steps as seen by an MCP client using the MandatePay extension (tools/call → payment-required → retry). */
export const MCP_PAYMENT_STEPS: StepDef[] = [
  { key: "mandate", label: "payment-required", short: "402", desc: "The server answers tools/call with x402 PaymentRequired + an HSP Cart Mandate" },
  { key: "guard", label: "Spend Guard", short: "Guard", desc: "The guard checks limits, conversation budget, recipient and expiry before signing" },
  { key: "sign", label: "Wallet signature (EIP‑712)", short: "Sign", desc: "If the policy passes, the custodial wallet signs the Payment Mandate (EIP-712)" },
  { key: "hsp", label: "HSP on-chain settlement", short: "Settle", desc: "HSP Gateway verifies the signature and settles on chain" },
  { key: "result", label: "Retry · receipt", short: "Result", desc: "Retries tools/call with the _meta payment proof to get the result and HSP receipt" },
];

/** Same five steps for a task delegated over A2A (message/send → input-required + payment-required → payment-submitted). */
export const A2A_PAYMENT_STEPS: StepDef[] = [
  { key: "mandate", label: "payment-required", short: "402", desc: "The A2A task turns input-required with an x402 payment request (HSP Cart Mandate)" },
  { key: "guard", label: "Spend Guard", short: "Guard", desc: "Delego's guard checks limits, conversation budget, recipient and expiry before signing" },
  { key: "sign", label: "Wallet signature (EIP‑712)", short: "Sign", desc: "If the policy passes, the custodial wallet signs the Payment Mandate (EIP-712)" },
  { key: "hsp", label: "HSP on-chain settlement", short: "Settle", desc: "HSP Gateway verifies the signature and settles on chain" },
  { key: "result", label: "payment-submitted · result", short: "Result", desc: "Once payment proof reaches the same task, the agent runs and completes it with the result and receipt" },
];

export type StepperVariant = "http" | "mcp" | "a2a";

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
  pending: "Pending",
  active: "In progress",
  done: "Done",
  blocked: "Blocked",
  approval: "Awaiting approval",
  failed: "Failed",
  skipped: "Skipped",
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

function BlockedBox({ event }: { event: PaymentEvent }) {
  // Matches the backend step titles; the Korean alternatives only cover older stored history.
  const priceCap = /price cap|\uC0C1\uD55C/i.test(event.title);
  const rejected = /rejected|\uAC70\uC808/i.test(event.title);
  return (
    <div className="flow-box flow-box-blocked" role="alert">
      <div className="flow-box-head">
        <span className="flow-box-icon" aria-hidden="true">
          🛡️
        </span>
        <div>
          <p className="flow-box-title">
            {priceCap
              ? "Client price cap exceeded — payment stopped"
              : rejected
                ? "A person rejected the payment — the wallet key did not sign"
                : "Blocked before signing — the wallet key did not sign"}
          </p>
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
              ? "A2A message/send → waiting for payment-required…"
              : mcp
                ? "tools/call → waiting for payment-required…"
                : "Calling the merchant API → waiting for HTTP 402…"}
          </p>
        );
      return (
        <>
          <dl className="kv-grid">
            <KV label="Amount">
              <Money value={e.amount} strong /> {e.token && <span className="muted">{e.token}</span>}
            </KV>
            <KV label="Merchant">{e.merchant ?? "—"}</KV>
            <KV label="Network">{e.network ?? "—"}</KV>
            <KV label="Cart Mandate">
              <Hash value={e.cart_mandate_id} label="Cart Mandate ID" head={10} tail={4} />
            </KV>
            <KV label="HSP flow">
              <TxHash hash={e.flow_id} flowId={e.flow_id} label="flow ID" />
            </KV>
            <KV label="Expires">{formatDateTime(e.cart_expiry)}</KV>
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
      if (view.state === "active") return <p className="step-note">Spend Guard is checking the policy rules…</p>;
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
      return (
        <>
          <p className="step-note success-text">{e?.detail ?? "Policy check passed"}</p>
          {e?.checks && <CheckList checks={e.checks} />}
        </>
      );
    case "sign":
      if (view.state === "active") return <p className="step-note">Signing the Payment Mandate with the custodial key…</p>;
      return (
        <dl className="kv-grid">
          <KV label="Payer wallet">
            <Hash value={e?.payer} label="Payer address" />
          </KV>
          <KV label="Mandate hash">
            <Hash value={e?.mandate_hash} label="Mandate hash" head={10} tail={6} />
          </KV>
          <KV label="EIP-712 signature">
            <code className="mono-sm">{e?.signature ?? "—"}</code>
          </KV>
        </dl>
      );
    case "hsp":
      if (view.state === "active") return <p className="step-note">The Gateway is verifying the signature and executing the transaction…</p>;
      if (view.state === "failed") return <p className="step-note danger-text">{e?.detail ?? "HSP payment failed"}</p>;
      return (
        <dl className="kv-grid">
          <KV label="HSP status">
            <HspStatusBadge status={e?.hsp_status} />
          </KV>
          <KV label="Transaction">
            <TxHash hash={e?.tx_hash} flowId={e?.flow_id} />
          </KV>
          <KV label="Block">{e?.block_number ?? "—"}</KV>
        </dl>
      );
    case "result":
      if (view.state === "active")
        return (
          <p className="step-note">
            {a2a
              ? "Sending payment-submitted (payment proof) to the same task → agent running…"
              : mcp
                ? "Retrying tools/call with payment proof (_meta payment) → agent running…"
                : "Payment confirmed → agent running… (retry with X-HSP-Payment)"}
          </p>
        );
      if (view.state === "failed")
        return <p className="step-note danger-text">{e?.title ?? "Result failed"} — the payment will be refunded automatically</p>;
      return (
        <p className="step-note success-text">
          {a2a
            ? "Task completed · result artifact and HSP receipt (payment-completed) received"
            : mcp
              ? "CallToolResult · result and HSP receipt (_meta) received"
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
  /** "a2a" / "mcp": labels for an A2A task or MCP tools/call (MandatePay) instead of the HTTP 402 flow. */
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
