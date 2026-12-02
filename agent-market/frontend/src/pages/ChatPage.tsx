// Delego chat: Delego thinks with its LLM over the OpenAI-compatible Chat Completions API and delegates the
// work it cannot do itself to AgentPort agents over A2A (agent cards from the registry → message/send →
// input-required + x402 payment-required carrying an HSP order → pre-signature checks + spend policy → EIP-3009
// signature → HSP submit and on-chain confirmation → payment-submitted → completed task + receipt → Delego's review). This page sends each message as `POST /v1/chat/completions`
// (model `delego/auto`, stream) and renders the SSE chunks: answer deltas + `mandatepay.event`s.
// The spend-policy guard is built into Delego: the "Guard" inspector tab shows it live, the full console lives at
// /delego/guard. Delego can only read the guard; policy changes and approvals are human-only.
import { useCallback, useEffect, useLayoutEffect, useMemo, useReducer, useRef, useState } from "react";
import { Link, useLocation, useNavigate, useParams } from "react-router-dom";
import { ApiError, api, errorMessage, streamChatCompletion } from "../api";
import { BudgetGauge, Composer, ProtocolBadges, SpendCard } from "../components/chat/ChatParts";
import { DecisionModal } from "../components/guard/DecisionDetail";
import { GuardPanel } from "../components/guard/GuardPanel";
import { guardLink } from "../components/guard/links";
import { PolicyModal } from "../components/guard/PolicyEditor";
import { Inspector, type InspectorTab } from "../components/chat/Inspector";
import { SkillCard } from "../components/chat/SkillCard";
import {
  chatReducer,
  conversationMessages,
  EMPTY_STATE,
  paidForRun,
  STEP_NAMES,
  stateFromHistory,
  type AssistantItem,
  type ChatState,
  type SkillItem,
} from "../components/chat/thread";
import { DelegoMark } from "../components/Brand";
import { Markdown } from "../components/Markdown";
import { Money } from "../components/Money";
import { Alert, Button, cx, Field, Modal, Spinner } from "../components/ui";
import { useAuth } from "../lib/auth";
import { formatAmount, formatUsd, timeAgo } from "../lib/format";
import { DELEGO, delegoChat } from "../lib/service";
import { QUICK_PROMPTS } from "../components/chat/prompts";
import { useDocumentTitle, useNow, usePolling } from "../lib/hooks";
import { toMicro } from "../lib/pricing";
import { useSystem } from "../lib/system";
import { useToast } from "../lib/toast";
import type { Budget, ChatCompletionRequest, ChatEvent, ChatSession, Wallet } from "../types";

const AGENT_MODEL = "delego/auto";
const APPROVAL_WAIT_SEC = 180;
const POLL_MS = 600;
const WIDE_QUERY = "(min-width: 1280px)";
const INSPECTOR_PREF = "am_inspector_open";
const GUARD_POLL_VISIBLE_MS = 2500;
const GUARD_POLL_HIDDEN_MS = 15000;
/** chat events that change guard state (decisions, approvals, budgets) */
const GUARD_EVENTS = new Set<ChatEvent["type"]>(["payment", "approval_required", "tool_result", "budget", "spend"]);

const FLOW_STEPS = [
  "Find Agent Cards · seller tier",
  "A2A message/send",
  "payment-required · HSP order",
  "Pre-signature checks · spend policy",
  "Signature · HSP on chain",
  "Result · review",
];

interface RunCtl {
  key: string;
  sessionId: string;
  runId: string | null;
  lastSeq: number;
  abort: AbortController;
}

interface ActiveRun {
  key: string;
  sessionId: string;
  startedAt: number;
}

function readPref(): boolean | null {
  try {
    const v = window.localStorage.getItem(INSPECTOR_PREF);
    return v === null ? null : v === "1";
  } catch {
    return null;
  }
}

function writePref(open: boolean): void {
  try {
    window.localStorage.setItem(INSPECTOR_PREF, open ? "1" : "0");
  } catch {
    // storage unavailable: the preference just is not remembered
  }
}

function isWideNow(): boolean {
  return typeof window !== "undefined" && typeof window.matchMedia === "function" && window.matchMedia(WIDE_QUERY).matches;
}

function sleep(ms: number, signal: AbortSignal): Promise<void> {
  return new Promise((resolve) => {
    if (signal.aborted) {
      resolve();
      return;
    }
    const onAbort = () => {
      window.clearTimeout(t);
      resolve();
    };
    const t = window.setTimeout(() => {
      signal.removeEventListener("abort", onAbort);
      resolve();
    }, ms);
    signal.addEventListener("abort", onAbort, { once: true });
  });
}

function budgetOf(s: ChatSession): Budget {
  return { limit_usd: s.budget_usd, spent_usd: "0", remaining_usd: s.budget_usd };
}

function NewSessionModal({ open, onClose, onCreated }: { open: boolean; onClose: () => void; onCreated: (s: ChatSession) => void }) {
  const toast = useToast();
  const [title, setTitle] = useState("");
  const [budget, setBudget] = useState("1.00");
  const [busy, setBusy] = useState(false);
  const micro = toMicro(budget);
  const invalid = micro === null || micro <= 0;

  useEffect(() => {
    if (open) {
      setTitle("");
      setBudget("1.00");
    }
  }, [open]);

  const create = async () => {
    if (invalid) return;
    setBusy(true);
    try {
      onCreated(await api.createChatSession(title.trim() || null, budget.trim()));
    } catch (e) {
      toast.error(errorMessage(e));
    } finally {
      setBusy(false);
    }
  };

  return (
    <Modal
      open={open}
      onClose={onClose}
      title="New conversation"
      footer={
        <>
          <Button variant="ghost" onClick={onClose}>
            Cancel
          </Button>
          <Button onClick={create} loading={busy} disabled={invalid}>
            Start conversation
          </Button>
        </>
      }
    >
      <form
        className="stack"
        onSubmit={(e) => {
          e.preventDefault();
          void create();
        }}
      >
        <Field
          label="Conversation budget (USD)"
          htmlFor="new-budget"
          hint="Delego's Spend Guard creates a budget scope just for this conversation. Once the payments for tasks delegated here add up to more than the budget, the next one is blocked with SCOPE_BUDGET before signing."
          error={invalid ? "Enter an amount greater than 0" : undefined}
        >
          <div className="input-affix">
            <span aria-hidden="true">$</span>
            <input id="new-budget" inputMode="decimal" value={budget} onChange={(e) => setBudget(e.target.value)} />
          </div>
        </Field>
        <div className="preset-row" role="group" aria-label="Budget presets">
          {["0.10", "0.50", "1.00", "2.00", "5.00"].map((p) => (
            <button key={p} type="button" className={budget === p ? "chip chip-sm active" : "chip chip-sm"} onClick={() => setBudget(p)}>
              ${p}
            </button>
          ))}
        </div>
        <p className="small muted">
          The poster tier ($1.32) is blocked at signing by the per-transaction limit (PER_TX_LIMIT $1.00) whatever the budget, and payments
          over $0.08 go through human approval. Set a small budget such as $0.10 to see a conversation budget (SCOPE_BUDGET) block too.
        </p>
        <Field label="Title (optional)" htmlFor="new-title" hint="Leave it empty to use the first message.">
          <input id="new-title" value={title} onChange={(e) => setTitle(e.target.value)} placeholder="e.g. Press release translation" maxLength={60} />
        </Field>
        <button type="submit" hidden aria-hidden="true" tabIndex={-1} />
      </form>
    </Modal>
  );
}

function AssistantMessage({ item, paid }: { item: AssistantItem; paid: string | null }) {
  const usage = item.usage;
  return (
    <div className="msg msg-assistant">
      <span className="msg-avatar msg-avatar-delego" aria-hidden="true">
        <DelegoMark size={28} />
      </span>
      <div className={cx("msg-body", item.streaming && "is-streaming")}>
        <Markdown content={item.content} />
        {item.streaming && <span className="stream-caret" aria-hidden="true" />}
        {!item.streaming && (
          <div className="msg-meta">
            {item.model && <span title="Delego LLM (OpenAI-compatible API)">{item.model}</span>}
            {usage && (
              <span title="prompt + completion tokens">
                {usage.prompt_tokens}+{usage.completion_tokens} tok
              </span>
            )}
            {paid && toMicro(paid) ? (
              <span className="msg-paid" title="Amount actually paid for the tasks delegated for this answer (based on HSP receipts)">
                💳 Paid ${paid}
              </span>
            ) : (
              <span className="msg-unpaid" title="No paid delegation for this answer">
                No payment
              </span>
            )}
          </div>
        )}
      </div>
    </div>
  );
}

export default function ChatPage() {
  useDocumentTitle("Chat");
  const { sessionId } = useParams<{ sessionId?: string }>();
  const navigate = useNavigate();
  const location = useLocation();
  const toast = useToast();
  const { wallet, balance, refreshWallet } = useAuth();
  const { publicUrl } = useSystem();

  const [state, dispatch] = useReducer(chatReducer, EMPTY_STATE);
  const [sessions, setSessions] = useState<ChatSession[] | null>(null);
  const [threadLoading, setThreadLoading] = useState(false);
  const [threadError, setThreadError] = useState<string | null>(null);
  const [active, setActive] = useState<ActiveRun | null>(null);
  const [sending, setSending] = useState(false);
  const [draft, setDraft] = useState("");
  const [sidebarOpen, setSidebarOpen] = useState(false);
  const [newOpen, setNewOpen] = useState(false);
  const [confirmDelete, setConfirmDelete] = useState<string | null>(null);
  const [isWide, setIsWide] = useState(isWideNow);
  const [inspectorOpen, setInspectorOpen] = useState<boolean>(() => (isWideNow() ? (readPref() ?? true) : false));
  const [inspectorTab, setInspectorTab] = useState<InspectorTab>("log");
  const [focusCall, setFocusCall] = useState<string | null>(null);
  const [guardTick, setGuardTick] = useState(0);
  const [openDecision, setOpenDecision] = useState<string | null>(null);
  const [policyOpen, setPolicyOpen] = useState(false);

  const activeRef = useRef<RunCtl | null>(null);
  const skipLoadFor = useRef<string | null>(null);
  const scrollRef = useRef<HTMLDivElement>(null);
  const innerRef = useRef<HTMLDivElement>(null);
  const stickToBottom = useRef(true);

  const running = sending || active !== null;
  // input is also blocked while a session's history loads: the history reset would drop a new run
  const busy = running || threadLoading;
  const now = useNow(1000, active !== null);
  const elapsed = active ? Math.max(0, Math.round((now - active.startedAt) / 1000)) : 0;
  const activeSession = sessions?.find((s) => s.id === sessionId) ?? null;

  // ------------------------------------------------------------ embedded spend guard (read here, changed only by the human)
  const guardVisible = inspectorOpen && inspectorTab === "guard";
  const guard = usePolling(() => api.guard(), [], { interval: guardVisible ? GUARD_POLL_VISIBLE_MS : GUARD_POLL_HIDDEN_MS });
  const guardOverview = guard.data;
  const guardWallet = guardOverview?.wallet ?? wallet;
  const pendingApprovals = guardOverview?.stats?.pending_approvals ?? 0;
  const frozen = !!guardWallet?.frozen;
  const policy = guardWallet?.policy;
  const refreshGuard = guard.refresh;

  useEffect(() => {
    if (guardVisible) void refreshGuard();
  }, [guardVisible, refreshGuard]);

  // payment / approval / result events: refresh once the burst settles
  useEffect(() => {
    if (!guardTick) return;
    const t = window.setTimeout(() => void refreshGuard(), 400);
    return () => window.clearTimeout(t);
  }, [guardTick, refreshGuard]);

  const bumpGuard = useCallback(() => setGuardTick((t) => t + 1), []);

  const onGuardWalletChange = useCallback(
    (w: Wallet) => {
      guard.setData((prev) => (prev ? { ...prev, wallet: { ...prev.wallet, ...w } } : prev));
      void refreshGuard();
      void refreshWallet();
    },
    // eslint-disable-next-line react-hooks/exhaustive-deps
    [refreshGuard, refreshWallet],
  );

  // ------------------------------------------------------------ layout preferences
  useEffect(() => {
    if (typeof window.matchMedia !== "function") return;
    const mq = window.matchMedia(WIDE_QUERY);
    const onChange = () => {
      setIsWide(mq.matches);
      setInspectorOpen(mq.matches ? (readPref() ?? true) : false);
    };
    mq.addEventListener("change", onChange);
    return () => mq.removeEventListener("change", onChange);
  }, []);

  const setInspector = useCallback(
    (open: boolean) => {
      setInspectorOpen(open);
      if (isWide) writePref(open);
    },
    [isWide],
  );

  // ------------------------------------------------------------ sessions
  const loadSessions = useCallback(async () => {
    try {
      setSessions(await api.chatSessions());
    } catch (e) {
      setSessions((prev) => prev ?? []);
      toast.error(`Could not load conversations: ${errorMessage(e)}`);
    }
  }, [toast]);

  useEffect(() => {
    void loadSessions();
  }, [loadSessions]);

  // ------------------------------------------------------------ run lifecycle
  const endRun = useCallback(
    (ctl: RunCtl) => {
      if (activeRef.current === ctl) {
        activeRef.current = null;
        setActive(null);
      }
      void refreshWallet();
      void loadSessions();
      bumpGuard();
    },
    [refreshWallet, loadSessions, bumpGuard],
  );

  const applyEvents = useCallback(
    (ctl: RunCtl, events: ChatEvent[]) => {
      for (const ev of events) {
        if (ev.type === "run") ctl.runId = ev.run_id;
        if (typeof ev.seq === "number") ctl.lastSeq = Math.max(ctl.lastSeq, ev.seq);
      }
      dispatch({ type: "events", runKey: ctl.key, events });
      if (events.some((e) => e.type === "tool_result" || e.type === "budget")) void refreshWallet();
      if (events.some((e) => GUARD_EVENTS.has(e.type))) bumpGuard();
    },
    [refreshWallet, bumpGuard],
  );

  /** GET /api/v1/chat/runs/{id}?after=n until the run is done (re-attach, or resume after a dropped stream). */
  const followByPolling = useCallback(
    async (ctl: RunCtl) => {
      if (!ctl.runId) return;
      dispatch({ type: "transport", runKey: ctl.key, transport: "poll" });
      let after = ctl.lastSeq + 1;
      let failures = 0;
      while (activeRef.current === ctl && !ctl.abort.signal.aborted) {
        try {
          const r = await api.chatRun(ctl.runId, after, ctl.abort.signal);
          if (activeRef.current !== ctl) return;
          failures = 0;
          if (r.events.length) applyEvents(ctl, r.events);
          after = Math.max(after, r.next);
          if (r.status !== "running") {
            if (!r.events.some((e) => e.type === "done")) dispatch({ type: "events", runKey: ctl.key, events: [{ type: "done" }] });
            endRun(ctl);
            return;
          }
        } catch (e) {
          if (ctl.abort.signal.aborted || activeRef.current !== ctl) return;
          if (e instanceof ApiError && e.status === 404) {
            dispatch({ type: "fail", runKey: ctl.key, text: "Run not found. The server may have restarted." });
            endRun(ctl);
            return;
          }
          failures += 1;
          if (failures > 20) {
            dispatch({ type: "fail", runKey: ctl.key, text: `Could not get the agent status: ${errorMessage(e)}` });
            endRun(ctl);
            return;
          }
        }
        await sleep(failures ? 1500 : POLL_MS, ctl.abort.signal);
      }
    },
    [applyEvents, endRun],
  );

  /** POST /v1/chat/completions (stream) and render the SSE chunks. */
  const runStream = useCallback(
    async (ctl: RunCtl, request: ChatCompletionRequest) => {
      let finished = false;
      try {
        const out = await streamChatCompletion(
          request,
          {
            onChunk: (chunk) => {
              if (activeRef.current !== ctl) return;
              const ev = chunk.mandatepay?.event;
              if (ev) applyEvents(ctl, [ev]);
              const choice = chunk.choices?.[0];
              const delta = choice?.delta?.content;
              if (delta) dispatch({ type: "delta", runKey: ctl.key, text: delta });
              if (choice?.finish_reason) {
                finished = true;
                dispatch({
                  type: "finish",
                  runKey: ctl.key,
                  summary: chunk.mandatepay?.summary ?? null,
                  usage: chunk.usage ?? null,
                  at: new Date().toISOString(),
                });
              }
            },
          },
          ctl.abort.signal,
        );
        if (activeRef.current !== ctl) return;
        if (finished || out.done) {
          if (!finished) dispatch({ type: "events", runKey: ctl.key, events: [{ type: "done" }] });
          endRun(ctl);
          return;
        }
        if (ctl.runId) {
          await followByPolling(ctl); // stream closed early: the run keeps going on the server
          return;
        }
        dispatch({ type: "fail", runKey: ctl.key, text: "The response stream ended unexpectedly." });
        endRun(ctl);
      } catch (e) {
        if (ctl.abort.signal.aborted || activeRef.current !== ctl) return;
        if (ctl.runId && !(e instanceof ApiError)) {
          await followByPolling(ctl); // network drop mid-stream
          return;
        }
        const text = e instanceof TypeError ? `Could not connect to the server (${e.message})` : errorMessage(e);
        dispatch({ type: "fail", runKey: ctl.key, text });
        endRun(ctl);
      }
    },
    [applyEvents, endRun, followByPolling],
  );

  const attach = useCallback(
    (sid: string, runId: string) => {
      const ctl: RunCtl = { key: runId, sessionId: sid, runId, lastSeq: -1, abort: new AbortController() };
      activeRef.current = ctl;
      setActive({ key: runId, sessionId: sid, startedAt: Date.now() });
      void followByPolling(ctl);
    },
    [followByPolling],
  );

  // abort the stream / polling when the page unmounts (the run itself continues on the server)
  useEffect(
    () => () => {
      activeRef.current?.abort.abort();
      activeRef.current = null;
    },
    [],
  );

  // ------------------------------------------------------------ load the selected session
  useEffect(() => {
    setSidebarOpen(false);
    setThreadError(null);
    setFocusCall(null);
    setConfirmDelete(null);
    setOpenDecision(null);
    const cur = activeRef.current;
    if (cur && cur.sessionId !== sessionId) {
      cur.abort.abort();
      activeRef.current = null;
      setActive(null);
    }
    if (!sessionId) {
      dispatch({ type: "reset", state: EMPTY_STATE });
      return;
    }
    if (skipLoadFor.current === sessionId) {
      skipLoadFor.current = null;
      return;
    }
    let cancelled = false;
    setThreadLoading(true);
    dispatch({ type: "reset", state: EMPTY_STATE });
    api
      .chatSession(sessionId)
      .then((d) => {
        if (cancelled) return;
        dispatch({ type: "reset", state: stateFromHistory(d) });
        stickToBottom.current = true;
        const own = activeRef.current;
        if (d.running_run_id && !(own && own.sessionId === sessionId)) attach(sessionId, d.running_run_id);
      })
      .catch((e) => {
        if (!cancelled) setThreadError(errorMessage(e));
      })
      .finally(() => {
        if (!cancelled) setThreadLoading(false);
      });
    return () => {
      cancelled = true;
    };
  }, [sessionId, attach]);

  // ------------------------------------------------------------ scrolling
  // The thread stops following only when the reader moves up. Being far from the bottom is not a sign of that: a
  // card that grows by more than the margin in one go (a result and its receipt appearing together) is far from
  // the bottom for a moment too, and the scroll event of our own last jump can arrive right then, before the
  // resize observer has followed the new content.
  const lastTop = useRef(0);
  const onScroll = () => {
    const el = scrollRef.current;
    if (!el) return;
    if (el.scrollHeight - el.scrollTop - el.clientHeight < 160) stickToBottom.current = true;
    else if (el.scrollTop < lastTop.current - 2) stickToBottom.current = false;
    lastTop.current = el.scrollTop;
  };
  useLayoutEffect(() => {
    const el = scrollRef.current;
    if (el && stickToBottom.current) el.scrollTop = el.scrollHeight;
  }, [state.items, state.status, active, threadLoading]);
  useEffect(() => {
    const el = scrollRef.current;
    const inner = innerRef.current;
    if (!el || !inner || typeof ResizeObserver === "undefined") return;
    const ro = new ResizeObserver(() => {
      if (stickToBottom.current) el.scrollTop = el.scrollHeight;
    });
    ro.observe(inner);
    return () => ro.disconnect();
  }, []);

  // ------------------------------------------------------------ actions
  // budget of the conversation a home-page request opens (null → the default $1.00)
  const handoverBudget = useRef<string | null>(null);

  const send = async (preset?: string) => {
    const text = (preset ?? draft).trim();
    if (!text || busy) return;
    setSending(true);
    stickToBottom.current = true;
    let sid = sessionId;
    let base: ChatState = state;
    if (!sid) {
      try {
        const fresh = await api.createChatSession(null, handoverBudget.current ?? "1.00");
        handoverBudget.current = null;
        sid = fresh.id;
        setSessions((prev) => [fresh, ...(prev ?? []).filter((x) => x.id !== fresh.id)]);
        base = { ...EMPTY_STATE, budget: budgetOf(fresh) };
        dispatch({ type: "reset", state: base });
        skipLoadFor.current = sid;
        navigate(delegoChat(sid), { replace: true });
      } catch (e) {
        toast.error(`Could not create the conversation: ${errorMessage(e)}`);
        setSending(false);
        return;
      }
    }
    if (!preset) setDraft("");
    const request: ChatCompletionRequest = {
      model: AGENT_MODEL,
      stream: true,
      messages: [...conversationMessages(base.items), { role: "user", content: text }],
      mandatepay: { session_id: sid, approval_wait_sec: APPROVAL_WAIT_SEC },
    };
    const ctl: RunCtl = { key: `local-${Date.now().toString(36)}`, sessionId: sid, runId: null, lastSeq: -1, abort: new AbortController() };
    dispatch({ type: "begin", runKey: ctl.key, prompt: text, request, at: new Date().toISOString() });
    // the server titles an untitled session with its first message; mirror that right away
    // (also matches the old Korean default title that sessions created before the English UI may still carry)
    setSessions((prev) =>
      prev
        ? prev.map((x) =>
            x.id === sid && (!x.title || x.title === "New conversation" || x.title === "\uC0C8 \uB300\uD654") ? { ...x, title: text.slice(0, 30) } : x,
          )
        : prev,
    );
    activeRef.current = ctl;
    setActive({ key: ctl.key, sessionId: sid, startedAt: Date.now() });
    setSending(false);
    await runStream(ctl, request);
  };

  // a request typed on the Delego home page opens a new conversation (with the budget chosen there) and is sent right
  // away (once)
  const handedOver = useRef(false);
  useEffect(() => {
    const handover = location.state as { prompt?: unknown; budget?: unknown } | null;
    const prompt = handover?.prompt;
    if (handedOver.current || sessionId || typeof prompt !== "string" || !prompt.trim()) return;
    handedOver.current = true;
    if (typeof handover?.budget === "string" && /^\d+(\.\d+)?$/.test(handover.budget)) handoverBudget.current = handover.budget;
    navigate(location.pathname, { replace: true, state: null });
    void send(prompt);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  const decide = useCallback(
    async (approvalId: string, approve: boolean) => {
      try {
        if (approve) await api.approve(approvalId, "Approved in chat (MandatePay)");
        else await api.reject(approvalId, "Rejected in chat (MandatePay)");
      } finally {
        bumpGuard();
      }
    },
    [bumpGuard],
  );

  const toggleInspectorTab = (tab: InspectorTab) => {
    if (showInspector && inspectorTab === tab) setInspector(false);
    else {
      setInspectorTab(tab);
      setInspector(true);
    }
  };

  const inspect = useCallback(
    (callId: string) => {
      setFocusCall(callId);
      setInspectorTab("log");
      setInspector(true);
    },
    [setInspector],
  );

  const deleteSession = async (s: ChatSession) => {
    try {
      await api.deleteChatSession(s.id);
      setSessions((prev) => (prev ?? []).filter((x) => x.id !== s.id));
      setConfirmDelete(null);
      toast.info("Conversation deleted");
      if (s.id === sessionId) navigate(delegoChat());
    } catch (e) {
      toast.error(errorMessage(e));
    }
  };

  // ------------------------------------------------------------ derived
  const runStatus = useMemo(() => new Map(state.runs.map((r) => [r.key, r.status])), [state.runs]);
  const activeAssistantStreaming = useMemo(
    () => !!active && state.items.some((it) => it.kind === "assistant" && it.runKey === active.key && it.streaming),
    [state.items, active],
  );
  const liveSkill = useMemo<SkillItem | null>(() => {
    if (!active) return null;
    for (let i = state.items.length - 1; i >= 0; i--) {
      const it = state.items[i];
      if (it.kind === "skill" && it.runKey === active.key && !it.result) return it;
    }
    return null;
  }, [state.items, active]);
  const indicator = useMemo(() => {
    if (liveSkill) {
      const last = liveSkill.payments[liveSkill.payments.length - 1];
      if (last?.step === "guard" && last.status === "approval") return "Waiting for human approval… (approve or reject in the card or the 🛡 Guard tab)";
      if (last?.step === "hsp" && last.status === "unconfirmed")
        return `${liveSkill.title ?? liveSkill.tool} · paid — waiting for HSP to confirm (Delego does not pay again)`;
      if (last) return `${liveSkill.title ?? liveSkill.tool} · ${STEP_NAMES[last.step] ?? last.step} — ${last.title}`;
      return `${liveSkill.title ?? liveSkill.tool} · sending A2A message/send…`;
    }
    return state.status || "Thinking…";
  }, [liveSkill, state.status]);

  const lastRequest = useMemo(() => [...state.runs].reverse().find((r) => r.request)?.request ?? null, [state.runs]);
  const previewRequest = useMemo<ChatCompletionRequest>(
    () => ({
      model: AGENT_MODEL,
      stream: true,
      messages: [...conversationMessages(state.items), { role: "user", content: draft.trim() || QUICK_PROMPTS[0].text }],
      mandatepay: { session_id: sessionId ?? "<new conversation id>", approval_wait_sec: APPROVAL_WAIT_SEC },
    }),
    [state.items, draft, sessionId],
  );
  const lastModel = useMemo(() => {
    for (let i = state.items.length - 1; i >= 0; i--) {
      const it = state.items[i];
      if (it.kind === "assistant" && it.model) return it.model;
    }
    return null;
  }, [state.items]);

  const showWelcome = !threadLoading && !threadError && state.items.length === 0 && !active;
  const showInspector = inspectorOpen;

  return (
    <div className={cx("chat-layout", showInspector && isWide && "with-inspector")}>
      <aside className={sidebarOpen ? "chat-sidebar open" : "chat-sidebar"} aria-label="Conversation list">
        <div className="sidebar-head">
          <Button block icon="＋" onClick={() => setNewOpen(true)}>
            New conversation · set budget
          </Button>
        </div>
        <nav className="session-list" aria-label="Conversations">
          {sessions === null ? (
            <div className="session-empty">
              <Spinner size={14} label="Loading…" />
            </div>
          ) : sessions.length === 0 ? (
            <p className="session-empty">No conversations yet. Type a task to delegate to get started.</p>
          ) : (
            sessions.map((s) => {
              const current = s.id === sessionId;
              const running = active?.sessionId === s.id;
              const confirming = confirmDelete === s.id;
              return (
                <div key={s.id} className={cx("session-item", current && "active", confirming && "confirming")}>
                  {confirming ? (
                    <div className="session-confirm" role="group" aria-label="Confirm deleting the conversation">
                      <span>Delete?</span>
                      <Button size="sm" variant="danger" onClick={() => void deleteSession(s)}>
                        Delete
                      </Button>
                      <Button size="sm" variant="ghost" onClick={() => setConfirmDelete(null)}>
                        Cancel
                      </Button>
                    </div>
                  ) : (
                    <>
                      <Link to={delegoChat(s.id)} className="session-link" aria-current={current ? "page" : undefined}>
                        <span className="session-title">
                          {running && <span className="session-live" aria-label="In progress" />}
                          {s.title || "New conversation"}
                        </span>
                        <span className="session-meta">
                          {timeAgo(s.updated_at)} · budget {formatUsd(s.budget_usd)}
                        </span>
                      </Link>
                      <button
                        type="button"
                        className="icon-btn session-del"
                        aria-label={`Delete '${s.title || "New conversation"}'`}
                        onClick={() => setConfirmDelete(s.id)}
                        disabled={running}
                      >
                        ×
                      </button>
                    </>
                  )}
                </div>
              );
            })
          )}
        </nav>
        <div className="sidebar-foot">
          <div className="sidebar-wallet">
            <span className="muted small">Delego wallet</span>
            <strong>{balance !== null ? `${formatAmount(balance, 4)} USDC` : "—"}</strong>
          </div>
          {frozen && (
            <p className="g-sidebar-frozen" role="status">
              <span aria-hidden="true">🧊</span> Wallet frozen — all payments blocked
            </p>
          )}
          {policy && (
            <ul className="policy-mini" aria-label="Spend policy summary">
              <li>
                Per-transaction limit <strong>{formatUsd(policy.max_per_tx_usd)}</strong>
              </li>
              <li>
                Approval threshold <strong>{policy.require_approval_over_usd ? formatUsd(policy.require_approval_over_usd) : "None"}</strong>
              </li>
              <li>
                Daily limit <strong>{formatUsd(policy.daily_limit_usd)}</strong>
              </li>
            </ul>
          )}
          <div className="sidebar-links">
            <Link to={DELEGO.policy} className="ext-link small">
              Spend policy →
            </Link>
            <Link to={DELEGO.wallet} className="ext-link small">
              Wallet &amp; approvals →
            </Link>
            <Link to={DELEGO.history} className="ext-link small">
              Delegation history →
            </Link>
          </div>
        </div>
      </aside>
      {sidebarOpen && <div className="sidebar-scrim" onClick={() => setSidebarOpen(false)} aria-hidden="true" />}

      <section className="chat-main" aria-label="Conversation">
        <div className="chat-topbar">
          <button
            type="button"
            className="icon-btn sidebar-toggle"
            aria-label="Open conversation list"
            aria-expanded={sidebarOpen}
            onClick={() => setSidebarOpen((v) => !v)}
          >
            ☰
          </button>
          <div className="chat-heading">
            <h1>{activeSession?.title || "New conversation"}</h1>
            <ProtocolBadges llmModel={lastModel} />
          </div>
          <div className="chat-topbar-right">
            <BudgetGauge budget={state.budget} />
            <div className="topbar-actions">
              <button
                type="button"
                className={cx("topbar-btn", "topbar-guard", showInspector && inspectorTab === "guard" && "active", frozen && "is-frozen")}
                aria-pressed={showInspector && inspectorTab === "guard"}
                onClick={() => toggleInspectorTab("guard")}
                title="Spend Guard — this conversation's budget · awaiting approvals · guard decisions"
                aria-label={`Spend Guard${pendingApprovals ? ` (${pendingApprovals} awaiting approval)` : ""}${frozen ? " — wallet frozen" : ""}`}
              >
                <span aria-hidden="true">🛡</span> <span className="topbar-btn-label">Guard</span>
                {pendingApprovals > 0 && (
                  <span className="topbar-count is-warn" aria-hidden="true">
                    {pendingApprovals}
                  </span>
                )}
              </button>
              <button
                type="button"
                className={cx("topbar-btn", showInspector && inspectorTab === "api" && "active")}
                aria-pressed={showInspector && inspectorTab === "api"}
                onClick={() => toggleInspectorTab("api")}
                title="The OpenAI-compatible request this chat sends (JSON · curl · Python)"
                aria-label="View API request"
              >
                {"{ }"} <span className="topbar-btn-label">View API request</span>
              </button>
              <button
                type="button"
                className={cx("topbar-btn", showInspector && inspectorTab === "log" && "active")}
                aria-pressed={showInspector && inspectorTab === "log"}
                onClick={() => toggleInspectorTab("log")}
                title="A2A · x402 payment · LLM protocol log"
                aria-label={`Protocol inspector${state.entries.length ? ` (${state.entries.length} events)` : ""}`}
              >
                ⇄ <span className="topbar-btn-label">Inspector</span>
                {state.entries.length > 0 && <span className="topbar-count">{state.entries.length}</span>}
              </button>
            </div>
          </div>
        </div>

        <div className="chat-scroll" ref={scrollRef} onScroll={onScroll}>
          <div className="chat-thread" ref={innerRef}>
            {threadLoading && (
              <div className="thread-loading">
                <Spinner label="Loading the conversation…" />
              </div>
            )}
            {threadError && (
              <Alert tone="danger" title="Could not load the conversation">
                {threadError}
              </Alert>
            )}

            {showWelcome && (
              <div className="chat-welcome">
                <DelegoMark size={48} />
                <h2>What should Delego take care of?</h2>
                <p>
                  Delego understands your request, and for work it cannot do itself (translation, images, search, summaries) it{" "}
                  <strong>finds specialist AgentPort agents over A2A and delegates to them</strong>, checking each seller's credit tier first. For
                  each delegation the agent answers with an <strong>x402 payment request carrying an HSP order</strong>, and Delego pays only after
                  its <strong>built-in Spend Guard</strong> has read the order at HSP and run the pre-signature checks and your spend policy (limits,
                  conversation budget, seller rules) — then the wallet signs, HSP settles on chain, and Delego reviews the result.
                </p>
                <p className="chat-welcome-guard">
                  <span aria-hidden="true">🔒</span> Delego can only read the guard; only people can change the policy, approve payments or freeze
                  the wallet ·{" "}
                  <button type="button" className="link-btn" onClick={() => toggleInspectorTab("guard")}>
                    🛡 Open guard
                  </button>
                </p>
                <ol className="flow-strip" aria-label="Flow of one A2A delegation">
                  {FLOW_STEPS.map((s, i) => (
                    <li key={s}>
                      <span className="flow-strip-num">{i + 1}</span>
                      {s}
                    </li>
                  ))}
                </ol>
                <div className="example-grid">
                  {QUICK_PROMPTS.map((ex) => (
                    <button key={ex.text} type="button" className={`example-card tone-${ex.tone}`} onClick={() => void send(ex.text)} disabled={busy}>
                      <span className="example-tag">{ex.tag}</span>
                      <span className="example-text">{ex.text}</span>
                    </button>
                  ))}
                </div>
                {policy && (
                  <p className="muted small">
                    Current spend policy · per-transaction limit {formatUsd(policy.max_per_tx_usd)} · approval threshold{" "}
                    {policy.require_approval_over_usd ? formatUsd(policy.require_approval_over_usd) : "none"} · budget set per conversation ·{" "}
                    <Link to={DELEGO.policy}>Spend policy</Link> · <Link to={guardLink({ tab: "policy", from: sessionId })}>Edit limits</Link> ·{" "}
                    <Link to="/standards/mandatepay">MandatePay · A2A payment standard</Link>
                  </p>
                )}
              </div>
            )}

            {state.items.map((it) => {
              switch (it.kind) {
                case "user":
                  return (
                    <div key={it.key} className="msg msg-user">
                      <div className="bubble">{it.text}</div>
                    </div>
                  );
                case "assistant":
                  return <AssistantMessage key={it.key} item={it} paid={it.summary?.totalUsd ?? paidForRun(state.items, it.runKey)} />;
                case "skill":
                  return (
                    <SkillCard
                      key={it.key}
                      item={it}
                      live={runStatus.get(it.runKey) === "running" && active?.key === it.runKey}
                      focused={focusCall === it.callId && showInspector}
                      onDecide={decide}
                      onInspect={inspect}
                      onShowDecision={setOpenDecision}
                    />
                  );
                case "spend":
                  return <SpendCard key={it.key} items={it.items} total={it.total} />;
                case "error":
                  return (
                    <Alert key={it.key} tone="danger" className="thread-alert">
                      {it.text}
                    </Alert>
                  );
                case "note":
                  return (
                    <div key={it.key} className="tool-chip">
                      {it.text}
                    </div>
                  );
                default:
                  return null;
              }
            })}

            {running && !activeAssistantStreaming && (
              <div className="thinking" role="status" aria-live="polite">
                <span className="msg-avatar thinking-avatar" aria-hidden="true">
                  🧠
                </span>
                <div className="thinking-body">
                  <div className="thinking-line">
                    <span className="thinking-text">{sending ? "Preparing the conversation…" : indicator}</span>
                    <span className="thinking-dots" aria-hidden="true">
                      <i />
                      <i />
                      <i />
                    </span>
                    {active && <span className="thinking-time">{elapsed}s</span>}
                  </div>
                  {elapsed >= 8 && !liveSkill && (
                    <p className="thinking-hint">Local gemma4 can take 5–30 s per step. Follow the progress live in the inspector (⇄).</p>
                  )}
                </div>
              </div>
            )}
          </div>
        </div>

        <div className="chat-bottom">
          {!showWelcome && (
            <div className="example-chips" role="group" aria-label="Example requests">
              {QUICK_PROMPTS.map((ex) => (
                <button
                  key={ex.text}
                  type="button"
                  className={`chip chip-sm tone-${ex.tone}`}
                  onClick={() => void send(ex.text)}
                  disabled={busy}
                  title={ex.text}
                >
                  {ex.tag}
                </button>
              ))}
            </div>
          )}
          {frozen && (
            <p className="g-chat-frozen" role="status">
              <span aria-hidden="true">🧊</span> Kill switch on — every payment signature is blocked with <code>WALLET_FROZEN</code>.{" "}
              <button type="button" className="link-btn" onClick={() => toggleInspectorTab("guard")}>
                Unfreeze in the guard
              </button>
            </p>
          )}
          <Composer
            value={draft}
            onChange={setDraft}
            onSend={() => void send()}
            busy={busy}
            placeholder={
              threadLoading
                ? "Loading the conversation…"
                : running
                  ? "The agent is working…"
                  : "Type a task to delegate (Enter to send · Shift+Enter for a new line)"
            }
          />
          <p className="composer-note">
            {state.budget ? (
              <>
                Conversation budget left <Money value={state.budget.remaining_usd} /> · delegations are paid through HSP orders (A2A x402,
                MandatePay) and signed only within the budget and spend policy.
              </>
            ) : sessionId ? (
              "Loading the conversation budget…"
            ) : (
              "Your first message starts a new conversation with a $1.00 budget. To choose the budget, click ‘New conversation · set budget’."
            )}
          </p>
        </div>
      </section>

      {showInspector && (
        <Inspector
          runs={state.runs}
          entries={state.entries}
          tab={inspectorTab}
          onTab={setInspectorTab}
          onClose={() => setInspector(false)}
          focusCall={focusCall}
          onClearFocus={() => setFocusCall(null)}
          apiRequest={lastRequest ?? previewRequest}
          apiIsPreview={!lastRequest}
          baseUrl={publicUrl}
          guardCount={pendingApprovals}
          guardPanel={
            <GuardPanel
              overview={guardOverview}
              overviewError={guard.error}
              fallbackWallet={wallet}
              sessionId={sessionId ?? null}
              sessionBudget={state.budget}
              refreshKey={guardTick}
              onRefresh={() => void refreshGuard()}
              onWalletChange={onGuardWalletChange}
              onOpenDecision={setOpenDecision}
              onEditPolicy={() => setPolicyOpen(true)}
            />
          }
        />
      )}
      {showInspector && !isWide && <div className="inspector-scrim" onClick={() => setInspector(false)} aria-hidden="true" />}

      <DecisionModal id={openDecision} onClose={() => setOpenDecision(null)} />
      <PolicyModal
        open={policyOpen}
        onClose={() => setPolicyOpen(false)}
        wallet={guardWallet}
        merchants={guardOverview?.merchants}
        defaultPolicy={guardOverview?.default_policy}
        onSaved={onGuardWalletChange}
      />

      <NewSessionModal
        open={newOpen}
        onClose={() => setNewOpen(false)}
        onCreated={(s) => {
          setNewOpen(false);
          setSessions((prev) => [s, ...(prev ?? []).filter((x) => x.id !== s.id)]);
          navigate(delegoChat(s.id));
          toast.success(`New conversation created · budget ${formatUsd(s.budget_usd)}`);
        }}
      />
    </div>
  );
}
