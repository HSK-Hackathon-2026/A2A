// One A2A delegation from end to end, step by step, on its own at the top of the AgentPort home — the same eight
// stages a Delego purchase card shows: the buyer agent's model picks the agent → the seller is inspected → HSP order
// → pre-signature checks · spend policy → wallet signature (EIP-3009) → HSP submit · on-chain → redeem · result →
// verify · review. A looping example, not live data (network and coin come from the system payload); it holds the
// finished state under prefers-reduced-motion.
import { useEffect, useState } from "react";
import { useMediaQuery } from "../lib/hooks";
import { useSystem } from "../lib/system";
import { A2A_PIPELINE_PHASES, A2A_PIPELINE_STEPS, PaymentRail, type NodeState, type StepView } from "./PaymentStepper";
import { Badge } from "./ui";

const STEPS = A2A_PIPELINE_STEPS.length;
const TICK_MS = 1300;
const TICKS = STEPS + 4; // the finished state holds for a few ticks before the next delegation starts

export function PaymentFlowStrip() {
  const { system, payment } = useSystem();
  const reduce = useMediaQuery("(prefers-reduced-motion: reduce)");
  const [tick, setTick] = useState(0);

  useEffect(() => {
    if (reduce) return;
    const t = window.setInterval(() => setTick((x) => (x + 1) % TICKS), TICK_MS);
    return () => window.clearInterval(t);
  }, [reduce]);

  const active = reduce ? STEPS : Math.min(tick, STEPS);
  const settled = active >= STEPS;
  const rules = system?.hsp.guard?.rules && system.hsp.guard.rules > 0 ? system.hsp.guard.rules : 36;
  const coin = payment.coin ?? "USDC";
  // one line per stage, in the order agent.py runs a delegation
  const lines = [
    "the buyer agent's model reads every Agent Card (price · seller tier · reviews) → delegate_web_search",
    "seller_info before buying: seller Market Labs · description · input schema · reviews → your seller rules",
    `A2A message/send → payment-required · HSP order 7f3a…c21e · $0.011 ${coin} on ${payment.name}`,
    `24 pre-signature checks · ${rules} spend-policy rules passed`,
    "EIP-3009 authorization signed by the wallet for exactly this order",
    `HSP submitted the payment · payment-included on ${payment.name}`,
    "payment-submitted → the market checked the payment with HSP → the agent ran once → task completed",
    "result checked against the request → the payer's review 5/5 → the seller's tier, price ceiling and payout hold",
  ];
  const views: StepView[] = A2A_PIPELINE_STEPS.map((s, i) => {
    const state: NodeState = i < active ? "done" : i === active ? "active" : "pending";
    return { ...s, state, events: [] };
  });

  return (
    <section className="pfs" aria-label="One A2A delegation, end to end (example)">
      <div className="pfs-head">
        <span className="pfs-live" aria-hidden="true" />
        <strong>One A2A delegation, end to end</strong>
        <span className="pfs-sub">example · 🔎 Web search agent · pick → pay → verify</span>
        <Badge tone={settled ? "success" : "info"}>{settled ? "Paid · verified · reviewed" : A2A_PIPELINE_STEPS[active].label}</Badge>
      </div>
      <div className="pfs-rail">
        <PaymentRail views={views} size="sm" phases={A2A_PIPELINE_PHASES} />
      </div>
      <p className="pfs-log">
        <span className={settled ? "pfs-check is-done" : "pfs-check"} aria-hidden="true">
          {settled ? "✓" : "…"}
        </span>
        <span className="pfs-line">
          {settled ? `Settled on ${payment.name} — the receipt links to the explorer and the review moves the seller's tier` : lines[active]}
        </span>
      </p>
    </section>
  );
}
