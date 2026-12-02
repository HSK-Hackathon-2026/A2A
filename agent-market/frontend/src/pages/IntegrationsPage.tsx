// Integrations (A2A · MCP · API): the MandatePay standard, A2A, MCP connection (Streamable HTTP / stdio), the
// OpenAI-compatible API with its priced models, and the three payment modes. Tokens and installed agents need a login.
import { useEffect, useMemo, useState, type ReactNode } from "react";
import { Link, useLocation } from "react-router-dom";
import { api, errorMessage } from "../api";
import { AgentIcon } from "../components/AgentCard";
import { guardLink } from "../components/guard/links";
import { Money } from "../components/Money";
import { Alert, Badge, Button, Card, CopyButton, EmptyState, Field, LinkButton, PageLoader, Tabs } from "../components/ui";
import { useAuth } from "../lib/auth";
import { DELEGO } from "../lib/service";
import { useSystem } from "../lib/system";
import { formatDateTime, skillToolName, timeAgo } from "../lib/format";
import { useAsync, useDocumentTitle } from "../lib/hooks";
import { toMicro } from "../lib/pricing";
import { useToast } from "../lib/toast";
import type { ApiToken, InstalledAgent, McpConfig, OpenAIModel, TokenScope } from "../types";

const TOKEN_PLACEHOLDER = "<your token>";
// Token placeholder inside the backend's snippets (GET /api/v1/mcp/config). Matches any `<…token…>` wording, plus the
// old Korean placeholder, so the issued token is filled in whichever form the backend sends.
const TOKEN_PLACEHOLDER_RE = /<[\w -]*token[\w -]*>|<\uBC1C\uAE09\uD55C \uD1A0\uD070>/gi;

const MCP_TOOLS: { name: string; paid?: boolean; delegated?: boolean; desc: string }[] = [
  { name: "skill_<id>", paid: true, desc: "One paid tool per agent — MandatePay price list in _meta (e.g. skill_image_gen)" },
  { name: "market_call", paid: true, desc: "Buy and call any agent once by agent_id (capped by max_price_usd)" },
  { name: "market_search", desc: "Search agents — tool name, summary, price list (incl. fee)" },
  { name: "market_agent_info", desc: "Agent details — description, input schema, sample input, price list" },
  { name: "market_quote", desc: "Exact quote for an input (no payment)" },
  { name: "payment_status", desc: "Result of a payment that is awaiting approval or in progress (call_id / payment_id)" },
  { name: "wallet_status", delegated: true, desc: "Wallet balance, 24-hour spend, guard policy" },
  { name: "spending_report", delegated: true, desc: "Recent paid calls with tx hashes, and guard blocks" },
  { name: "pending_approvals", delegated: true, desc: "Payments awaiting human approval" },
  { name: "market_install", delegated: true, desc: "Install an agent into your tool list (for delegated hosts), with a per-call cap" },
];

const FLOW: { title: string; text: ReactNode }[] = [
  { title: "tools/call", text: "The client calls a paid tool, naming its paying wallet if it pays itself" },
  { title: "payment-required", text: "x402 v2 PaymentRequired carrying the HSP order the market opened for this call (flow id, pay-to, amount, expiry)" },
  { title: "Pre-signature checks", text: "The payer reads the order at HSP and checks it field by field, then the spend policy: limits, merchant, payee, seller tier" },
  { title: "EIP-3009 signature", text: "If everything passes, the wallet signs a transfer authorization for exactly this order" },
  { title: "HSP settlement", text: "HSP submits the payment and it settles on chain (USDC on the payment testnet)" },
  { title: "Retry · Receipt", text: "Retry with the hsp-payment proof in _meta → the market asks HSP, runs the agent once → result + receipt" },
];

const MODES: { id: string; who: string; signal: ReactNode; payer: string; guard: string }[] = [
  {
    id: "native",
    who: "Clients that advertise the MandatePay extension at initialize (e.g. this market's gemma4 agent)",
    signal: (
      <>
        A claimed <code className="mono-sm">org.hsp2026/mandatepay/payment-required</code> result → the client pays itself, then retries with{" "}
        <code className="mono-sm">_meta["org.hsp2026/mandatepay/payment"]</code>
      </>
    ),
    payer: "The client's own wallet (a guard-held wallet or its own key), named in _meta[\"org.hsp2026/mandatepay/payer\"]",
    guard: "Client-side Spend Guard / owner policy file + pre-signature checks",
  },
  {
    id: "x402",
    who: "x402 v2 MCP clients without the extension",
    signal: (
      <>
        An <code className="mono-sm">isError</code> result whose structuredContent is a PaymentRequired → retry with{" "}
        <code className="mono-sm">_meta["x402/payment"]</code>; the response carries <code className="mono-sm">_meta["x402/payment-response"]</code>
      </>
    ),
    payer: "The client (paying wallet in _meta or the X-Payer header)",
    guard: "Up to the client",
  },
  {
    id: "delegated",
    who: "Hosts without the extension, authenticated with a Bearer token (Claude Desktop / Claude Code)",
    signal: "The result comes back directly with no payment signal — the server pays on the user's behalf and attaches the receipt (_meta)",
    payer: "The server, from the account's custodial wallet",
    guard: "Server-side Spend Guard (URL elicitation · payment_status when approval is needed)",
  },
];

function withToken(s: string, token: string | null): string {
  return token ? s.replace(TOKEN_PLACEHOLDER_RE, () => token) : s;
}

function CodeSnippet({ text, hint }: { text: string; hint?: ReactNode }) {
  return (
    <div className="snippet-wrap">
      {hint && <p className="small muted snippet-hint">{hint}</p>}
      <div className="snippet">
        <pre className="json-block snippet-code">{text}</pre>
        <div className="snippet-copy">
          <CopyButton text={text} />
        </div>
      </div>
    </div>
  );
}

function CopyField({ label, value, hint }: { label: string; value: string; hint?: ReactNode }) {
  return (
    <div className="copy-field">
      <span className="copy-field-label">{label}</span>
      <div className="copy-field-row">
        <code className="copy-field-value">{value}</code>
        <CopyButton text={value} />
      </div>
      {hint && <p className="small muted">{hint}</p>}
    </div>
  );
}

function TokenHint({ token }: { token: string | null }) {
  if (token) return <p className="small success-text">Your issued token is filled into the commands and config below.</p>;
  return (
    <p className="small warning-text">
      ⚠️ No token yet. Issue one and it replaces <code className="mono-sm">{TOKEN_PLACEHOLDER}</code> automatically.
    </p>
  );
}

type McpTab = "http" | "desktop" | "stdio";

function McpSnippets({ cfg, token }: { cfg: McpConfig; token: string | null }) {
  const [tab, setTab] = useState<McpTab>("http");
  const desktop = useMemo(() => withToken(JSON.stringify(cfg.claude_desktop, null, 2), token), [cfg, token]);
  return (
    <div className="snippets">
      <Tabs<McpTab>
        label="MCP client"
        value={tab}
        onChange={setTab}
        tabs={[
          { id: "http", label: "Claude Code (HTTP)" },
          { id: "desktop", label: "Claude Desktop (stdio)" },
          { id: "stdio", label: "Claude Code (stdio)" },
        ]}
      />
      {tab === "http" && (
        <CodeSnippet
          text={withToken(cfg.claude_code, token)}
          hint={<>Run this once in a terminal and Claude Code connects over Streamable HTTP. With a Bearer token, calls are paid from your wallet in delegated mode.</>}
        />
      )}
      {tab === "desktop" && (
        <CodeSnippet
          text={desktop}
          hint={
            <>
              Add this to <code className="mono-sm">mcpServers</code> in <code className="mono-sm">claude_desktop_config.json</code> and restart Claude
              Desktop. A stdio proxy relays to <code className="mono-sm">{cfg.mcp_url}</code>.
            </>
          }
        />
      )}
      {tab === "stdio" && <CodeSnippet text={withToken(cfg.claude_code_stdio, token)} hint="Registers the stdio proxy with Claude Code (when HTTP isn't an option)." />}
      <TokenHint token={token} />
    </div>
  );
}

type ApiTab = "python" | "stream" | "skill";

function agentCurl(baseUrl: string, token: string | null): string {
  const body = {
    model: "agent-market/auto",
    stream: true,
    messages: [{ role: "user", content: "Translate 'Hello' into Korean" }],
    mandatepay: { budget_usd: "0.50", approval_wait_sec: 60 },
  };
  return [
    `curl -N ${baseUrl}/chat/completions \\`,
    `  -H "Authorization: Bearer ${token ?? TOKEN_PLACEHOLDER}" \\`,
    `  -H "Content-Type: application/json" \\`,
    `  -d '${JSON.stringify(body).replace(/'/g, `'\\''`)}'`,
  ].join("\n");
}

function ApiSnippets({ cfg, token }: { cfg: McpConfig; token: string | null }) {
  const [tab, setTab] = useState<ApiTab>("python");
  return (
    <div className="snippets">
      <Tabs<ApiTab>
        label="API examples"
        value={tab}
        onChange={setTab}
        tabs={[
          { id: "python", label: "Python (openai SDK)" },
          { id: "stream", label: "curl · Delego stream" },
          { id: "skill", label: "curl · agent model 402" },
        ]}
      />
      {tab === "python" && (
        <CodeSnippet
          text={withToken(cfg.openai_python, token)}
          hint={
            <>
              Use the official OpenAI SDK as is. <code className="mono-sm">extra_body.mandatepay.budget_usd</code> is the spend budget for this request,
              and the response's <code className="mono-sm">mandatepay</code> field carries the receipts and the total.
            </>
          }
        />
      )}
      {tab === "stream" && (
        <CodeSnippet
          text={agentCurl(cfg.openai_base_url, token)}
          hint={
            <>
              Over SSE, <code className="mono-sm">choices[0].delta.content</code> (the answer) and <code className="mono-sm">mandatepay.event</code> (MCP
              and payment events) stream in, and the last chunk's <code className="mono-sm">mandatepay.summary</code> carries the receipts. Delego's chat
              works this way.
            </>
          }
        />
      )}
      {tab === "skill" && (
        <CodeSnippet
          text={cfg.openai_curl_skill}
          hint={
            <>
              Paid calls need an account (a Bearer token). Name your own paying wallet with <code className="mono-sm">X-Payer</code> and you get HTTP 402
              with a <code className="mono-sm">PAYMENT-REQUIRED</code> header carrying the HSP order. Pay it, then retry with{" "}
              <code className="mono-sm">PAYMENT-SIGNATURE</code> or <code className="mono-sm">X-HSP-Payment</code> to get the result and{" "}
              <code className="mono-sm">PAYMENT-RESPONSE</code>. Without <code className="mono-sm">X-Payer</code> the account's wallet pays.
            </>
          }
        />
      )}
      <TokenHint token={token} />
    </div>
  );
}

function priceRange(m: OpenAIModel): ReactNode {
  const p = m.mandatepay?.pricing;
  if (!p?.fromUsd) return <span className="muted">—</span>;
  return p.fromUsd === p.toUsd || !p.toUsd ? (
    <Money value={p.fromUsd} strong />
  ) : (
    <>
      <Money value={p.fromUsd} strong /> <span className="muted">~</span> <Money value={p.toUsd} strong />
    </>
  );
}

function ModelsTable() {
  const models = useAsync(() => api.openaiModels(), []);
  if (models.loading && !models.data) return <PageLoader label="Loading models…" />;
  if (models.error || !models.data) return <Alert tone="danger">{models.error ?? "Couldn't load models"}</Alert>;
  const rows = models.data.data;
  return (
    <div className="table-wrap">
      <table className="table models-table">
        <thead>
          <tr>
            <th scope="col">model</th>
            <th scope="col">Kind</th>
            <th scope="col">Name</th>
            <th scope="col">Price (incl. fee)</th>
            <th scope="col">Price list</th>
            <th scope="col">MCP tool</th>
          </tr>
        </thead>
        <tbody>
          {rows.map((m) => {
            const x = m.mandatepay;
            const agent = x?.kind === "agent";
            return (
              <tr key={m.id} className={agent ? "row-highlight" : undefined}>
                <th scope="row">
                  <code className="mono-sm">{m.id}</code>
                </th>
                <td>{agent ? <Badge tone="accent">Orchestrator</Badge> : <Badge>Agent</Badge>}</td>
                <td className="cell-wide">
                  {agent ? (
                    <>
                      <strong>Delego · gemma4 agent</strong>
                      <div className="small muted">
                        {x?.llm} · {x?.llmApi} · options {x?.options?.join(", ")}
                      </div>
                    </>
                  ) : (
                    <>
                      {x?.agentId ? <Link to={`/agents/${encodeURIComponent(x.agentId)}`}>{x?.name}</Link> : x?.name}
                      {x?.summary && <div className="small muted">{x.summary}</div>}
                    </>
                  )}
                </td>
                <td>{agent ? <span className="small muted">Billed per agent within the budget</span> : priceRange(m)}</td>
                <td className="cell-wide">
                  {agent ? (
                    <span className="small muted">{x?.payment}</span>
                  ) : (
                    <ul className="price-list-mini">
                      {(x?.pricing?.priceList ?? []).map((r, i) => (
                        <li key={`${r.label}-${i}`}>
                          <span>{r.label}</span> <Money value={r.total} />
                        </li>
                      ))}
                    </ul>
                  )}
                </td>
                <td>{x?.mcpTool ? <code className="mono-sm">{x.mcpTool}</code> : <span className="muted">—</span>}</td>
              </tr>
            );
          })}
        </tbody>
      </table>
    </div>
  );
}

const TTL_OPTIONS = [7, 30, 90, 365];
const SCOPE_LABEL: Record<string, string> = { read: "Read", pay: "Pay" };
const STATUS_TONE = { active: "success", expired: "neutral", revoked: "danger" } as const;
const STATUS_LABEL = { active: "Active", expired: "Expired", revoked: "Revoked" } as const;

function TokenRow({ t, onRevoked }: { t: ApiToken; onRevoked: () => void }) {
  const toast = useToast();
  const [confirming, setConfirming] = useState(false);
  const [busy, setBusy] = useState(false);
  const revoke = async () => {
    setBusy(true);
    try {
      await api.revokeToken(t.id);
      toast.success(`Token ${t.prefix}… revoked — connections using it stop working immediately`);
      onRevoked();
    } catch (e) {
      toast.error(errorMessage(e));
    } finally {
      setBusy(false);
      setConfirming(false);
    }
  };
  const action =
    t.status !== "active" ? null : confirming ? (
      <span className="inline-confirm" role="group" aria-label="Confirm token revocation">
        <Button size="sm" variant="danger" loading={busy} onClick={() => void revoke()}>
          Revoke
        </Button>
        <Button size="sm" variant="ghost" disabled={busy} onClick={() => setConfirming(false)}>
          Cancel
        </Button>
      </span>
    ) : (
      <Button size="sm" variant="ghost" onClick={() => setConfirming(true)} aria-label={`Revoke token ${t.label ?? t.prefix}`}>
        Revoke
      </Button>
    );
  return (
    <li className={t.status === "active" ? "token-item" : "token-item row-muted"}>
      <div className="token-main">
        <div className="token-head">
          <span className="token-name">{t.label ?? "—"}</span>
          {(t.scopes ?? []).map((s) => (
            <Badge key={s} tone={s === "pay" ? "warning" : "neutral"}>
              {SCOPE_LABEL[s] ?? s}
            </Badge>
          ))}
          <Badge tone={STATUS_TONE[t.status] ?? "neutral"} dot>
            {STATUS_LABEL[t.status] ?? t.status}
          </Badge>
        </div>
        <div className="token-meta">
          <code className="mono-sm">{t.prefix}…</code>
          <span title={t.expires_at ? formatDateTime(t.expires_at) : undefined}>
            Expires {t.expires_at ? formatDateTime(t.expires_at) : "—"}
          </span>
          <span>{t.last_used_at ? `Last used ${timeAgo(t.last_used_at)}` : "Never used"}</span>
          {t.revoked_at && <span>Revoked {timeAgo(t.revoked_at)}</span>}
        </div>
      </div>
      {action && <div className="token-action">{action}</div>}
    </li>
  );
}

function TokenSection({ token, onIssued }: { token: string | null; onIssued: (t: string) => void }) {
  const toast = useToast();
  const tokens = useAsync(() => api.tokens(), []);
  const [label, setLabel] = useState("Claude MCP");
  const [canPay, setCanPay] = useState(true);
  const [ttl, setTtl] = useState(30);
  const [busy, setBusy] = useState(false);
  const issue = async () => {
    setBusy(true);
    try {
      const scopes: TokenScope[] = canPay ? ["read", "pay"] : ["read"];
      const r = await api.createToken(label.trim() || "MCP", scopes, ttl);
      onIssued(r.token);
      toast.success(`API token issued (${canPay ? "read + pay" : "read-only"}, ${ttl} days) — copy it now`);
      await tokens.reload();
    } catch (e) {
      toast.error(errorMessage(e));
    } finally {
      setBusy(false);
    }
  };
  return (
    <div className="stack">
      <p className="small muted">
        An API token is the key you hand to an agent. It can read and pay, nothing more, and it expires on a set date.{" "}
        <strong>A token can't change the spend policy, approve payments, freeze the wallet or issue tokens</strong> — only a signed-in person can,
        in the app.
      </p>
      <div className="token-form token-form-wrap">
        <Field label="Token name" htmlFor="tok-label">
          <input id="tok-label" value={label} onChange={(e) => setLabel(e.target.value)} maxLength={40} />
        </Field>
        <Field label="Expires in" htmlFor="tok-ttl">
          <select id="tok-ttl" value={ttl} onChange={(e) => setTtl(Number(e.target.value))}>
            {TTL_OPTIONS.map((d) => (
              <option key={d} value={d}>
                {d} days{d === 30 ? " (default)" : ""}
              </option>
            ))}
          </select>
        </Field>
        <Button onClick={issue} loading={busy} icon="🔑">
          Issue token
        </Button>
      </div>
      <label className="checkbox">
        <input type="checkbox" checked={canPay} onChange={(e) => setCanPay(e.target.checked)} />
        Include pay permission — turn it off for a read-only token that can only view the wallet and spending (no delegated MCP payments or OpenAI API
        payments)
      </label>
      {token && (
        <div className="token-reveal" role="status">
          <p className="token-warn">This token is shown only once. Copy it somewhere safe.</p>
          <div className="token-value">
            <code>{token}</code>
            <CopyButton text={token} label="Copy token" variant="primary" />
          </div>
        </div>
      )}
      {tokens.error && <Alert tone="danger">{tokens.error}</Alert>}
      {tokens.data && tokens.data.length > 0 && (
        <ul className="token-list" aria-label="Issued API tokens">
          {tokens.data.map((t) => (
            <TokenRow key={t.id ?? t.prefix + t.created_at} t={t} onRevoked={() => void tokens.reload()} />
          ))}
        </ul>
      )}
    </div>
  );
}

function InstalledRow({ agent, onChanged }: { agent: InstalledAgent; onChanged: () => void }) {
  const toast = useToast();
  const [cap, setCap] = useState(agent.max_price_usd ?? "");
  const [busy, setBusy] = useState(false);
  const invalid = cap.trim() !== "" && toMicro(cap) === null;
  const save = async () => {
    setBusy(true);
    try {
      await api.install(agent.id, cap.trim() || null);
      toast.success("Per-call cap saved");
      onChanged();
    } catch (e) {
      toast.error(errorMessage(e));
    } finally {
      setBusy(false);
    }
  };
  const remove = async () => {
    setBusy(true);
    try {
      await api.uninstall(agent.id);
      toast.info(`${agent.name} uninstalled`);
      onChanged();
    } catch (e) {
      toast.error(errorMessage(e));
      setBusy(false);
    }
  };
  return (
    <li className="install-row">
      <AgentIcon icon={agent.icon} size="sm" />
      <div className="install-info">
        <Link to={`/agents/${encodeURIComponent(agent.id)}`} className="install-name">
          {agent.name}
        </Link>
        <span className="small muted">
          <code className="mono-sm">{skillToolName(agent.id)}</code> · {agent.price_summary} · installed {timeAgo(agent.installed_at)}
        </span>
      </div>
      <div className="install-cap">
        <label className="sr-only" htmlFor={`cap-${agent.id}`}>
          {agent.name} per-call cap
        </label>
        <div className="input-affix input-sm">
          <span aria-hidden="true">$</span>
          <input
            id={`cap-${agent.id}`}
            inputMode="decimal"
            value={cap}
            onChange={(e) => setCap(e.target.value)}
            placeholder="No cap"
            aria-invalid={invalid}
          />
        </div>
        <Button size="sm" variant="secondary" onClick={save} disabled={busy || invalid || cap === (agent.max_price_usd ?? "")}>
          Save
        </Button>
        <Button size="sm" variant="ghost" onClick={remove} disabled={busy} aria-label={`Uninstall ${agent.name}`}>
          Remove
        </Button>
      </div>
    </li>
  );
}

function SectionHead({ num, title, sub, id }: { num: string; title: string; sub: ReactNode; id: string }) {
  return (
    <header className="int-section-head" id={id}>
      <span className="int-section-num" aria-hidden="true">
        {num}
      </span>
      <div>
        <h2 id={`${id}-title`}>{title}</h2>
        <p className="section-sub">{sub}</p>
      </div>
    </header>
  );
}

const A2A_STEPS: { title: string; text: string }[] = [
  { title: "message/send", text: "Send the input as a DataPart (no payment details)" },
  { title: "input-required", text: "x402.payment.status = payment-required · x402.payment.required = the HSP order for this task" },
  { title: "Payment", text: "Pre-signature checks · spend policy → EIP-3009 signature → HSP settles on chain (guard wallet or your own key)" },
  { title: "payment-submitted", text: "Send x402.payment.payload (hsp-payment: payment id, flow id, tx hash) with the same taskId" },
  { title: "completed", text: "The market asks HSP, runs the agent once · result artifact · payment-completed · x402.payment.receipts" },
];

function A2aSection() {
  const { publicUrl } = useSystem();
  const example = [
    `# 1) Delegate — you get a payment request (input-required + payment-required)`,
    `curl -s ${publicUrl}/a2a/agents/translator-lite -H 'Content-Type: application/json' \\`,
    `  -H 'X-A2A-Extensions: https://github.com/google-agentic-commerce/a2a-x402/blob/main/spec/v0.1' -d '{`,
    `  "jsonrpc": "2.0", "id": 1, "method": "message/send",`,
    `  "params": {"message": {"kind": "message", "role": "user", "messageId": "m-1",`,
    `    "parts": [{"kind": "data", "data": {"text": "Hello", "target_lang": "ko"}}]}}}'`,
    ``,
    `#    Add "metadata": {"org.hsp2026/mandatepay/payer": "0x…"} to pay from your own wallet`,
    `# 2) Pay the HSP order (e.g. scripts/hsp-mcp-pay.py --flow <flow id> … --key-file <key>), then send the proof`,
    `#    to the same task; it completes with the result and a receipt`,
    `#    {"message": {"taskId": "<task id>", "parts": [...],`,
    `#      "metadata": {"x402.payment.status": "payment-submitted", "x402.payment.payload": {...}}}}`,
  ].join("\n");
  return (
    <section className="int-section" aria-labelledby="a2a-title">
      <SectionHead
        num="2"
        id="a2a"
        title="A2A connection — agent-to-agent delegation"
        sub="Every agent on AgentPort is an A2A agent. Find it by its Agent Card and delegate with JSON-RPC message/send; the task asks for payment of an HSP order through the A2A x402 extension and ends with the result and a receipt."
      />
      <div className="integrations-grid">
        <div className="stack-lg">
          <Card title="Registry · Agent Card" subtitle="A2A 0.3 · JSON-RPC 2.0 · message/send · tasks/get · tasks/cancel">
            <div className="stack">
              <CopyField label="A2A registry (list of Agent Cards)" value={`${publicUrl}/a2a/agents`} />
              <CopyField label="AgentPort gateway card" value={`${publicUrl}/.well-known/agent-card.json`} hint="There's also a gateway endpoint (/a2a) that picks the agent from agentport.skillId in the metadata." />
              <CopyField label="Per-agent endpoint" value={`${publicUrl}/a2a/agents/<agent id>`} hint="Card: …/<agent id>/.well-known/agent-card.json" />
            </div>
          </Card>
          <Card title="Extensions (capabilities.extensions)">
            <ul className="mp-key-list">
              <li>
                <code className="mono-sm">a2a-x402 v0.1</code> payments — required · scheme <code className="mono-sm">hsp-mandate</code> (MandatePay x402 v2
                object describing the HSP order)
              </li>
              <li>
                <code className="mono-sm">urn:agentport:pricing:v1</code> price list, input schema, merchant
              </li>
            </ul>
          </Card>
        </div>
        <div className="stack-lg">
          <Card title="One delegation, step by step" subtitle="Payment status travels in the metadata of Task status messages">
            <ol className="a2a-steps" aria-label="A2A x402 flow">
              {A2A_STEPS.map((f, i) => (
                <li key={f.title}>
                  <span className="a2a-step-num">{i + 1}</span>
                  <span className="a2a-step-text">
                    <code className="mono-sm">{f.title}</code>
                    <span>{f.text}</span>
                  </span>
                </li>
              ))}
            </ol>
            <div className="row-actions">
              <LinkButton to={DELEGO.home} icon="🤝">
                Delego — the AI agent that delegates over A2A
              </LinkButton>
              <LinkButton to={DELEGO.connect} variant="secondary">
                Call Delego over A2A
              </LinkButton>
            </div>
          </Card>
        </div>
      </div>
      <Card title="Example request (curl)" className="a2a-example">
        <CodeSnippet text={example} />
      </Card>
    </section>
  );
}

export default function IntegrationsPage() {
  useDocumentTitle("Integrations · A2A · MCP · API");
  const { user, loading } = useAuth();
  const { payment } = useSystem();
  const [token, setToken] = useState<string | null>(null);
  const cfg = useAsync(() => api.mcpConfig(), []);
  const installs = useAsync(() => api.installs(), [user?.id], !!user);
  const c = cfg.data;
  const location = useLocation();

  // /integrations#mcp etc. — scroll once the sections exist
  useEffect(() => {
    if (!c || !location.hash) return;
    const t = window.setTimeout(() => document.getElementById(decodeURIComponent(location.hash.slice(1)))?.scrollIntoView({ block: "start" }), 30);
    return () => window.clearTimeout(t);
  }, [c, location.hash]);

  return (
    <div className="container page integrations-page">
      <header className="page-head">
        <div>
          <h1>Integrations · A2A · MCP · API</h1>
          <p className="page-sub">
            Every AgentPort agent is open the same way as an <strong>A2A</strong> agent, an <strong>MCP</strong> tool and an{" "}
            <strong>OpenAI-compatible API</strong> model. Whichever you use, paid calls go through the <strong>MandatePay</strong> payment extension: each call
            is one HSP order, paid after the pre-signature checks and settled in {payment.coin ?? "USDC"} on {payment.name}.
          </p>
        </div>
        <nav className="int-jump" aria-label="Jump to section">
          <a href="#mandatepay">Standard</a>
          <a href="#a2a">A2A</a>
          <a href="#mcp">MCP</a>
          <a href="#openai">OpenAI API</a>
          <a href="#modes">Payment modes</a>
        </nav>
      </header>

      {cfg.loading && !c ? (
        <PageLoader label="Loading integration details…" />
      ) : cfg.error || !c ? (
        <Alert tone="danger" title="Couldn't load integration details">
          {cfg.error}
        </Alert>
      ) : (
        <>
          {/* 1. MandatePay ----------------------------------------------------- */}
          <section className="int-section" aria-labelledby="mandatepay-title">
            <SectionHead
              num="1"
              id="mandatepay"
              title="MandatePay payment standard"
              sub="A per-call payment extension shared by A2A, MCP (protocol) and the OpenAI-compatible API — x402 v2-compatible objects describing an HSP order"
            />
            <Card className="mp-card">
              <div className="mp-intro">
                <div className="mp-id">
                  <code className="mp-identifier">
                    {c.extension.identifier}
                  </code>
                  <Badge tone="accent">v{c.extension.version}</Badge>
                  <Badge tone="info">A2A x402 binding</Badge>
                  <Badge tone="info">MCP extension (SEP-2133)</Badge>
                  <Badge>OpenAI binding</Badge>
                </div>
                <p>
                  Call a paid tool without payment details and the server opens an <strong>HSP order</strong> through HSP's Agentic Payment MCP and answers
                  with <strong>payment-required</strong> (an x402 v2 PaymentRequired describing that order). The payer reads the order at HSP, runs the{" "}
                  <strong>pre-signature checks</strong> and the <strong>Spend Guard</strong> policy, and signs an EIP-3009 authorization only if all of them
                  pass; HSP settles it on {payment.name}. The client then sends the same call again with the payment id in{" "}
                  <code className="mono-sm">_meta</code>: the market asks HSP whether exactly that order was paid, runs the agent once and returns the result
                  with a receipt linked to the block explorer.
                </p>
              </div>
              <ol className="mp-flow" aria-label="MandatePay call flow">
                {FLOW.map((f, i) => (
                  <li key={f.title}>
                    <span className="mp-flow-num">{i + 1}</span>
                    <strong>{f.title}</strong>
                    <span>{f.text}</span>
                  </li>
                ))}
              </ol>
              <div className="mp-keys">
                <div>
                  <p className="subhead">MCP _meta keys</p>
                  <ul className="mp-key-list">
                    <li>
                      <code className="mono-sm">…/pricing</code> tool price list
                    </li>
                    <li>
                      <code className="mono-sm">…/payer</code> paying wallet (your own key)
                    </li>
                    <li>
                      <code className="mono-sm">…/payment</code> payment proof (retry)
                    </li>
                    <li>
                      <code className="mono-sm">…/receipt</code> payment receipt (explorer link)
                    </li>
                    <li>
                      <code className="mono-sm">…/decision</code> guard decision (block reason)
                    </li>
                  </ul>
                </div>
                <div>
                  <p className="subhead">HTTP / OpenAI headers</p>
                  <ul className="mp-key-list">
                    <li>
                      <code className="mono-sm">PAYMENT-REQUIRED</code> 402 response
                    </li>
                    <li>
                      <code className="mono-sm">PAYMENT-SIGNATURE</code> payment payload
                    </li>
                    <li>
                      <code className="mono-sm">X-HSP-Payment</code> payment ID shorthand (retry)
                    </li>
                    <li>
                      <code className="mono-sm">X-Payer</code> paying wallet (your own key)
                    </li>
                    <li>
                      <code className="mono-sm">PAYMENT-RESPONSE</code> settlement result
                    </li>
                  </ul>
                </div>
              </div>
              <div className="row-actions">
                <LinkButton to="/standards/mandatepay" icon="📄">
                  Read the standard
                </LinkButton>
                <LinkButton to={DELEGO.home} variant="secondary">
                  Try delegating to Delego
                </LinkButton>
              </div>
            </Card>
          </section>

          {/* 2. A2A ------------------------------------------------------------- */}
          <A2aSection />

          {/* 3. MCP ------------------------------------------------------------- */}
          <section className="int-section" aria-labelledby="mcp-title">
            <SectionHead
              num="3"
              id="mcp"
              title="MCP connection"
              sub="Connect an MCP host such as Claude Desktop or Claude Code and each agent shows up as a skill_<id> tool, paid per call with MandatePay."
            />
            <div className="integrations-grid">
              <div className="stack-lg">
                <Card title="Streamable HTTP endpoint" subtitle="Clients that support the MandatePay extension connect to this URL directly.">
                  <div className="stack">
                    <CopyField label="MCP URL" value={c.mcp_url} hint="POST · Streamable HTTP · Authorization: Bearer <token> (delegated mode)" />
                    <McpSnippets cfg={c} token={token} />
                  </div>
                </Card>
                <Card title="API tokens" subtitle="MCP hosts and the OpenAI-compatible API send them as Authorization: Bearer. Payments made with a token follow your wallet's spend policy, and a token can't change the policy.">
                  {loading ? (
                    <PageLoader />
                  ) : user ? (
                    <TokenSection token={token} onIssued={setToken} />
                  ) : (
                    <EmptyState
                      compact
                      icon="🔑"
                      title="Sign in required"
                      description="A token can pay from your wallet. Sign in to issue one."
                      action={<LinkButton to="/login?next=/integrations">Sign in</LinkButton>}
                    />
                  )}
                </Card>
              </div>
              <div className="stack-lg">
                <Card title="MCP tools">
                  <ul className="tool-list">
                    {MCP_TOOLS.map((t) => (
                      <li key={t.name}>
                        <code className="mono-sm">{t.name}</code>
                        {t.paid ? <Badge tone="warning">Paid</Badge> : t.delegated ? <Badge tone="info">Token</Badge> : <Badge>Free</Badge>}
                        <span>{t.desc}</span>
                      </li>
                    ))}
                  </ul>
                  <p className="muted small">
                    MandatePay and x402 clients see the full agent catalog; delegated hosts connected with a token see their installed agents and the wallet
                    tools.
                  </p>
                </Card>
                {user && (
                  <Card
                    title="Installed agents (for delegated hosts)"
                    subtitle="Delegated hosts such as Claude see only installed agents as tools. Quotes above the cap are not paid."
                    actions={
                      <LinkButton to="/market" size="sm" variant="secondary">
                        Browse the market
                      </LinkButton>
                    }
                  >
                    {installs.loading && !installs.data ? (
                      <PageLoader />
                    ) : installs.data && installs.data.length > 0 ? (
                      <ul className="install-list">
                        {installs.data.map((a) => (
                          <InstalledRow key={a.id} agent={a} onChanged={() => void installs.reload()} />
                        ))}
                      </ul>
                    ) : (
                      <EmptyState
                        compact
                        icon="🧩"
                        title="No installed agents yet"
                        description="Open an agent's page and install it for MCP to use it as a tool here."
                      />
                    )}
                  </Card>
                )}
              </div>
            </div>
          </section>

          {/* 4. OpenAI-compatible API ------------------------------------------- */}
          <section className="int-section" aria-labelledby="openai-title">
            <SectionHead
              num="4"
              id="openai"
              title="OpenAI-compatible API"
              sub="Just change the OpenAI SDK's base_url. There's one model per agent (skill/<id>), plus the Delego agent model (delego/auto), which delegates over A2A on its own."
            />
            <div className="integrations-grid">
              <Card title="Endpoint">
                <div className="stack">
                  <CopyField label="base_url" value={c.openai_base_url} hint="GET /models · POST /chat/completions (stream / non-stream)" />
                  <ApiSnippets cfg={c} token={token} />
                </div>
              </Card>
              <Card title="MandatePay extension fields">
                <dl className="ext-fields">
                  <div>
                    <dt>
                      Request <code className="mono-sm">mandatepay</code>
                    </dt>
                    <dd>
                      <code className="mono-sm">budget_usd</code> request budget · <code className="mono-sm">session_id</code> use a conversation budget ·{" "}
                      <code className="mono-sm">max_price_usd</code> per-call cap · <code className="mono-sm">approval_wait_sec</code> wait for human approval ·{" "}
                      <code className="mono-sm">input</code> agent input (JSON)
                    </dd>
                  </div>
                  <div>
                    <dt>
                      Response <code className="mono-sm">mandatepay</code>
                    </dt>
                    <dd>
                      <code className="mono-sm">mode</code> · <code className="mono-sm">receipts[]</code> payment receipts · <code className="mono-sm">totalUsd</code> ·{" "}
                      <code className="mono-sm">settlement</code> · <code className="mono-sm">decision</code> guard decision
                    </dd>
                  </div>
                  <div>
                    <dt>Stream</dt>
                    <dd>
                      <code className="mono-sm">chunk.mandatepay.event</code> agent, MCP and payment events; last chunk{" "}
                      <code className="mono-sm">chunk.mandatepay.summary</code>
                    </dd>
                  </div>
                  <div>
                    <dt>Errors</dt>
                    <dd>
                      OpenAI format <code className="mono-sm">{"{error: {code, message}}"}</code> — <code className="mono-sm">payment_required</code> (402),{" "}
                      <code className="mono-sm">spend_policy_blocked</code> (403), <code className="mono-sm">approval_required</code>,{" "}
                      <code className="mono-sm">execution_failed</code> (502, auto refund) …
                    </dd>
                  </div>
                </dl>
              </Card>
            </div>
            <Card title="Models · Price list" subtitle={<>GET /v1/models — each model's <code className="mono-sm">mandatepay.pricing</code> matches the MCP tool's price list.</>}>
              <ModelsTable />
            </Card>
          </section>

          {/* 5. Payment modes --------------------------------------------------- */}
          <section className="int-section" aria-labelledby="modes-title">
            <SectionHead
              num="5"
              id="modes"
              title="Three payment modes"
              sub="The server picks the mode from what the client supports. In every mode, the spend policy is checked before signing."
            />
            <Card>
              <div className="table-wrap">
                <table className="table modes-table">
                  <caption className="sr-only">MandatePay payment modes compared</caption>
                  <thead>
                    <tr>
                      <th scope="col">Mode</th>
                      <th scope="col">Clients</th>
                      <th scope="col">Payment signal · retry</th>
                      <th scope="col">Payer</th>
                      <th scope="col">Spend policy</th>
                    </tr>
                  </thead>
                  <tbody>
                    {MODES.map((m) => (
                      <tr key={m.id}>
                        <th scope="row">
                          <code className="mode-name">{m.id}</code>
                        </th>
                        <td className="cell-wide" data-label="Clients">
                          {m.who}
                        </td>
                        <td className="cell-wide" data-label="Payment signal · retry">
                          {m.signal}
                        </td>
                        <td className="cell-wide" data-label="Payer">
                          {m.payer}
                        </td>
                        <td className="cell-wide" data-label="Spend policy">
                          {m.guard}
                        </td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
              <p className="muted small">
                For example, Delego delegates over A2A and pays directly, like <strong>native</strong> — from a guard wallet with a conversation budget
                scope; the command-line buyer (<code className="mono-sm">scripts/a2a-buy.py</code>) pays from its own key under its owner's policy file. Claude Desktop is <strong>delegated</strong> — the server pays small amounts such as <Money value="0.011" /> from the token owner's
                wallet, through the guard. Policies such as the per-transaction limit and approval threshold can be changed in Delego's{" "}
                <Link to={DELEGO.policy}>Spend policy</Link> or <Link to={guardLink({ tab: "policy" })}>Spend Guard</Link> (people only).
              </p>
            </Card>
          </section>
        </>
      )}
    </div>
  );
}
