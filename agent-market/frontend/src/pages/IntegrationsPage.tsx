// MCP · API 연동: the MandatePay standard, MCP connection (Streamable HTTP / stdio), the OpenAI-compatible API
// with its priced models, and the three payment modes. Tokens and installed skills need a login.
import { useEffect, useMemo, useState, type ReactNode } from "react";
import { Link, useLocation } from "react-router-dom";
import { api, errorMessage } from "../api";
import { AgentIcon } from "../components/AgentCard";
import { guardLink } from "../components/guard/links";
import { Money } from "../components/Money";
import { Alert, Badge, Button, Card, CopyButton, EmptyState, Field, LinkButton, PageLoader, Tabs } from "../components/ui";
import { useAuth } from "../lib/auth";
import { formatDateTime, skillToolName, timeAgo } from "../lib/format";
import { useAsync, useDocumentTitle } from "../lib/hooks";
import { toMicro } from "../lib/pricing";
import { useToast } from "../lib/toast";
import type { ApiToken, InstalledAgent, McpConfig, OpenAIModel, TokenScope } from "../types";

const TOKEN_PLACEHOLDER = "<발급한 토큰>";

const MCP_TOOLS: { name: string; paid?: boolean; delegated?: boolean; desc: string }[] = [
  { name: "skill_<id>", paid: true, desc: "스킬마다 하나씩 있는 유료 도구 — _meta 에 MandatePay 가격표 (예: skill_image_gen)" },
  { name: "market_call", paid: true, desc: "agent_id 로 아무 스킬이나 1회 구매·호출 (max_price_usd 상한)" },
  { name: "market_search", desc: "스킬 검색 — 도구 이름, 요약, 가격표(수수료 포함)" },
  { name: "market_agent_info", desc: "스킬 상세 — 설명, 입력 스키마, 샘플 입력, 가격표" },
  { name: "market_quote", desc: "입력에 대한 정확한 견적 (결제 없음)" },
  { name: "payment_status", desc: "승인 대기·처리 중인 결제의 결과 조회 (call_id / payment_id)" },
  { name: "wallet_status", delegated: true, desc: "지갑 잔액, 24시간 지출, 가드 정책" },
  { name: "spending_report", delegated: true, desc: "최근 유료 호출과 tx 해시, 가드 차단 내역" },
  { name: "pending_approvals", delegated: true, desc: "사람 승인을 기다리는 결제 목록" },
  { name: "market_install", delegated: true, desc: "스킬을 내 도구 목록에 설치 (delegated 호스트용), 호출당 상한" },
];

const FLOW: { title: string; text: ReactNode }[] = [
  { title: "tools/call", text: "클라이언트가 결제 정보 없이 유료 도구를 호출" },
  { title: "payment-required", text: "x402 v2 PaymentRequired + 가맹점 서명 HSP Cart Mandate" },
  { title: "지출 정책 가드", text: "한도·세션 예산·수신자·만료를 서명 전에 검사" },
  { title: "EIP-712 서명", text: "통과하면 지갑이 Payment Mandate 에 서명" },
  { title: "HSP 정산", text: "HSP Gateway 가 검증 후 온체인 실행" },
  { title: "재호출 · 영수증", text: "_meta 결제 증명과 함께 재호출 → 결과 + HSP 영수증" },
];

const MODES: { id: string; who: string; signal: ReactNode; payer: string; guard: string }[] = [
  {
    id: "native",
    who: "MandatePay 확장을 initialize 때 광고하는 클라이언트 (예: 이 마켓의 gemma4 에이전트)",
    signal: (
      <>
        claimed 결과 <code className="mono-sm">org.hsp2026/mandatepay/payment-required</code> → 클라이언트가 직접 결제 후{" "}
        <code className="mono-sm">_meta["org.hsp2026/mandatepay/payment"]</code> 로 재호출
      </>
    ),
    payer: "클라이언트 자신의 지갑 (가드 보관 지갑 또는 로컬 키)",
    guard: "클라이언트 측 지출 정책 가드 / 로컬 정책",
  },
  {
    id: "x402",
    who: "확장이 없는 x402 v2 MCP 클라이언트",
    signal: (
      <>
        <code className="mono-sm">isError</code> 결과의 structuredContent 가 PaymentRequired → <code className="mono-sm">_meta["x402/payment"]</code> 로
        재호출, 응답 <code className="mono-sm">_meta["x402/payment-response"]</code>
      </>
    ),
    payer: "클라이언트",
    guard: "클라이언트 책임",
  },
  {
    id: "delegated",
    who: "Bearer 토큰으로 인증된, 확장이 없는 호스트 (Claude Desktop / Claude Code)",
    signal: "결제 신호 없이 바로 결과 — 서버가 사용자 대신 결제하고 결과에 영수증(_meta)을 붙임",
    payer: "서버가 사용자 보관 지갑으로",
    guard: "서버 측 지출 정책 가드 (승인 필요 시 URL elicitation · payment_status)",
  },
];

function withToken(s: string, token: string | null): string {
  return token ? s.split(TOKEN_PLACEHOLDER).join(token) : s;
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
  if (token) return <p className="small success-text">발급한 토큰이 아래 명령과 설정에 채워져 있습니다.</p>;
  return (
    <p className="small warning-text">
      ⚠️ 아직 토큰이 없습니다. 토큰을 발급하면 <code className="mono-sm">{TOKEN_PLACEHOLDER}</code> 자리에 자동으로 채워집니다.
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
        label="MCP 클라이언트"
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
          hint={<>터미널에서 한 번 실행하면 Claude Code 가 Streamable HTTP 로 연결합니다. Bearer 토큰이 있으면 delegated 모드로 내 지갑에서 결제됩니다.</>}
        />
      )}
      {tab === "desktop" && (
        <CodeSnippet
          text={desktop}
          hint={
            <>
              <code className="mono-sm">claude_desktop_config.json</code> 의 <code className="mono-sm">mcpServers</code> 에 추가하고 Claude Desktop 을
              재시작하세요. stdio 프록시가 <code className="mono-sm">{cfg.mcp_url}</code> 로 중계합니다.
            </>
          }
        />
      )}
      {tab === "stdio" && <CodeSnippet text={withToken(cfg.claude_code_stdio, token)} hint="stdio 프록시를 Claude Code 에 등록합니다 (HTTP 연결이 어려울 때)." />}
      <TokenHint token={token} />
    </div>
  );
}

type ApiTab = "python" | "stream" | "skill";

function agentCurl(baseUrl: string, token: string | null): string {
  const body = {
    model: "agent-market/auto",
    stream: true,
    messages: [{ role: "user", content: "'안녕하세요'를 영어로 번역해줘" }],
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
        label="API 예제"
        value={tab}
        onChange={setTab}
        tabs={[
          { id: "python", label: "Python (openai SDK)" },
          { id: "stream", label: "curl · 에이전트 스트림" },
          { id: "skill", label: "curl · 스킬 402" },
        ]}
      />
      {tab === "python" && (
        <CodeSnippet
          text={withToken(cfg.openai_python, token)}
          hint={
            <>
              공식 OpenAI SDK 그대로 씁니다. <code className="mono-sm">extra_body.mandatepay.budget_usd</code> 가 이번 요청의 지출 예산이고, 응답의{" "}
              <code className="mono-sm">mandatepay</code> 필드에 영수증과 합계가 옵니다.
            </>
          }
        />
      )}
      {tab === "stream" && (
        <CodeSnippet
          text={agentCurl(cfg.openai_base_url, token)}
          hint={
            <>
              SSE 로 <code className="mono-sm">choices[0].delta.content</code>(답변)와 <code className="mono-sm">mandatepay.event</code>(MCP·결제 이벤트)가
              흐르고, 마지막 청크의 <code className="mono-sm">mandatepay.summary</code> 에 영수증이 옵니다. 대화형 에이전트 페이지가 이 방식입니다.
            </>
          }
        />
      )}
      {tab === "skill" && (
        <CodeSnippet
          text={cfg.openai_curl_skill}
          hint={
            <>
              토큰 없이 스킬 모델을 부르면 HTTP 402 와 <code className="mono-sm">PAYMENT-REQUIRED</code> 헤더(base64 x402 PaymentRequired)가 옵니다.{" "}
              <code className="mono-sm">PAYMENT-SIGNATURE</code> 또는 <code className="mono-sm">X-HSP-Payment</code> 헤더로 재요청하면 결과와{" "}
              <code className="mono-sm">PAYMENT-RESPONSE</code> 가 옵니다.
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
  if (models.loading && !models.data) return <PageLoader label="모델 목록 불러오는 중…" />;
  if (models.error || !models.data) return <Alert tone="danger">{models.error ?? "모델 목록을 불러오지 못했습니다"}</Alert>;
  const rows = models.data.data;
  return (
    <div className="table-wrap">
      <table className="table models-table">
        <thead>
          <tr>
            <th scope="col">model</th>
            <th scope="col">종류</th>
            <th scope="col">이름</th>
            <th scope="col">가격 (수수료 포함)</th>
            <th scope="col">가격표</th>
            <th scope="col">MCP 도구</th>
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
                <td>{agent ? <Badge tone="accent">에이전트</Badge> : <Badge>스킬</Badge>}</td>
                <td className="cell-wide">
                  {agent ? (
                    <>
                      <strong>gemma4 사용자 에이전트</strong>
                      <div className="small muted">
                        {x?.llm} · {x?.llmApi} · 옵션 {x?.options?.join(", ")}
                      </div>
                    </>
                  ) : (
                    <>
                      {x?.agentId ? <Link to={`/agents/${encodeURIComponent(x.agentId)}`}>{x?.name}</Link> : x?.name}
                      {x?.summary && <div className="small muted">{x.summary}</div>}
                    </>
                  )}
                </td>
                <td>{agent ? <span className="small muted">예산 안에서 스킬별 과금</span> : priceRange(m)}</td>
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
const SCOPE_LABEL: Record<string, string> = { read: "조회", pay: "결제" };
const STATUS_TONE = { active: "success", expired: "neutral", revoked: "danger" } as const;
const STATUS_LABEL = { active: "사용 중", expired: "만료", revoked: "폐기" } as const;

function TokenRow({ t, onRevoked }: { t: ApiToken; onRevoked: () => void }) {
  const toast = useToast();
  const [confirming, setConfirming] = useState(false);
  const [busy, setBusy] = useState(false);
  const revoke = async () => {
    setBusy(true);
    try {
      await api.revokeToken(t.id);
      toast.success(`토큰 ${t.prefix}… 을(를) 폐기했습니다 — 이 토큰을 쓰던 연결은 바로 끊깁니다`);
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
      <span className="inline-confirm" role="group" aria-label="토큰 폐기 확인">
        <Button size="sm" variant="danger" loading={busy} onClick={() => void revoke()}>
          폐기
        </Button>
        <Button size="sm" variant="ghost" disabled={busy} onClick={() => setConfirming(false)}>
          취소
        </Button>
      </span>
    ) : (
      <Button size="sm" variant="ghost" onClick={() => setConfirming(true)} aria-label={`${t.label ?? t.prefix} 토큰 폐기`}>
        폐기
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
            만료 {t.expires_at ? formatDateTime(t.expires_at) : "—"}
          </span>
          <span>{t.last_used_at ? `마지막 사용 ${timeAgo(t.last_used_at)}` : "사용 안 함"}</span>
          {t.revoked_at && <span>{timeAgo(t.revoked_at)} 폐기</span>}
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
      toast.success(`API 토큰을 발급했습니다 (${canPay ? "조회·결제" : "조회 전용"}, ${ttl}일) — 지금 복사해 두세요`);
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
        API 토큰은 에이전트에게 주는 열쇠입니다. 권한은 조회·결제까지이고 정해진 날짜에 만료됩니다.{" "}
        <strong>지출 정책 변경·결제 승인·지갑 동결·토큰 발급은 토큰으로 할 수 없고</strong>, 로그인한 사람만 화면에서 할 수 있습니다.
      </p>
      <div className="token-form token-form-wrap">
        <Field label="토큰 이름" htmlFor="tok-label">
          <input id="tok-label" value={label} onChange={(e) => setLabel(e.target.value)} maxLength={40} />
        </Field>
        <Field label="만료" htmlFor="tok-ttl">
          <select id="tok-ttl" value={ttl} onChange={(e) => setTtl(Number(e.target.value))}>
            {TTL_OPTIONS.map((d) => (
              <option key={d} value={d}>
                {d}일{d === 30 ? " (기본)" : ""}
              </option>
            ))}
          </select>
        </Field>
        <Button onClick={issue} loading={busy} icon="🔑">
          토큰 발급
        </Button>
      </div>
      <label className="checkbox">
        <input type="checkbox" checked={canPay} onChange={(e) => setCanPay(e.target.checked)} />
        결제 권한 포함 — 끄면 지갑·지출 조회만 되는 조회 전용 토큰입니다 (MCP 위임 결제·OpenAI API 결제 불가)
      </label>
      {token && (
        <div className="token-reveal" role="status">
          <p className="token-warn">이 토큰은 지금 한 번만 표시됩니다. 안전한 곳에 복사해 두세요.</p>
          <div className="token-value">
            <code>{token}</code>
            <CopyButton text={token} label="토큰 복사" variant="primary" />
          </div>
        </div>
      )}
      {tokens.error && <Alert tone="danger">{tokens.error}</Alert>}
      {tokens.data && tokens.data.length > 0 && (
        <ul className="token-list" aria-label="발급한 API 토큰">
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
      toast.success("호출당 상한을 저장했습니다");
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
      toast.info(`${agent.name} 설치를 해제했습니다`);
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
          <code className="mono-sm">{skillToolName(agent.id)}</code> · {agent.price_summary} · 설치 {timeAgo(agent.installed_at)}
        </span>
      </div>
      <div className="install-cap">
        <label className="sr-only" htmlFor={`cap-${agent.id}`}>
          {agent.name} 호출당 상한
        </label>
        <div className="input-affix input-sm">
          <span aria-hidden="true">$</span>
          <input
            id={`cap-${agent.id}`}
            inputMode="decimal"
            value={cap}
            onChange={(e) => setCap(e.target.value)}
            placeholder="상한 없음"
            aria-invalid={invalid}
          />
        </div>
        <Button size="sm" variant="secondary" onClick={save} disabled={busy || invalid || cap === (agent.max_price_usd ?? "")}>
          저장
        </Button>
        <Button size="sm" variant="ghost" onClick={remove} disabled={busy} aria-label={`${agent.name} 설치 해제`}>
          제거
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

export default function IntegrationsPage() {
  useDocumentTitle("MCP · API 연동");
  const { user, loading } = useAuth();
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
          <h1>MCP · API 연동</h1>
          <p className="page-sub">
            Agent Market 의 스킬은 <strong>MCP</strong> 도구와 <strong>OpenAI 호환 API</strong> 모델로 똑같이 열려 있습니다. 어느 쪽이든 유료 호출은{" "}
            <strong>MandatePay</strong> 결제 확장으로 처리되고, HSP 에서 호출마다 정산됩니다.
          </p>
        </div>
        <nav className="int-jump" aria-label="섹션 바로가기">
          <a href="#mandatepay">표준</a>
          <a href="#mcp">MCP</a>
          <a href="#openai">OpenAI API</a>
          <a href="#modes">결제 모드</a>
        </nav>
      </header>

      {cfg.loading && !c ? (
        <PageLoader label="연동 정보를 불러오는 중…" />
      ) : cfg.error || !c ? (
        <Alert tone="danger" title="연동 정보를 불러오지 못했습니다">
          {cfg.error}
        </Alert>
      ) : (
        <>
          {/* 1. MandatePay ----------------------------------------------------- */}
          <section className="int-section" aria-labelledby="mandatepay-title">
            <SectionHead
              num="1"
              id="mandatepay"
              title="MandatePay 결제 표준"
              sub="MCP(프로토콜)와 OpenAI 호환 API 에 공통으로 붙는 호출 단위 결제 확장 — x402 v2 호환 객체 + HSP Cart/Payment Mandate"
            />
            <Card className="mp-card">
              <div className="mp-intro">
                <div className="mp-id">
                  <code className="mp-identifier">
                    {c.extension.identifier}
                  </code>
                  <Badge tone="accent">v{c.extension.version}</Badge>
                  <Badge tone="info">MCP 확장 (SEP-2133)</Badge>
                  <Badge>OpenAI 바인딩</Badge>
                </div>
                <p>
                  유료 도구를 결제 정보 없이 부르면 서버는 <strong>payment-required</strong>(x402 v2 PaymentRequired + 가맹점이 서명한 HSP Cart
                  Mandate)로 답합니다. 클라이언트는 <strong>지출 정책 가드</strong>를 통과한 경우에만 EIP-712 로 서명하고, HSP Gateway 가 온체인에서
                  정산하면 결제 증명을 <code className="mono-sm">_meta</code> 에 담아 같은 호출을 다시 보냅니다. 결과에는 HSP 영수증이 붙습니다.
                </p>
              </div>
              <ol className="mp-flow" aria-label="MandatePay 호출 흐름">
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
                  <p className="subhead">MCP _meta 키</p>
                  <ul className="mp-key-list">
                    <li>
                      <code className="mono-sm">…/pricing</code> 도구 가격표
                    </li>
                    <li>
                      <code className="mono-sm">…/payment</code> 결제 증명 (재호출)
                    </li>
                    <li>
                      <code className="mono-sm">…/receipt</code> HSP 영수증
                    </li>
                    <li>
                      <code className="mono-sm">…/decision</code> 가드 결정 (차단 사유)
                    </li>
                  </ul>
                </div>
                <div>
                  <p className="subhead">HTTP / OpenAI 헤더</p>
                  <ul className="mp-key-list">
                    <li>
                      <code className="mono-sm">PAYMENT-REQUIRED</code> 402 응답
                    </li>
                    <li>
                      <code className="mono-sm">PAYMENT-SIGNATURE</code> 결제 페이로드
                    </li>
                    <li>
                      <code className="mono-sm">X-HSP-Payment</code> HSP 결제 ID 단축형
                    </li>
                    <li>
                      <code className="mono-sm">PAYMENT-RESPONSE</code> 정산 결과
                    </li>
                  </ul>
                </div>
              </div>
              <div className="row-actions">
                <LinkButton to="/standards/mandatepay" icon="📄">
                  표준 문서 보기
                </LinkButton>
                <LinkButton to="/chat" variant="secondary">
                  대화형 에이전트로 체험
                </LinkButton>
              </div>
            </Card>
          </section>

          {/* 2. MCP ------------------------------------------------------------- */}
          <section className="int-section" aria-labelledby="mcp-title">
            <SectionHead
              num="2"
              id="mcp"
              title="MCP 연결"
              sub="Claude Desktop / Claude Code 같은 MCP 호스트에 연결하면 스킬이 skill_<id> 도구로 보이고, 호출마다 MandatePay 로 결제됩니다."
            />
            <div className="integrations-grid">
              <div className="stack-lg">
                <Card title="Streamable HTTP 엔드포인트" subtitle="MandatePay 확장을 지원하는 클라이언트는 이 URL 로 직접 연결합니다.">
                  <div className="stack">
                    <CopyField label="MCP URL" value={c.mcp_url} hint="POST · Streamable HTTP · Authorization: Bearer <토큰> (delegated 모드)" />
                    <McpSnippets cfg={c} token={token} />
                  </div>
                </Card>
                <Card title="API 토큰" subtitle="MCP 호스트와 OpenAI 호환 API 가 Authorization: Bearer 로 사용합니다. 토큰으로 한 결제도 지갑의 지출 정책을 그대로 적용받고, 토큰은 정책을 바꿀 수 없습니다.">
                  {loading ? (
                    <PageLoader />
                  ) : user ? (
                    <TokenSection token={token} onIssued={setToken} />
                  ) : (
                    <EmptyState
                      compact
                      icon="🔑"
                      title="로그인이 필요합니다"
                      description="토큰은 내 지갑으로 결제하는 권한을 가집니다. 로그인 후 발급하세요."
                      action={<LinkButton to="/login?next=/integrations">로그인</LinkButton>}
                    />
                  )}
                </Card>
              </div>
              <div className="stack-lg">
                <Card title="제공 MCP 도구">
                  <ul className="tool-list">
                    {MCP_TOOLS.map((t) => (
                      <li key={t.name}>
                        <code className="mono-sm">{t.name}</code>
                        {t.paid ? <Badge tone="warning">유료</Badge> : t.delegated ? <Badge tone="info">토큰</Badge> : <Badge>무료</Badge>}
                        <span>{t.desc}</span>
                      </li>
                    ))}
                  </ul>
                  <p className="muted small">
                    MandatePay 클라이언트와 x402 클라이언트는 전체 스킬 카탈로그를, 토큰으로 연결한 delegated 호스트는 설치한 스킬과 지갑 도구를 봅니다.
                  </p>
                </Card>
                {user && (
                  <Card
                    title="설치한 스킬 (delegated 호스트용)"
                    subtitle="Claude 같은 delegated 호스트에는 설치한 스킬만 도구로 보입니다. 상한을 넘는 견적은 결제하지 않습니다."
                    actions={
                      <LinkButton to="/" size="sm" variant="secondary">
                        마켓에서 찾기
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
                        title="아직 설치한 스킬이 없습니다"
                        description="에이전트 상세 페이지에서 ‘MCP에 연동(내 스킬로 설치)’을 누르세요."
                      />
                    )}
                  </Card>
                )}
              </div>
            </div>
          </section>

          {/* 3. OpenAI-compatible API ------------------------------------------- */}
          <section className="int-section" aria-labelledby="openai-title">
            <SectionHead
              num="3"
              id="openai"
              title="OpenAI 호환 API"
              sub="OpenAI SDK 의 base_url 만 바꾸면 됩니다. 스킬마다 모델 하나(skill/<id>), 그리고 스킬을 알아서 사서 쓰는 에이전트 모델(agent-market/auto)."
            />
            <div className="integrations-grid">
              <Card title="엔드포인트">
                <div className="stack">
                  <CopyField label="base_url" value={c.openai_base_url} hint="GET /models · POST /chat/completions (stream / non-stream)" />
                  <ApiSnippets cfg={c} token={token} />
                </div>
              </Card>
              <Card title="MandatePay 확장 필드">
                <dl className="ext-fields">
                  <div>
                    <dt>
                      요청 <code className="mono-sm">mandatepay</code>
                    </dt>
                    <dd>
                      <code className="mono-sm">budget_usd</code> 요청 예산 · <code className="mono-sm">session_id</code> 대화 예산 사용 ·{" "}
                      <code className="mono-sm">max_price_usd</code> 호출당 상한 · <code className="mono-sm">approval_wait_sec</code> 사람 승인 대기 ·{" "}
                      <code className="mono-sm">input</code> 스킬 입력(JSON)
                    </dd>
                  </div>
                  <div>
                    <dt>
                      응답 <code className="mono-sm">mandatepay</code>
                    </dt>
                    <dd>
                      <code className="mono-sm">mode</code> · <code className="mono-sm">receipts[]</code> HSP 영수증 · <code className="mono-sm">totalUsd</code> ·{" "}
                      <code className="mono-sm">settlement</code> · <code className="mono-sm">decision</code> 가드 결정
                    </dd>
                  </div>
                  <div>
                    <dt>스트림</dt>
                    <dd>
                      <code className="mono-sm">chunk.mandatepay.event</code> 에이전트·MCP·결제 이벤트, 마지막 청크{" "}
                      <code className="mono-sm">chunk.mandatepay.summary</code>
                    </dd>
                  </div>
                  <div>
                    <dt>오류</dt>
                    <dd>
                      OpenAI 형식 <code className="mono-sm">{"{error: {code, message}}"}</code> — <code className="mono-sm">payment_required</code>(402),{" "}
                      <code className="mono-sm">spend_policy_blocked</code>(403), <code className="mono-sm">approval_required</code>,{" "}
                      <code className="mono-sm">execution_failed</code>(502, 자동 환불) …
                    </dd>
                  </div>
                </dl>
              </Card>
            </div>
            <Card title="모델 · 가격표" subtitle={<>GET /v1/models — 각 모델의 <code className="mono-sm">mandatepay.pricing</code> 은 MCP 도구의 가격표와 같습니다.</>}>
              <ModelsTable />
            </Card>
          </section>

          {/* 4. Payment modes --------------------------------------------------- */}
          <section className="int-section" aria-labelledby="modes-title">
            <SectionHead
              num="4"
              id="modes"
              title="세 가지 결제 모드"
              sub="서버는 클라이언트가 무엇을 지원하는지 보고 모드를 고릅니다. 어느 모드든 서명 전 지출 정책 검사를 거칩니다."
            />
            <Card>
              <div className="table-wrap">
                <table className="table modes-table">
                  <caption className="sr-only">MandatePay 결제 모드 비교</caption>
                  <thead>
                    <tr>
                      <th scope="col">모드</th>
                      <th scope="col">대상 클라이언트</th>
                      <th scope="col">결제 신호 · 재시도</th>
                      <th scope="col">결제 주체</th>
                      <th scope="col">지출 정책</th>
                    </tr>
                  </thead>
                  <tbody>
                    {MODES.map((m) => (
                      <tr key={m.id}>
                        <th scope="row">
                          <code className="mode-name">{m.id}</code>
                        </th>
                        <td className="cell-wide" data-label="대상 클라이언트">
                          {m.who}
                        </td>
                        <td className="cell-wide" data-label="결제 신호 · 재시도">
                          {m.signal}
                        </td>
                        <td className="cell-wide" data-label="결제 주체">
                          {m.payer}
                        </td>
                        <td className="cell-wide" data-label="지출 정책">
                          {m.guard}
                        </td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
              <p className="muted small">
                예: 대화형 에이전트(gemma4)는 <strong>native</strong> — 세션 예산 scope 를 가진 가드 지갑으로 직접 결제합니다. Claude Desktop 은{" "}
                <strong>delegated</strong> — 서버가 토큰 주인의 지갑에서 <Money value="0.011" /> 같은 소액을 가드를 거쳐 결제합니다. 건당 한도·승인 기준
                같은 정책은 <Link to={guardLink({ tab: "policy" })}>지출 가드</Link> 에서 바꿀 수 있습니다 (사람만 변경 가능).
              </p>
            </Card>
          </section>
        </>
      )}
    </div>
  );
}
