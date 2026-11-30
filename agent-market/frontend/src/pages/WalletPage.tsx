// 내 지갑·내역: custodied wallet (address, balances, 24 h spend, faucet), a summary of the embedded spend guard
// and the paid call history. Policy, approvals and the decision log live in 지출 가드 (/chat/guard).
import { useState } from "react";
import { Link, Navigate, useSearchParams } from "react-router-dom";
import { api, errorMessage } from "../api";
import { GuardModeBadge } from "../components/guard/GuardBadges";
import { PolicySummary } from "../components/guard/GuardParts";
import { DecisionSplit } from "../components/guard/GuardStats";
import { GUARD_PATH, guardLink } from "../components/guard/links";
import { Hash, TxHash } from "../components/Hash";
import { Money } from "../components/Money";
import { InvocationStatusBadge } from "../components/StatusBadge";
import { Alert, Badge, Button, Card, EmptyState, KV, LinkButton, PageLoader } from "../components/ui";
import { useAuth } from "../lib/auth";
import { formatAmount, formatCount, formatDateTime, formatMs, formatUsd, timeAgo, usdcBalance } from "../lib/format";
import { useAsync, useDocumentTitle, usePolling } from "../lib/hooks";
import { useToast } from "../lib/toast";
import type { SpendPolicy, Wallet } from "../types";

function GuardSummaryCard({ fallback }: { fallback: Wallet }) {
  const guard = usePolling(() => api.guard(), [], { interval: 10_000 });
  const ov = guard.data;
  const wallet = ov?.wallet ?? fallback;
  const policy: SpendPolicy | undefined = wallet.policy;
  const stats = ov?.stats;
  const pending = stats?.pending_approvals ?? 0;
  return (
    <Card
      className="g-wallet-guard"
      title={
        <>
          <span aria-hidden="true">🛡</span> 지출 가드
        </>
      }
      subtitle="대화형 에이전트에 내장 · 지갑 서명 직전에 정책을 검사합니다"
      actions={
        <LinkButton to={GUARD_PATH} size="sm" variant="secondary">
          가드 열기 →
        </LinkButton>
      }
    >
      <div className="g-inline">
        {wallet.frozen ? (
          <Badge tone="danger" dot>
            동결 — 모든 서명 차단
          </Badge>
        ) : policy?.enabled === false ? (
          <Badge tone="danger" dot>
            정책 비활성
          </Badge>
        ) : (
          <Badge tone="success" dot>
            작동 중
          </Badge>
        )}
        <GuardModeBadge mode={ov?.mode} embedded={ov?.embedded} />
      </div>
      {pending > 0 && (
        <Alert tone="warning" title={`사람 승인을 기다리는 결제 ${pending}건`}>
          <Link to={guardLink({ tab: "approvals" })}>승인 탭에서 처리하기 →</Link>
        </Alert>
      )}
      <PolicySummary policy={policy} />
      {stats && stats.decisions > 0 && (
        <>
          <p className="subhead">
            가드 결정 {formatCount(stats.decisions)}건 · 차단액 {formatUsd(stats.blocked_usd)}
          </p>
          <DecisionSplit compact allowed={stats.allowed ?? 0} approvals={stats.approvals ?? 0} blocked={stats.blocked ?? 0} />
        </>
      )}
      {guard.error && !ov && <p className="muted small">가드 통계를 불러오지 못했습니다 — {guard.error}</p>}
      <nav className="g-quicklinks" aria-label="지출 가드 바로가기">
        <Link to={guardLink({ tab: "decisions" })}>결정 로그</Link>
        <Link to={guardLink({ tab: "approvals" })}>승인</Link>
        <Link to={guardLink({ tab: "policy" })}>정책 편집</Link>
        <Link to={guardLink({ tab: "budgets" })}>세션 예산</Link>
      </nav>
    </Card>
  );
}

function WalletView() {
  useDocumentTitle("지갑·내역");
  const { refreshWallet } = useAuth();
  const toast = useToast();
  const wallet = useAsync(() => api.wallet(), []);
  const invocations = useAsync(() => api.invocations(), []);
  const [fauceting, setFauceting] = useState(false);

  const reloadAll = () => {
    void wallet.reload();
    void invocations.reload();
    void refreshWallet();
  };

  const faucet = async () => {
    setFauceting(true);
    try {
      await api.faucet();
      toast.success("테스트 USDC 10 을 충전했습니다");
      await wallet.reload();
      void refreshWallet();
    } catch (e) {
      toast.error(errorMessage(e));
    } finally {
      setFauceting(false);
    }
  };

  if (wallet.loading && !wallet.data) return <PageLoader label="지갑 불러오는 중…" />;
  if (wallet.error && !wallet.data)
    return (
      <div className="container page">
        <Alert tone="danger" title="지갑을 불러오지 못했습니다">
          {wallet.error}
        </Alert>
      </div>
    );
  if (!wallet.data) return null;

  const w = wallet.data.wallet;
  const p = w.policy;
  const usdc = usdcBalance(w.balances);

  return (
    <div className="container page wallet-page">
      <header className="page-head">
        <div>
          <h1>내 지갑·내역</h1>
          <p className="page-sub">
            에이전트는 키를 갖지 않습니다. 지갑 키는 마켓에 내장된 <Link to={GUARD_PATH}>지출 가드</Link>가 보관하고, 정책을 통과한 결제에만 EIP-712
            서명을 합니다. 정책·사람 승인·결정 기록은 지출 가드에서 관리합니다.
          </p>
        </div>
        <div className="page-head-actions">
          <Button variant="secondary" onClick={reloadAll} icon="↻">
            새로고침
          </Button>
        </div>
      </header>

      <div className="wallet-top">
        <Card
          className="wallet-card"
          title="사용자 에이전트 지갑"
          subtitle={w.label}
          actions={
            <Button onClick={faucet} loading={fauceting} icon="💧">
              테스트 USDC +10
            </Button>
          }
        >
          <div className="wallet-balance">
            <span className="wallet-balance-label">잔액</span>
            <span className="wallet-balance-value">{usdc !== null ? formatAmount(usdc, 6) : "—"}</span>
            <span className="wallet-balance-coin">USDC</span>
            {w.frozen ? (
              <Badge tone="danger" dot>
                동결
              </Badge>
            ) : (
              <Badge tone="success" dot>
                정상
              </Badge>
            )}
          </div>
          <dl className="kv-grid">
            <KV label="지갑 주소">
              <Hash value={w.address} label="지갑 주소" head={8} tail={6} />
            </KV>
            <KV label="24시간 지출">
              <Money value={w.spent_24h_usd} strong /> <span className="muted">/ {formatUsd(p?.daily_limit_usd)}</span>
            </KV>
            {(w.balances ?? []).map((b) => (
              <KV key={`${b.coin}-${b.network}`} label={`${b.coin} · ${b.network ?? ""}`}>
                {formatAmount(b.balance, 6)}
              </KV>
            ))}
          </dl>
        </Card>

        <GuardSummaryCard fallback={w} />
      </div>

      <Card title="내 호출 내역" subtitle="웹 콘솔·대화형 에이전트·MCP 에서 결제한 호출">
        {invocations.loading && !invocations.data ? (
          <PageLoader />
        ) : !invocations.data || invocations.data.length === 0 ? (
          <EmptyState
            compact
            icon="⚡"
            title="아직 호출한 스킬이 없습니다"
            action={
              <Link to="/" className="ext-link">
                마켓에서 스킬 찾기 →
              </Link>
            }
          />
        ) : (
          <div className="table-wrap">
            <table className="table">
              <thead>
                <tr>
                  <th scope="col">시각</th>
                  <th scope="col">에이전트</th>
                  <th scope="col">상태</th>
                  <th scope="col" className="num">
                    금액
                  </th>
                  <th scope="col">경로</th>
                  <th scope="col" className="num">
                    실행
                  </th>
                  <th scope="col">트랜잭션</th>
                  <th scope="col">환불</th>
                </tr>
              </thead>
              <tbody>
                {invocations.data.map((inv) => (
                  <tr key={inv.id}>
                    <td title={formatDateTime(inv.created_at)}>{timeAgo(inv.created_at)}</td>
                    <td>
                      <Link to={`/agents/${encodeURIComponent(inv.agent_id)}`} className="cell-agent">
                        <span aria-hidden="true">{inv.agent_icon ?? "🤖"}</span> {inv.agent_name}
                      </Link>
                    </td>
                    <td>
                      <InvocationStatusBadge status={inv.status} />
                    </td>
                    <td className="num">
                      <Money value={inv.amount} />
                    </td>
                    <td>
                      <Badge>{inv.client ?? "api"}</Badge>
                    </td>
                    <td className="num">{formatMs(inv.duration_ms)}</td>
                    <td>
                      <TxHash hash={inv.receipt?.tx_hash} flowId={inv.receipt?.flow_id ?? inv.flow_id} />
                    </td>
                    <td>
                      {inv.refund ? (
                        <span className="refund-cell">
                          <Badge tone={inv.refund.status === "executed" ? "warning" : "danger"}>
                            {inv.refund.status === "executed" ? "환불됨" : `환불 ${inv.refund.status ?? "실패"}`}
                          </Badge>
                          {inv.refund.tx_hash && <TxHash hash={inv.refund.tx_hash} label="환불 트랜잭션" />}
                        </span>
                      ) : (
                        <span className="muted">—</span>
                      )}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </Card>
    </div>
  );
}

/** Legacy approval links (`/wallet?approval=<id>`) now open the guard's approval tab. */
export default function WalletPage() {
  const [params] = useSearchParams();
  const approval = params.get("approval");
  if (approval) return <Navigate to={guardLink({ tab: "approvals", approval })} replace />;
  return <WalletView />;
}
