// Protocol inspector: the OpenAI-compatible request, SSE chunks, A2A JSON-RPC messages (agent cards, message/send
// with the x402 payment states), LLM chat.completions steps and every payment step of the conversation (each one
// tagged with the HSP Agentic Payment MCP call behind it), grouped per run — plus the live view of Delego's built-in
// spend guard ("Guard" tab). Older conversations may show MCP messages of the agents themselves.
import { useEffect, useLayoutEffect, useMemo, useRef, useState, type ReactNode } from "react";
import { Link } from "react-router-dom";
import { formatClock, prettyJson, timeAgo } from "../../lib/format";
import type { ChatCompletionRequest } from "../../types";
import { Badge, CopyButton, cx, Segmented, Tabs } from "../ui";
import type { EntryKind, InspectorEntry, RunInfo } from "./thread";

export type InspectorTab = "log" | "api" | "guard";
type Filter = "all" | "a2a" | "hsp" | "llm" | "pay" | "result";

const FILTERS: { id: Filter; label: string; kinds: EntryKind[] | null }[] = [
  { id: "all", label: "All", kinds: null },
  { id: "a2a", label: "A2A·HTTP", kinds: ["request", "stream", "a2a", "mcp", "summary"] },
  { id: "hsp", label: "HSP MCP", kinds: null },
  { id: "llm", label: "LLM", kinds: ["llm"] },
  { id: "pay", label: "Payments", kinds: ["skill", "payment", "approval"] },
  { id: "result", label: "Results & budget", kinds: ["result", "review", "tool", "spend", "error"] },
];

const TAG: Record<EntryKind, string> = {
  request: "HTTP",
  stream: "SSE",
  status: "Status",
  a2a: "A2A",
  mcp: "MCP",
  llm: "LLM",
  skill: "Delegate",
  tool: "Tool",
  payment: "Payment",
  approval: "Approval",
  result: "Result",
  review: "Review",
  spend: "Budget",
  summary: "SSE",
  error: "Error",
};

/** Tools of HSP's Agentic Payment MCP server (an `mcp` entry calling one of them is a payment-rail call). */
const HSP_TOOL_RE =
  /\b(create_order|get_order|check_order|get_chain_config|prepare_payment|finalize_payment|check_final|submit_payment|query_payment|track_payment|list_tools|tools\/list)\b/;

/** Which HSP MCP call each payment step stands for (the step ids are historical; see PaymentStepper). */
const PAYMENT_TAG: Record<string, { tag: string; title: string }> = {
  mandate: { tag: "HSP MCP", title: "create_order — the market opened the HSP order" },
  guard: { tag: "HSP MCP", title: "get_chain_config · get_order · prepare_payment — read by the Spend Guard before signing" },
  sign: { tag: "Wallet", title: "EIP-3009 authorization signed by the wallet key (no network call)" },
  hsp: { tag: "HSP MCP", title: "finalize_payment · submit_payment · query_payment — HSP submits and confirms on chain" },
  result: { tag: "Redeem", title: "The market checked the payment with HSP (query_payment) and ran the agent" },
};

/** An entry that touches the HSP payment rail. */
function isHspEntry(e: InspectorEntry): boolean {
  if (e.kind === "payment") return (PAYMENT_TAG[e.method ?? ""]?.tag ?? "") === "HSP MCP";
  if (e.kind === "mcp") return HSP_TOOL_RE.test(`${e.method ?? ""} ${e.title}`);
  return false;
}

function tagOf(e: InspectorEntry): { tag: string; title?: string } {
  if (e.kind === "payment" && e.method && PAYMENT_TAG[e.method]) return PAYMENT_TAG[e.method];
  if (e.kind === "mcp" && HSP_TOOL_RE.test(`${e.method ?? ""} ${e.title}`)) return { tag: "HSP MCP", title: "HSP Agentic Payment MCP" };
  return { tag: TAG[e.kind] };
}

function EntryRow({ e, highlighted }: { e: InspectorEntry; highlighted: boolean }) {
  const [open, setOpen] = useState(false);
  const hasPayload = e.payload !== undefined && e.payload !== null;
  const json = useMemo(() => (open && hasPayload ? prettyJson(e.payload) : ""), [open, hasPayload, e.payload]);
  const tag = tagOf(e);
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
        title={hasPayload ? (open ? "Collapse JSON" : "Expand JSON") : undefined}
      >
        <span className={cx("insp-dir", e.direction && `dir-${e.direction}`)} aria-hidden="true">
          {e.direction === "out" ? "→" : e.direction === "in" ? "←" : "·"}
        </span>
        <span className={cx("insp-tag", `tag-${e.kind}`, tag.tag === "HSP MCP" && "tag-hsp")} title={tag.title}>
          {tag.tag}
        </span>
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
        {e.direction && <span className="sr-only">{e.direction === "out" ? "Outgoing" : "Incoming"}</span>}
      </button>
      {open && (
        <div className="insp-payload">
          <pre className="json-block">{json}</pre>
          <div className="insp-payload-copy">
            <CopyButton text={json} label="Copy JSON" />
          </div>
        </div>
      )}
    </li>
  );
}

const RUN_STATUS: Record<string, { label: string; tone: "info" | "success" | "danger" }> = {
  running: { label: "In progress", tone: "info" },
  done: { label: "Done", tone: "success" },
  error: { label: "Error", tone: "danger" },
};

const TRANSPORT: Record<string, string> = { sse: "SSE stream", poll: "Re-attached by polling", history: "Saved history" };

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
          {run.prompt || "(earlier request)"}
        </span>
        <Badge tone={st.tone} dot>
          {st.label}
        </Badge>
      </button>
      <p className="insp-run-meta">
        <span title={run.startedAt}>{timeAgo(run.startedAt)}</span>
        <span>{TRANSPORT[run.transport] ?? run.transport}</span>
        {run.runId && <code className="mono-sm">{run.runId}</code>}
        <span>
          {entries.length} {entries.length === 1 ? "event" : "events"}
        </span>
      </p>
      {open && (
        <>
          {run.transport === "history" &&
            (entries.some((e) => e.kind === "a2a" || e.kind === "mcp") ? (
              <p className="insp-note">Saved history. A2A and LLM messages and results are kept as they were; the payment steps are shown in each card's stepper.</p>
            ) : (
              <p className="insp-note">Older-format history: only results, receipts and spend were kept.</p>
            ))}
          {entries.length > 0 ? (
            <ol className="insp-rows">
              {entries.map((e) => (
                <EntryRow key={e.key} e={e} highlighted={!!focusCall && e.callId === focusCall} />
              ))}
            </ol>
          ) : (
            <p className="insp-note">No events to show.</p>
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
    `client = OpenAI(base_url="${baseUrl}/v1", api_key="<your token>")`,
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
    '        print("\\nPayment total $" + ext["summary"]["totalUsd"])',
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
        {isPreview ? "Preview of the request built from the message you are typing." : "The request for the last message you sent."} This chat sends an
        OpenAI-compatible <code className="mono-sm">POST /v1/chat/completions</code> (stream) request like the one below and receives the
        payment process as <code className="mono-sm">mandatepay.event</code> in the SSE response.
      </p>
      <Segmented<ApiFormat>
        label="Request format"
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
          <code className="mono-sm">choices[0].delta.content</code> — answer text (streamed in chunks)
        </li>
        <li>
          <code className="mono-sm">mandatepay.event</code> — A2A messages, LLM steps, payment steps and receipt events
        </li>
        <li>
          Last chunk: <code className="mono-sm">mandatepay.summary</code> — receipts, totalUsd, calls, budget · then{" "}
          <code className="mono-sm">data: [DONE]</code>
        </li>
        <li>
          Issue the token in AgentPort <Link to="/integrations">Integrations</Link> (<code className="mono-sm">$AGENT_MARKET_TOKEN</code>). The same
          token can also <Link to="/delego/connect">call Delego over A2A</Link>.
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
  /** live spend-guard view rendered in the "Guard" tab */
  guardPanel?: ReactNode;
  /** pending human approvals (tab badge) */
  guardCount?: number;
}) {
  const [filter, setFilter] = useState<Filter>("all");
  const scrollRef = useRef<HTMLDivElement>(null);
  const pinned = useRef(true);

  const visible = useMemo(() => {
    const kinds = FILTERS.find((f) => f.id === filter)?.kinds ?? null;
    return entries.filter(
      (e) => (filter === "hsp" ? isHspEntry(e) : !kinds || kinds.includes(e.kind)) && (!focusCall || e.callId === focusCall),
    );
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
    <aside className="inspector" aria-label={tab === "guard" ? "Spend Guard" : "Protocol inspector"}>
      <header className="insp-head">
        <div className="insp-head-text">
          <h2>{tab === "guard" ? "Spend Guard" : "Protocol inspector"}</h2>
          <p>
            {tab === "guard"
              ? "Built into Delego · checks the policy right before signing · only people can change it"
              : "OpenAI-compatible API · A2A · x402 (MandatePay) · HSP Agentic Payment MCP"}
          </p>
        </div>
        <button type="button" className="icon-btn" aria-label="Close inspector" onClick={onClose}>
          ×
        </button>
      </header>
      <Tabs<InspectorTab>
        label="Inspector view"
        value={tab}
        onChange={onTab}
        className="insp-tabs"
        tabs={[
          { id: "log", label: `Protocol log ${entries.length ? `(${entries.length})` : ""}` },
          { id: "api", label: "API request" },
          {
            id: "guard",
            label: (
              <>
                <span aria-hidden="true">🛡</span> Guard
                {guardCount > 0 && (
                  <span className="g-tab-count">
                    {guardCount}
                    <span className="sr-only"> awaiting approval</span>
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
          <div className="insp-filters" role="group" aria-label="Log filter">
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
              <button type="button" className="chip chip-sm insp-focus-chip" onClick={onClearFocus} title="Clear call filter">
                Only call {focusCall.slice(-6)} ×
              </button>
            )}
          </div>
          <div className="insp-scroll" ref={scrollRef} onScroll={onScroll}>
            {groups.length === 0 ? (
              <div className="insp-empty">
                <p className="insp-empty-title">Nothing logged yet</p>
                <p>
                  Send a message to watch the <strong>OpenAI-compatible request</strong> → <strong>A2A Agent Card</strong> →{" "}
                  <strong>message/send</strong> → <strong>payment-required (HSP order)</strong> →{" "}
                  <strong>pre-signature checks · signature · HSP submit</strong> → <strong>payment-submitted · receipt</strong> → <strong>review</strong>{" "}
                  sequence build up in real time.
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
            <span>→ outgoing</span>
            <span>← incoming</span>
            <span>Click a row for the raw JSON</span>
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
