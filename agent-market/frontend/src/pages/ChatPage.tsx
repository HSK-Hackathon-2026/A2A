// 대화형 에이전트 데모: the gemma4 user agent talks to its LLM over the OpenAI-compatible Chat Completions API
// and buys paid skills over MCP + MandatePay (tools/call → payment-required → spend-policy guard → EIP-712
// signature → HSP settlement → retry with _meta payment → result + HSP receipt). This page sends each message
// as `POST /v1/chat/completions` (stream) and renders the SSE chunks: answer deltas + `mandatepay.event`s.
// The spend-policy guard is built into this agent: the "가드" inspector tab shows it live, and the full
// console lives at /chat/guard. The agent can only read the guard; policy changes and approvals are human-only.
import { useCallback, useEffect, useLayoutEffect, useMemo, useReducer, useRef, useState } from "react";
import { Link, useNavigate, useParams } from "react-router-dom";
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
import { BrandMark } from "../components/Layout";
import { Markdown } from "../components/Markdown";
import { Money } from "../components/Money";
import { Alert, Button, cx, Field, Modal, Spinner } from "../components/ui";
import { useAuth } from "../lib/auth";
import { formatAmount, formatUsd, timeAgo } from "../lib/format";
import { useDocumentTitle, useNow, usePolling } from "../lib/hooks";
import { toMicro } from "../lib/pricing";
import { useSystem } from "../lib/system";
import { useToast } from "../lib/toast";
import type { Budget, ChatCompletionRequest, ChatEvent, ChatSession, Wallet } from "../types";

const AGENT_MODEL = "agent-market/auto";
const APPROVAL_WAIT_SEC = 180;
const POLL_MS = 600;
const WIDE_QUERY = "(min-width: 1280px)";
const INSPECTOR_PREF = "am_inspector_open";
const GUARD_POLL_VISIBLE_MS = 2500;
const GUARD_POLL_HIDDEN_MS = 15000;
/** chat events that change guard state (decisions, approvals, budgets) */
const GUARD_EVENTS = new Set<ChatEvent["type"]>(["payment", "approval_required", "tool_result", "budget", "spend"]);

const QUICK_PROMPTS: { text: string; tag: string; tone: "plain" | "approval" | "block" }[] = [
  {
    text: "'에이전트끼리 결제하는 시대가 왔습니다'를 영어로 번역하고, 그 문장을 주제로 그림도 그려줘",
    tag: "번역 + 이미지 · 2회 결제",
    tone: "plain",
  },
  { text: "포스터 등급(ultra)으로 도시 야경 그려줘", tag: "가드 차단 데모 · $1.32", tone: "block" },
  { text: "HD 고화질로 고양이 그림 그려줘", tag: "사람 승인 데모 · $0.088", tone: "approval" },
  { text: "HSP 스테이블코인 결제 최신 소식 검색해줘", tag: "웹 검색", tone: "plain" },
];

const FLOW_STEPS = ["MCP tools/call", "payment-required", "지출 정책 가드", "EIP-712 서명", "HSP 정산", "재호출 · 영수증"];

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
      title="새 대화"
      footer={
        <>
          <Button variant="ghost" onClick={onClose}>
            취소
          </Button>
          <Button onClick={create} loading={busy} disabled={invalid}>
            대화 시작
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
          label="세션 예산 (USD)"
          htmlFor="new-budget"
          hint="지출 정책 가드에 이 대화 전용 예산 범위(scope)가 만들어집니다. 누적 결제가 예산을 넘으면 서명 전에 SCOPE_BUDGET 으로 차단됩니다."
          error={invalid ? "0보다 큰 금액을 입력하세요" : undefined}
        >
          <div className="input-affix">
            <span aria-hidden="true">$</span>
            <input id="new-budget" inputMode="decimal" value={budget} onChange={(e) => setBudget(e.target.value)} />
          </div>
        </Field>
        <div className="preset-row" role="group" aria-label="예산 프리셋">
          {["0.10", "0.50", "1.00", "2.00", "5.00"].map((p) => (
            <button key={p} type="button" className={budget === p ? "chip chip-sm active" : "chip chip-sm"} onClick={() => setBudget(p)}>
              ${p}
            </button>
          ))}
        </div>
        <p className="small muted">
          포스터 등급($1.32)은 예산과 상관없이 건당 한도(PER_TX_LIMIT $1.00)에서 서명이 차단되고, $0.08 을 넘는 결제는 사람 승인을 거칩니다.
          예산을 $0.10 처럼 작게 잡으면 세션 예산(SCOPE_BUDGET) 차단도 볼 수 있습니다.
        </p>
        <Field label="제목 (선택)" htmlFor="new-title" hint="비우면 첫 메시지로 자동 지정됩니다.">
          <input id="new-title" value={title} onChange={(e) => setTitle(e.target.value)} placeholder="예: 결제 데모" maxLength={60} />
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
      <span className="msg-avatar" aria-hidden="true">
        🤖
      </span>
      <div className={cx("msg-body", item.streaming && "is-streaming")}>
        <Markdown content={item.content} />
        {item.streaming && <span className="stream-caret" aria-hidden="true" />}
        {!item.streaming && (
          <div className="msg-meta">
            {item.model && <span title="사용자 에이전트 LLM (OpenAI 호환 API)">{item.model}</span>}
            {usage && (
              <span title="prompt + completion 토큰">
                {usage.prompt_tokens}+{usage.completion_tokens} tok
              </span>
            )}
            {paid && toMicro(paid) ? (
              <span className="msg-paid" title="이 답변을 위해 실제로 결제한 금액 (HSP 영수증 기준)">
                💳 결제 ${paid}
              </span>
            ) : (
              <span className="msg-unpaid" title="이 답변에서는 유료 스킬 결제가 없었습니다">
                결제 없음
              </span>
            )}
          </div>
        )}
      </div>
    </div>
  );
}

export default function ChatPage() {
  useDocumentTitle("대화형 에이전트");
  const { sessionId } = useParams<{ sessionId?: string }>();
  const navigate = useNavigate();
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
      toast.error(`대화 목록을 불러오지 못했습니다: ${errorMessage(e)}`);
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
            dispatch({ type: "fail", runKey: ctl.key, text: "실행 정보를 찾을 수 없습니다. 서버가 재시작되었을 수 있습니다." });
            endRun(ctl);
            return;
          }
          failures += 1;
          if (failures > 20) {
            dispatch({ type: "fail", runKey: ctl.key, text: `에이전트 상태를 가져오지 못했습니다: ${errorMessage(e)}` });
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
        dispatch({ type: "fail", runKey: ctl.key, text: "응답 스트림이 예기치 않게 종료되었습니다." });
        endRun(ctl);
      } catch (e) {
        if (ctl.abort.signal.aborted || activeRef.current !== ctl) return;
        if (ctl.runId && !(e instanceof ApiError)) {
          await followByPolling(ctl); // network drop mid-stream
          return;
        }
        const text = e instanceof TypeError ? `서버에 연결하지 못했습니다 (${e.message})` : errorMessage(e);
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
  const onScroll = () => {
    const el = scrollRef.current;
    if (el) stickToBottom.current = el.scrollHeight - el.scrollTop - el.clientHeight < 160;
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
  const send = async (preset?: string) => {
    const text = (preset ?? draft).trim();
    if (!text || busy) return;
    setSending(true);
    stickToBottom.current = true;
    let sid = sessionId;
    let base: ChatState = state;
    if (!sid) {
      try {
        const fresh = await api.createChatSession(null, "1.00");
        sid = fresh.id;
        setSessions((prev) => [fresh, ...(prev ?? []).filter((x) => x.id !== fresh.id)]);
        base = { ...EMPTY_STATE, budget: budgetOf(fresh) };
        dispatch({ type: "reset", state: base });
        skipLoadFor.current = sid;
        navigate(`/chat/${sid}`, { replace: true });
      } catch (e) {
        toast.error(`대화를 만들지 못했습니다: ${errorMessage(e)}`);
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
    setSessions((prev) =>
      prev ? prev.map((x) => (x.id === sid && (!x.title || x.title === "새 대화") ? { ...x, title: text.slice(0, 30) } : x)) : prev,
    );
    activeRef.current = ctl;
    setActive({ key: ctl.key, sessionId: sid, startedAt: Date.now() });
    setSending(false);
    await runStream(ctl, request);
  };

  const decide = useCallback(
    async (approvalId: string, approve: boolean) => {
      try {
        if (approve) await api.approve(approvalId, "대화 중 승인 (MandatePay)");
        else await api.reject(approvalId, "대화 중 거절 (MandatePay)");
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
      toast.info("대화를 삭제했습니다");
      if (s.id === sessionId) navigate("/chat");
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
      if (last?.step === "guard" && last.status === "approval") return "사람 승인을 기다리는 중… (카드 또는 🛡 가드 탭에서 승인/거절)";
      if (last) return `${liveSkill.title ?? liveSkill.tool} · ${STEP_NAMES[last.step] ?? last.step} — ${last.title}`;
      return `${liveSkill.title ?? liveSkill.tool} · MCP tools/call 보내는 중…`;
    }
    return state.status || "생각하는 중…";
  }, [liveSkill, state.status]);

  const lastRequest = useMemo(() => [...state.runs].reverse().find((r) => r.request)?.request ?? null, [state.runs]);
  const previewRequest = useMemo<ChatCompletionRequest>(
    () => ({
      model: AGENT_MODEL,
      stream: true,
      messages: [...conversationMessages(state.items), { role: "user", content: draft.trim() || QUICK_PROMPTS[0].text }],
      mandatepay: { session_id: sessionId ?? "<새 대화 id>", approval_wait_sec: APPROVAL_WAIT_SEC },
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
      <aside className={sidebarOpen ? "chat-sidebar open" : "chat-sidebar"} aria-label="대화 목록">
        <div className="sidebar-head">
          <Button block icon="＋" onClick={() => setNewOpen(true)}>
            새 대화 · 예산 설정
          </Button>
        </div>
        <nav className="session-list" aria-label="대화 세션">
          {sessions === null ? (
            <div className="session-empty">
              <Spinner size={14} label="불러오는 중…" />
            </div>
          ) : sessions.length === 0 ? (
            <p className="session-empty">아직 대화가 없습니다. 오른쪽 예시로 시작해 보세요.</p>
          ) : (
            sessions.map((s) => {
              const current = s.id === sessionId;
              const running = active?.sessionId === s.id;
              const confirming = confirmDelete === s.id;
              return (
                <div key={s.id} className={cx("session-item", current && "active", confirming && "confirming")}>
                  {confirming ? (
                    <div className="session-confirm" role="group" aria-label="대화 삭제 확인">
                      <span>삭제할까요?</span>
                      <Button size="sm" variant="danger" onClick={() => void deleteSession(s)}>
                        삭제
                      </Button>
                      <Button size="sm" variant="ghost" onClick={() => setConfirmDelete(null)}>
                        취소
                      </Button>
                    </div>
                  ) : (
                    <>
                      <Link to={`/chat/${s.id}`} className="session-link" aria-current={current ? "page" : undefined}>
                        <span className="session-title">
                          {running && <span className="session-live" aria-label="진행 중" />}
                          {s.title || "새 대화"}
                        </span>
                        <span className="session-meta">
                          {timeAgo(s.updated_at)} · 예산 {formatUsd(s.budget_usd)}
                        </span>
                      </Link>
                      <button
                        type="button"
                        className="icon-btn session-del"
                        aria-label={`'${s.title || "새 대화"}' 삭제`}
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
            <span className="muted small">내 지갑</span>
            <strong>{balance !== null ? `${formatAmount(balance, 4)} USDC` : "—"}</strong>
          </div>
          {frozen && (
            <p className="g-sidebar-frozen" role="status">
              <span aria-hidden="true">🧊</span> 지갑 동결 중 — 모든 결제 차단
            </p>
          )}
          {policy && (
            <ul className="policy-mini" aria-label="지출 정책 요약">
              <li>
                건당 한도 <strong>{formatUsd(policy.max_per_tx_usd)}</strong>
              </li>
              <li>
                승인 기준 <strong>{policy.require_approval_over_usd ? formatUsd(policy.require_approval_over_usd) : "없음"}</strong>
              </li>
              <li>
                일일 한도 <strong>{formatUsd(policy.daily_limit_usd)}</strong>
              </li>
            </ul>
          )}
          <Link to={guardLink({ from: sessionId })} className="ext-link small">
            정책·결제 내역 관리 →
          </Link>
        </div>
      </aside>
      {sidebarOpen && <div className="sidebar-scrim" onClick={() => setSidebarOpen(false)} aria-hidden="true" />}

      <section className="chat-main" aria-label="대화">
        <div className="chat-topbar">
          <button
            type="button"
            className="icon-btn sidebar-toggle"
            aria-label="대화 목록 열기"
            aria-expanded={sidebarOpen}
            onClick={() => setSidebarOpen((v) => !v)}
          >
            ☰
          </button>
          <div className="chat-heading">
            <h1>{activeSession?.title || "새 대화"}</h1>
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
                title="지출 가드 — 이 대화의 예산 · 승인 대기 · 가드 결정"
                aria-label={`지출 가드${pendingApprovals ? ` (승인 대기 ${pendingApprovals}건)` : ""}${frozen ? " — 지갑 동결됨" : ""}`}
              >
                <span aria-hidden="true">🛡</span> <span className="topbar-btn-label">가드</span>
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
                title="이 채팅이 보내는 OpenAI 호환 요청 (JSON · curl · Python)"
                aria-label="API 요청 보기"
              >
                {"{ }"} <span className="topbar-btn-label">API 요청 보기</span>
              </button>
              <button
                type="button"
                className={cx("topbar-btn", showInspector && inspectorTab === "log" && "active")}
                aria-pressed={showInspector && inspectorTab === "log"}
                onClick={() => toggleInspectorTab("log")}
                title="MCP · MandatePay · LLM 프로토콜 로그"
                aria-label={`프로토콜 인스펙터${state.entries.length ? ` (이벤트 ${state.entries.length}개)` : ""}`}
              >
                ⇄ <span className="topbar-btn-label">인스펙터</span>
                {state.entries.length > 0 && <span className="topbar-count">{state.entries.length}</span>}
              </button>
            </div>
          </div>
        </div>

        <div className="chat-scroll" ref={scrollRef} onScroll={onScroll}>
          <div className="chat-thread" ref={innerRef}>
            {threadLoading && (
              <div className="thread-loading">
                <Spinner label="대화를 불러오는 중…" />
              </div>
            )}
            {threadError && (
              <Alert tone="danger" title="대화를 불러오지 못했습니다">
                {threadError}
              </Alert>
            )}

            {showWelcome && (
              <div className="chat-welcome">
                <BrandMark size={48} />
                <h2>무엇을 도와드릴까요?</h2>
                <p>
                  이 에이전트(gemma4)는 OpenAI 호환 API 로 생각하고, 직접 못 하는 일(번역·이미지·검색·요약)은 Agent Market 의 유료 스킬을{" "}
                  <strong>MCP 로 호출 단위 구매</strong>합니다. 결제는 <strong>MandatePay</strong> 표준으로 진행되고, 이 에이전트에{" "}
                  <strong>내장된 지출 가드</strong>가 지갑 서명 직전에 한도·세션 예산·가맹점·만료를 검사합니다.
                </p>
                <p className="chat-welcome-guard">
                  <span aria-hidden="true">🔒</span> 에이전트는 가드 상태를 읽기만 하고, 정책 변경·결제 승인·지갑 동결은 사람만 할 수 있습니다 ·{" "}
                  <button type="button" className="link-btn" onClick={() => toggleInspectorTab("guard")}>
                    🛡 가드 열기
                  </button>
                </p>
                <ol className="flow-strip" aria-label="스킬 1회 구매 흐름">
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
                    현재 지갑 정책 · 건당 한도 {formatUsd(policy.max_per_tx_usd)} · 승인 기준{" "}
                    {policy.require_approval_over_usd ? formatUsd(policy.require_approval_over_usd) : "없음"} · 세션 예산은 새 대화마다 설정 ·{" "}
                    <Link to={guardLink({ tab: "policy", from: sessionId })}>정책 편집</Link> ·{" "}
                    <Link to="/standards/mandatepay">MandatePay 표준 보기</Link>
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
                    <span className="thinking-text">{sending ? "대화를 준비하는 중…" : indicator}</span>
                    <span className="thinking-dots" aria-hidden="true">
                      <i />
                      <i />
                      <i />
                    </span>
                    {active && <span className="thinking-time">{elapsed}초</span>}
                  </div>
                  {elapsed >= 8 && !liveSkill && (
                    <p className="thinking-hint">로컬 gemma4 는 한 단계에 5~30초 걸릴 수 있어요. 진행 상황은 인스펙터(⇄)에서 실시간으로 볼 수 있습니다.</p>
                  )}
                </div>
              </div>
            )}
          </div>
        </div>

        <div className="chat-bottom">
          {!showWelcome && (
            <div className="example-chips" role="group" aria-label="데모 프롬프트">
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
              <span aria-hidden="true">🧊</span> 킬 스위치 작동 중 — 모든 결제 서명이 <code>WALLET_FROZEN</code> 으로 차단됩니다.{" "}
              <button type="button" className="link-btn" onClick={() => toggleInspectorTab("guard")}>
                가드에서 해제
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
                ? "대화를 불러오는 중…"
                : running
                  ? "에이전트가 작업 중입니다…"
                  : "메시지를 입력하세요 (Enter 전송 · Shift+Enter 줄바꿈)"
            }
          />
          <p className="composer-note">
            {state.budget ? (
              <>
                남은 세션 예산 <Money value={state.budget.remaining_usd} /> · 스킬 결제는 MCP + MandatePay 로, 예산과 지갑 정책 안에서만 서명됩니다.
              </>
            ) : sessionId ? (
              "세션 예산을 불러오는 중…"
            ) : (
              "첫 메시지를 보내면 세션 예산 $1.00 의 새 대화가 만들어집니다. 예산을 정하려면 ‘새 대화 · 예산 설정’을 누르세요."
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

      <DecisionModal id={openDecision} onClose={() => setOpenDecision(null)} gatewayUrl={guardOverview?.gateway_url} />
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
          navigate(`/chat/${s.id}`);
          toast.success(`새 대화를 만들었습니다 · 예산 ${formatUsd(s.budget_usd)}`);
        }}
      />
    </div>
  );
}
