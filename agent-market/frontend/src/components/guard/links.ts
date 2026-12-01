// Routes of Delego's spend-guard console (/delego/guard).
import { DELEGO } from "../../lib/service";

export const GUARD_PATH = DELEGO.guard;

export type GuardTab = "overview" | "decisions" | "approvals" | "policy" | "budgets";

/** `/delego/guard?tab=…&approval=…` — empty values are dropped. */
export function guardLink(params: { tab?: GuardTab; [key: string]: string | null | undefined } = {}): string {
  const qs = new URLSearchParams();
  for (const [k, v] of Object.entries(params)) if (v) qs.set(k, v);
  const s = qs.toString();
  return s ? `${GUARD_PATH}?${s}` : GUARD_PATH;
}
