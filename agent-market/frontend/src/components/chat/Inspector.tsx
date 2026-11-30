// Protocol inspector: the OpenAI-compatible request, SSE chunks, MCP JSON-RPC messages, gemma4
// chat.completions steps and every MandatePay payment step of the conversation, grouped per run —
// plus the live view of the built-in spend guard ("가드" tab).
import { useEffect, useLayoutEffect, useMemo, useRef, useState, type ReactNode } from "react";
import { Link } from "react-router-dom";
import { formatClock, prettyJson, timeAgo } from "../../lib/format";
import type { ChatCompletionRequest } from "../../types";
import { Badge, CopyButton, cx, Segmented, Tabs } from "../ui";
import type { EntryKind, InspectorEntry, RunInfo } from "./thread";

export type InspectorTab = "log" | "api" | "guard";
type Filter = "all" | "mcp" | "llm" | "pay" | "result";

const FILTERS: { id: Filter; label: string; kinds: EntryKind[] | null }[] = [
  { id: "all", label: "전체", kinds: null },
  { id: "mcp", label: "MCP·HTTP", kinds: ["request", "stream", "mcp", "summary"] },
  { id: "llm", label: "LLM", kinds: ["llm"] },
  { id: "pay", label: "결제", kinds: ["skill", "payment", "approval"] },
  { id: "result", label: "결과·예산", kinds: ["result", "spend", "error"] },
];

const TAG: Record<EntryKind, string> = {
  request: "HTTP",
  stream: "SSE",
  status: "상태",
  mcp: "MCP",
  llm: "LLM",
  skill: "스킬",
  payment: "결제",
  approval: "승인",
  result: "결과",
  spend: "예산",
  summary: "SSE",
  error: "오류",
};

function EntryRow({ e, highlighted }: { e: InspectorEntry; highlighted: boolean }) {
  const [open, setOpen] = useState(false);
  const hasPayload = e.payload !== undefined && e.payload !== null;
  const json = useMemo(() => (open && hasPayload ? prettyJson(e.payload) : ""), [open, hasPayload, e.payload]);
  return (
    <li
      className={cx("insp-row", `kind-${e.kind}`, e.tone && `tone-${e.tone}`, highlighted && "is-hl", open && "is-open")}
      data-call={e.callId ?? undefined}
    >
      <button
        type="button"
        className="insp-row-head"
        onClick={() => hasPayload && setOpen((v) => !v)}
        aria-expanded={hasPayload ? open : undefined}
        disabled={!hasPayload}
        title={hasPayload ? (open ? "JSON 접기" : "JSON 펼치기") : undefined}
      >
        <span className={cx("insp-dir", e.direction && `dir-${e.direction}`)} aria-hidden="true">
          {e.direction === "out" ? "→" : e.direction === "in" ? "←" : "·"}
        </span>
        <span className={cx("insp-tag", `tag-${e.kind}`)}>{TAG[e.kind]}</span>
        <span className="insp-main">
          <span className="insp-title">{e.title}</span>
          {e.detail && <span className="insp-detail">{e.detail}</span>}
        </span>
        <span className="insp-side">
          {e.at && <time className="insp-time">{formatClock(e.at)}</time>}
          {hasPayload && (
            <span className="insp-caret" aria-hidden="true">
              {open ? "▾" : "▸"}
            </span>
          )}
        </span>
        {e.direction && <span className="sr-only">{e.direction === "out" ? "송신" : "수신"}</span>}
      </button>
      {open && (
        <div className="insp-payload">
          <pre className="json-block">{json}</pre>
          <div className="insp-payload-copy">
            <CopyButton text={json} label="JSON 복사" />
          </div>
        </div>
      )}
    </li>
  );
}

const RUN_STATUS: Record<string, { label: string; tone: "info" | "success" | "danger" }> = {
  running: { label: "진행 중", tone: "info" },
  done: { label: "완료", tone: "success" },
  error: { label: "오류", tone: "danger" },
};

const TRANSPORT: Record<string, string> = { sse: "SSE 스트림", poll: "폴링 재연결", history: "저장된 기록" };

function RunGroup({
  run,
  entries,
  focusCall,
  defaultOpen,
}: {
  run: RunInfo;
  entries: InspectorEntry[];
  focusCall: string | null;
  defaultOpen: boolean;
}) {
  const [open, setOpen] = useState(defaultOpen);
  const st = RUN_STATUS[run.status] ?? RUN_STATUS.done;
  const hasFocus = !!focusCall && entries.some((e) => e.callId === focusCall);
  useEffect(() => {
    if (hasFocus) setOpen(true);
  }, [hasFocus]);
  return (
    <section className={cx("insp-run", run.status === "running" && "is-running")}>
      <button type="button" className="insp-run-head" aria-expanded={open} onClick={() => setOpen((v) => !v)}>
        <span className="insp-caret" aria-hidden="true">
          {open ? "▾" : "▸"}
        </span>
        <span className="insp-run-prompt" title={run.prompt}>
          {run.prompt || "(이전 요청)"}
        </span>
        <Badge tone={st.tone} dot>
          {st.label}
        </Badge>
      </button>
      <p className="insp-run-meta">
        <span title={run.startedAt}>{timeAgo(run.startedAt)}</span>
        <span>{TRANSPORT[run.transport] ?? run.transport}</span>
        {run.runId && <code className="mono-sm">{run.runId}</code>}
        <span>{entries.length}개 이벤트</span>
      </p>
      {open && (
        <>
          {run.transport === "history" &&
            (entries.some((e) => e.kind === "mcp") ? (
              <p className="insp-note">저장된 기록입니다. MCP·LLM 메시지와 결과가 그대로 남고, 결제 단계는 카드의 스테퍼에서 볼 수 있습니다.</p>
            ) : (
              <p className="insp-note">이전 형식의 기록이라 결과·영수증·지출만 남아 있습니다.</p>
            ))}
          {entries.length > 0 ? (
            <ol className="insp-rows">
              {entries.map((e) => (
                <EntryRow key={e.key} e={e} highlighted={!!focusCall && e.callId === focusCall} />
              ))}
            </ol>
          ) : (
            <p className="insp-note">표시할 이벤트가 없습니다.</p>
          )}
        </>
      )}
    </section>
  );
}

// ------------------------------------------------------------------ API request view
type ApiFormat = "json" | "curl" | "python";

function shellSingleQuote(s: string): string {
  return `'${s.replace(/'/g, `'\\''`)}'`;
}

function indentBlock(s: string, pad: string): string {
  return s
    .split("\n")
    .map((l, i) => (i === 0 ? l : pad + l))
    .join("\n");
}

export function buildApiSnippets(req: ChatCompletionRequest, baseUrl: string): Record<ApiFormat, string> {
  const json = JSON.stringify(req, null, 2);
  const curl = [
    `curl -N ${baseUrl}/v1/chat/completions \\`,
    `  -H "Authorization: Bearer $AGENT_MARKET_TOKEN" \\`,
    `  -H "Content-Type: application/json" \\`,
    `  -d ${shellSingleQuote(JSON.stringify(req))}`,
  ].join("\n");
  const python = [
    "from openai import OpenAI",
    "",
    `client = OpenAI(base_url="${baseUrl}/v1", api_key="<발급한 토큰>")`,
    "stream = client.chat.completions.create(",
    `    model=${JSON.stringify(req.model)},`,
    `    messages=${indentBlock(JSON.stringify(req.messages, null, 4), "    ")},`,
    "    stream=True,",
    `    extra_body={"mandatepay": ${indentBlock(JSON.stringify(req.mandatepay ?? {}, null, 4), "    ")}},`,
    ")",
    "for chunk in stream:",
    '    ext = (chunk.model_extra or {}).get("mandatepay") or {}',
    '    if ext.get("event"):',
    '        print("[event]", ext["event"]["type"])',
    "    if chunk.choices and chunk.choices[0].delta.content:",
    '        print(chunk.choices[0].delta.content, end="", flush=True)',
    '    if ext.get("summary"):',
    '        print("\\n결제 합계 $" + ext["summary"]["totalUsd"])',
  ].join("\n");
  return { json, curl, python };
}

function ApiRequestView({ request, isPreview, baseUrl }: { request: ChatCompletionRequest; isPreview: boolean; baseUrl: string }) {
  const [fmt, setFmt] = useState<ApiFormat>("json");
  const snippets = useMemo(() => buildApiSnippets(request, baseUrl), [request, baseUrl]);
  const text = snippets[fmt];
  return (
    <div className="insp-api">
      <p className="insp-note">
        {isPreview ? "입력 중인 메시지로 만든 요청 미리보기입니다." : "마지막으로 보낸 메시지의 요청입니다."} 이 채팅은 아래와 같은 OpenAI 호환{" "}
        <code className="mono-sm">POST /v1/chat/completions</code> (stream) 요청을 보내고, 응답 SSE 의{" "}
        <code className="mono-sm">mandatepay.event</code> 로 결제 과정을 받습니다.
      </p>
      <Segmented<ApiFormat>
        label="요청 형식"
        value={fmt}
        onChange={setFmt}
        options={[
          { id: "json", label: "JSON" },
          { id: "curl", label: "curl" },
          { id: "python", label: "Python (openai)" },
        ]}
      />
      <div className="snippet">
        <pre className="json-block snippet-code">{text}</pre>
        <div className="snippet-copy">
          <CopyButton text={text} />
        </div>
      </div>
      <ul className="insp-api-notes">
        <li>
          <code className="mono-sm">choices[0].delta.content</code> — 답변 텍스트 (조각 단위 스트리밍)
        </li>
        <li>
          <code className="mono-sm">mandatepay.event</code> — MCP 메시지·LLM 단계·결제 단계·영수증 이벤트
        </li>
        <li>
          마지막 청크 <code className="mono-sm">mandatepay.summary</code> — receipts, totalUsd, calls, budget · 이어서{" "}
          <code className="mono-sm">data: [DONE]</code>
        </li>
        <li>
          토큰은 <Link to="/integrations">MCP·API 연동</Link> 에서 발급합니다 (<code className="mono-sm">$AGENT_MARKET_TOKEN</code>).
        </li>
      </ul>
    </div>
  );
}

// ------------------------------------------------------------------ panel
export function Inspector({
  runs,
  entries,
  tab,
  onTab,
  onClose,
  focusCall,
  onClearFocus,
  apiRequest,
  apiIsPreview,
  baseUrl,
  guardPanel,
  guardCount = 0,
}: {
  runs: RunInfo[];
  entries: InspectorEntry[];
  tab: InspectorTab;
  onTab: (t: InspectorTab) => void;
  onClose: () => void;
  focusCall: string | null;
  onClearFocus: () => void;
  apiRequest: ChatCompletionRequest;
  apiIsPreview: boolean;
  baseUrl: string;
  /** live spend-guard view rendered in the "가드" tab */
  guardPanel?: ReactNode;
  /** pending human approvals (tab badge) */
  guardCount?: number;
}) {
  const [filter, setFilter] = useState<Filter>("all");
  const scrollRef = useRef<HTMLDivElement>(null);
  const pinned = useRef(true);

  const visible = useMemo(() => {
    const kinds = FILTERS.find((f) => f.id === filter)?.kinds ?? null;
    return entries.filter((e) => (!kinds || kinds.includes(e.kind)) && (!focusCall || e.callId === focusCall));
  }, [entries, filter, focusCall]);

  const groups = useMemo(() => {
    const byRun = new Map<string, InspectorEntry[]>();
    for (const e of visible) {
      const list = byRun.get(e.runKey);
      if (list) list.push(e);
      else byRun.set(e.runKey, [e]);
    }
    return runs.filter((r) => byRun.has(r.key) || (!focusCall && filter === "all")).map((r) => ({ run: r, entries: byRun.get(r.key) ?? [] }));
  }, [visible, runs, focusCall, filter]);

  const onScroll = () => {
    const el = scrollRef.current;
    if (el) pinned.current = el.scrollHeight - el.scrollTop - el.clientHeight < 80;
  };
  useLayoutEffect(() => {
    const el = scrollRef.current;
    if (el && pinned.current && !focusCall) el.scrollTop = el.scrollHeight;
  }, [entries.length, tab, focusCall]);
  useEffect(() => {
    if (!focusCall || tab !== "log") return;
    const t = window.setTimeout(() => {
      const row = scrollRef.current?.querySelector<HTMLElement>(`[data-call="${CSS.escape(focusCall)}"]`);
      row?.scrollIntoView({ block: "start", behavior: "smooth" });
    }, 60);
    return () => window.clearTimeout(t);
  }, [focusCall, tab]);

  const lastKeys = new Set(runs.slice(-2).map((r) => r.key));

  return (
    <aside className="inspector" aria-label={tab === "guard" ? "지출 가드" : "프로토콜 인스펙터"}>
      <header className="insp-head">
        <div className="insp-head-text">
          <h2>{tab === "guard" ? "지출 가드" : "프로토콜 인스펙터"}</h2>
          <p>{tab === "guard" ? "이 에이전트에 내장 · 서명 직전 정책 검사 · 사람만 변경" : "OpenAI 호환 API · MCP · MandatePay · HSP"}</p>
        </div>
        <button type="button" className="icon-btn" aria-label="인스펙터 닫기" onClick={onClose}>
          ×
        </button>
      </header>
      <Tabs<InspectorTab>
        label="인스펙터 보기"
        value={tab}
        onChange={onTab}
        className="insp-tabs"
        tabs={[
          { id: "log", label: `프로토콜 로그 ${entries.length ? `(${entries.length})` : ""}` },
          { id: "api", label: "API 요청" },
          {
            id: "guard",
            label: (
              <>
                <span aria-hidden="true">🛡</span> 가드
                {guardCount > 0 && (
                  <span className="g-tab-count">
                    {guardCount}
                    <span className="sr-only">건 승인 대기</span>
                  </span>
                )}
              </>
            ),
          },
        ]}
      />
      {tab === "guard" ? (
        <div className="insp-scroll g-insp-scroll">{guardPanel}</div>
      ) : tab === "log" ? (
        <>
          <div className="insp-filters" role="group" aria-label="로그 필터">
            {FILTERS.map((f) => (
              <button
                key={f.id}
                type="button"
                className={filter === f.id ? "chip chip-sm active" : "chip chip-sm"}
                aria-pressed={filter === f.id}
                onClick={() => setFilter(f.id)}
              >
                {f.label}
              </button>
            ))}
            {focusCall && (
              <button type="button" className="chip chip-sm insp-focus-chip" onClick={onClearFocus} title="호출 필터 해제">
                호출 {focusCall.slice(-6)} 만 ×
              </button>
            )}
          </div>
          <div className="insp-scroll" ref={scrollRef} onScroll={onScroll}>
            {groups.length === 0 ? (
              <div className="insp-empty">
                <p className="insp-empty-title">아직 기록이 없습니다</p>
                <p>
                  메시지를 보내면 <strong>OpenAI 호환 요청</strong> → <strong>MCP tools/call</strong> → <strong>payment-required</strong> →{" "}
                  <strong>가드·서명·HSP 정산</strong> → <strong>재호출·영수증</strong> 순서가 실시간으로 쌓입니다.
                </p>
              </div>
            ) : (
              groups.map((g) => (
                <RunGroup
                  key={g.run.key}
                  run={g.run}
                  entries={g.entries}
                  focusCall={focusCall}
                  defaultOpen={lastKeys.has(g.run.key) || g.run.status === "running"}
                />
              ))
            )}
          </div>
          <p className="insp-legend">
            <span>→ 송신</span>
            <span>← 수신</span>
            <span>행을 누르면 원본 JSON</span>
          </p>
        </>
      ) : (
        <div className="insp-scroll">
          <ApiRequestView request={apiRequest} isPreview={apiIsPreview} baseUrl={baseUrl} />
        </div>
      )}
    </aside>
  );
}
