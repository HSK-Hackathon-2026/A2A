// Brand marks of the two services.
// AgentPort: the AgentPort terminal seen from above — a hub with the gold settlement coin and three jet bridges, an
// agent (a small robot head, as in the home animation) docked at each. Delego: a hand-off — one node passes the task
// to another.
import { useId } from "react";
import type { ServiceId } from "../lib/service";

// The mark's three gates: angle (0° = east, clockwise), the bridge from the hub, and the docked agent's centre.
// Agents stay upright; the top one sits a little closer so its antenna stays inside the mark.
const MARK_GATES = [
  { deg: -90, r: 9 },
  { deg: 30, r: 10.4 },
  { deg: 150, r: 10.4 },
].map(({ deg, r }) => {
  const a = (deg * Math.PI) / 180;
  const at = (d: number) => [16 + d * Math.cos(a), 16 + d * Math.sin(a)].map((v) => Math.round(v * 100) / 100);
  return { deg, bridge: [at(4.1), at(6.9)], head: at(r) };
});

/** An agent in the mark, centred on (0, 0): white head, indigo eyes, gold antenna tip. */
function MarkAgent() {
  return (
    <g className="ap-mark-head">
      <path d="M0 -3.6V-5" stroke="#fff" strokeWidth=".9" strokeLinecap="round" />
      <circle cy="-5.6" r=".8" fill="#ffd166" />
      <rect x="-4.2" y="-3.6" width="8.4" height="7.2" rx="2.4" fill="#fff" />
      <rect x="-2.55" y="-1.1" width="1.6" height="2.4" rx=".8" fill="#4338ca" />
      <rect x=".95" y="-1.1" width="1.6" height="2.4" rx=".8" fill="#4338ca" />
    </g>
  );
}

export function AgentPortMark({ size = 30 }: { size?: number }) {
  const id = useId().replace(/[^a-zA-Z0-9_-]/g, "");
  return (
    <svg width={size} height={size} viewBox="0 0 32 32" aria-hidden="true" className="brand-mark ap-mark">
      <defs>
        <linearGradient id={`ap-${id}`} x1="0" y1="0" x2="1" y2="1">
          <stop offset="0" stopColor="#4f46e5" />
          <stop offset="1" stopColor="#8b5cf6" />
        </linearGradient>
      </defs>
      <rect width="32" height="32" rx="9" fill={`url(#ap-${id})`} />
      <g className="ap-mark-gates">
        {MARK_GATES.map((g) => (
          <g key={g.deg}>
            <path
              d={`M${g.bridge[0][0]} ${g.bridge[0][1]}L${g.bridge[1][0]} ${g.bridge[1][1]}`}
              stroke="#fff"
              strokeOpacity=".8"
              strokeWidth="1.7"
              strokeLinecap="round"
            />
            <g transform={`translate(${g.head[0]} ${g.head[1]})`}>
              <MarkAgent />
            </g>
          </g>
        ))}
      </g>
      <circle cx="16" cy="16" r="4.3" fill="#fff" />
      <circle cx="16" cy="16" r="2.25" fill="#ffd166" stroke="#f4b740" strokeWidth=".6" />
    </svg>
  );
}

export function DelegoMark({ size = 30 }: { size?: number }) {
  const id = useId().replace(/[^a-zA-Z0-9_-]/g, "");
  return (
    <svg width={size} height={size} viewBox="0 0 32 32" aria-hidden="true" className="brand-mark dg-mark">
      <defs>
        <linearGradient id={`dg-${id}`} x1="0" y1="0" x2="1" y2="1">
          <stop offset="0" stopColor="#0f766e" />
          <stop offset="1" stopColor="#0ea5e9" />
        </linearGradient>
      </defs>
      <rect width="32" height="32" rx="9" fill={`url(#dg-${id})`} />
      <circle cx="10" cy="16" r="4.2" fill="#fff" />
      <path d="M15.2 16h7.3" stroke="#fff" strokeWidth="2.2" strokeLinecap="round" strokeDasharray="0.1 3.4" />
      <path d="M19.8 12.6 23.4 16l-3.6 3.4" fill="none" stroke="#fff" strokeWidth="2.2" strokeLinecap="round" strokeLinejoin="round" />
      <circle cx="24.2" cy="9.4" r="2.6" fill="#a7f3d0" />
    </svg>
  );
}

export function ServiceMark({ service, size = 30 }: { service: ServiceId; size?: number }) {
  return service === "delego" ? <DelegoMark size={size} /> : <AgentPortMark size={size} />;
}

/** Kept for existing imports: the AgentPort mark. */
export const BrandMark = AgentPortMark;
