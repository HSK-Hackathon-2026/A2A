// Chat thread + protocol-inspector model for the MandatePay chat.
//
// One reducer consumes the same event objects from three sources:
//   * the OpenAI-compatible SSE stream (`chunk.mandatepay.event`, content deltas, final summary),
//   * the polling endpoint used to re-attach to a running run (`GET /api/v1/chat/runs/{id}`),
//   * persisted history rows (`assistant`, `tool_result`, `review`, `spend`, `error`; legacy `call`).
//
// A paid delegation becomes one SkillItem (its payment steps, result and the review Delego wrote). Free tools
// (`seller_info`, `review`, `spend_guard_status`) never get a delegation card: they show as notes and log entries.
import { fromMicro, toMicro } from "../../lib/pricing";
import type {
  ApprovalRequiredEvent,
  Budget,
  ChatCompletionRequest,
  ChatEvent,
  ChatSessionDetail,
  CreditBrief,
  LegacyCallEvent,
  MpRunSummary,
  PaymentEvent,
  ReviewBrief,
  ReviewChatEvent,
  SellerRecord,
  SpendItem,
  TokenUsage,
  ToolCallEvent,
  ToolResultEvent,
} from "../../types";
import type { Tone } from "../ui";

// ------------------------------------------------------------------ model
export type RunTransport = "sse" | "poll" | "history";
export type RunStatus = "running" | "done" | "error";

export interface RunInfo {
  /** UI key: a local id until the server run id is known (history / re-attach: the run id). */
  key: string;
  runId: string | null;
  prompt: string;
  startedAt: string;
  status: RunStatus;
  transport: RunTransport;
  request: ChatCompletionRequest | null;
  summary: MpRunSummary | null;
  usage: TokenUsage | null;
  llmApi: string | null;
  protocol: string | null;
}

export interface SkillItem {
  kind: "skill";
  key: string;
  runKey: string;
  callId: string;
  tool: string;
  agentId: string | null;
  title: string | null;
  args: Record<string, unknown> | null;
  price: ToolCallEvent["price"] | null;
  /** "a2a" (delegated to an AgentPort agent) or "mcp" (older conversations) */
  protocol: string;
  agentUrl: string | null;
  payments: PaymentEvent[];
  approval: (ApprovalRequiredEvent & { receivedAt: number }) | null;
  result: ToolResultEvent | null;
  legacy: LegacyCallEvent | null;
  /** the seller's credit when the purchase was chosen (tier, reviews, price ceiling) */
  credit: CreditBrief | null;
  /** the review Delego wrote for this purchase (from a `review` event or the call record) */
  review: ReviewBrief | ReviewChatEvent | null;
  /** how this agent came to be chosen: out of how many listed agents, and by what (the model, or the fallback) */
  pick: PickInfo | null;
  /** the `seller_info` look at this agent's seller made earlier in the same request (null: none was made) */
  inspection: SellerCheck | null;
  /** what the model says it compared or recomputed before it reviewed the result */
  reviewCheck: string | null;
  at: string | null;
}

export interface PickInfo {
  /** agents listed in the A2A registry when the choice was made */
  listed: number | null;
  /** the model's name, or "rule-based fallback" */
  by: string | null;
}

export interface SellerCheck {
  ok: boolean;
  credit: CreditBrief | null;
  /** what the look read: the seller's name, the price, its reviews (conversations from before this was sent: null) */
  record: SellerRecord | null;
  at: string | null;
}

/** Tools that never pay: no delegation card, only a note and an inspector entry. */
const FREE_TOOLS = new Set(["seller_info", "review", "spend_guard_status"]);

export interface AssistantItem {
  kind: "assistant";
  key: string;
  runKey: string;
  content: string;
  streaming: boolean;
  model: string | null;
  usage: TokenUsage | null;
  summary: MpRunSummary | null;
}

export type ThreadItem =
  | { kind: "user"; key: string; runKey: string; text: string; at: string | null }
  | AssistantItem
  | SkillItem
  | { kind: "spend"; key: string; runKey: string; items: SpendItem[]; total: string | null }
  | { kind: "error"; key: string; runKey: string; text: string }
  | { kind: "note"; key: string; runKey: string; text: string };

export type EntryKind =
  | "request"
  | "stream"
  | "status"
  | "a2a"
  | "mcp"
  | "llm"
  | "skill"
  | "tool"
  | "payment"
  | "approval"
  | "result"
  | "review"
  | "spend"
  | "summary"
  | "error";

export type EntryTone = "ok" | "warn" | "danger" | "info";

export interface InspectorEntry {
  key: string;
  runKey: string;
  callId: string | null;
  kind: EntryKind;
  at: string | null;
  direction: "in" | "out" | null;
  method: string | null;
  title: string;
  detail: string | null;
  tone: EntryTone | null;
  payload?: unknown;
}

export interface ChatState {
  items: ThreadItem[];
  entries: InspectorEntry[];
  runs: RunInfo[];
  /** last applied event `seq` per run (dedupe when a stream is resumed by polling) */
  lastSeq: Record<string, number>;
  /** latest `status` text of the active run */
  status: string | null;
  budget: Budget | null;
  counter: number;
  /** call ids of free tool calls (`run:call` → tool), so their results do not open a delegation card */
  freeCalls: Record<string, string>;
  /** agents the A2A registry listed for a run (`run` → count), from its Agent Card lookup */
  listed: Record<string, number>;
  /** the model that made the latest step of a run (`run` → model) */
  models: Record<string, string>;
  /** sellers looked at with `seller_info` in a run (`run:agent` → what came back) */
  sellerChecks: Record<string, SellerCheck>;
  /** the model's note on what it verified, from its `review` tool call (`run:invocation` → text) */
  reviewChecks: Record<string, string>;
}

export const EMPTY_STATE: ChatState = {
  items: [],
  entries: [],
  runs: [],
  lastSeq: {},
  status: null,
  budget: null,
  counter: 0,
  freeCalls: {},
  listed: {},
  models: {},
  sellerChecks: {},
  reviewChecks: {},
};

// ------------------------------------------------------------------ labels
const MP_STATUS: Record<string, { label: string; tone: Tone }> = {
  running: { label: "In progress", tone: "info" },
  succeeded: { label: "Succeeded", tone: "success" },
  spend_policy_blocked: { label: "Blocked by guard", tone: "danger" },
  approval_required: { label: "Awaiting approval", tone: "warning" },
  approval_timeout: { label: "Approval timed out", tone: "danger" },
  approval_rejected: { label: "Approval rejected", tone: "danger" },
  price_exceeded: { label: "Over max price", tone: "danger" },
  over_credit_cap: { label: "Over the seller's price ceiling", tone: "danger" },
  execution_failed: { label: "Agent failed · refund", tone: "danger" },
  payment_invalid: { label: "Payment verification failed", tone: "danger" },
  payment_pending: { label: "Waiting for HSP", tone: "warning" },
  /** HSP has not confirmed yet: the money may have moved; never bought again */
  payment_unconfirmed: { label: "Waiting for HSP", tone: "warning" },
  payment_expired: { label: "Payment expired", tone: "danger" },
  settlement_failed: { label: "Settlement failed", tone: "danger" },
  input_mismatch: { label: "Input mismatch", tone: "danger" },
  failed: { label: "Payment failed", tone: "danger" },
  invalid_input: { label: "Input refused", tone: "danger" },
  refused: { label: "Not delegated", tone: "neutral" },
  error: { label: "Error", tone: "danger" },
  interrupted: { label: "Interrupted", tone: "neutral" },
  // legacy (HTTP x402 era)
  blocked: { label: "Blocked by guard", tone: "danger" },
  approval_pending: { label: "Awaiting approval", tone: "warning" },
  agent_failed: { label: "Agent failed · refund", tone: "danger" },
  payment_failed: { label: "Payment failed", tone: "danger" },
  free: { label: "Free", tone: "neutral" },
};

/** Review outcome (`review` event / call record status). */
export const REVIEW_STATUS: Record<string, { label: string; tone: Tone }> = {
  recorded: { label: "Review recorded", tone: "success" },
  held: { label: "Review held for the operator", tone: "warning" },
  rejected: { label: "Review rejected", tone: "danger" },
  dropped: { label: "Review dropped", tone: "neutral" },
};

/** A seller's credit as the UI shows it. Chat events carry the market's `CreditBrief` (snake_case); A2A registry
 *  entries carry the credit card extension's params (camelCase: `reviews`, `priceCeilingUsd`). Both are read. */
export interface CreditView {
  tier: string | null;
  exempt: boolean;
  seeded: boolean;
  reviews: number | null;
  average: string | null;
  /** highest seller price per call (fee excluded); null for sellers run by the market */
  ceiling: string | null;
}

export function creditView(c: unknown): CreditView | null {
  if (!c || typeof c !== "object") return null;
  const o = c as Record<string, unknown>;
  const tier = typeof o.tier === "string" && o.tier ? o.tier : null;
  const num = (v: unknown) => (typeof v === "number" && Number.isFinite(v) ? v : null);
  const text = (v: unknown) => (typeof v === "string" && v ? v : typeof v === "number" ? String(v) : null);
  if (!tier && o.exempt == null) return null;
  return {
    tier,
    exempt: o.exempt === true,
    seeded: o.seeded === true,
    reviews: num(o.counted) ?? num(o.reviews),
    average: text(o.average),
    ceiling: text(o.max_price_usd) ?? text(o.priceCeilingUsd),
  };
}

/** "Bronze · 4 reviews · avg 4.5" style summary (without the tier, which the badge shows). */
export function creditFacts(c: CreditView | null): string {
  if (!c) return "";
  if (c.exempt) return "run by the market";
  const parts: string[] = [];
  if (c.reviews !== null) parts.push(`${c.reviews} ${c.reviews === 1 ? "review" : "reviews"}`);
  if (c.average) parts.push(`avg ${c.average}`);
  return parts.join(" · ");
}

export function mpStatusInfo(status: string | null | undefined): { label: string; tone: Tone } {
  return MP_STATUS[status ?? ""] ?? { label: status || "—", tone: "neutral" };
}

/** Payment step names (same labels as the stepper: STEP_LABELS in PaymentStepper). */
export const STEP_NAMES: Record<string, string> = {
  mandate: "HSP order",
  guard: "Pre-signature checks · spend policy",
  sign: "Wallet signature",
  hsp: "HSP submit · on-chain",
  result: "Redeem · result",
};

function toneOfPayment(status: string): EntryTone {
  if (status === "done") return "ok";
  if (status === "approval" || status === "unconfirmed") return "warn";
  if (status === "blocked" || status === "failed") return "danger";
  return "info";
}

function toneOfStatus(status: string | null | undefined): EntryTone {
  const t = mpStatusInfo(status).tone;
  return t === "success" ? "ok" : t === "warning" ? "warn" : t === "danger" ? "danger" : "info";
}

export function shortHash(v: string | null | undefined, head = 8, tail = 6): string {
  if (!v) return "—";
  return v.length > head + tail + 1 ? `${v.slice(0, head)}…${v.slice(-tail)}` : v;
}

export function argsPreview(args: Record<string, unknown> | null | undefined, max = 60): string {
  if (!args) return "";
  return Object.entries(args)
    .map(([k, v]) => {
      const s = typeof v === "string" ? v : JSON.stringify(v);
      return `${k}: ${s.length > max ? `${s.slice(0, max)}…` : s}`;
    })
    .join(" · ");
}

// ------------------------------------------------------------------ draft helpers
interface Draft extends ChatState {
  now: number;
}

function draftOf(s: ChatState): Draft {
  return {
    ...s,
    items: s.items.slice(),
    entries: s.entries.slice(),
    runs: s.runs.slice(),
    lastSeq: { ...s.lastSeq },
    freeCalls: { ...(s.freeCalls ?? {}) },
    listed: { ...(s.listed ?? {}) },
    models: { ...(s.models ?? {}) },
    sellerChecks: { ...(s.sellerChecks ?? {}) },
    reviewChecks: { ...(s.reviewChecks ?? {}) },
    now: Date.now(),
  };
}

function finalize(d: Draft): ChatState {
  const { now: _now, ...rest } = d;
  void _now;
  return rest;
}

function runIndex(d: Draft, runKey: string): number {
  return d.runs.findIndex((r) => r.key === runKey);
}

function patchRun(d: Draft, runKey: string, patch: Partial<RunInfo>): void {
  const i = runIndex(d, runKey);
  if (i >= 0) d.runs[i] = { ...d.runs[i], ...patch };
}

function ensureRun(d: Draft, run: Omit<RunInfo, "request" | "summary" | "usage" | "llmApi" | "protocol"> & Partial<RunInfo>): void {
  if (runIndex(d, run.key) >= 0) return;
  d.runs.push({ request: null, summary: null, usage: null, llmApi: null, protocol: null, ...run });
}

function addEntry(d: Draft, runKey: string, e: Omit<InspectorEntry, "key" | "runKey" | "callId" | "direction" | "method" | "detail" | "tone" | "at"> & Partial<InspectorEntry>): void {
  d.counter += 1;
  d.entries.push({
    key: `${runKey}:e${d.counter}`,
    runKey,
    callId: null,
    direction: null,
    method: null,
    detail: null,
    tone: null,
    at: null,
    ...e,
  });
}

function findSkill(d: Draft, runKey: string, callId: string): number {
  for (let i = d.items.length - 1; i >= 0; i--) {
    const it = d.items[i];
    if (it.kind === "skill" && it.callId === callId && it.runKey === runKey) return i;
  }
  return -1;
}

function upsertSkill(d: Draft, runKey: string, callId: string, init: Partial<SkillItem>, patch: (s: SkillItem) => SkillItem): void {
  const i = findSkill(d, runKey, callId);
  if (i >= 0) {
    d.items[i] = patch(d.items[i] as SkillItem);
    return;
  }
  const base: SkillItem = {
    kind: "skill",
    key: `${runKey}:c:${callId}`,
    runKey,
    callId,
    tool: "",
    agentId: null,
    title: null,
    args: null,
    price: null,
    protocol: "mcp",
    agentUrl: null,
    payments: [],
    approval: null,
    result: null,
    legacy: null,
    credit: null,
    review: null,
    pick: null,
    inspection: null,
    reviewCheck: null,
    at: null,
    ...init,
  };
  d.items.push(patch(base));
}

/** Most recent skill of the run that has no final result yet (payment events without call_id). */
function openSkillId(d: Draft, runKey: string): string | null {
  for (let i = d.items.length - 1; i >= 0; i--) {
    const it = d.items[i];
    if (it.kind === "skill" && it.runKey === runKey && !it.result && !it.legacy) return it.callId;
  }
  return null;
}

function findAssistant(d: Draft, runKey: string): number {
  for (let i = d.items.length - 1; i >= 0; i--) {
    const it = d.items[i];
    if (it.kind === "assistant" && it.runKey === runKey) return i;
  }
  return -1;
}

function upsertAssistant(d: Draft, runKey: string, patch: (a: AssistantItem) => AssistantItem): void {
  const i = findAssistant(d, runKey);
  if (i >= 0) {
    d.items[i] = patch(d.items[i] as AssistantItem);
    return;
  }
  d.items.push(
    patch({ kind: "assistant", key: `${runKey}:a`, runKey, content: "", streaming: false, model: null, usage: null, summary: null }),
  );
}

function stripArrow(s: string): string {
  return s.replace(/^\s*[←→]\s*/, "");
}

/** Adds a paid amount to the session budget until the authoritative `budget` event arrives. */
function bumpBudget(b: Budget, amount: string): Budget {
  const spent = toMicro(String(b.spent_usd));
  const limit = toMicro(String(b.limit_usd));
  const add = toMicro(String(amount));
  if (spent === null || limit === null || add === null) return b;
  const next = spent + add;
  return { ...b, spent_usd: fromMicro(next), remaining_usd: fromMicro(Math.max(0, limit - next)) };
}

// ------------------------------------------------------------------ events
function applyEvent(d: Draft, runKey: string, ev: ChatEvent, fallbackId: string): void {
  if (typeof ev.seq === "number") {
    const last = d.lastSeq[runKey];
    if (last !== undefined && ev.seq <= last) return;
    d.lastSeq[runKey] = ev.seq;
  }
  const at = ev.at ?? null;
  switch (ev.type) {
    case "run": {
      patchRun(d, runKey, { runId: ev.run_id, protocol: ev.protocol ?? null, llmApi: ev.llm_api ?? null });
      addEntry(d, runKey, {
        kind: "stream",
        direction: "in",
        method: "SSE",
        title: "chat.completion.chunk stream started",
        detail: `run ${ev.run_id} · ${ev.protocol ?? "A2A + x402 (MandatePay)"} · LLM ${ev.llm_api ?? "openai-chat-completions"}`,
        tone: "info",
        payload: ev,
        at,
      });
      break;
    }
    case "status":
      d.status = ev.text;
      addEntry(d, runKey, { kind: "status", title: ev.text, at });
      break;
    case "a2a":
      if (ev.method === "agent-cards" && ev.direction === "in" && Array.isArray(ev.payload)) d.listed[runKey] = ev.payload.length;
      addEntry(d, runKey, {
        kind: "a2a",
        callId: ev.call_id ?? null,
        direction: ev.direction,
        method: ev.method,
        title: stripArrow(ev.summary || ev.method),
        tone: /payment-required/.test(ev.summary)
          ? "warn"
          : /completed|payment-completed|Agent Card/.test(ev.summary)
            ? "ok"
            : /error|failed|rejected|canceled/.test(ev.summary)
              ? "danger"
              : null,
        payload: ev.payload,
        at,
      });
      break;
    case "mcp":
      addEntry(d, runKey, {
        kind: "mcp",
        callId: ev.call_id ?? null,
        direction: ev.direction,
        method: ev.method,
        title: stripArrow(ev.summary || ev.method),
        tone: /payment-required/.test(ev.summary) ? "warn" : /receipt/.test(ev.summary) ? "ok" : /error/.test(ev.summary) ? "danger" : null,
        payload: ev.payload,
        at,
      });
      break;
    case "llm": {
      if (ev.model) d.models[runKey] = ev.model;
      const names = (ev.tool_calls ?? []).map((c) => c.name);
      addEntry(d, runKey, {
        kind: "llm",
        direction: "out",
        method: "chat.completions",
        title: `OpenAI chat.completions · step ${ev.step}`,
        detail: `${ev.model} · ${ev.elapsed}s · ${names.length ? `tool_calls → ${names.join(", ")}` : "final answer"}`,
        payload: { api: ev.api ?? "openai-chat-completions", model: ev.model, step: ev.step, elapsed_sec: ev.elapsed, tool_calls: ev.tool_calls },
        at,
      });
      break;
    }
    case "tool_call": {
      if (!ev.call_id) {
        const args = ev.args ?? ev.arguments ?? {};
        d.items.push({ kind: "note", key: `${runKey}:n:${fallbackId}`, runKey, text: `🔧 ${ev.tool} ${argsPreview(args, 40)}` });
        break;
      }
      const callId = ev.call_id;
      if (ev.paid === false || FREE_TOOLS.has(ev.tool)) {
        d.freeCalls[`${runKey}:${callId}`] = ev.tool;
        const who = ev.agent_id ?? (typeof ev.arguments?.agent_id === "string" ? ev.arguments.agent_id : null);
        if (ev.tool === "review" && typeof ev.arguments?.check === "string" && typeof ev.arguments?.invocation_id === "string") {
          d.reviewChecks[`${runKey}:${ev.arguments.invocation_id}`] = ev.arguments.check;
        }
        const text =
          ev.tool === "seller_info"
            ? `🔎 Checked the seller${who ? ` of ${who}` : ""}${ev.credit?.tier ? ` · tier ${ev.credit.tier}` : ""}`
            : ev.tool === "spend_guard_status"
              ? "🛡 Checked the Spend Guard status"
              : ev.tool === "review"
                ? `⭐ Reviewing a purchase ${argsPreview(ev.arguments, 40)}`
                : `🔧 ${ev.tool} ${argsPreview(ev.arguments, 40)}`;
        d.items.push({ kind: "note", key: `${runKey}:n:${callId}`, runKey, text });
        addEntry(d, runKey, {
          kind: "tool",
          callId,
          title: `Free tool · ${ev.title ?? ev.tool}`,
          detail: `${ev.tool}(${argsPreview(ev.arguments, 40)})`,
          payload: ev,
          at,
        });
        break;
      }
      upsertSkill(d, runKey, callId, { at }, (s) => ({
        ...s,
        tool: ev.tool || s.tool,
        agentId: ev.agent_id ?? s.agentId,
        title: ev.title ?? s.title,
        args: ev.arguments ?? s.args,
        price: ev.price ?? s.price,
        protocol: ev.protocol ?? s.protocol,
        agentUrl: ev.agent_url ?? s.agentUrl,
        credit: ev.credit ?? s.credit,
        // conversations recorded before the event carried these are read from the run's earlier events
        pick: { listed: ev.listed ?? d.listed[runKey] ?? null, by: ev.picked_by ?? d.models[runKey] ?? null },
        inspection: (ev.agent_id ? d.sellerChecks[`${runKey}:${ev.agent_id}`] : undefined) ?? s.inspection,
        at: s.at ?? at,
      }));
      d.status = ev.protocol === "a2a" ? "Delegating over A2A…" : "Calling a paid agent…";
      addEntry(d, runKey, {
        kind: "skill",
        callId,
        title: `${ev.protocol === "a2a" ? "Delegate to" : "Selected agent"} · ${ev.title ?? ev.tool}`,
        detail: `${ev.tool}(${argsPreview(ev.arguments, 40)})`,
        payload: { tool: ev.tool, agent_id: ev.agent_id, arguments: ev.arguments, price: ev.price },
        at,
      });
      break;
    }
    case "payment": {
      const callId = ev.call_id ?? openSkillId(d, runKey);
      if (!callId) break;
      const { type: _t, call_id: _c, seq: _s, ...payment } = ev;
      void _t;
      void _c;
      void _s;
      upsertSkill(d, runKey, callId, { tool: ev.tool ?? "", at }, (s) => ({ ...s, payments: [...s.payments, payment as PaymentEvent] }));
      addEntry(d, runKey, {
        kind: "payment",
        callId,
        method: ev.step,
        title: `${STEP_NAMES[ev.step] ?? ev.step} · ${ev.title}`,
        detail:
          ev.detail ??
          (ev.tx_hash ? `tx ${shortHash(ev.tx_hash)}` : ev.amount ? `$${ev.amount}${ev.merchant ? ` → ${ev.merchant}` : ""}` : null),
        tone: toneOfPayment(ev.status),
        payload: payment,
        at,
      });
      break;
    }
    case "approval_required": {
      const callId = ev.call_id ?? openSkillId(d, runKey);
      if (!callId) break;
      upsertSkill(d, runKey, callId, { at }, (s) => ({ ...s, approval: { ...ev, receivedAt: d.now } }));
      addEntry(d, runKey, {
        kind: "approval",
        callId,
        title: `Human approval requested · $${ev.amount_usd ?? "?"}`,
        detail: `${ev.summary ?? ""}${ev.wait_sec ? ` · waits up to ${ev.wait_sec}s` : ""}`.trim() || null,
        tone: "warn",
        payload: ev,
        at,
      });
      break;
    }
    case "tool_result": {
      if (!ev.call_id) {
        d.items.push({ kind: "note", key: `${runKey}:n:${fallbackId}`, runKey, text: `↳ ${ev.summary ?? ev.tool}` });
        break;
      }
      const callId = ev.call_id;
      if (d.freeCalls[`${runKey}:${callId}`] || FREE_TOOLS.has(ev.tool)) {
        // seller_info answers with the seller's credit: complete the note written at tool_call time
        const cv = creditView(ev.credit);
        if (ev.agent_id && (ev.tool === "seller_info" || d.freeCalls[`${runKey}:${callId}`] === "seller_info")) {
          d.sellerChecks[`${runKey}:${ev.agent_id}`] = { ok: ev.status !== "error" && !ev.error, credit: ev.credit ?? null, record: ev.record ?? null, at };
        }
        if (cv?.tier && (ev.tool === "seller_info" || d.freeCalls[`${runKey}:${callId}`] === "seller_info")) {
          const ni = d.items.findIndex((it) => it.key === `${runKey}:n:${callId}`);
          const who = ev.title ?? ev.agent_id ?? null;
          const facts = creditFacts(cv);
          const text = `🔎 Checked the seller${who ? ` of ${who}` : ""} · tier ${cv.tier}${facts ? ` · ${facts}` : ""}`;
          if (ni >= 0) d.items[ni] = { kind: "note", key: `${runKey}:n:${callId}`, runKey, text };
        }
        addEntry(d, runKey, {
          kind: "tool",
          callId,
          direction: "in",
          title: `${ev.title ?? ev.tool} · ${ev.status ? mpStatusInfo(ev.status).label : "done"}`,
          detail: ev.error ?? null,
          tone: ev.error ? "danger" : "ok",
          payload: ev,
          at,
        });
        break;
      }
      upsertSkill(d, runKey, callId, { tool: ev.tool, at }, (s) => ({
        ...s,
        result: ev,
        review: ev.review ?? s.review,
        credit: ev.credit ?? s.credit,
        tool: s.tool || ev.tool,
        agentId: s.agentId ?? ev.agent_id ?? null,
        title: s.title ?? ev.title ?? null,
        protocol: ev.protocol ?? (ev.a2a ? "a2a" : s.protocol),
        agentUrl: s.agentUrl ?? ev.agent_url ?? null,
        payments: s.payments.length ? s.payments : (ev.steps ?? []),
      }));
      const amount = ev.receipt?.amountUsd;
      // optimistic gauge update — only for a stream started on this page (a re-attached run's earlier payments
      // are already included in the budget loaded with the session)
      const run = d.runs[runIndex(d, runKey)];
      if (d.budget && amount && run?.transport === "sse" && (ev.status === "succeeded" || ev.status === "execution_failed")) {
        d.budget = bumpBudget(d.budget, String(amount));
      }
      addEntry(d, runKey, {
        kind: "result",
        callId,
        direction: "in",
        method: ev.a2a || ev.protocol === "a2a" ? "message/send" : "tools/call",
        title: `${ev.title ?? ev.tool} · ${mpStatusInfo(ev.status).label}${amount ? ` · $${amount}` : ""}`,
        detail: ev.receipt?.txHash
          ? `HSP receipt · tx ${shortHash(ev.receipt.txHash)} · ${ev.receipt.status ?? ""}`
          : (ev.decision?.summary ?? ev.error ?? null),
        tone: toneOfStatus(ev.status),
        payload: {
          status: ev.status,
          mode: ev.mode,
          receipt: ev.receipt,
          settlement: ev.settlement,
          decision: ev.decision,
          refund: ev.refund,
          invocation_id: ev.invocation_id,
          duration_ms: ev.duration_ms,
          a2a: ev.a2a,
        },
        at,
      });
      if (d.status === "Calling a paid agent…" || d.status === "Delegating over A2A…") d.status = "Reviewing the results…";
      break;
    }
    case "review": {
      // the purchase it belongs to: by call id, else by invocation id (a review may name either)
      let i = ev.call_id ? findSkill(d, runKey, ev.call_id) : -1;
      if (i < 0 && ev.invocation_id) {
        for (let j = d.items.length - 1; j >= 0; j--) {
          const it = d.items[j];
          if (it.kind === "skill" && (it.result?.invocation_id === ev.invocation_id || it.legacy?.invocation_id === ev.invocation_id)) {
            i = j;
            break;
          }
        }
      }
      if (i >= 0) {
        const card = d.items[i] as SkillItem;
        const noted = ev.check ?? (ev.invocation_id ? d.reviewChecks[`${runKey}:${ev.invocation_id}`] : undefined) ?? card.reviewCheck;
        d.items[i] = { ...card, review: ev, reviewCheck: noted ?? null };
      }
      const info = REVIEW_STATUS[ev.status] ?? { label: `Review ${ev.status}`, tone: "neutral" as Tone };
      addEntry(d, runKey, {
        kind: "review",
        callId: ev.call_id ?? null,
        title: `${info.label}${typeof ev.score === "number" ? ` · ${ev.score}/5` : ""}${ev.agent_id ? ` · ${ev.agent_id}` : ""}`,
        detail: ev.reason ?? ev.error ?? null,
        tone: ev.status === "recorded" ? "ok" : ev.status === "held" ? "warn" : ev.status === "rejected" ? "danger" : "info",
        payload: ev,
        at,
      });
      break;
    }
    case "call": {
      // legacy (HTTP x402) call record
      const callId = ev.call_id ?? fallbackId;
      upsertSkill(d, runKey, callId, { at }, (s) => ({
        ...s,
        legacy: ev,
        tool: s.tool || ev.agent?.id || "",
        agentId: ev.agent?.id ?? s.agentId,
        title: ev.agent?.name ?? s.title,
        payments: ev.events?.length ? ev.events : s.payments,
      }));
      break;
    }
    case "assistant":
      upsertAssistant(d, runKey, (a) => ({
        ...a,
        content: ev.content ?? a.content,
        streaming: false,
        model: ev.model ?? a.model,
        usage: ev.usage ?? a.usage,
      }));
      d.status = null;
      break;
    case "spend": {
      const key = `${runKey}:spend`;
      const item = { kind: "spend" as const, key, runKey, items: ev.items ?? [], total: ev.total ?? null };
      const i = d.items.findIndex((it) => it.key === key);
      if (i >= 0) d.items[i] = item;
      else d.items.push(item);
      addEntry(d, runKey, {
        kind: "spend",
        title: `Spend summary · total $${ev.total ?? "0"}`,
        detail: (ev.items ?? []).map((it) => `${it.agent ?? it.agent_id} $${it.amount ?? "0"}`).join(", ") || null,
        tone: "ok",
        payload: ev,
        at,
      });
      break;
    }
    case "budget":
      if (ev.budget) d.budget = ev.budget;
      addEntry(d, runKey, {
        kind: "spend",
        title: "Conversation budget updated",
        detail: ev.budget
          ? `spent $${ev.budget.spent_usd} / limit $${ev.budget.limit_usd} · $${ev.budget.remaining_usd} left`
          : "No budget info",
        payload: ev,
        at,
      });
      break;
    case "error":
      d.items.push({ kind: "error", key: `${runKey}:x:${fallbackId}`, runKey, text: ev.text });
      addEntry(d, runKey, { kind: "error", title: ev.text, tone: "danger", payload: ev, at });
      break;
    case "done":
      patchRun(d, runKey, { status: "done" });
      d.status = null;
      {
        const i = findAssistant(d, runKey);
        if (i >= 0) d.items[i] = { ...(d.items[i] as AssistantItem), streaming: false };
      }
      break;
    default:
      break;
  }
}

// ------------------------------------------------------------------ reducer
export type ChatAction =
  | { type: "reset"; state: ChatState }
  | { type: "begin"; runKey: string; prompt: string; request: ChatCompletionRequest | null; at: string }
  | { type: "events"; runKey: string; events: ChatEvent[] }
  | { type: "delta"; runKey: string; text: string }
  | { type: "finish"; runKey: string; summary: MpRunSummary | null; usage: TokenUsage | null; at: string }
  | { type: "fail"; runKey: string; text: string }
  | { type: "transport"; runKey: string; transport: RunTransport };

export function chatReducer(state: ChatState, action: ChatAction): ChatState {
  switch (action.type) {
    case "reset":
      return action.state;
    case "begin": {
      const d = draftOf(state);
      ensureRun(d, {
        key: action.runKey,
        runId: null,
        prompt: action.prompt,
        startedAt: action.at,
        status: "running",
        transport: "sse",
        request: action.request,
      });
      d.items.push({ kind: "user", key: `${action.runKey}:u`, runKey: action.runKey, text: action.prompt, at: action.at });
      d.status = "Sending the request…";
      if (action.request) {
        addEntry(d, action.runKey, {
          kind: "request",
          direction: "out",
          method: "POST",
          title: "POST /v1/chat/completions",
          detail: `model ${action.request.model} · stream · mandatepay.session_id`,
          payload: action.request,
          at: action.at,
        });
      }
      return finalize(d);
    }
    case "events": {
      if (!action.events.length) return state;
      const d = draftOf(state);
      action.events.forEach((ev, i) => applyEvent(d, action.runKey, ev, `${d.counter}-${i}`));
      return finalize(d);
    }
    case "delta": {
      if (!action.text) return state;
      const d = draftOf(state);
      upsertAssistant(d, action.runKey, (a) => ({ ...a, content: a.content + action.text, streaming: true }));
      d.status = null;
      return finalize(d);
    }
    case "finish": {
      const d = draftOf(state);
      const { summary, usage } = action;
      patchRun(d, action.runKey, { status: "done", summary, usage });
      upsertAssistant(d, action.runKey, (a) => ({
        ...a,
        content: a.content || "(no response)",
        streaming: false,
        summary,
        usage: usage ?? a.usage,
        model: summary?.llm ?? a.model,
      }));
      if (summary?.budget) d.budget = summary.budget;
      d.status = null;
      addEntry(d, action.runKey, {
        kind: "summary",
        direction: "in",
        method: "SSE",
        title: "finish_reason: stop · mandatepay.summary",
        detail: summary
          ? `${summary.receipts.length} ${summary.receipts.length === 1 ? "payment" : "payments"} · total $${summary.totalUsd}${usage ? ` · tokens ${usage.prompt_tokens}+${usage.completion_tokens}` : ""}`
          : "No summary",
        tone: "ok",
        payload: { usage, mandatepay: { summary } },
        at: action.at,
      });
      return finalize(d);
    }
    case "fail": {
      const d = draftOf(state);
      patchRun(d, action.runKey, { status: "error" });
      d.counter += 1;
      d.items.push({ kind: "error", key: `${action.runKey}:fail${d.counter}`, runKey: action.runKey, text: action.text });
      const i = findAssistant(d, action.runKey);
      if (i >= 0) d.items[i] = { ...(d.items[i] as AssistantItem), streaming: false };
      d.status = null;
      addEntry(d, action.runKey, { kind: "error", title: action.text, tone: "danger" });
      return finalize(d);
    }
    case "transport": {
      const d = draftOf(state);
      patchRun(d, action.runKey, { transport: action.transport });
      return finalize(d);
    }
    default:
      return state;
  }
}

// ------------------------------------------------------------------ history
/**
 * Rebuilds the thread from persisted rows. Rows of `running_run_id` (except the user's prompt) are skipped:
 * the run is replayed from event 0 by polling.
 */
export function stateFromHistory(detail: ChatSessionDetail): ChatState {
  const d = draftOf(EMPTY_STATE);
  const running = detail.running_run_id;
  d.budget = detail.budget ?? {
    limit_usd: detail.session.budget_usd,
    spent_usd: "0",
    remaining_usd: detail.session.budget_usd,
  };
  for (const m of detail.messages) {
    const runKey = m.run_id ?? `m${m.id}`;
    const isRunning = !!running && m.run_id === running;
    if (m.role === "user") {
      ensureRun(d, {
        key: runKey,
        runId: m.run_id,
        prompt: m.content ?? "",
        startedAt: m.created_at,
        status: isRunning ? "running" : "done",
        transport: isRunning ? "poll" : "history",
      });
      d.items.push({ kind: "user", key: `${runKey}:u`, runKey, text: m.content ?? "", at: m.created_at });
      continue;
    }
    if (isRunning) continue;
    ensureRun(d, { key: runKey, runId: m.run_id, prompt: "", startedAt: m.created_at, status: "done", transport: "history" });
    if (m.role === "assistant") {
      const a = m.data && m.data.type === "assistant" ? m.data : null;
      upsertAssistant(d, runKey, (x) => ({
        ...x,
        content: m.content ?? a?.content ?? "",
        streaming: false,
        model: a?.model ?? null,
        usage: a?.usage ?? null,
      }));
      continue;
    }
    if (m.data) applyEvent(d, runKey, m.data, `m${m.id}`);
  }
  d.status = null;
  return finalize(d);
}

// ------------------------------------------------------------------ derived values
/** USD actually charged for a run (HSP receipts of calls that were paid), as a decimal string. */
export function paidForRun(items: ThreadItem[], runKey: string): string | null {
  let micro = 0;
  let any = false;
  for (const it of items) {
    if (it.kind !== "skill" || it.runKey !== runKey) continue;
    if (it.result) {
      const st = it.result.status;
      const amt = it.result.receipt?.amountUsd;
      if ((st === "succeeded" || st === "execution_failed") && amt) {
        const m = toMicro(String(amt));
        if (m !== null) {
          micro += m;
          any = true;
        }
      }
    } else if (it.legacy) {
      const st = it.legacy.status;
      const amt = it.legacy.receipt?.amount;
      if ((st === "succeeded" || st === "agent_failed") && amt) {
        const m = toMicro(String(amt));
        if (m !== null) {
          micro += m;
          any = true;
        }
      }
    }
  }
  return any ? fromMicro(micro) : null;
}

/** Prior user/assistant texts for the OpenAI `messages` array (most recent `limit`). */
export function conversationMessages(items: ThreadItem[], limit = 16): { role: "user" | "assistant"; content: string }[] {
  const out: { role: "user" | "assistant"; content: string }[] = [];
  for (const it of items) {
    if (it.kind === "user" && it.text) out.push({ role: "user", content: it.text });
    else if (it.kind === "assistant" && it.content && !it.streaming) out.push({ role: "assistant", content: it.content });
  }
  return out.slice(-limit);
}

/** Effective card status: final result, legacy record, live guard state, or interrupted. */
export function skillStatus(item: SkillItem, live: boolean): string {
  if (item.result) return item.result.status ?? "error";
  if (item.legacy) return item.legacy.status;
  if (!live) return "interrupted";
  const guard = [...item.payments].reverse().find((p) => p.step === "guard");
  if (guard?.status === "approval") return "approval_required";
  return "running";
}
