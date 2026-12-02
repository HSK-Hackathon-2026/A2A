// Visualises the payment of one paid call on the HSP MCP rail:
// ① HSP order (402) → ② pre-signature checks · spend policy → ③ wallet signature (EIP-3009) → ④ HSP submit · on-chain
// → ⑤ redeem · result. The step ids (mandate, guard, sign, hsp, result) are historical; the labels carry the meaning.
//
// A task Delego delegates over A2A has more to it than its payment, and the same rail shows all of it
// (A2A_PIPELINE_STEPS): the model picks the agent → the seller is inspected → the five payment steps → the result is
// verified and reviewed. What happens around the payment comes from the chat events (PipelineInfo), not from
// payment events.
import { useEffect, useRef, useState } from "react";
import { Link } from "react-router-dom";
import { errorMessage } from "../api";
import { networkName } from "../lib/chain";
import { formatClock, formatDateTime } from "../lib/format";
import { useToast } from "../lib/toast";
import type { PaymentEvent, PolicyCheck, StepKey } from "../types";
import { BLOCK_KIND_TITLE, blockKindOf, splitChecks } from "./guard/decision";
import { guardLink } from "./guard/links";
import { AddressHash, Hash, OrderId, TxHash } from "./Hash";
import { Money } from "./Money";
import { CheckList, ViolationList } from "./PolicyChecks";
import { HspStatusBadge } from "./StatusBadge";
import { Button, cx, KV } from "./ui";

/** A stage of an A2A delegation: the five payment steps, and what Delego does before and after them. */
export type PipelineKey = "pick" | "inspect" | StepKey | "review";

export interface StepDef {
  key: PipelineKey;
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

/** One A2A delegation from the buyer agent's side, as agent.py runs it: choose (the model's pick out of the
 *  registry's Agent Cards, then seller_info for the agent it picked and the owner's seller rules),
 *  pay (MandatePay on HSP: order → checks → signature → settlement), deliver and verify (the market redeems the
 *  payment and runs the agent once; Delego checks the result and leaves the payer's review). */
export const A2A_PIPELINE_STEPS: StepDef[] = [
  {
    key: "pick",
    label: "Pick the agent",
    short: "Pick",
    desc: "Delego's model reads every Agent Card in the A2A registry (price, seller tier, review count and average) and delegates to the one that fits, the cheaper one when two are good enough",
  },
  {
    key: "inspect",
    label: "Inspect the seller",
    short: "Inspect",
    desc: "Before buying, Delego reads the agent's record (seller_info, free): its seller, description, input schema, price and reviews, and for a seller AgentPort does not run its tier and on-chain record. Your seller rules are applied before any order",
  },
  ...A2A_PAYMENT_STEPS,
  {
    key: "review",
    label: "Verify · review",
    short: "Review",
    desc: "Delego checks the result against your request and leaves the payer's review: it sets the seller's tier, price ceiling and payout hold",
  },
];

export interface RailPhase {
  label: string;
  /** how many steps of the rail the phase covers */
  span: number;
}

export const A2A_PIPELINE_PHASES: RailPhase[] = [
  { label: "Choose", span: 2 },
  { label: "Pay · MandatePay on HSP", span: 4 },
  { label: "Deliver · verify", span: 2 },
];

export type StepperVariant = "http" | "mcp" | "a2a";

/** `unconfirmed`: HSP has not confirmed the payment yet (the money may have moved; never pay again). */
export type NodeState = "pending" | "active" | "done" | "blocked" | "approval" | "failed" | "skipped" | "unconfirmed";

/** What the chat knows about the stages around the payment of one A2A delegation (see A2A_PIPELINE_STEPS). */
export interface PipelineInfo {
  pick: {
    agent: string;
    /** the model's name, or "rule-based fallback" */
    by: string | null;
    /** agents listed in the registry when the choice was made */
    listed: number | null;
    /** the agent's listed price, as text */
    price: string | null;
    /** the seller's standing the choice was made on ("tier NEW · 0 reviews", "run by AgentPort") */
    seller: string | null;
  };
  inspect: { state: NodeState; note: string };
  /** set when the market opened no HSP order for the purchase (its price is over the seller's tier ceiling) */
  noOrder?: string | null;
  review: { state: NodeState; note: string; check?: string | null; score?: number | null; reason?: string | null };
}

export interface StepView {
  key: PipelineKey;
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

/** The eight stages of an A2A delegation: the five payment steps from their events, the rest from the chat. */
export function derivePipeline(events: PaymentEvent[], running: boolean, finalStatus: string | undefined, info: PipelineInfo): StepView[] {
  const def = (key: PipelineKey) => A2A_PIPELINE_STEPS.find((s) => s.key === key) as StepDef;
  const stopped = info.inspect.state === "blocked" || !!info.noOrder;
  const pay = deriveSteps(events, running && !stopped, finalStatus, A2A_PAYMENT_STEPS);
  if (info.noOrder && pay[0].state !== "done") pay[0] = { ...pay[0], state: "blocked" };
  return [
    { ...def("pick"), state: "done", events: [] },
    { ...def("inspect"), state: info.inspect.state, events: [] },
    ...pay,
    { ...def("review"), state: info.review.state, events: [] },
  ];
}

function phaseState(part: StepView[]): "pending" | "active" | "done" | "blocked" {
  if (part.some((v) => v.state === "blocked" || v.state === "failed")) return "blocked";
  if (part.some((v) => v.state === "active" || v.state === "approval" || v.state === "unconfirmed")) return "active";
  if (part.some((v) => v.state === "done") && part.every((v) => v.state === "done" || v.state === "skipped")) return "done";
  return "pending";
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

/** Horizontal progress rail: the five payment steps, or the eight stages of an A2A delegation under their phases. */
export function PaymentRail({ views, size = "md", phases }: { views: StepView[]; size?: "sm" | "md"; phases?: RailPhase[] }) {
  const dense = views.length > 5;
  const columns = { gridTemplateColumns: `repeat(${views.length}, minmax(0, 1fr))` };
  const rail = (
    <ol
      className={cx("pay-rail", size === "sm" && "pay-rail-sm", dense && "pay-rail-dense")}
      style={columns}
      aria-label={dense ? "Steps of the A2A delegation" : "Payment steps"}
    >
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
  if (!phases) return rail;
  const starts = phases.map((_, i) => phases.slice(0, i).reduce((n, ph) => n + ph.span, 0));
  return (
    <div className="rail-wrap">
      <div className="rail-phases" style={columns} aria-hidden="true">
        {phases.map((ph, i) => (
          <span
            key={ph.label}
            className={cx("rail-phase", `is-${phaseState(views.slice(starts[i], starts[i] + ph.span))}`)}
            style={{ gridColumn: `span ${ph.span}` }}
          >
            {ph.label}
          </span>
        ))}
      </div>
      {rail}
    </div>
  );
}

// ---------------------------------------------------------------- the step being worked on, one at a time
/** How long a finished step stays on screen before the next one is shown, when a delegation is followed live;
 *  shorter while the panel is two or more steps behind what has already happened. */
const STEP_DWELL_MS = 1100;
const STEP_CATCH_UP_MS = 700;

/** Where the step panel of a followed delegation is: the step it shows, and the step the delegation is really at. */
export interface StepProgress {
  shown: number;
  target: number;
}

/** The step a delegation is at: the one in progress or waiting, else the one that stopped it, else the last one
 *  that ran. */
function currentIndex(views: StepView[]): number {
  const going = views.findIndex((v) => v.state === "active" || v.state === "approval" || v.state === "unconfirmed");
  if (going >= 0) return going;
  const halt = views.findIndex((v) => v.state === "blocked" || v.state === "failed");
  if (halt >= 0) return halt;
  const next = views.findIndex((v) => v.state === "pending");
  if (next >= 0) return next;
  for (let i = views.length - 1; i >= 0; i--) if (views[i].state !== "skipped") return i;
  return 0;
}

function short(v: string | null | undefined, head = 8, tail = 6): string {
  if (!v) return "";
  return v.length > head + tail + 1 ? v.slice(0, head) + "…" + v.slice(-tail) : v;
}

/** What is being done at one step, in a sentence with the values of this delegation (the order, the checks, the
 *  wallet, the transaction), and one more line of detail where there is one. */
function describeStep(view: StepView, info: PipelineInfo): { text: string; extra?: string | null } {
  const e = view.last;
  const s = view.state;
  const agent = info.pick.agent;
  switch (view.key) {
    case "pick": {
      const { by, listed, price, seller } = info.pick;
      return {
        text:
          (by ?? "Delego") +
          (listed ? " read the " + listed + " Agent Cards in the AgentPort A2A registry (price, seller tier, review count and average)" : " read the Agent Cards in the AgentPort A2A registry") +
          " and picked " +
          agent +
          " for this task",
        extra: [price, seller].filter(Boolean).join(" · ") || null,
      };
    }
    case "inspect":
      if (s === "pending" || s === "active") return { text: "Reading the record of " + agent + " with seller_info: its seller, description, input schema, price and reviews…" };
      return { text: info.inspect.note };
    case "mandate": {
      if (info.noOrder && s === "blocked") return { text: info.noOrder };
      if (!e) return { text: "A2A message/send to " + agent + " → waiting for the task to answer payment-required with an HSP order…" };
      const where = [e.merchant ? "to " + e.merchant : null, e.network ? "on " + networkName(e.network) : null].filter(Boolean).join(" ");
      return {
        text: "The task answered input-required · payment-required: an HSP order for $" + (e.amount ?? "?") + (e.token ? " " + e.token : "") + (where ? " " + where : ""),
        extra: [e.flow_id ? "order " + short(e.flow_id, 10, 4) : null, e.pay_to ? "pay to " + short(e.pay_to, 6, 4) : null].filter(Boolean).join(" · ") || null,
      };
    }
    case "guard": {
      if (s === "active" || s === "pending")
        return { text: "The Spend Guard reads the order at HSP and runs the pre-signature checks (order, quote, typed data, token, nonce) and your spend policy. The wallet signs only if all of it passes…" };
      if (s === "approval") return { text: "Over your approval threshold: the payment waits for a person, and the wallet has not signed", extra: e?.detail ?? null };
      if (s === "blocked") return { text: (e?.title ?? "Blocked before signing") + ": the wallet key did not sign", extra: e?.detail ?? null };
      if (s === "failed") return { text: (e?.detail ?? e?.title ?? "The payment could not be started") + ": nothing was signed" };
      const { presign, policy } = splitChecks(e?.checks);
      const passed = (list: PolicyCheck[]) => list.filter((c) => c.ok).length + " of " + list.length;
      return {
        text:
          presign.length || policy.length
            ? "Passed: " + [presign.length ? passed(presign) + " pre-signature checks" : null, policy.length ? passed(policy) + " spend-policy rules" : null].filter(Boolean).join(" and ") + ". The wallet may sign"
            : (e?.detail ?? "Pre-signature checks and spend policy passed. The wallet may sign"),
        extra: e?.detail ?? null,
      };
    }
    case "sign":
      if (s === "skipped") return { text: "Not signed: the wallet key was not used" };
      if (s === "active" || s === "pending") return { text: "The wallet signs an EIP-3009 authorization for exactly this order: this amount, this recipient, one nonce, a deadline…" };
      return {
        text: "Signed by the wallet" + (e?.payer ? " " + short(e.payer, 6, 4) : "") + ": an EIP-3009 authorization for exactly this order",
        extra: [e?.mandate_hash ? "digest " + short(e.mandate_hash, 10, 6) : null, e?.valid_until ? "valid until " + formatDateTime(e.valid_until) : null].filter(Boolean).join(" · ") || null,
      };
    case "hsp":
      if (s === "active" || s === "pending") return { text: "HSP submits the signed payment and it is waited for on the payment chain…" };
      if (s === "failed") return { text: e?.detail ?? "The HSP payment failed" };
      if (s === "unconfirmed") return { text: (e?.detail ?? "HSP has not confirmed the payment yet") + ": the money may have moved, so it is not paid again" };
      return {
        text: "HSP settled the payment on chain" + (e?.hsp_status ? " (" + e.hsp_status + ")" : ""),
        extra: e?.tx_hash ? "transaction " + short(e.tx_hash, 10, 6) : null,
      };
    case "result":
      if (s === "active" || s === "pending")
        return { text: "payment-submitted goes to the same A2A task → the market checks the payment with HSP field by field, then runs " + agent + " once…" };
      if (s === "unconfirmed") return { text: (e?.detail ?? "The result is not collected yet") + ": it can be asked for again later and is never paid twice" };
      if (s === "failed") return { text: (e?.title ?? "The agent failed after payment") + ": the payment is refunded" };
      return { text: "The market confirmed the payment and " + agent + " completed the task: result and receipt received" };
    default: {
      const { note, check, score, reason } = info.review;
      if (s === "pending") return { text: "Next: Delego checks the result against your request and leaves the payer's review" };
      return {
        text: note,
        extra: [check ? "checked: " + check : null, reason ? "review" + (typeof score === "number" ? " " + score + "/5" : "") + ": " + reason : null].filter(Boolean).join(" · ") || null,
      };
    }
  }
}

/** Which step to show: the one the delegation is at. Followed live, every step is shown on its way there (each
 *  for a moment), so the panel reads as one line of work that keeps updating; a finished or saved delegation
 *  shows where it ended. Steps that were skipped are passed over. */
function useShownStep(views: StepView[], follow: boolean): StepProgress {
  const target = currentIndex(views);
  const latest = useRef(views);
  useEffect(() => {
    latest.current = views;
  });
  const [shown, setShown] = useState(() => (follow ? 0 : target));
  useEffect(() => {
    if (shown >= target) {
      if (shown > target) setShown(target);
      return;
    }
    const t = window.setTimeout(() => {
      setShown((at) => {
        let next = at + 1;
        while (next < target && latest.current[next]?.state === "skipped") next += 1;
        return Math.min(next, target);
      });
    }, target - shown >= 2 ? STEP_CATCH_UP_MS : STEP_DWELL_MS);
    return () => window.clearTimeout(t);
  }, [shown, target]);
  return { shown: Math.min(shown, target), target };
}

/** The step being worked on, alone: its number, its name, what is being done with the values of this delegation,
 *  and a row of ticks for how far along it is. It is replaced by the next step as the delegation moves on. */
function NowStep({
  views,
  info,
  follow,
  onProgress,
}: {
  views: StepView[];
  info: PipelineInfo;
  follow: boolean;
  onProgress?: (p: StepProgress) => void;
}) {
  const { shown: at, target } = useShownStep(views, follow);
  const report = useRef(onProgress);
  useEffect(() => {
    report.current = onProgress;
  });
  // the card shows what a step produced (the checks, the result, the review) once the panel has reached that step
  useEffect(() => {
    report.current?.({ shown: at, target });
  }, [at, target]);
  const view = views[at];
  const starts = A2A_PIPELINE_PHASES.map((_, i) => A2A_PIPELINE_PHASES.slice(0, i).reduce((n, ph) => n + ph.span, 0));
  const phase = A2A_PIPELINE_PHASES.filter((_, i) => at >= starts[i]).pop();
  const { text, extra } = describeStep(view, info);
  return (
    <div className={cx("now-step", `is-${view.state}`)} role="status" aria-live="polite" aria-label={`Step ${at + 1} of ${views.length}: ${view.label}`}>
      <div className="now-head">
        <span className="now-node" aria-hidden="true">
          <NodeGlyph state={view.state} index={at} />
        </span>
        <span className="now-count">
          Step {at + 1} of {views.length}
        </span>
        {phase && <span className="now-phase">{phase.label}</span>}
        <span className="now-ticks" aria-hidden="true">
          {views.map((v, i) => (
            <span key={v.key} className={cx("now-tick", i < at ? `is-${v.state}` : i === at ? `is-${view.state} is-now` : "is-pending")} title={`${i + 1}. ${v.label}`} />
          ))}
        </span>
      </div>
      <div className="now-body" key={`${view.key}:${view.state}`}>
        <p className="now-title">
          {view.label}
          <span className={cx("step-state", `is-${view.state}`)}>{STATE_TEXT[view.state]}</span>
        </p>
        <p className="now-text">{text}</p>
        {extra && extra !== text && <p className="now-extra">{extra}</p>}
      </div>
    </div>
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

const NOTE_TONE: Partial<Record<NodeState, string>> = {
  done: "success-text",
  blocked: "danger-text",
  failed: "danger-text",
  approval: "warning-text",
  unconfirmed: "warning-text",
};

/** The stages of an A2A delegation that are not payment steps: what the chat events say about them. */
function PipelineBody({ view, info }: { view: StepView; info: PipelineInfo }) {
  if (view.key === "pick") {
    const { agent, by, listed, price, seller } = info.pick;
    return (
      <>
        <p className="step-note success-text">
          {by ? `${by} picked ` : "Picked "}
          <strong>{agent}</strong>
          {listed ? ` out of ${listed} agents listed in the AgentPort A2A registry` : ""}
        </p>
        <p className="step-note">
          It sees each Agent Card's price, seller tier, review count and average, and takes the cheaper one when two are good enough
          {price || seller ? ` · this one: ${[price, seller].filter(Boolean).join(" · ")}` : ""}
        </p>
      </>
    );
  }
  if (view.key === "inspect") return <p className={cx("step-note", NOTE_TONE[view.state])}>{info.inspect.note}</p>;
  const { note, check, score, reason } = info.review;
  return (
    <>
      <p className={cx("step-note", NOTE_TONE[view.state])}>{note}</p>
      {check && (
        <p className="step-note">
          <span className="muted">Checked</span> {check}
        </p>
      )}
      {reason && (
        <p className="step-note">
          <span className="muted">Review{typeof score === "number" ? ` ${score}/5` : ""}</span> {reason}
        </p>
      )}
    </>
  );
}

function StepBody({
  view,
  onDecide,
  running,
  variant,
  hideBoxes,
  info,
}: {
  view: StepView;
  onDecide?: ApprovalHandler;
  running: boolean;
  variant: StepperVariant;
  hideBoxes: boolean;
  info?: PipelineInfo;
}) {
  const e = view.last;
  const mcp = variant === "mcp";
  const a2a = variant === "a2a";
  if (info && (view.key === "pick" || view.key === "inspect" || view.key === "review")) {
    return view.state === "pending" ? <p className="step-note">{view.desc}</p> : <PipelineBody view={view} info={info} />;
  }
  if (info?.noOrder && view.key === "mandate" && view.state === "blocked") {
    return <p className="step-note danger-text">{info.noOrder}</p>;
  }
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
  pipeline,
  live = false,
  onProgress,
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
  /** An A2A delegation by Delego: show the whole pipeline (pick → inspect → the payment steps → verify · review). */
  pipeline?: PipelineInfo;
  /** The run this delegation belongs to is going on now: the step panel walks through the steps as they happen. */
  live?: boolean;
  /** Told where the step panel is (the step it shows, the step the delegation is at), each time either changes. */
  onProgress?: (p: StepProgress) => void;
}) {
  const [expanded, setExpanded] = useState(false);
  // decided once, when the card appears: a delegation met while its run is going on is followed step by step, a
  // saved one shows where it ended
  const [follow] = useState(live);
  const steps = variant === "a2a" ? A2A_PAYMENT_STEPS : variant === "mcp" ? MCP_PAYMENT_STEPS : PAYMENT_STEPS;
  const info = variant === "a2a" ? pipeline : undefined;
  const views = info ? derivePipeline(events, running, finalStatus, info) : deriveSteps(events, running, finalStatus, steps);
  const showDetails = !compact || expanded;
  const guard = views.find((v) => v.key === "guard");
  const approvalEvent = guard?.state === "approval" ? guard.last : undefined;
  const blockedEvent = guard?.state === "blocked" ? guard.last : undefined;

  return (
    <div className={cx("stepper", compact && "stepper-compact")}>
      {info && compact ? (
        // on a delegation card: the step being worked on, alone, replaced as the delegation moves on (the whole
        // list is one click away)
        <NowStep views={views} info={info} follow={follow} onProgress={onProgress} />
      ) : (
        <PaymentRail views={views} size={compact ? "sm" : "md"} phases={info ? A2A_PIPELINE_PHASES : undefined} />
      )}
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
                <StepBody view={v} onDecide={onDecide} running={running} variant={variant} hideBoxes={hideBoxes} info={info} />
              </div>
            </li>
          ))}
        </ol>
      )}
      {compact && (
        <button type="button" className="link-btn stepper-toggle" aria-expanded={expanded} onClick={() => setExpanded((x) => !x)}>
          {expanded ? (info ? "▾ Hide the steps" : "▾ Hide payment steps") : info ? `▸ Show all ${views.length} steps` : "▸ Show payment steps"}
        </button>
      )}
    </div>
  );
}
