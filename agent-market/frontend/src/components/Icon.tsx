// Line icons for the Delego app shell (24×24, stroked with currentColor).
import type { ReactNode } from "react";

const ICONS = {
  plus: <path d="M12 5v14M5 12h14" />,
  home: <path d="M4 11.2 12 4.8l8 6.4V19a1 1 0 0 1-1 1h-4.4v-5.2H9.4V20H5a1 1 0 0 1-1-1z" />,
  chat: <path d="M5 6.8A2.8 2.8 0 0 1 7.8 4h8.4A2.8 2.8 0 0 1 19 6.8v6.4a2.8 2.8 0 0 1-2.8 2.8H11l-4.2 3.6V16A2.8 2.8 0 0 1 5 13.2z" />,
  shield: (
    <>
      <path d="M12 3.6 5.6 6.1v5.1c0 4 2.7 7.4 6.4 9.2 3.7-1.8 6.4-5.2 6.4-9.2V6.1z" />
      <path d="m9.2 12 2 2 3.8-3.9" />
    </>
  ),
  wallet: (
    <>
      <path d="M4.5 7.6A2.6 2.6 0 0 1 7.1 5H17v2.6" />
      <path d="M4.5 7.6V17a2 2 0 0 0 2 2h12a1 1 0 0 0 1-1V9.2a1 1 0 0 0-1-1H7.1a2.6 2.6 0 0 1-2.6-2.6" />
      <circle cx="15.8" cy="13.6" r="1.1" />
    </>
  ),
  history: (
    <>
      <path d="M4.6 12a7.4 7.4 0 1 0 2.2-5.3" />
      <path d="M4.4 4.6v3.6H8" />
      <path d="M12 8.2v4.1l2.7 1.7" />
    </>
  ),
  link: (
    <>
      <path d="M10.2 13.8a3.4 3.4 0 0 0 4.9 0l3-3a3.4 3.4 0 0 0-4.9-4.9l-1 1" />
      <path d="M13.8 10.2a3.4 3.4 0 0 0-4.9 0l-3 3a3.4 3.4 0 0 0 4.9 4.9l1-1" />
    </>
  ),
  panel: (
    <>
      <rect x="4" y="5" width="16" height="14" rx="2.6" />
      <path d="M9.6 5v14" />
    </>
  ),
  menu: <path d="M4.5 7h15M4.5 12h15M4.5 17h15" />,
  close: <path d="m6.5 6.5 11 11M17.5 6.5l-11 11" />,
  signout: (
    <>
      <path d="M14 4.5h3.5a2 2 0 0 1 2 2v11a2 2 0 0 1-2 2H14" />
      <path d="m10 16-4-4 4-4M6 12h9.5" />
    </>
  ),
  signin: (
    <>
      <path d="M14 4.5h3.5a2 2 0 0 1 2 2v11a2 2 0 0 1-2 2H14" />
      <path d="m10.5 8 4 4-4 4M14.5 12H5" />
    </>
  ),
  external: <path d="M8.5 15.5 16 8M9.8 8H16v6.2" />,
  send: <path d="M12 18.5V6m0 0-5 5m5-5 5 5" />,
  spark: <path d="M12 4.5 13.6 10l5.4 1.9-5.4 1.9L12 19.5l-1.6-5.7L5 11.9 10.4 10z" />,
  agents: (
    <>
      <circle cx="12" cy="12" r="2.6" />
      <circle cx="12" cy="4.8" r="1.6" />
      <circle cx="18.2" cy="15.6" r="1.6" />
      <circle cx="5.8" cy="15.6" r="1.6" />
      <path d="M12 6.4v3M16.8 14.8l-2.6-1.5M7.2 14.8l2.6-1.5" />
    </>
  ),
  budget: (
    <>
      <circle cx="12" cy="12" r="7.5" />
      <path d="M14.3 9.4c-.4-.8-1.2-1.2-2.3-1.2-1.4 0-2.3.7-2.3 1.7 0 2.4 4.8 1.2 4.8 3.8 0 1-.9 1.8-2.5 1.8-1.2 0-2.1-.5-2.5-1.3M12 6.8v1.4M12 15.5v1.6" />
    </>
  ),
  chevron: <path d="m8 10 4 4 4-4" />,
} satisfies Record<string, ReactNode>;

export type IconName = keyof typeof ICONS;

export function Icon({ name, size = 18, className }: { name: IconName; size?: number; className?: string }) {
  return (
    <svg
      width={size}
      height={size}
      viewBox="0 0 24 24"
      fill="none"
      stroke="currentColor"
      strokeWidth={1.7}
      strokeLinecap="round"
      strokeLinejoin="round"
      aria-hidden="true"
      className={className}
    >
      {ICONS[name]}
    </svg>
  );
}
