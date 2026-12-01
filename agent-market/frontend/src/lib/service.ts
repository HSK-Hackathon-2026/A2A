// Two services on one origin: AgentPort (the gateway to the agent economy, `/`) and Delego (the A2A AI agent service,
// `/delego`). Pages, navigation and branding are separate; the account (login, wallet) is shared.

export type ServiceId = "agentport" | "delego";

export const DELEGO_BASE = "/delego";

export const DELEGO = {
  home: DELEGO_BASE,
  chat: `${DELEGO_BASE}/chat`,
  policy: `${DELEGO_BASE}/policy`,
  guard: `${DELEGO_BASE}/guard`,
  wallet: `${DELEGO_BASE}/wallet`,
  history: `${DELEGO_BASE}/history`,
  connect: `${DELEGO_BASE}/connect`,
  login: `${DELEGO_BASE}/login`,
} as const;

export const SERVICE: Record<ServiceId, { name: string; home: string; login: string; tagline: string }> = {
  agentport: { name: "AgentPort", home: "/", login: "/login", tagline: "The Gateway to Agent Economy" },
  delego: { name: "Delego", home: DELEGO.home, login: DELEGO.login, tagline: "Think, Delegate, and Execute" },
};

export function serviceOf(pathname: string): ServiceId {
  return pathname === DELEGO_BASE || pathname.startsWith(`${DELEGO_BASE}/`) ? "delego" : "agentport";
}

/** `/delego/chat` or `/delego/chat/<session>` */
export function delegoChat(sessionId?: string | null): string {
  return sessionId ? `${DELEGO.chat}/${encodeURIComponent(sessionId)}` : DELEGO.chat;
}

/** Whether a menu item for `to` is current at `pathname` (`end`: exact match only; `also`: other owned paths, a
 * trailing `/` meaning "any path under it"). */
export function isCurrentPath(to: string, pathname: string, end = false, also: string[] = []): boolean {
  const own = end ? pathname === to : pathname === to || pathname.startsWith(`${to}/`);
  return own || also.some((p) => (p.endsWith("/") ? pathname.startsWith(p) : pathname === p || pathname.startsWith(`${p}/`)));
}

/** Login page of the service that owns `path` (the session itself is shared). */
export function loginFor(path: string): string {
  const s = serviceOf(path.split("?")[0]);
  return `${SERVICE[s].login}?next=${encodeURIComponent(path)}`;
}
