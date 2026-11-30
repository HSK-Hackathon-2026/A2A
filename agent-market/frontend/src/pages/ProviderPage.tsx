// 공급자·정산: my agents (status toggle), market ledger, on-chain settlement payouts.
import { useState } from "react";
import { Link, useNavigate } from "react-router-dom";
import { api, errorMessage } from "../api";
import { AgentIcon } from "../components/AgentCard";
import { Hash, TxHash } from "../components/Hash";
import { Money } from "../components/Money";
import { KindBadge, SettlementBadge } from "../components/StatusBadge";
import { Alert, Button, Card, EmptyState, LinkButton, PageLoader, Stat, Toggle } from "../components/ui";
import { useAuth } from "../lib/auth";
import { formatCount, formatDateTime, formatMs, formatPercent, timeAgo } from "../lib/format";
import { useAsync, useDocumentTitle } from "../lib/hooks";
import { useToast } from "../lib/toast";
import type { AgentDetail, Settlement } from "../types";

function MyAgentRow({ agent, onChanged }: { agent: AgentDetail; onChanged: () => void }) {
  const toast = useToast();
  const [busy, setBusy] = useState(false);
  const active = agent.status === "active";
  const toggle = async (on: boolean) => {
    setBusy(true);
    try {
      await api.patchAgent(agent.id, { status: on ? "active" : "disabled" });
      toast.success(on ? `${agent.name} 판매를 재개했습니다` : `${agent.name} 판매를 중지했습니다 (마켓에서 숨김)`);
      onChanged();
    } catch (e) {
      toast.error(errorMessage(e));
    } finally {
      setBusy(false);
    }
  };
  return (
    <tr className={active ? undefined : "row-muted"}>
      <td>
        <Link to={`/agents/${encodeURIComponent(agent.id)}`} className="cell-agent">
          <AgentIcon icon={agent.icon} size="sm" /> <span>{agent.name}</span>
        </Link>
      </td>
      <td>
        <KindBadge kind={agent.kind} />
      </td>
      <td>{agent.price_summary}</td>
      <td className="num">{formatCount(agent.stats.calls)}</td>
      <td className="num">{formatPercent(agent.stats.success_rate)}</td>
      <td className="num">{formatMs(agent.stats.avg_ms)}</td>
      <td className="num">
        <Money value={agent.stats.revenue_usd} strong />
      </td>
      <td>
        <span className="toggle-cell">
          <Toggle checked={active} onChange={toggle} disabled={busy} label={`${agent.name} 판매 상태`} />
          <span className={active ? "success-text small" : "muted small"}>{active ? "판매 중" : "중지"}</span>
        </span>
      </td>
    </tr>
  );
}

function SettlementTable({ rows }: { rows: Settlement[] }) {
  if (!rows.length) return <EmptyState compact icon="🏦" title="아직 정산 기록이 없습니다" description="‘정산 실행’을 누르면 미정산 매출이 공급자 지갑으로 온체인 지급됩니다." />;
  return (
    <div className="table-wrap">
      <table className="table">
        <thead>
          <tr>
            <th scope="col">시각</th>
            <th scope="col">공급자</th>
            <th scope="col" className="num">
              지급액
            </th>
            <th scope="col" className="num">
              건수
            </th>
            <th scope="col">상태</th>
            <th scope="col">트랜잭션</th>
          </tr>
        </thead>
        <tbody>
          {rows.map((s) => (
            <tr key={s.id}>
              <td title={formatDateTime(s.created_at)}>{timeAgo(s.created_at)}</td>
              <td>{s.provider_name ?? s.provider_id}</td>
              <td className="num">
                <Money value={s.amount} strong />
              </td>
              <td className="num">{s.entries ?? "—"}</td>
              <td>
                <SettlementBadge status={s.status} />
                {s.error && <span className="danger-text small"> {s.error}</span>}
              </td>
              <td>{s.tx_hash ? <TxHash hash={s.tx_hash} label="정산 트랜잭션" /> : <span className="muted">—</span>}</td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}

export default function ProviderPage() {
  useDocumentTitle("공급자·정산");
  const { user, loading, isAdmin } = useAuth();
  const toast = useToast();
  const navigate = useNavigate();
  // the ledger needs a login: the operator sees every provider, everyone else only the providers they own
  const ledger = useAsync(() => api.ledger(), [user?.id], !!user);
  const dash = useAsync(() => api.providerDashboard(), [user?.id], !!user);
  const [settling, setSettling] = useState(false);
  const [settleResult, setSettleResult] = useState<Settlement[] | null>(null);

  const settle = async () => {
    if (!user) {
      navigate("/login?next=/provider");
      return;
    }
    setSettling(true);
    try {
      const r = await api.runSettlement();
      setSettleResult(r);
      if (r.length === 0) toast.info("지급할 미정산 금액이 없습니다 (공급자별 $0.01 이상부터 지급)");
      else toast.success(`${r.length}개 공급자에게 정산을 실행했습니다`);
      void ledger.reload();
      void dash.reload();
    } catch (e) {
      toast.error(errorMessage(e));
    } finally {
      setSettling(false);
    }
  };

  const totals = ledger.data?.totals;

  return (
    <div className="container page provider-page">
      <header className="page-head">
        <div>
          <h1>공급자·정산</h1>
          <p className="page-sub">
            호출 매출은 마켓 treasury 에 HSP 로 입금되고, 수수료 10% 를 뺀 순매출이 공급자 정산 지갑으로 온체인 지급됩니다. 지급도 지출 가드 정책(등록된
            정산 주소만 허용)을 통과해야 서명됩니다.
          </p>
        </div>
        <div className="page-head-actions">
          {isAdmin ? (
            <Button onClick={settle} loading={settling} icon="🏦" size="lg">
              정산 실행
            </Button>
          ) : (
            <p className="small muted settle-note">
              정산 실행은 운영자(admin) 계정만 할 수 있습니다.
              {!user && (
                <>
                  {" "}
                  <Link to="/login?next=/provider">로그인</Link>
                </>
              )}
            </p>
          )}
        </div>
      </header>

      <section className="kpi-strip kpi-strip-flat" aria-label="정산 요약">
        <Stat label="정산 대상 호출" value={totals ? formatCount(totals.calls) : "—"} />
        <Stat label="총 결제액 (gross)" value={totals ? <Money value={totals.gross} /> : "—"} />
        <Stat label="플랫폼 수수료" value={totals ? <Money value={totals.fees} /> : "—"} />
        <Stat label="미정산 순매출" value={totals ? <Money value={totals.unsettled} /> : "—"} tone="accent" />
      </section>

      {settleResult && (
        <Card className="settle-result" title="온체인 정산 지급 결과" actions={<Button size="sm" variant="ghost" onClick={() => setSettleResult(null)}>닫기</Button>}>
          {settleResult.length === 0 ? (
            <p className="muted">지급할 미정산 금액이 없습니다.</p>
          ) : (
            <ul className="settle-list">
              {settleResult.map((s) => (
                <li key={s.id} className={`settle-item is-${s.status}`}>
                  <div>
                    <strong>{s.provider_name ?? s.provider_id}</strong>
                    <span className="muted small"> · {s.entries ?? 0}건</span>
                  </div>
                  <Money value={s.amount} strong />
                  <SettlementBadge status={s.status} />
                  {s.tx_hash ? <TxHash hash={s.tx_hash} label="정산 트랜잭션" /> : <span className="danger-text small">{s.error ?? "—"}</span>}
                </li>
              ))}
            </ul>
          )}
        </Card>
      )}

      <Card
        title="내 에이전트"
        subtitle="판매 상태를 끄면 마켓 목록과 호출에서 제외됩니다."
        actions={
          <LinkButton to="/publish" size="sm" icon="＋">
            새 에이전트 등록
          </LinkButton>
        }
      >
        {loading ? (
          <PageLoader />
        ) : !user ? (
          <EmptyState
            compact
            icon="🔐"
            title="로그인하면 내 에이전트와 매출을 볼 수 있습니다"
            description="데모 공급자 계정: provider / provider1234"
            action={<LinkButton to="/login?next=/provider">로그인</LinkButton>}
          />
        ) : dash.loading && !dash.data ? (
          <PageLoader />
        ) : dash.error ? (
          <Alert tone="danger">{dash.error}</Alert>
        ) : dash.data && dash.data.agents.length > 0 ? (
          <>
            <div className="table-wrap">
              <table className="table">
                <thead>
                  <tr>
                    <th scope="col">에이전트</th>
                    <th scope="col">유형</th>
                    <th scope="col">가격</th>
                    <th scope="col" className="num">
                      호출
                    </th>
                    <th scope="col" className="num">
                      성공률
                    </th>
                    <th scope="col" className="num">
                      평균
                    </th>
                    <th scope="col" className="num">
                      매출(단가 기준)
                    </th>
                    <th scope="col">판매</th>
                  </tr>
                </thead>
                <tbody>
                  {dash.data.agents.map((a) => (
                    <MyAgentRow key={a.id} agent={a} onChanged={() => void dash.reload()} />
                  ))}
                </tbody>
              </table>
            </div>
            {dash.data.ledger.map((l) => (
              <div key={l.provider_id} className="my-ledger">
                <span>
                  <strong>{l.provider_name}</strong> 정산 지갑 <Hash value={l.payout_address} label="정산 주소" />
                </span>
                <span>
                  미정산 <Money value={l.unsettled} strong />
                </span>
                <span>
                  정산 완료 <Money value={l.settled} />
                </span>
                <span className="muted small">
                  {l.calls}건 · 수수료 <Money value={l.fees} />
                </span>
              </div>
            ))}
          </>
        ) : (
          <EmptyState
            compact
            icon="🛠️"
            title="아직 등록한 에이전트가 없습니다"
            description="Python 코드나 API 엔드포인트로 첫 에이전트를 등록해 보세요."
            action={<LinkButton to="/publish">에이전트 등록</LinkButton>}
          />
        )}
      </Card>

      <Card
        title="공급자별 원장"
        subtitle={ledger.data?.scope === "all" ? "모든 공급자의 매출·수수료·정산 현황 (운영자 보기)" : "내가 운영하는 공급자의 매출·수수료·정산 현황"}
      >
        {!user && !loading ? (
          <EmptyState
            compact
            icon="🔒"
            title="로그인이 필요합니다"
            description="원장은 로그인한 공급자에게 자기 매출만, 운영자에게 전체가 보입니다."
            action={<LinkButton to="/login?next=/provider">로그인</LinkButton>}
          />
        ) : ledger.loading && !ledger.data ? (
          <PageLoader />
        ) : ledger.error ? (
          <Alert tone="danger">{ledger.error}</Alert>
        ) : ledger.data && ledger.data.providers.length > 0 ? (
          <div className="table-wrap">
            <table className="table">
              <thead>
                <tr>
                  <th scope="col">공급자</th>
                  <th scope="col">정산 지갑</th>
                  <th scope="col" className="num">
                    호출
                  </th>
                  <th scope="col" className="num">
                    결제액
                  </th>
                  <th scope="col" className="num">
                    수수료
                  </th>
                  <th scope="col" className="num">
                    순매출
                  </th>
                  <th scope="col" className="num">
                    미정산
                  </th>
                  <th scope="col" className="num">
                    정산 완료
                  </th>
                </tr>
              </thead>
              <tbody>
                {ledger.data.providers.map((p) => (
                  <tr key={p.provider_id}>
                    <th scope="row">{p.provider_name ?? p.provider_id}</th>
                    <td>
                      <Hash value={p.payout_address} label="정산 주소" />
                    </td>
                    <td className="num">{formatCount(p.calls)}</td>
                    <td className="num">
                      <Money value={p.gross} />
                    </td>
                    <td className="num muted">
                      <Money value={p.fees} />
                    </td>
                    <td className="num">
                      <Money value={p.net} />
                    </td>
                    <td className="num">
                      <Money value={p.unsettled} strong />
                    </td>
                    <td className="num">
                      <Money value={p.settled} />
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        ) : (
          <EmptyState compact icon="📒" title="아직 원장 기록이 없습니다" description="유료 호출이 성공하면 공급자별 매출이 쌓입니다." />
        )}
      </Card>

      <Card title="정산 기록" subtitle="treasury → 공급자 정산 지갑 온체인 지급 내역">
        {ledger.data ? (
          <SettlementTable rows={ledger.data.settlements} />
        ) : !user && !loading ? (
          <p className="muted small">로그인하면 내 공급자의 정산 기록이 보입니다.</p>
        ) : ledger.error ? (
          <Alert tone="danger">{ledger.error}</Alert>
        ) : (
          <PageLoader />
        )}
      </Card>
    </div>
  );
}
