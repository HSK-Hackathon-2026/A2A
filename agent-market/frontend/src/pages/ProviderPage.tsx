// 공급자·정산: my agents (status toggle), market ledger, on-chain settlement payouts.
import { useState } from "react";
import { Link, useNavigate } from "react-router-dom";
import { api, errorMessage } from "../api";
import { AgentIcon } from "../components/AgentCard";
import { Hash, TxHash } from "../components/Hash";
import { Money } from "../components/Money";
import { ReviewItem, Stars } from "../components/Reviews";
import { KindBadge, SettlementBadge } from "../components/StatusBadge";
import { TierBadge, holdText } from "../components/TierBadge";
import { Alert, Badge, Button, Card, EmptyState, LinkButton, PageLoader, Stat, Toggle, type Tone } from "../components/ui";
import { useAuth } from "../lib/auth";
import {
  formatCount,
  formatDateTime,
  formatDuration,
  formatMs,
  formatPercent,
  formatUsd,
  timeAgo,
  toNumber,
} from "../lib/format";
import { useAsync, useDocumentTitle, useNow } from "../lib/hooks";
import { useToast } from "../lib/toast";
import type { AgentDetail, Dispute, DisputeAction, DisputeStatus, ProviderPayout, Review, Settlement } from "../types";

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

function releaseIn(iso: string, now: number): string {
  const t = new Date(iso).getTime();
  if (Number.isNaN(t)) return "—";
  const sec = (t - now) / 1000;
  return sec <= 60 ? "곧 풀림" : `${formatDuration(Math.ceil(sec / 60) * 60)} 후`;
}

function PayoutBlock({ payout: p, name, now }: { payout: ProviderPayout; name: string; now: number }) {
  const c = p.credit;
  const held = p.held ?? [];
  const disputed = p.disputed ?? [];
  return (
    <section className="payout" aria-label={`${name} 정산 대기`}>
      <div className="payout-head">
        <strong>{name}</strong>
        <TierBadge tier={c?.tier ?? (p.exempt ? "PLATFORM" : null)} />
        {!p.exempt && c && (
          <span className="muted small">
            1회 가격 상한 <Money value={c.max_price_usd} /> · 정산 보류 {holdText(c.hold_hours)}
          </span>
        )}
      </div>
      {p.exempt ? (
        <p className="muted small">마켓이 직접 운영하는 판매자라 정산 보류 없이 미정산 매출 전액을 다음 정산 때 지급합니다.</p>
      ) : (
        <>
          <div className="payout-amounts">
            <Stat label="지금 받을 수 있음" value={<Money value={p.releasable_usd} />} tone="accent" hint="다음 정산 때 지급" />
            <Stat label="보류 중" value={<Money value={p.held_usd} />} hint={`등급 보류 시간 ${holdText(c?.hold_hours)}`} />
            <Stat
              label="나쁜 리뷰로 보류"
              value={<Money value={p.disputed_usd} />}
              tone={(toNumber(p.disputed_usd) ?? 0) > 0 ? "danger" : undefined}
              hint="2점 이하 리뷰를 받은 결제"
            />
          </div>
          {held.length > 0 && (
            <div className="payout-list">
              <p className="payout-list-title">보류 중 · {formatCount(held.length)}건</p>
              <div className="table-wrap">
                <table className="table">
                  <thead>
                    <tr>
                      <th scope="col">호출</th>
                      <th scope="col" className="num">
                        금액
                      </th>
                      <th scope="col">풀리는 때</th>
                    </tr>
                  </thead>
                  <tbody>
                    {held.map((h) => (
                      <tr key={h.invocation_id}>
                        <td>
                          <Hash value={h.invocation_id} label="호출 ID" head={8} tail={4} />
                        </td>
                        <td className="num">
                          <Money value={h.amount} />
                        </td>
                        <td>
                          {formatDateTime(h.release_at)} <span className="muted small">· {releaseIn(h.release_at, now)}</span>
                        </td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            </div>
          )}
          {disputed.length > 0 && (
            <div className="payout-list">
              <p className="payout-list-title">나쁜 리뷰로 보류 · {formatCount(disputed.length)}건</p>
              <div className="table-wrap">
                <table className="table">
                  <thead>
                    <tr>
                      <th scope="col">호출</th>
                      <th scope="col" className="num">
                        금액
                      </th>
                    </tr>
                  </thead>
                  <tbody>
                    {disputed.map((d) => (
                      <tr key={d.invocation_id}>
                        <td>
                          <Hash value={d.invocation_id} label="호출 ID" head={8} tail={4} />
                          {d.refund && d.refund !== "blocked" && (
                            <>
                              {" "}
                              <Badge tone="info">환불 진행 중</Badge>
                            </>
                          )}
                        </td>
                        <td className="num">
                          <Money value={d.amount} />
                        </td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            </div>
          )}
        </>
      )}
    </section>
  );
}

/** Operator queue: reviews held for a human look (suspected hidden instructions in the reason). */
function HeldReviewQueue({ refreshKey, onChanged }: { refreshKey: number; onChanged: () => void }) {
  const toast = useToast();
  const held = useAsync(() => api.heldReviews(), [refreshKey]);
  const [busy, setBusy] = useState<{ id: string; action: "accept" | "drop" } | null>(null);

  const decide = async (r: Review, accept: boolean) => {
    setBusy({ id: r.id, action: accept ? "accept" : "drop" });
    try {
      await (accept ? api.acceptReview(r.id) : api.dropReview(r.id));
      toast.success(accept ? "리뷰를 기록했습니다" : "리뷰를 버렸습니다");
    } catch (e) {
      toast.error(errorMessage(e));
    } finally {
      setBusy(null);
      onChanged(); // reloads this queue, the dispute queue and the payout card
    }
  };

  return (
    <Card
      title="확인 대기 리뷰"
      subtitle="리뷰 이유에 숨긴 지시문이 의심돼 보류된 리뷰입니다. 기록하면 판매자 신용에 반영되고, 버리면 반영되지 않습니다."
      actions={
        <Button size="sm" variant="ghost" onClick={() => void held.reload()} loading={held.loading && !!held.data}>
          새로고침
        </Button>
      }
    >
      {held.error ? (
        <Alert tone="danger">{held.error}</Alert>
      ) : !held.data ? (
        <PageLoader />
      ) : held.data.length === 0 ? (
        <EmptyState compact title="확인할 리뷰가 없습니다" />
      ) : (
        <ul className="review-list">
          {held.data.map((r) => (
            <ReviewItem key={r.id} review={r}>
              <div className="review-admin">
                <span className="small muted">
                  에이전트 <Link to={`/agents/${encodeURIComponent(r.agent_id)}`}>{r.agent_id}</Link>
                </span>
                {r.flags.length > 0 && (
                  <span className="code-chips">
                    {r.flags.map((f) => (
                      <code key={f} className="chip-code warn">
                        {f}
                      </code>
                    ))}
                  </span>
                )}
                <span className="review-admin-actions">
                  <Button
                    size="sm"
                    variant="success"
                    loading={busy?.id === r.id && busy.action === "accept"}
                    disabled={!!busy}
                    onClick={() => void decide(r, true)}
                  >
                    기록
                  </Button>
                  <Button
                    size="sm"
                    variant="danger"
                    loading={busy?.id === r.id && busy.action === "drop"}
                    disabled={!!busy}
                    onClick={() => void decide(r, false)}
                  >
                    버림
                  </Button>
                </span>
              </div>
            </ReviewItem>
          ))}
        </ul>
      )}
    </Card>
  );
}

const DISPUTE_STATE: Record<DisputeStatus, { label: string; tone: Tone }> = {
  approval: { label: "가드에서 사람 승인 대기", tone: "warning" },
  unconfirmed: { label: "환불 거래 전송됨, 블록 확인 대기", tone: "info" },
  unknown: { label: "환불 결과 확인 필요", tone: "warning" },
  sending: { label: "환불 결과 확인 필요", tone: "warning" },
  blocked: { label: "환불이 거절됨 — 다시 시도 가능", tone: "danger" },
  done: { label: "환불 완료", tone: "success" },
};

function disputeState(status: DisputeStatus | null): { label: string; tone: Tone } {
  return status ? (DISPUTE_STATE[status] ?? { label: status, tone: "neutral" }) : { label: "결정 전", tone: "neutral" };
}

/** Actions that ask first: what the operator is about to do, and the button that does it. */
const DISPUTE_CONFIRM: Partial<Record<DisputeAction, { question: (d: Dispute) => string; label: string }>> = {
  refund: { question: (d) => `구매자에게 ${formatUsd(d.refund_usd)} 전액을 돌려줄까요?`, label: "환불" },
  sent: { question: () => "구매자가 환불받은 것을 확인했나요?", label: "환불됨으로 정리" },
  "not-sent": { question: () => "송금이 나가지 않은 것을 확인했나요?", label: "안 나감으로 정리" },
};

/** Operator queue: payments a bad review (score ≤ 2) keeps back from the seller — refund the buyer or pay the seller. */
function DisputeQueue({ refreshKey, onChanged }: { refreshKey: number; onChanged: () => void }) {
  const toast = useToast();
  const list = useAsync(() => api.disputes(), [refreshKey]);
  const [busy, setBusy] = useState<{ id: string; action: DisputeAction } | null>(null);
  const [confirming, setConfirming] = useState<{ id: string; action: DisputeAction } | null>(null);

  const act = async (d: Dispute, action: DisputeAction) => {
    setBusy({ id: d.invocation_id, action });
    try {
      const res = await api.decideDispute(d.invocation_id, action);
      const status = ("dispute" in res ? res.dispute : res).status;
      if (action === "release") toast.success("판매자에게 지급하기로 했습니다 — 보류 시간이 지나면 정산됩니다");
      else if (action === "not-sent") toast.info("안 나감으로 정리했습니다 — 다시 환불하거나 지급할 수 있습니다");
      else if (status === "done") toast.success(action === "sent" ? "환불됨으로 정리했습니다" : `구매자에게 ${formatUsd(d.refund_usd)} 를 환불했습니다`);
      else toast.info(`환불 진행 중 — ${disputeState(status).label}`); // 202: out, not finished
    } catch (e) {
      toast.error(errorMessage(e));
    } finally {
      setBusy(null);
      setConfirming(null);
      onChanged();
    }
  };

  const button = (d: Dispute, action: DisputeAction, label: string, variant: "primary" | "secondary", ask = false) => (
    <Button
      key={`${action}-${label}`}
      size="sm"
      variant={variant}
      loading={busy?.id === d.invocation_id && busy.action === action}
      disabled={!!busy}
      onClick={() => (ask ? setConfirming({ id: d.invocation_id, action }) : void act(d, action))}
    >
      {label}
    </Button>
  );

  const actions = (d: Dispute) => {
    const s = d.dispute_status;
    if (s === null || s === "blocked") return [button(d, "refund", "환불", "primary", true), button(d, "release", "지급", "secondary")];
    if (s === "done") return [];
    // `refund` again only looks up the earlier transfer, it never sends twice: no confirmation needed
    const out = [button(d, "refund", "다시 확인", "primary")];
    if (s === "unknown" || s === "sending" || s === "unconfirmed") out.push(button(d, "sent", "환불됨으로 정리", "secondary", true));
    if (s === "unknown" || s === "sending") out.push(button(d, "not-sent", "안 나감으로 정리", "secondary", true));
    return out;
  };

  return (
    <Card
      title="나쁜 리뷰로 보류된 결제"
      subtitle="2점 이하 리뷰를 받아 판매자에게 지급하지 않고 붙잡아 둔 결제입니다. 환불하면 수수료까지 전액을 구매자에게 돌려주고, 지급하면 보류 시간이 지난 뒤 판매자에게 정산합니다."
      actions={
        <Button size="sm" variant="ghost" onClick={() => void list.reload()} loading={list.loading && !!list.data}>
          새로고침
        </Button>
      }
    >
      {list.error ? (
        <Alert tone="danger">{list.error}</Alert>
      ) : !list.data ? (
        <PageLoader />
      ) : list.data.length === 0 ? (
        <EmptyState compact title="보류된 결제가 없습니다" />
      ) : (
        <ul className="review-list">
          {list.data.map((d) => {
            const st = disputeState(d.dispute_status);
            const ask = confirming?.id === d.invocation_id ? confirming.action : null;
            const confirm = ask ? DISPUTE_CONFIRM[ask] : undefined;
            return (
              <li key={d.invocation_id} className="review-item">
                <div className="review-head">
                  {d.score !== null ? (
                    <>
                      <Stars score={d.score} />
                      <span className="review-score">{d.score}/5</span>
                    </>
                  ) : (
                    <span className="muted small">리뷰 없음</span>
                  )}
                  <span className="small muted">
                    에이전트 <Link to={`/agents/${encodeURIComponent(d.agent_id)}`}>{d.agent_id}</Link>
                  </span>
                  <span className="muted small" title={formatDateTime(d.paid_at)}>
                    결제 {timeAgo(d.paid_at)}
                  </span>
                  <span className="review-chain">
                    <Badge tone={st.tone} dot>
                      {st.label}
                    </Badge>
                  </span>
                </div>
                {d.reason ? (
                  <p className="review-reason">{d.reason}</p>
                ) : (
                  <p className="muted small">리뷰는 버려졌지만 진행 중인 환불이 남아 있습니다.</p>
                )}
                <p className="dispute-amounts small">
                  환불될 금액 <Money value={d.refund_usd} strong /> <span className="muted">(수수료 포함)</span> · 판매자 몫{" "}
                  <Money value={d.net} />
                </p>
                {d.error && <p className={d.dispute_status === "blocked" ? "danger-text small" : "muted small"}>{d.error}</p>}
                <div className="review-admin">
                  <Hash value={d.invocation_id} label="호출 ID" head={8} tail={4} />
                  <span className="review-admin-actions">
                    {ask && confirm ? (
                      <span className="inline-confirm" role="group" aria-label={`${confirm.label} 확인`}>
                        <span className="small dispute-question">{confirm.question(d)}</span>
                        <Button size="sm" variant="primary" loading={!!busy} onClick={() => void act(d, ask)}>
                          {confirm.label}
                        </Button>
                        <Button size="sm" variant="ghost" disabled={!!busy} onClick={() => setConfirming(null)}>
                          취소
                        </Button>
                      </span>
                    ) : (
                      actions(d)
                    )}
                  </span>
                </div>
              </li>
            );
          })}
        </ul>
      )}
    </Card>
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
  const payouts = useAsync(() => api.providerPayouts(), [user?.id], !!user);
  const now = useNow(30_000, !!payouts.data?.length);
  const [settling, setSettling] = useState(false);
  const [settleResult, setSettleResult] = useState<Settlement[] | null>(null);
  // operator actions on reviews or disputes reload both queues, the payout card and the ledger
  const [adminTick, setAdminTick] = useState(0);
  const adminChanged = () => {
    setAdminTick((n) => n + 1);
    void payouts.reload();
    void ledger.reload();
  };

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
      void payouts.reload();
    } catch (e) {
      toast.error(errorMessage(e));
    } finally {
      setSettling(false);
    }
  };

  const totals = ledger.data?.totals;
  const providerNames = new Map<string, string>();
  for (const l of [...(ledger.data?.providers ?? []), ...(dash.data?.ledger ?? [])]) {
    if (l.provider_name) providerNames.set(l.provider_id, l.provider_name);
  }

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

      {isAdmin && <HeldReviewQueue refreshKey={adminTick} onChanged={adminChanged} />}
      {isAdmin && <DisputeQueue refreshKey={adminTick} onChanged={adminChanged} />}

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

      {user && (payouts.error || (payouts.data && payouts.data.length > 0)) && (
        <Card
          className="payout-card"
          title="정산 대기"
          subtitle="판매자 등급에 따라 매출이 잠시 보류됩니다. 보류가 풀린 금액은 다음 정산 때 지급됩니다."
        >
          {payouts.error ? (
            <Alert tone="danger">{payouts.error}</Alert>
          ) : (
            payouts.data?.map((p) => (
              <PayoutBlock key={p.provider_id} payout={p} name={providerNames.get(p.provider_id) ?? p.provider_id} now={now} />
            ))
          )}
        </Card>
      )}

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
