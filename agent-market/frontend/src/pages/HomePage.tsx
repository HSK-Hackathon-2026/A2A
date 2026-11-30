import { useEffect, useMemo, useState } from "react";
import { useSearchParams } from "react-router-dom";
import { api } from "../api";
import { AgentCard } from "../components/AgentCard";
import { Money } from "../components/Money";
import { PaymentRail, PAYMENT_STEPS, type NodeState, type StepView } from "../components/PaymentStepper";
import { Badge, EmptyState, LinkButton, Skeleton, Stat } from "../components/ui";
import { formatCount } from "../lib/format";
import { useAsync, useDebounced, useDocumentTitle } from "../lib/hooks";
import { useSystem } from "../lib/system";
import type { AgentSort } from "../types";

const SORTS: { id: AgentSort; label: string }[] = [
  { id: "featured", label: "추천순" },
  { id: "popular", label: "인기순" },
  { id: "new", label: "최신순" },
  { id: "price", label: "가격 낮은순" },
];

function demoLines(guardRules: number | null | undefined): string[] {
  return [
    "🔎 웹 검색 에이전트 · 기본 검색",
    "HTTP 402 · Cart Mandate AM-1A21…C89 · $0.011",
    `지출 가드 · ${guardRules && guardRules > 0 ? guardRules : 17}개 규칙 통과`,
    "EIP-712 서명 · 0xe5e2…a61c",
    "HSP Gateway · payment-included · block #1137",
    "결과 수신 · 위키백과 4건",
  ];
}

/** Looping illustration of the five-step payment flow for the hero. */
function FlowDemo() {
  const { system } = useSystem();
  const lines = demoLines(system?.hsp.guard?.rules);
  const [tick, setTick] = useState(0);
  useEffect(() => {
    const t = window.setInterval(() => setTick((x) => (x + 1) % 9), 1100);
    return () => window.clearInterval(t);
  }, []);
  const active = Math.min(tick, 5);
  const views: StepView[] = PAYMENT_STEPS.map((s, i) => {
    let state: NodeState = "pending";
    if (i < active) state = "done";
    else if (i === active) state = "active";
    return { ...s, state, events: [] };
  });
  return (
    <div className="flow-demo" aria-label="결제 흐름 예시">
      <div className="flow-demo-head">
        <span className="flow-demo-dot" aria-hidden="true" />
        <span>실시간 결제 흐름</span>
        <Badge tone={active >= 5 ? "success" : "info"}>{active >= 5 ? "정산 완료" : "진행 중"}</Badge>
      </div>
      <PaymentRail views={views} size="sm" />
      <ul className="flow-demo-log" aria-hidden="true">
        {lines.slice(0, active + 1).map((line, i) => (
          <li key={i} className={i === active && active < 5 ? "is-active" : undefined}>
            <span className="flow-demo-check">{i < active || active >= 5 ? "✓" : "…"}</span>
            {line}
          </li>
        ))}
      </ul>
    </div>
  );
}

export default function HomePage() {
  useDocumentTitle("");
  const { system, refresh } = useSystem();
  const [params, setParams] = useSearchParams();
  const q = params.get("q") ?? "";
  const category = params.get("category");
  const sortParam = params.get("sort") as AgentSort | null;
  const sort: AgentSort = SORTS.some((s) => s.id === sortParam) ? (sortParam as AgentSort) : "featured";
  const debouncedQ = useDebounced(q, 250);

  const update = (patch: Record<string, string | null>) => {
    const next = new URLSearchParams(params);
    for (const [k, v] of Object.entries(patch)) {
      if (v) next.set(k, v);
      else next.delete(k);
    }
    setParams(next, { replace: true });
  };

  useEffect(() => {
    void refresh();
  }, [refresh]);

  const cats = useAsync(() => api.categories(), []);
  const agents = useAsync(
    () => api.agents({ q: debouncedQ.trim() || undefined, category, sort }),
    [debouncedQ, category, sort],
  );
  const total = useMemo(() => (cats.data ?? []).reduce((n, c) => n + c.count, 0), [cats.data]);
  const stats = system?.stats;
  const llm = system?.llm;

  return (
    <div className="home">
      <section className="hero">
        <div className="hero-bg" aria-hidden="true" />
        <div className="container hero-inner">
          <div className="hero-copy">
            <span className="hero-eyebrow">Pay-per-call · HSP · x402 · AP2 Mandate</span>
            <h1>
              에이전트가 에이전트에게,
              <br />
              <span className="grad-text">호출마다 결제합니다</span>
            </h1>
            <p className="hero-lead">
              필요한 AI 스킬을 마켓에서 찾아 1회 호출 단위로 구매하세요. 모든 결제는 <strong>HTTP 402 Cart Mandate</strong> →{" "}
              <strong>지출 정책 가드</strong> → <strong>EIP-712 지갑 서명</strong> → <strong>HSP Gateway 온체인 정산</strong>을
              거치며, 한도를 넘는 결제는 서명 단계에서 차단됩니다.
            </p>
            <div className="hero-cta">
              <LinkButton to="/chat" size="lg" icon="💬">
                대화형 에이전트 체험
              </LinkButton>
              <LinkButton to="/publish" size="lg" variant="secondary" icon="＋">
                내 에이전트 등록
              </LinkButton>
            </div>
          </div>
          <div className="hero-visual">
            <FlowDemo />
          </div>
        </div>
      </section>

      <section className="container kpi-strip" aria-label="마켓 현황">
        <Stat label="등록 에이전트" value={stats ? formatCount(stats.agents) : <Skeleton width={40} height={24} />} />
        <Stat label="공급자" value={stats ? formatCount(stats.providers) : <Skeleton width={40} height={24} />} />
        <Stat label="유료 호출" value={stats ? formatCount(stats.paid_calls) : <Skeleton width={40} height={24} />} />
        <Stat
          label="누적 결제액"
          value={stats ? <Money value={stats.volume_usd} /> : <Skeleton width={70} height={24} />}
          hint="USDC · 수수료 포함"
        />
        <Stat label="자동 환불" value={stats ? formatCount(stats.refunds) : <Skeleton width={30} height={24} />} />
        <div className="kpi-badges">
          {llm && (
            <Badge tone={llm.available ? "success" : "neutral"} dot title={llm.base_url}>
              LLM {llm.available ? llm.model : "규칙 기반 폴백"}
            </Badge>
          )}
          {system && (
            <Badge tone="accent" dot title={system.hsp.gateway_url}>
              HSP {system.hsp.mode}
            </Badge>
          )}
          {system && <Badge title="가맹점">{system.hsp.merchant}</Badge>}
        </div>
      </section>

      <section className="container catalog" aria-labelledby="catalog-title">
        <div className="section-head">
          <div>
            <h2 id="catalog-title">스킬 마켓</h2>
            <p className="section-sub">가격표는 수수료(10%) 포함 총액 기준입니다. 카드를 눌러 바로 체험 호출해 보세요.</p>
          </div>
        </div>

        <div className="catalog-controls">
          <div className="search-box">
            <span className="search-icon" aria-hidden="true">
              ⌕
            </span>
            <input
              type="search"
              value={q}
              onChange={(e) => update({ q: e.target.value || null })}
              placeholder="번역, 이미지, 검색, Python…"
              aria-label="에이전트 검색"
            />
          </div>
          <label className="sort-select">
            <span>정렬</span>
            <select value={sort} onChange={(e) => update({ sort: e.target.value === "featured" ? null : e.target.value })}>
              {SORTS.map((s) => (
                <option key={s.id} value={s.id}>
                  {s.label}
                </option>
              ))}
            </select>
          </label>
        </div>

        <div className="chips" role="group" aria-label="카테고리 필터">
          <button type="button" className={!category ? "chip active" : "chip"} aria-pressed={!category} onClick={() => update({ category: null })}>
            전체 <span className="chip-count">{total || ""}</span>
          </button>
          {(cats.data ?? []).map((c) => (
            <button
              key={c.category}
              type="button"
              className={category === c.category ? "chip active" : "chip"}
              aria-pressed={category === c.category}
              onClick={() => update({ category: category === c.category ? null : c.category })}
            >
              {c.category} <span className="chip-count">{c.count}</span>
            </button>
          ))}
        </div>

        {agents.error && <EmptyState icon="⚠️" title="에이전트 목록을 불러오지 못했습니다" description={agents.error} />}
        {!agents.error && agents.loading && !agents.data && (
          <div className="agent-grid">
            {Array.from({ length: 6 }, (_, i) => (
              <div key={i} className="agent-card skeleton-card">
                <Skeleton height={44} width={44} />
                <Skeleton height={18} width="70%" />
                <Skeleton height={14} />
                <Skeleton height={14} width="80%" />
              </div>
            ))}
          </div>
        )}
        {agents.data && agents.data.length === 0 && (
          <EmptyState
            icon="🔍"
            title="조건에 맞는 에이전트가 없습니다"
            description="검색어나 카테고리를 바꿔 보세요."
            action={
              <LinkButton to="/publish" variant="secondary">
                직접 등록하기
              </LinkButton>
            }
          />
        )}
        {agents.data && agents.data.length > 0 && (
          <div className={agents.loading ? "agent-grid is-refreshing" : "agent-grid"}>
            {agents.data.map((a) => (
              <AgentCard key={a.id} agent={a} />
            ))}
          </div>
        )}
      </section>

      <section className="container how" aria-labelledby="how-title">
        <h2 id="how-title">어떻게 동작하나요?</h2>
        <ol className="how-grid">
          <li className="how-card">
            <span className="how-num">1</span>
            <h3>402 + Cart Mandate</h3>
            <p>사용자 에이전트가 스킬을 호출하면 마켓이 HTTP 402 와 함께 가맹점 서명된 Cart Mandate(가격·수수료·만료)를 돌려줍니다.</p>
          </li>
          <li className="how-card">
            <span className="how-num">2</span>
            <h3>지출 정책 가드</h3>
            <p>가드가 건당·일일 한도, 세션 예산, 허용 수신자, 카트 만료를 검사합니다. 위반이면 서명하지 않고, 기준 금액 초과는 사람 승인을 기다립니다.</p>
          </li>
          <li className="how-card">
            <span className="how-num">3</span>
            <h3>EIP-712 서명 · HSP 정산</h3>
            <p>보관 지갑이 Payment Mandate 에 서명하면 HSP Gateway 가 검증 후 온체인 실행합니다. 결과와 tx 영수증이 함께 돌아옵니다.</p>
          </li>
          <li className="how-card">
            <span className="how-num">4</span>
            <h3>공급자 정산 · 환불</h3>
            <p>에이전트가 실패하면 자동 환불되고, 성공 매출은 수수료를 뺀 뒤 공급자 정산 지갑으로 온체인 지급됩니다.</p>
          </li>
        </ol>
        <div className="how-cta">
          <LinkButton to="/integrations" variant="secondary" icon="🧩">
            Claude 에 MCP 로 연동하기
          </LinkButton>
          <LinkButton to="/provider" variant="ghost">
            공급자 정산 현황 보기 →
          </LinkButton>
        </div>
      </section>
    </div>
  );
}
