// AgentPort's onboarding illustration, drawn into the hero: the AgentPort terminal seen from above — the logo's
// indigo hub with the gold settlement coin and three jet bridges — with two agents docked and a third coming down
// from the payment strip above to dock at the free gate. Agents are small robot heads; the arriving one smiles once
// its call is settled. Honours prefers-reduced-motion and pauses while off screen.
import { useEffect, useId, useRef } from "react";
import { useMediaQuery } from "../lib/hooks";

const HUB = { x: 250, y: 236, r: 58 };
const BRIDGE = 26; // jet bridge length from the terminal edge
const POD = { w: 40, h: 34 }; // an agent's head
const STOP_Y = HUB.y - HUB.r - BRIDGE - POD.h / 2 + 2; // the arriving agent's centre at the top gate
// comes down from under the payment strip, swings over and runs straight in to the top gate (not drawn)
const ROUTE = `M 58 -26 C 58 58 ${HUB.x} 14 ${HUB.x} 78 L ${HUB.x} ${STOP_Y}`;
// agents already docked: gate angle (0° = east, clockwise) and antenna colour
const DOCKED = [
  { deg: 150, tone: "#a78bfa", blink: "0.6s" },
  { deg: 30, tone: "#2dd4bf", blink: "2.1s" },
];

// one loop, in seconds
const LOOP = 7.6;
const TL = { enter: [0, 0.6], route: [0, 3.6], dock: [3.6, 4.1], pulse: [4.1, 5.2], leave: [6.4, 7.0] } as const;

const clamp = (v: number, lo = 0, hi = 1) => Math.min(hi, Math.max(lo, v));
const prog = (t: number, [a, b]: readonly [number, number]) => clamp((t - a) / (b - a));
const easeInOut = (x: number) => (x < 0.5 ? 4 * x * x * x : 1 - (-2 * x + 2) ** 3 / 2);
const easeOut = (x: number) => 1 - (1 - x) ** 3;

function polar(r: number, deg: number) {
  const a = (deg * Math.PI) / 180;
  return { x: HUB.x + r * Math.cos(a), y: HUB.y + r * Math.sin(a) };
}

/** An agent: a rounded head with two eyes and an antenna, centred on (0, 0); `happy` eyes are shown by the parent. */
function Agent({ tone, blink }: { tone: string; blink?: string }) {
  return (
    <>
      <path d={`M0 ${-POD.h / 2} V${-POD.h / 2 - 8}`} className="apx-antenna" />
      <circle cy={-POD.h / 2 - 10} r="3.8" fill={tone} />
      <rect x={-POD.w / 2} y={-POD.h / 2} width={POD.w} height={POD.h} rx="11" className="apx-head" />
      <g className="apx-eyes" style={blink ? { animationDelay: blink } : undefined}>
        <rect x="-11.5" y="-6" width="6.5" height="10" rx="3.25" />
        <rect x="5" y="-6" width="6.5" height="10" rx="3.25" />
      </g>
      <path d="M-12.5 1.5 Q-8.25 -5 -4 1.5 M4 1.5 Q8.25 -5 12.5 1.5" className="apx-eyes-happy" />
    </>
  );
}

export function AirportScene() {
  const reduce = useMediaQuery("(prefers-reduced-motion: reduce)");
  const uid = useId().replace(/[^a-zA-Z0-9_-]/g, "");
  const wrapRef = useRef<HTMLElement>(null);
  const routeRef = useRef<SVGPathElement>(null);
  const agentRef = useRef<SVGGElement>(null);
  const bridgeRef = useRef<SVGRectElement>(null);
  const pulseRef = useRef<SVGCircleElement>(null);

  useEffect(() => {
    const route = routeRef.current;
    const len = route ? route.getTotalLength() : 0;

    const draw = (t: number) => {
      const agent = agentRef.current;
      if (!route || !agent) return;
      // the agent: along the route, leaning a little into its turns, then docked; fades in on arrival, out before
      // the next one
      const s = easeInOut(prog(t, TL.route)) * len;
      const a = route.getPointAtLength(s);
      const b = s + 1 <= len ? route.getPointAtLength(s + 1) : null;
      const lean = b ? clamp((b.x - a.x) / Math.max(0.001, Math.hypot(b.x - a.x, b.y - a.y)), -1, 1) * 12 : 0;
      agent.setAttribute("transform", `translate(${a.x.toFixed(2)} ${a.y.toFixed(2)}) rotate(${lean.toFixed(1)})`);
      agent.style.opacity = String(t < TL.leave[0] ? prog(t, TL.enter) : 1 - prog(t, TL.leave));
      // it smiles from the moment the call is settled until it leaves
      const happy = t >= TL.pulse[0] && t < TL.leave[1] ? "1" : "0";
      if (agent.dataset.happy !== happy) agent.dataset.happy = happy;
      // the jet bridge reaches out to the docked agent and pulls back as it leaves
      const k = t < TL.dock[0] ? 0.25 : t < TL.leave[0] ? 0.25 + 0.75 * easeOut(prog(t, TL.dock)) : 1 - 0.75 * prog(t, TL.leave);
      const reach = BRIDGE * k;
      bridgeRef.current?.setAttribute("y", String(HUB.y - HUB.r - reach));
      bridgeRef.current?.setAttribute("height", String(reach + 3));
      // one gold ripple from the coin when it docks: the call is settled
      const p = prog(t, TL.pulse);
      pulseRef.current?.setAttribute("r", String(HUB.r + 3 + 30 * easeOut(p)));
      if (pulseRef.current) pulseRef.current.style.opacity = String(p > 0 && p < 1 ? 0.7 * (1 - p) : 0);
    };

    if (reduce) {
      draw(TL.leave[0] - 0.1); // docked, bridge out, smiling
      return;
    }

    let raf = 0;
    let origin = performance.now();
    let pausedAt: number | null = null;
    const frame = (now: number) => {
      if (!agentRef.current) return; // unmounted
      // a frame's timestamp can be a little earlier than `origin`, so never go negative
      const elapsed = Math.max(0, (now - origin) / 1000);
      draw(elapsed % LOOP);
      raf = requestAnimationFrame(frame);
    };
    raf = requestAnimationFrame(frame);

    const io = new IntersectionObserver(([entry]) => {
      if (!entry) return;
      if (!entry.isIntersecting && pausedAt === null) {
        cancelAnimationFrame(raf);
        pausedAt = performance.now();
      } else if (entry.isIntersecting && pausedAt !== null) {
        origin += performance.now() - pausedAt;
        pausedAt = null;
        raf = requestAnimationFrame(frame);
      }
    });
    if (wrapRef.current) io.observe(wrapRef.current);
    return () => {
      cancelAnimationFrame(raf);
      io.disconnect();
    };
  }, [reduce]);

  return (
    <figure className="apx" ref={wrapRef}>
      <svg
        className="apx-svg"
        viewBox="0 0 440 330"
        role="img"
        aria-label="Top view of the AgentPort terminal: two agents are docked and a third comes in to dock at the free gate"
      >
        <defs>
          <linearGradient id={`roof-${uid}`} x1="0" y1="0" x2="1" y2="1">
            <stop offset="0" stopColor="#4f46e5" />
            <stop offset="1" stopColor="#8b5cf6" />
          </linearGradient>
          <radialGradient id={`apron-${uid}`}>
            <stop offset="0" stopColor="#6d5ef5" stopOpacity="0.16" />
            <stop offset="0.62" stopColor="#6d5ef5" stopOpacity="0.06" />
            <stop offset="1" stopColor="#6d5ef5" stopOpacity="0" />
          </radialGradient>
        </defs>

        <circle cx={HUB.x} cy={HUB.y} r="178" fill={`url(#apron-${uid})`} />
        <path ref={routeRef} d={ROUTE} fill="none" stroke="none" />

        {DOCKED.map((g) => {
          const c = polar(HUB.r + BRIDGE + 18, g.deg);
          return (
            <g key={g.deg}>
              <rect
                x={HUB.x - 5}
                y={HUB.y - HUB.r - BRIDGE}
                width="10"
                height={BRIDGE + 3}
                rx="2"
                className="apx-bridge"
                transform={`rotate(${g.deg + 90} ${HUB.x} ${HUB.y})`}
              />
              <g transform={`translate(${c.x.toFixed(2)} ${c.y.toFixed(2)})`}>
                <Agent tone={g.tone} blink={g.blink} />
              </g>
            </g>
          );
        })}
        <rect ref={bridgeRef} x={HUB.x - 5} y={HUB.y - HUB.r - 7} width="10" height="10" rx="2" className="apx-bridge" />

        <circle cx={HUB.x} cy={HUB.y} r={HUB.r + 5} className="apx-terminal-edge" />
        <circle cx={HUB.x} cy={HUB.y} r={HUB.r} fill={`url(#roof-${uid})`} />
        <circle cx={HUB.x} cy={HUB.y} r={HUB.r - 15} className="apx-roof" />
        <circle ref={pulseRef} cx={HUB.x} cy={HUB.y} r={HUB.r + 3} className="apx-pulse" style={{ opacity: 0 }} />
        <circle cx={HUB.x} cy={HUB.y} r="17" className="apx-coin" />

        <g ref={agentRef} className="apx-agent-live" style={{ opacity: 0 }}>
          <Agent tone="#ffd166" />
        </g>
      </svg>
    </figure>
  );
}
