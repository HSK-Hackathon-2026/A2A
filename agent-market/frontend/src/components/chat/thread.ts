// Chat thread + protocol-inspector model for the MandatePay chat.
//
// One reducer consumes the same event objects from three sources:
//   * the OpenAI-compatible SSE stream (`chunk.mandatepay.event`, content deltas, final summary),
//   * the polling endpoint used to re-attach to a running run (`GET /api/v1/chat/runs/{id}`),
//   * persisted history rows (`assistant`, `tool_result`, `spend`, `error`; legacy `call`).
import { fromMicro, toMicro } from "../../lib/pricing";
import type {
  ApprovalRequiredEvent,
  Budget,
  ChatCompletionRequest,
  ChatEvent,
  ChatSessionDetail,
  LegacyCallEvent,
  MpRunSummary,
  PaymentEvent,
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
  payments: PaymentEvent[];
  approval: (ApprovalRequiredEvent & { receivedAt: number }) | null;
  result: ToolResultEvent | null;
  legacy: LegacyCallEvent | null;
  at: string | null;
}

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
  | "mcp"
  | "llm"
  | "skill"
  | "payment"
  | "approval"
  | "result"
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
}

export const EMPTY_STATE: ChatState = {
  items: [],
  entries: [],
  runs: [],
  lastSeq: {},
  status: null,
  budget: null,
  counter: 0,
};

// ------------------------------------------------------------------ labels
const MP_STATUS: Record<string, { label: string; tone: Tone }> = {
  running: { label: "진행 중", tone: "info" },
  succeeded: { label: "성공", tone: "success" },
  spend_policy_blocked: { label: "가드 차단", tone: "danger" },
  approval_required: { label: "승인 대기", tone: "warning" },
  approval_timeout: { label: "승인 시간 초과", tone: "danger" },
  approval_rejected: { label: "승인 거절", tone: "danger" },
  price_exceeded: { label: "가격 상한 초과", tone: "danger" },
  execution_failed: { label: "실행 실패·환불", tone: "danger" },
  payment_invalid: { label: "결제 검증 실패", tone: "danger" },
  payment_pending: { label: "결제 처리 중", tone: "warning" },
  payment_expired: { label: "결제 만료", tone: "danger" },
  settlement_failed: { label: "정산 실패", tone: "danger" },
  input_mismatch: { label: "입력 불일치", tone: "danger" },
  failed: { label: "결제 실패", tone: "danger" },
  error: { label: "오류", tone: "danger" },
  interrupted: { label: "중단됨", tone: "neutral" },
  // legacy (HTTP x402 era)
  blocked: { label: "가드 차단", tone: "danger" },
  approval_pending: { label: "승인 대기", tone: "warning" },
  agent_failed: { label: "실행 실패·환불", tone: "danger" },
  payment_failed: { label: "결제 실패", tone: "danger" },
  free: { label: "무료", tone: "neutral" },
};

export function mpStatusInfo(status: string | null | undefined): { label: string; tone: Tone } {
  return MP_STATUS[status ?? ""] ?? { label: status || "—", tone: "neutral" };
}

export const STEP_NAMES: Record<string, string> = {
  mandate: "payment-required",
  guard: "지출 정책 가드",
  sign: "지갑 서명",
  hsp: "HSP 정산",
  result: "재호출·결과",
};

function toneOfPayment(status: string): EntryTone {
  if (status === "done") return "ok";
  if (status === "approval") return "warn";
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
    payments: [],
    approval: null,
    result: null,
    legacy: null,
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
        title: "chat.completion.chunk 스트림 시작",
        detail: `run ${ev.run_id} · ${ev.protocol ?? "MCP + MandatePay"} · LLM ${ev.llm_api ?? "openai-chat-completions"}`,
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
      const names = (ev.tool_calls ?? []).map((c) => c.name);
      addEntry(d, runKey, {
        kind: "llm",
        direction: "out",
        method: "chat.completions",
        title: `OpenAI chat.completions · step ${ev.step}`,
        detail: `${ev.model} · ${ev.elapsed}s · ${names.length ? `tool_calls → ${names.join(", ")}` : "최종 답변 생성"}`,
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
      upsertSkill(d, runKey, callId, { at }, (s) => ({
        ...s,
        tool: ev.tool || s.tool,
        agentId: ev.agent_id ?? s.agentId,
        title: ev.title ?? s.title,
        args: ev.arguments ?? s.args,
        price: ev.price ?? s.price,
        at: s.at ?? at,
      }));
      d.status = "스킬 구매 중…";
      addEntry(d, runKey, {
        kind: "skill",
        callId,
        title: `스킬 선택 · ${ev.title ?? ev.tool}`,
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
        title: `사람 승인 요청 · $${ev.amount_usd ?? "?"}`,
        detail: `${ev.summary ?? ""}${ev.wait_sec ? ` · ${ev.wait_sec}초 대기` : ""}`.trim() || null,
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
      upsertSkill(d, runKey, callId, { tool: ev.tool, at }, (s) => ({
        ...s,
        result: ev,
        tool: s.tool || ev.tool,
        agentId: s.agentId ?? ev.agent_id ?? null,
        title: s.title ?? ev.title ?? null,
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
        method: "tools/call",
        title: `${ev.title ?? ev.tool} · ${mpStatusInfo(ev.status).label}${amount ? ` · $${amount}` : ""}`,
        detail: ev.receipt?.txHash
          ? `HSP 영수증 · tx ${shortHash(ev.receipt.txHash)} · ${ev.receipt.status ?? ""}`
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
        },
        at,
      });
      if (d.status === "스킬 구매 중…") d.status = "결과를 검토하는 중…";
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
        title: `지출 요약 · 합계 $${ev.total ?? "0"}`,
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
        title: "세션 예산 갱신",
        detail: ev.budget
          ? `사용 $${ev.budget.spent_usd} / 한도 $${ev.budget.limit_usd} · 남은 $${ev.budget.remaining_usd}`
          : "예산 정보 없음",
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
      d.status = "요청을 보내는 중…";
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
        content: a.content || "(응답 없음)",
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
          ? `결제 ${summary.receipts.length}건 · 합계 $${summary.totalUsd}${usage ? ` · 토큰 ${usage.prompt_tokens}+${usage.completion_tokens}` : ""}`
          : "요약 없음",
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
