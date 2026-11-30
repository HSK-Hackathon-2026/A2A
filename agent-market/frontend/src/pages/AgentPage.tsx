import { useEffect, useMemo, useState } from "react";
import { Link, useLocation, useParams } from "react-router-dom";
import { api, errorMessage } from "../api";
import { AgentIcon } from "../components/AgentCard";
import { CallOutcome } from "../components/CallOutcome";
import { CodeViewer } from "../components/CodeEditor";
import { Hash } from "../components/Hash";
import { JsonEditor, parseJsonObject } from "../components/JsonEditor";
import { Money } from "../components/Money";
import { PaymentRail, PaymentStepper, deriveSteps, type ApprovalHandler } from "../components/PaymentStepper";
import { PriceTable } from "../components/PriceTable";
import { JsonBlock } from "../components/ResultView";
import { InvocationStatusBadge, KindBadge } from "../components/StatusBadge";
import { Alert, Badge, Button, Card, CopyButton, EmptyState, Field, KV, LinkButton, PageLoader } from "../components/ui";
import { useAuth } from "../lib/auth";
import { useCallJob } from "../lib/callJob";
import { formatCount, formatDateTime, formatMs, formatPercent, prettyJson, skillToolName, timeAgo } from "../lib/format";
import { useAsync, useDebounced, useDocumentTitle } from "../lib/hooks";
import { maxTotal, toMicro } from "../lib/pricing";
import { useToast } from "../lib/toast";
import type { AgentDetail, Pricing, Quote } from "../types";

function pricingExplain(p: Pricing): string {
  if (p.model === "per_call") return "호출 1회당 고정 가격입니다.";
  if (p.model === "per_unit")
    return `입력 필드 '${p.field}' 의 길이를 ${p.unit_label} 단위로 올림해 과금합니다 (최소 $${p.min}${p.max ? `, 최대 $${p.max}` : ""}).`;
  return `입력 필드 '${p.field}' 값으로 등급을 고릅니다 (기본값: ${p.default}).`;
}

const approvalHandler: ApprovalHandler = async (approvalId, approve) => {
  if (approve) await api.approve(approvalId, "웹 콘솔에서 승인");
  else await api.reject(approvalId, "웹 콘솔에서 거절");
};

function TryConsole({
  agent,
  onFinished,
  onTierChange,
}: {
  agent: AgentDetail;
  onFinished: () => void;
  onTierChange?: (tier: string | null) => void;
}) {
  const { user, refreshWallet } = useAuth();
  const toast = useToast();
  const location = useLocation();
  const [text, setText] = useState(() => prettyJson(agent.sample_input ?? {}));
  const [maxPrice, setMaxPrice] = useState("");
  const [quote, setQuote] = useState<Quote | null>(null);
  const [quoteError, setQuoteError] = useState<string | null>(null);
  const [quoting, setQuoting] = useState(false);
  const [quoteNonce, setQuoteNonce] = useState(0);
  const parsed = useMemo(() => parseJsonObject(text), [text]);
  const debouncedText = useDebounced(text, 450);

  const call = useCallJob((job) => {
    void refreshWallet();
    onFinished();
    if (job.status === "succeeded") toast.success(`호출 성공 · $${job.receipt?.amount ?? "?"} 결제`);
    else if (job.status === "blocked") toast.error("지출 정책 가드가 결제를 차단했습니다");
    else if (job.status === "agent_failed") toast.error("에이전트 실행 실패 — 자동 환불되었습니다");
  });

  useEffect(() => {
    const input = parseJsonObject(debouncedText);
    if (!input) {
      setQuote(null);
      setQuoteError(null);
      return;
    }
    const ctrl = new AbortController();
    setQuoting(true);
    api
      .quote(agent.id, input, ctrl.signal)
      .then((q) => {
        setQuote(q);
        setQuoteError(null);
      })
      .catch((e) => {
        if (ctrl.signal.aborted) return;
        setQuote(null);
        setQuoteError(errorMessage(e));
      })
      .finally(() => {
        if (!ctrl.signal.aborted) setQuoting(false);
      });
    return () => ctrl.abort();
  }, [debouncedText, agent.id, quoteNonce]);

  const enumProps = Object.entries(agent.input_schema?.properties ?? {}).filter(([, p]) => (p.enum?.length ?? 0) > 0);
  const setField = (key: string, value: string) => {
    const obj = parseJsonObject(text) ?? {};
    obj[key] = value;
    setText(prettyJson(obj));
  };

  const maxPriceInvalid = maxPrice.trim() !== "" && toMicro(maxPrice) === null;
  const tierKey =
    agent.pricing.model === "tiered" ? String(parsed?.[agent.pricing.field] ?? agent.pricing.default) : null;
  useEffect(() => {
    onTierChange?.(tierKey);
  }, [tierKey, onTierChange]);

  const pay = () => {
    if (!parsed) return;
    void call.start({
      agent_id: agent.id,
      input: parsed,
      max_price_usd: maxPrice.trim() ? maxPrice.trim() : null,
    });
  };

  const job = call.job;
  const idleViews = deriveSteps([], false).map((v) => ({ ...v, state: "pending" as const }));

  return (
    <Card
      className="console-card"
      title={
        <>
          <span aria-hidden="true">🧪</span> 체험 호출 콘솔
        </>
      }
      subtitle="입력을 고치면 견적이 자동 갱신됩니다. 결제는 내 지갑에서 HSP 로 실행됩니다."
    >
      <Field label="입력 (JSON)" htmlFor="console-input">
        <JsonEditor id="console-input" value={text} onChange={setText} rows={7} label="호출 입력 JSON" />
      </Field>

      {enumProps.length > 0 && (
        <div className="enum-pickers">
          {enumProps.map(([key, prop]) => (
            <div key={key} className="enum-row" role="group" aria-label={`${key} 선택`}>
              <span className="enum-key">{key}</span>
              {prop.enum!.map((opt) => (
                <button
                  key={opt}
                  type="button"
                  className={parsed?.[key] === opt ? "chip chip-sm active" : "chip chip-sm"}
                  aria-pressed={parsed?.[key] === opt}
                  onClick={() => setField(key, opt)}
                  disabled={!parsed}
                >
                  {opt}
                </button>
              ))}
            </div>
          ))}
        </div>
      )}

      <div className="quote-box" aria-live="polite">
        {quote ? (
          <>
            <div className="quote-main">
              <span className="quote-label">견적</span>
              <Money value={quote.total} strong className="quote-total" />
              <span className="muted small">USDC</span>
            </div>
            <div className="quote-sub">
              단가 <Money value={quote.base} /> + 수수료 <Money value={quote.fee} /> · {quote.detail}
            </div>
          </>
        ) : quoteError ? (
          <span className="danger-text small">견적 불가: {quoteError}</span>
        ) : (
          <span className="muted small">{quoting ? "견적 계산 중…" : parsed ? "견적을 계산합니다" : "올바른 JSON 을 입력하세요"}</span>
        )}
      </div>

      <Field
        label="최대 지불 금액 (선택)"
        htmlFor="console-max"
        hint="견적이 이 금액을 넘으면 결제하지 않습니다 (클라이언트 상한)."
        error={maxPriceInvalid ? "숫자로 입력하세요 (예: 0.05)" : undefined}
      >
        <div className="input-affix">
          <span aria-hidden="true">$</span>
          <input
            id="console-max"
            inputMode="decimal"
            value={maxPrice}
            onChange={(e) => setMaxPrice(e.target.value)}
            placeholder={quote ? quote.total : "0.05"}
          />
        </div>
      </Field>

      <div className="console-actions">
        <Button variant="secondary" onClick={() => setQuoteNonce((n) => n + 1)} disabled={!parsed} loading={quoting}>
          견적
        </Button>
        {user ? (
          <Button onClick={pay} disabled={!parsed || maxPriceInvalid || call.running} loading={call.running} icon="⚡">
            {call.running ? "결제·실행 중" : `결제하고 호출${quote ? ` · $${quote.total}` : ""}`}
          </Button>
        ) : (
          <LinkButton to={`/login?next=${encodeURIComponent(location.pathname)}`}>로그인하고 호출</LinkButton>
        )}
      </div>

      {call.error && (
        <Alert tone="danger" title="호출을 시작하지 못했습니다">
          {call.error}
        </Alert>
      )}

      <div className="console-flow">
        {job || call.starting ? (
          <>
            <div className="console-flow-head">
              <span>결제 흐름</span>
              {job && job.status !== "running" && (
                <button type="button" className="link-btn" onClick={call.reset}>
                  초기화
                </button>
              )}
            </div>
            <PaymentStepper
              events={job?.events ?? []}
              running={call.running}
              finalStatus={job?.status}
              onDecide={approvalHandler}
            />
            {job && job.status !== "running" && <CallOutcome job={job} />}
          </>
        ) : (
          <div className="flow-idle">
            <PaymentRail views={idleViews} size="sm" />
            <p className="muted small">‘결제하고 호출’을 누르면 위 5단계가 실시간으로 진행됩니다.</p>
          </div>
        )}
      </div>
    </Card>
  );
}

function InstallPanel({ agent }: { agent: AgentDetail }) {
  const { user } = useAuth();
  const toast = useToast();
  const installs = useAsync(() => api.installs(), [user?.id], !!user);
  const mine = installs.data?.find((a) => a.id === agent.id) ?? null;
  const [cap, setCap] = useState(() => maxTotal(agent.price_list) ?? "");
  const [busy, setBusy] = useState(false);

  useEffect(() => {
    if (mine?.max_price_usd) setCap(mine.max_price_usd);
  }, [mine?.max_price_usd]);

  const capInvalid = cap.trim() !== "" && toMicro(cap) === null;
  const install = async () => {
    setBusy(true);
    try {
      await api.install(agent.id, cap.trim() || null);
      toast.success(`${agent.name} 을(를) 내 스킬로 설치했습니다 — Claude 에서 ${skillToolName(agent.id)} 로 호출`);
      await installs.reload();
    } catch (e) {
      toast.error(errorMessage(e));
    } finally {
      setBusy(false);
    }
  };
  const uninstall = async () => {
    setBusy(true);
    try {
      await api.uninstall(agent.id);
      toast.info("스킬 설치를 해제했습니다");
      await installs.reload();
    } catch (e) {
      toast.error(errorMessage(e));
    } finally {
      setBusy(false);
    }
  };

  return (
    <Card
      className="install-card"
      title={
        <>
          <span aria-hidden="true">🧩</span> MCP 에 연동
        </>
      }
      subtitle={
        <>
          설치하면 Claude 에서 <code className="mono-sm">{skillToolName(agent.id)}</code> 도구로 바로 호출합니다. 호출마다 HSP 로 결제됩니다.
        </>
      }
    >
      {!user ? (
        <LinkButton to={`/login?next=${encodeURIComponent(`/agents/${agent.id}`)}`} variant="secondary" size="sm">
          로그인하고 설치
        </LinkButton>
      ) : (
        <>
          {mine && (
            <p className="install-state">
              <Badge tone="success" dot>
                설치됨
              </Badge>{" "}
              호출당 상한 {mine.max_price_usd ? <Money value={mine.max_price_usd} strong /> : "없음"}
            </p>
          )}
          <Field label="호출당 최대 금액" htmlFor="install-cap" error={capInvalid ? "숫자로 입력하세요" : undefined} hint="비우면 상한 없이 가드 정책만 적용됩니다.">
            <div className="input-affix">
              <span aria-hidden="true">$</span>
              <input id="install-cap" inputMode="decimal" value={cap} onChange={(e) => setCap(e.target.value)} placeholder="0.05" />
            </div>
          </Field>
          <div className="install-actions">
            <Button onClick={install} loading={busy} disabled={capInvalid} variant={mine ? "secondary" : "primary"} icon="🧩">
              {mine ? "상한 저장" : "MCP에 연동 (내 스킬로 설치)"}
            </Button>
            {mine && (
              <Button variant="ghost" onClick={uninstall} disabled={busy}>
                설치 해제
              </Button>
            )}
          </div>
          <Link to="/integrations" className="ext-link small">
            Claude 연결 설정 보기 →
          </Link>
        </>
      )}
    </Card>
  );
}

export default function AgentPage() {
  const { id = "" } = useParams();
  const agent = useAsync(() => api.agent(id), [id]);
  const a = agent.data;
  const [activeTier, setActiveTier] = useState<string | null>(null);
  useDocumentTitle(a?.name ?? "에이전트");

  if (agent.loading && !a) return <PageLoader />;
  if (agent.error && !a)
    return (
      <div className="container page">
        <EmptyState
          icon="🤖"
          title="에이전트를 찾을 수 없습니다"
          description={agent.error}
          action={<LinkButton to="/">마켓으로</LinkButton>}
        />
      </div>
    );
  if (!a) return null;

  const schemaProps = Object.entries(a.input_schema?.properties ?? {});
  const required = new Set(a.input_schema?.required ?? []);

  return (
    <div className="container page agent-page">
      <nav className="breadcrumb" aria-label="경로">
        <Link to="/">마켓</Link> <span aria-hidden="true">/</span> {a.category && <span>{a.category}</span>}
      </nav>

      <header className="agent-hero">
        <AgentIcon icon={a.icon} size="lg" />
        <div className="agent-hero-text">
          <div className="agent-hero-badges">
            <KindBadge kind={a.kind} />
            {a.category && <Badge>{a.category}</Badge>}
            {a.featured && <Badge tone="accent">★ 추천</Badge>}
            {a.status !== "active" && <Badge tone="danger">비활성</Badge>}
          </div>
          <h1>{a.name}</h1>
          <p className="agent-hero-summary">{a.summary}</p>
          <p className="agent-hero-provider">
            공급자 <strong>{a.provider.name ?? a.provider.id}</strong> · 정산 주소 <Hash value={a.provider.payout_address} label="정산 주소" />
          </p>
        </div>
        <div className="agent-hero-stats">
          <div>
            <span className="muted small">가격</span>
            <strong>{a.price_summary}</strong>
          </div>
          <div>
            <span className="muted small">호출</span>
            <strong>{formatCount(a.stats.calls)}</strong>
          </div>
          <div>
            <span className="muted small">성공률</span>
            <strong>{formatPercent(a.stats.success_rate)}</strong>
          </div>
          <div>
            <span className="muted small">평균</span>
            <strong>{formatMs(a.stats.avg_ms)}</strong>
          </div>
        </div>
      </header>

      <div className="agent-layout">
        <div className="agent-primary">
          <TryConsole key={a.id} agent={a} onFinished={() => void agent.reload()} onTierChange={setActiveTier} />
        </div>
        <aside className="agent-aside" aria-label="가격표와 연동">
          <Card title="가격표" subtitle={pricingExplain(a.pricing)}>
            <PriceTable rows={a.price_list} caption={`${a.name} 가격표`} highlight={activeTier} />
            <p className="muted small">플랫폼 수수료 {Math.round(Number(a.fee_rate) * 100)}% 는 HSP Cart Mandate 의 별도 표시 항목으로 청구됩니다.</p>
          </Card>
          <InstallPanel agent={a} />
          <Card title="입력 형식">
            {schemaProps.length > 0 ? (
              <div className="table-wrap">
                <table className="table">
                  <thead>
                    <tr>
                      <th scope="col">필드</th>
                      <th scope="col">타입</th>
                      <th scope="col">필수</th>
                      <th scope="col">설명 / 허용값</th>
                    </tr>
                  </thead>
                  <tbody>
                    {schemaProps.map(([k, p]) => (
                      <tr key={k}>
                        <th scope="row">
                          <code className="mono-sm">{k}</code>
                        </th>
                        <td>{p.type ?? "any"}</td>
                        <td>{required.has(k) ? <Badge tone="accent">필수</Badge> : <span className="muted">선택</span>}</td>
                        <td>
                          {p.description && <span>{p.description} </span>}
                          {p.enum && (
                            <span className="enum-list">
                              {p.enum.map((e) => (
                                <code key={e} className="mono-sm">
                                  {e}
                                </code>
                              ))}
                            </span>
                          )}
                          {!p.description && !p.enum && <span className="muted">—</span>}
                        </td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            ) : (
              <p className="muted">스키마가 정의되지 않았습니다.</p>
            )}
            <p className="subhead">샘플 입력</p>
            <JsonBlock value={a.sample_input} maxHeight={220} />
          </Card>
        </aside>
      </div>

      <div className="agent-details">
        <Card title="소개">
          <p className="prose">{a.description || a.summary || "설명이 없습니다."}</p>
          {a.tags.length > 0 && (
            <div className="tag-row">
              {a.tags.map((t) => (
                <span key={t} className="tag">
                  #{t}
                </span>
              ))}
            </div>
          )}
          <dl className="kv-grid kv-compact">
            <KV label="에이전트 ID">
              <code className="mono-sm">{a.id}</code>
            </KV>
            <KV label="버전">v{a.version ?? 1}</KV>
            <KV label="등록일">{formatDateTime(a.created_at)}</KV>
            <KV label="누적 매출">
              <Money value={a.stats.revenue_usd} />
            </KV>
          </dl>
          <div className="invoke-url">
            <span className="muted small">x402 엔드포인트</span>
            <code className="mono-sm">POST {a.invoke_url}</code>
            <CopyButton text={a.invoke_url} label="URL 복사" />
          </div>
        </Card>

        {a.kind === "python" && a.code && (
          <Card
            title="Python 소스"
            subtitle="격리 샌드박스(네트워크·파일 차단, 허용 모듈만 import)에서 실행됩니다."
            actions={<CopyButton text={a.code} label="코드 복사" />}
          >
            <CodeViewer code={a.code} />
            {a.code_sha256 && (
              <p className="muted small code-hash">
                SHA-256 <Hash value={a.code_sha256} label="코드 해시" head={12} tail={8} />
              </p>
            )}
          </Card>
        )}

        {a.kind === "http" && (
          <Card title="API 엔드포인트" subtitle="마켓이 결제 확인 후 HMAC 서명 헤더와 함께 공급자 API 를 호출합니다.">
            {a.endpoint ? <code className="mono-sm endpoint">{a.endpoint}</code> : <p className="muted">비공개</p>}
            <ul className="bullet small">
              <li>
                <code className="mono-sm">X-Market-Signature</code> = HMAC-SHA256(secret, <code className="mono-sm">{"`${timestamp}.${body}`"}</code>)
              </li>
              <li>
                <code className="mono-sm">X-Market-Timestamp</code>, <code className="mono-sm">X-Market-Agent</code>,{" "}
                <code className="mono-sm">X-Market-Invocation</code>
              </li>
            </ul>
          </Card>
        )}

        <Card title="최근 호출" subtitle="이 에이전트의 최근 유료 호출 10건">
          {a.recent && a.recent.length > 0 ? (
            <div className="table-wrap">
              <table className="table">
                <thead>
                  <tr>
                    <th scope="col">시각</th>
                    <th scope="col">상태</th>
                    <th scope="col" className="num">
                      금액
                    </th>
                    <th scope="col" className="num">
                      실행
                    </th>
                    <th scope="col">경로</th>
                  </tr>
                </thead>
                <tbody>
                  {a.recent.map((r) => (
                    <tr key={r.id}>
                      <td title={formatDateTime(r.created_at)}>{timeAgo(r.created_at)}</td>
                      <td>
                        <InvocationStatusBadge status={r.status} />
                      </td>
                      <td className="num">
                        <Money value={r.amount} />
                      </td>
                      <td className="num">{formatMs(r.duration_ms)}</td>
                      <td>
                        <Badge>{r.client ?? "api"}</Badge>
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          ) : (
            <EmptyState compact icon="⚡" title="아직 호출 기록이 없습니다" description="위 콘솔에서 첫 호출을 해보세요." />
          )}
        </Card>
      </div>
    </div>
  );
}
