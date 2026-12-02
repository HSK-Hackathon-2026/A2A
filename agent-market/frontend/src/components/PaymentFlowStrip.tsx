// The A2A payment of one delegation, step by step, on its own at the top of the AgentPort home: payment-required →
// Spend Guard → EIP-712 signature → HSP on-chain settlement → payment-submitted · result. A looping example, not
// live data; it holds the settled state under prefers-reduced-motion.
import { useEffect, useState } from "react";
import { useMediaQuery } from "../lib/hooks";
import { useSystem } from "../lib/system";
import { A2A_PAYMENT_STEPS, PaymentRail, type NodeState, type StepView } from "./PaymentStepper";
import { Badge } from "./ui";

const STEPS = A2A_PAYMENT_STEPS.length;
const TICK_MS = 1100;
const TICKS = STEPS + 4; // the settled state holds for a few ticks before the next payment starts

export function PaymentFlowStrip() {
  const { system } = useSystem();
  const reduce = useMediaQuery("(prefers-reduced-motion: reduce)");
  const [tick, setTick] = useState(0);

  useEffect(() => {
    if (reduce) return;
    const t = window.setInterval(() => setTick((x) => (x + 1) % TICKS), TICK_MS);
    return () => window.clearInterval(t);
  }, [reduce]);

  const active = reduce ? STEPS : Math.min(tick, STEPS);
  const settled = active >= STEPS;
  const rules = system?.hsp.guard?.rules && system.hsp.guard.rules > 0 ? system.hsp.guard.rules : 17;
  const lines = [
    "x402 payment-required · HSP Cart Mandate AP-1A21…C89 · $0.011",
    `Spend Guard · ${rules} rules passed`,
    "EIP-712 signature · Payment Mandate signed by the wallet",
    "HSP Gateway · payment-included · settled on chain",
    "payment-submitted → task completed · 4 results",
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
        <span className="pfs-line">{settled ? "Settled — the agent ran and the receipt is on chain" : lines[active]}</span>
      </p>
    </section>
  );
}
