// 지출 가드 (/chat/guard): the spend-policy guard built into 대화형 에이전트 — overview, decision log, human approvals,
// policy editor + rule catalog and per-session budgets. Only the signed-in human can change anything here.
import { useCallback, useMemo, type ReactNode } from "react";
import { Link, useSearchParams } from "react-router-dom";
import { api } from "../api";
import { ApprovalInbox } from "../components/guard/ApprovalInbox";
import { BudgetList, budgetTitle } from "../components/guard/BudgetList";
import { DecisionModal } from "../components/guard/DecisionDetail";
import { DecisionList } from "../components/guard/DecisionList";
import { GuardModeBadge } from "../components/guard/GuardBadges";
import { AgentReadOnlyNote, SpendMeter } from "../components/guard/GuardParts";
import { ChannelBreakdown, DecisionSplit, GuardKpis, ViolationBars } from "../components/guard/GuardStats";
import { KillSwitch } from "../components/guard/KillSwitch";
import { CHANNEL_LABEL, labelOf } from "../components/guard/labels";
import { guardLink, type GuardTab } from "../components/guard/links";
import { PolicyEditor } from "../components/guard/PolicyEditor";
import { RuleCatalog } from "../components/guard/RuleCatalog";
import { Hash } from "../components/Hash";
import { Alert, Button, Card, LinkButton, PageLoader, Segmented, Spinner, Tabs, cx } from "../components/ui";
import { useAuth } from "../lib/auth";
import { formatCount } from "../lib/format";
import { useDocumentTitle, usePolling } from "../lib/hooks";
import { useSystem } from "../lib/system";
import type { GuardDecision, GuardOverview, Wallet } from "../types";

const TAB_IDS: GuardTab[] = ["overview", "decisions", "approvals", "policy", "budgets"];
const POLL_MS = 4000;
const LIMITS = [50, 100, 200];

type ResultFilter = "" | "allow" | "approval_required" | "deny";

function isTab(v: string | null): v is GuardTab {
  return !!v && (TAB_IDS as string[]).includes(v);
}

function TabPanel({ id, label, children }: { id: string; label: string; children: ReactNode }) {
  return (
    <div role="tabpanel" id={`guard-panel-${id}`} aria-label={label} className="g-tabpanel">
      {children}
    </div>
  );
}

function countResults(list: GuardDecision[]) {
  const c = { allow: 0, approval: 0, deny: 0 };
  for (const d of list) {
    if (d.result === "allow") c.allow += 1;
    else if (d.result === "deny") c.deny += 1;
    else if (d.result === "approval_required") c.approval += 1;
  }
  return c;
}

// ------------------------------------------------------------------ overview
function OverviewTab({
  overview,
  from,
  onOpenDecision,
  onFilterChannel,
}: {
  overview: GuardOverview;
  from: string | null;
  onOpenDecision: (id: string) => void;
  onFilterChannel: (channel: string) => void;
}) {
  const recent = usePolling(() => api.decisions({ limit: 8 }), [], { interval: POLL_MS });
  const s = overview.stats;
  const policy = overview.wallet?.policy;
  return (
    <div className="g-overview">
      <GuardKpis
        stats={s}
        links={{
          decisions: guardLink({ tab: "decisions", from }),
          allow: guardLink({ tab: "decisions", result: "allow", from }),
          deny: guardLink({ tab: "decisions", result: "deny", from }),
          approvals: guardLink({ tab: "approvals", from }),
        }}
      />
      <div className="g-grid">
        <Card title="결정 분포" subtitle="모든 결제는 서명 직전에 허용 · 사람 승인 · 차단 중 하나로 판단됩니다">
          <DecisionSplit allowed={s.allowed ?? 0} approvals={s.approvals ?? 0} blocked={s.blocked ?? 0} />
          <ol className="g-flow" aria-label="가드 판단 흐름">
            <li>
              <strong>허용</strong> → 보관 키로 EIP-712 서명 → HSP Gateway 온체인 정산
            </li>
            <li>
              <strong>승인 필요</strong> → 서명하지 않고 대기 → 사람이 승인하면 재검사 후 서명(승인된 건은 허용으로 집계)
            </li>
            <li>
              <strong>차단</strong> → 키를 꺼내지 않고 거부 → 아무것도 제출하지 않음
            </li>
          </ol>
        </Card>
        <Card title="지출 한도" subtitle="실행 완료된 결제 기준 누적 (검증된 환불은 다시 반영)">
          <SpendMeter
            label="24시간 지출"
            spent={s.spent_24h_usd}
            limit={s.daily_limit_usd ?? policy?.daily_limit_usd}
            remaining={s.daily_remaining_usd}
            hint="초과 시 DAILY_LIMIT"
          />
          <SpendMeter
            label="30일 지출"
            spent={s.spent_30d_usd}
            limit={s.monthly_limit_usd}
            remaining={s.monthly_remaining_usd}
            hint={s.monthly_limit_usd ? "초과 시 MONTHLY_LIMIT" : undefined}
          />
          <Link className="ext-link small" to={guardLink({ tab: "budgets", from })}>
            대화별 세션 예산 보기 →
          </Link>
        </Card>
        <Card title="위반 코드" subtitle="차단된 결정에서 어긴 규칙">
          <ViolationBars data={s.violation_codes ?? []} />
        </Card>
        <Card title="채널별 결정" subtitle="결제 요청이 들어온 경로 · 채널을 누르면 결정 로그">
          <ChannelBreakdown channels={s.channels ?? []} onSelect={onFilterChannel} />
        </Card>
        <Card
          className="g-span-2"
          title="최근 결정"
          subtitle="눌러서 가드 판단 상세 보기"
          actions={
            <Link className="ext-link small" to={guardLink({ tab: "decisions", from })}>
              결정 로그 →
            </Link>
          }
        >
          {recent.data === null ? (
            recent.error ? (
              <Alert tone="danger" title="최근 결정을 불러오지 못했습니다">
                {recent.error}
              </Alert>
            ) : (
              <Spinner size={14} label="불러오는 중…" />
            )
          ) : (
            <DecisionList
              decisions={recent.data}
              onOpen={onOpenDecision}
              emptyDescription="대화형 에이전트에게 스킬 구매를 요청하면 가드의 모든 판단이 여기에 기록됩니다."
            />
          )}
        </Card>
        <Card className="g-span-2" title="안전 장치" subtitle="에이전트가 할 수 있는 일과 없는 일">
          <AgentReadOnlyNote />
          <ul className="g-bullets">
            <li>지갑 키는 가드가 보관하고 에이전트에게 주지 않습니다.</li>
            <li>정책 위반이면 키를 꺼내지 않으므로 서명 자체가 존재하지 않습니다.</li>
            <li>각 대화는 자기 예산(scope)만 쓸 수 있습니다 — SCOPE_BUDGET.</li>
            <li>킬 스위치를 켜면 모든 서명이 즉시 WALLET_FROZEN 으로 막힙니다.</li>
          </ul>
        </Card>
      </div>
    </div>
  );
}

// ------------------------------------------------------------------ decision log
function DecisionsTab({
  overview,
  params,
  patch,
  focusId,
  onOpenDecision,
}: {
  overview: GuardOverview | null;
  params: URLSearchParams;
  patch: (p: Record<string, string | null>) => void;
  focusId: string | null;
  onOpenDecision: (id: string) => void;
}) {
  const result = (params.get("result") ?? "") as ResultFilter;
  const channel = params.get("channel") ?? "";
  const session = params.get("session") ?? "";
  const scope = params.get("scope") ?? "";
  const limitParam = Number(params.get("limit"));
  const limit = LIMITS.includes(limitParam) ? limitParam : 50;

  const list = usePolling(
    () => api.decisions({ result: result || null, channel: channel || null, session_id: session || null, scope_id: scope || null, limit }),
    [result, channel, session, scope, limit],
    { interval: POLL_MS },
  );
  const rows = Array.isArray(list.data) ? list.data : [];
  const counts = countResults(rows);

  const channelOptions = useMemo(() => {
    const map = new Map<string, string>();
    for (const c of overview?.stats?.channels ?? []) if (c?.channel) map.set(c.channel, c.label || labelOf(CHANNEL_LABEL, c.channel));
    if (channel && !map.has(channel)) map.set(channel, labelOf(CHANNEL_LABEL, channel));
    return [...map.entries()];
  }, [overview, channel]);

  const sessionOptions = useMemo(() => {
    const map = new Map<string, string>();
    for (const b of overview?.budgets ?? []) if (b?.session_id) map.set(b.session_id, budgetTitle(b));
    for (const d of rows) if (d.session_id && !map.has(d.session_id)) map.set(d.session_id, d.session_title || d.session_id);
    if (session && !map.has(session)) map.set(session, session);
    return [...map.entries()];
  }, [overview, rows, session]);

  const filtered = !!(result || channel || session || scope);

  return (
    <div className="stack">
      <div className="g-toolbar" role="group" aria-label="결정 로그 필터">
        <Segmented<ResultFilter>
          label="결과"
          value={result}
          onChange={(v) => patch({ result: v || null })}
          options={[
            { id: "", label: "전체" },
            { id: "allow", label: "허용" },
            { id: "approval_required", label: "승인 필요" },
            { id: "deny", label: "차단" },
          ]}
        />
        <select aria-label="채널" value={channel} onChange={(e) => patch({ channel: e.target.value || null })} className="g-select">
          <option value="">전체 채널</option>
          {channelOptions.map(([id, label]) => (
            <option key={id} value={id}>
              {label}
            </option>
          ))}
        </select>
        <select aria-label="대화 세션" value={session} onChange={(e) => patch({ session: e.target.value || null })} className="g-select">
          <option value="">전체 대화</option>
          {sessionOptions.map(([id, label]) => (
            <option key={id} value={id}>
              {label}
            </option>
          ))}
        </select>
        <select
          aria-label="최대 건수"
          value={limit}
          onChange={(e) => patch({ limit: e.target.value === "50" ? null : e.target.value })}
          className="g-select g-select-sm"
        >
          {LIMITS.map((l) => (
            <option key={l} value={l}>
              최근 {l}건
            </option>
          ))}
        </select>
        {scope && (
          <button type="button" className="chip chip-sm active" onClick={() => patch({ scope: null })} title="예산 범위 필터 해제">
            예산 {scope} ×
          </button>
        )}
        {filtered && (
          <Button size="sm" variant="ghost" onClick={() => patch({ result: null, channel: null, session: null, scope: null })}>
            필터 초기화
          </Button>
        )}
      </div>

      <div className="g-summary-bar" aria-live="polite">
        <span>
          표시 <strong>{formatCount(rows.length)}</strong>건
        </span>
        <span className="g-sum is-allow">허용 {formatCount(counts.allow)}</span>
        <span className="g-sum is-approval">승인 필요 {formatCount(counts.approval)}</span>
        <span className="g-sum is-block">차단 {formatCount(counts.deny)}</span>
        <span className="g-spacer" />
        <span className="muted small">{POLL_MS / 1000}초마다 자동 갱신</span>
        {list.loading && list.data !== null && <Spinner size={12} />}
      </div>

      <div className={cx("g-refetch", list.loading && list.data !== null && "is-refetching")}>
        {list.data === null ? (
          list.error ? (
            <Alert tone="danger" title="결정 로그를 불러오지 못했습니다">
              <p>{list.error}</p>
              <div>
                <Button size="sm" variant="secondary" onClick={() => void list.reload()}>
                  다시 시도
                </Button>
              </div>
            </Alert>
          ) : (
            <PageLoader label="결정 로그를 불러오는 중…" />
          )
        ) : (
          <DecisionList
            decisions={rows}
            onOpen={onOpenDecision}
            highlightId={focusId}
            emptyTitle={filtered ? "조건에 맞는 결정이 없습니다" : "아직 가드 결정이 없습니다"}
            emptyDescription={filtered ? "필터를 바꾸거나 초기화해 보세요." : "에이전트가 결제를 요청하면 모든 판단이 여기에 기록됩니다."}
          />
        )}
      </div>
    </div>
  );
}

// ------------------------------------------------------------------ page
export default function GuardPage() {
  useDocumentTitle("지출 가드");
  const [params, setParams] = useSearchParams();
  const { refreshWallet } = useAuth();
  const { system } = useSystem();
  const tabParam = params.get("tab");
  const approvalId = params.get("approval");
  const decisionId = params.get("decision");
  const from = params.get("from");
  const tab: GuardTab = isTab(tabParam) ? tabParam : approvalId ? "approvals" : decisionId ? "decisions" : "overview";

  const ov = usePolling(() => api.guard(), [], { interval: POLL_MS });
  const overview = ov.data;
  const wallet = overview?.wallet ?? null;
  const pending = overview?.stats?.pending_approvals ?? 0;

  const patch = useCallback(
    (p: Record<string, string | null>) => {
      setParams(
        (prev) => {
          const next = new URLSearchParams(prev);
          for (const [k, v] of Object.entries(p)) {
            if (v) next.set(k, v);
            else next.delete(k);
          }
          return next;
        },
        { replace: true },
      );
    },
    [setParams],
  );

  const openDecision = useCallback((id: string) => patch({ tab, decision: id }), [patch, tab]);

  const onWalletChange = (w: Wallet) => {
    ov.setData((prev) => (prev ? { ...prev, wallet: { ...prev.wallet, ...w } } : prev));
    void ov.refresh();
    void refreshWallet();
  };

  const tabs = [
    { id: "overview" as const, label: "개요" },
    { id: "decisions" as const, label: "결정 로그" },
    {
      id: "approvals" as const,
      label: (
        <>
          승인
          {pending > 0 && (
            <span className="g-tab-count">
              {pending}
              <span className="sr-only">건 대기</span>
            </span>
          )}
        </>
      ),
    },
    { id: "policy" as const, label: "정책" },
    { id: "budgets" as const, label: "예산" },
  ];
  const tabLabel: Record<GuardTab, string> = { overview: "개요", decisions: "결정 로그", approvals: "승인", policy: "정책", budgets: "예산" };

  const backTo = from ? `/chat/${encodeURIComponent(from)}` : "/chat";

  return (
    <div className="container page guard-page">
      <nav className="g-crumb" aria-label="위치">
        <Link to={backTo}>
          <span aria-hidden="true">←</span> 대화형 에이전트{from ? " (대화로 돌아가기)" : ""}
        </Link>
        <span aria-hidden="true">/</span>
        <span aria-current="page">지출 가드</span>
      </nav>

      <header className="page-head g-page-head">
        <div>
          <h1>
            <span aria-hidden="true">🛡</span> 지출 가드
          </h1>
          <p className="page-sub">
            대화형 에이전트에 내장된 지출 정책 가드입니다. 에이전트가 스킬을 살 때마다 지갑이 EIP-712 서명을 하기 <strong>직전에</strong> 한도·세션
            예산·가맹점·만료·빈도를 검사하고, 위반이면 서명하지 않습니다.
          </p>
        </div>
        <div className="page-head-actions g-head-actions">
          <GuardModeBadge mode={overview?.mode ?? system?.hsp.mode} embedded={overview?.embedded ?? system?.hsp.guard?.embedded} />
          <LinkButton to="/policy" size="sm" icon="🧭">
            지출 정책 설정
          </LinkButton>
          <Button variant="secondary" size="sm" icon="↻" onClick={() => void ov.reload()} loading={ov.loading && ov.data !== null}>
            새로고침
          </Button>
        </div>
      </header>

      <KillSwitch wallet={wallet} onChanged={onWalletChange} />
      {wallet && (
        <p className="g-wallet-line">
          보호 중인 지갑 <strong>{wallet.label}</strong> <Hash value={wallet.address} label="지갑 주소" head={8} tail={6} />
          {wallet.policy?.enabled === false && <span className="danger-text"> · 정책 비활성 (모든 결제 거부)</span>}
          <Link to="/wallet" className="ext-link small">
            잔액·호출 내역 →
          </Link>
        </p>
      )}

      <Tabs<GuardTab>
        label="지출 가드 보기"
        value={tab}
        onChange={(id) => patch({ tab: id, decision: null, approval: id === "approvals" ? approvalId : null })}
        tabs={tabs}
        className="g-tabs"
      />

      {ov.data === null && ov.error && tab !== "approvals" && tab !== "decisions" ? (
        <Alert tone="danger" title="가드 정보를 불러오지 못했습니다">
          <p>{ov.error}</p>
          <div>
            <Button size="sm" variant="secondary" onClick={() => void ov.reload()}>
              다시 시도
            </Button>
          </div>
        </Alert>
      ) : (
        <TabPanel id={tab} label={tabLabel[tab]}>
          {tab === "overview" &&
            (overview ? (
              <OverviewTab overview={overview} from={from} onOpenDecision={openDecision} onFilterChannel={(c) => patch({ tab: "decisions", channel: c })} />
            ) : (
              <PageLoader label="가드 개요를 불러오는 중…" />
            ))}

          {tab === "decisions" && <DecisionsTab overview={overview} params={params} patch={patch} focusId={decisionId} onOpenDecision={openDecision} />}

          {tab === "approvals" && (
            <div className="stack">
              <Alert tone="warning" title="사람 승인">
                <p>
                  승인 기준을 넘는 결제는 서명하지 않고 여기서 기다립니다. <strong>승인</strong>하면 가드가 정책을 다시 검사한 뒤(다른 위반이 있으면
                  차단) 보관 키로 서명해 HSP Gateway 에 제출하고, <strong>거절</strong>하면 서명 없이 끝납니다. 대화 에이전트는 이 결정을 대신할 수
                  없습니다.
                </p>
              </Alert>
              <ApprovalInbox highlightId={approvalId} onOpenDecision={openDecision} onChanged={() => void ov.refresh()} />
            </div>
          )}

          {tab === "policy" &&
            (overview && wallet?.policy ? (
              <>
              <Alert tone="info" title="말로 정하기 · 스킬 범위 · 결제 경로 · 시간대">
                자연어로 정책을 정하고, 스킬·카테고리별 허용/승인/금지와 결제 경로·시간대를 미리보기와 함께 설정하려면{" "}
                <Link to="/policy">지출 정책</Link> 페이지를 쓰세요. 이 탭은 기존 한도·가맹점·안전장치 항목을 직접 고칩니다.
              </Alert>
              <div className="g-policy-layout">
                <Card title="지출 정책" subtitle="저장하면 다음 서명 요청부터 적용됩니다 · 바꾼 항목만 PUT 으로 보냅니다">
                  <PolicyEditor wallet={wallet} merchants={overview.merchants ?? []} defaultPolicy={overview.default_policy} onSaved={onWalletChange} />
                </Card>
                <Card title="규칙 카탈로그" subtitle="가드가 서명 전에 검사하는 규칙과 지금 정책 값">
                  <RuleCatalog rules={overview.rules ?? []} policy={wallet.policy} />
                </Card>
              </div>
              </>
            ) : (
              <PageLoader label="정책을 불러오는 중…" />
            ))}

          {tab === "budgets" &&
            (overview ? (
              <Card title="예산 범위 (scope)" subtitle="대화마다 전용 예산이 있고, 누적 결제가 예산을 넘으면 서명 전에 SCOPE_BUDGET 으로 차단됩니다">
                <BudgetList
                  budgets={overview.budgets ?? []}
                  currentSessionId={from}
                  onShowDecisions={(b) =>
                    patch(b.session_id ? { tab: "decisions", session: b.session_id, scope: null } : { tab: "decisions", scope: b.scope_id, session: null })
                  }
                />
              </Card>
            ) : (
              <PageLoader label="예산을 불러오는 중…" />
            ))}
        </TabPanel>
      )}

      <DecisionModal id={decisionId} onClose={() => patch({ decision: null })} gatewayUrl={overview?.gateway_url} showLogLink={tab !== "decisions"} />
    </div>
  );
}
