// The A2A payment of one delegation, step by step, on its own at the top of the AgentPort home: HSP order →
// pre-signature checks · spend policy → wallet signature (EIP-3009) → HSP submit · on-chain → redeem · result. A
// looping example, not live data (network and coin come from the system payload); it holds the settled state under
// prefers-reduced-motion.
import { useEffect, useState } from "react";
import { useMediaQuery } from "../lib/hooks";
import { useSystem } from "../lib/system";
import { A2A_PAYMENT_STEPS, PaymentRail, type NodeState, type StepView } from "./PaymentStepper";
import { Badge } from "./ui";

const STEPS = A2A_PAYMENT_STEPS.length;
const TICK_MS = 1100;
const TICKS = STEPS + 4; // the settled state holds for a few ticks before the next payment starts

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
  const lines = [
    `payment-required · HSP order 7f3a…c21e · $0.011 ${coin} on ${payment.name}`,
    `24 pre-signature checks · ${rules} spend-policy rules passed`,
    "EIP-3009 authorization signed by the wallet for exactly this order",
    `HSP submitted the payment · payment-included on ${payment.name}`,
    "payment-submitted → market redeemed it → task completed",
  ];
  const views: StepView[] = A2A_PAYMENT_STEPS.map((s, i) => {
    const state: NodeState = i < active ? "done" : i === active ? "active" : "pending";
    return { ...s, state, events: [] };
  });

  return (
    <section className="pfs" aria-label="A2A payment of one delegation (example)">
      <div className="pfs-head">
        <span className="pfs-live" aria-hidden="true" />
        <strong>A2A payment of one delegation</strong>
        <span className="pfs-sub">example · 🔎 Web search agent</span>
        <Badge tone={settled ? "success" : "info"}>{settled ? "Settled" : A2A_PAYMENT_STEPS[active].label}</Badge>
      </div>
      <div className="pfs-rail">
        <PaymentRail views={views} size="sm" />
      </div>
      <p className="pfs-log">
        <span className={settled ? "pfs-check is-done" : "pfs-check"} aria-hidden="true">
          {settled ? "✓" : "…"}
        </span>
        <span className="pfs-line">{settled ? `Settled on ${payment.name} — the agent ran and the receipt links to the explorer` : lines[active]}</span>
      </p>
    </section>
  );
}
