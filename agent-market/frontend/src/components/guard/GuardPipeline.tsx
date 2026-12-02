// Signing pipeline of one guard decision (HSP order → pre-signature checks · policy → signature → HSP submit →
// on-chain)
// and the HSP payment lifecycle track (required → … → finalized).
import type { GuardDecision, PaymentHistoryEntry } from "../../types";
import { cx } from "../ui";
import { STEP_STATE_TEXT, guardSteps, type StepState } from "./decision";
import { PAYMENT_FLOW, PAYMENT_SHORT, PAYMENT_STATUS_LABEL, labelOf } from "./labels";

const STEP_ICON: Record<StepState, string> = {
  ok: "✓",
  fail: "✕",
  wait: "⏸",
  active: "…",
  skip: "–",
  none: "⊘",
};

export function GuardPipeline({ decision }: { decision: GuardDecision }) {
  const steps = guardSteps(decision);
  return (
    <ol className="g-pipe" aria-label="Guard steps: HSP order, pre-signature checks and policy, signature, HSP submit, on-chain">
      {steps.map((s, i) => (
        <li key={s.key} className={cx("g-pipe-step", `is-${s.state}`)}>
          <span className="g-pipe-icon" aria-hidden="true">
            {STEP_ICON[s.state]}
          </span>
          <span className="g-pipe-text">
            <span className="g-pipe-title">
              <span className="g-pipe-num" aria-hidden="true">
                {i + 1}
              </span>
              {s.title}
            </span>
            <span className="g-pipe-sub">{s.sub}</span>
            <span className="sr-only">Status: {STEP_STATE_TEXT[s.state]}</span>
          </span>
        </li>
      ))}
    </ol>
  );
}

type TrackState = "done" | "current" | "todo" | "fail";

/** HSP payment lifecycle; a failed payment marks the step after the last state it reached. */
export function HspStatusTrack({ status, history }: { status: string; history?: PaymentHistoryEntry[] | null }) {
  const failed = status === "payment-failed";
  let reached = PAYMENT_FLOW.indexOf(status);
  if (failed) {
    const prev = [...(history ?? [])].reverse().find((h) => h.status !== "payment-failed");
    reached = prev ? Math.max(0, PAYMENT_FLOW.indexOf(prev.status)) : 0;
  }
  const last = PAYMENT_FLOW.length - 1;
  return (
    <ol className="g-track" aria-label={`HSP payment status: ${labelOf(PAYMENT_STATUS_LABEL, status)}`}>
      {PAYMENT_FLOW.map((s, i) => {
        let st: TrackState = "todo";
        if (i < reached) st = "done";
        else if (i === reached) st = failed || i === last ? "done" : "current";
        else if (failed && i === reached + 1) st = "fail";
        return (
          <li key={s} className={cx("g-track-step", `is-${st}`)} title={`${labelOf(PAYMENT_STATUS_LABEL, s)} (${s})`}>
            <span className="g-track-dot" aria-hidden="true" />
            <span className="g-track-label">{st === "fail" ? "Failed" : PAYMENT_SHORT[s]}</span>
          </li>
        );
      })}
    </ol>
  );
}
