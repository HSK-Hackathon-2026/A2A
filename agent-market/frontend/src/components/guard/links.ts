// Routes of the guard page inside 대화형 에이전트 (/chat/guard).
export const GUARD_PATH = "/chat/guard";

export type GuardTab = "overview" | "decisions" | "approvals" | "policy" | "budgets";

/** `/chat/guard?tab=…&approval=…` — empty values are dropped. */
export function guardLink(params: { tab?: GuardTab; [key: string]: string | null | undefined } = {}): string {
  const qs = new URLSearchParams();
  for (const [k, v] of Object.entries(params)) if (v) qs.set(k, v);
  const s = qs.toString();
  return s ? `${GUARD_PATH}?${s}` : GUARD_PATH;
}
