// "가드" tab of the chat inspector: live guard state for this conversation — kill switch, session budget,
// 24 h spend, pending approvals, this session's guard decisions and a policy summary. Human-only controls.
import { useEffect } from "react";
import { Link } from "react-router-dom";
import { api } from "../../api";
import { usePolling } from "../../lib/hooks";
import type { Budget, GuardOverview, Wallet } from "../../types";
import { Alert, Button, Spinner } from "../ui";
import { ApprovalInbox } from "./ApprovalInbox";
import { DecisionList } from "./DecisionList";
import { GuardModeBadge } from "./GuardBadges";
import { AgentReadOnlyNote, PolicySummary, SpendMeter } from "./GuardParts";
import { DecisionSplit } from "./GuardStats";
import { KillSwitch } from "./KillSwitch";
import { guardLink } from "./links";

const POLL_MS = 2500;

export function GuardPanel({
  overview,
  overviewError,
  fallbackWallet,
  sessionId,
  sessionBudget,
  refreshKey,
  onRefresh,
  onWalletChange,
  onOpenDecision,
  onEditPolicy,
}: {
  overview: GuardOverview | null;
  overviewError: string | null;
  /** wallet from the auth context, used until the overview loads */
  fallbackWallet: Wallet | null;
  sessionId: string | null;
  /** budget the chat already knows (gauge), used when the overview has no scope for this session yet */
  sessionBudget: Budget | null;
  /** bumped by the chat when a run emits payment / approval / result events */
  refreshKey: number;
  onRefresh: () => void;
  onWalletChange: (w: Wallet) => void;
  onOpenDecision: (decisionId: string) => void;
  onEditPolicy: () => void;
}) {
  const decisions = usePolling(() => api.decisions({ session_id: sessionId ?? "", limit: 12 }), [sessionId], {
    interval: POLL_MS,
    enabled: !!sessionId,
  });

  useEffect(() => {
    if (!refreshKey || !sessionId) return;
    const t = window.setTimeout(() => void decisions.refresh(), 350);
    return () => window.clearTimeout(t);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [refreshKey]);

  const wallet = overview?.wallet ?? fallbackWallet;
  const policy = wallet?.policy ?? null;
  const stats = overview?.stats ?? null;
  const scope = sessionId ? `chat:${sessionId}` : null;
  const budget = sessionId ? (overview?.budgets ?? []).find((b) => b.session_id === sessionId || b.scope_id === scope) : undefined;
  const sessionList = Array.isArray(decisions.data) ? decisions.data : [];
  const counts = sessionList.reduce(
    (c, d) => {
      if (d.result === "allow") c.allowed += 1;
      else if (d.result === "deny") c.blocked += 1;
      else if (d.result === "approval_required") c.approvals += 1;
      return c;
    },
    { allowed: 0, approvals: 0, blocked: 0 },
  );

  return (
    <div className="g-panel">
      <div className="g-panel-top">
        <GuardModeBadge mode={overview?.mode} embedded={overview?.embedded} />
        <Link className="ext-link small" to={guardLink(sessionId ? { from: sessionId } : {})}>
          전체 화면 →
        </Link>
      </div>
      <KillSwitch wallet={wallet} onChanged={onWalletChange} compact />
      {overviewError && !overview && (
        <Alert tone="warning" title="가드 개요를 불러오지 못했습니다">
          {overviewError}
        </Alert>
      )}

      <section className="g-panel-sec" aria-labelledby="gp-approvals">
        <h3 className="g-panel-title" id="gp-approvals">
          승인 대기
          {stats && stats.pending_approvals > 0 && <span className="g-count is-warn">{stats.pending_approvals}</span>}
        </h3>
        <ApprovalInbox compact showHistory={false} pollMs={POLL_MS} refreshKey={refreshKey} onChanged={onRefresh} onOpenDecision={onOpenDecision} />
      </section>

      <section className="g-panel-sec" aria-labelledby="gp-budget">
        <h3 className="g-panel-title" id="gp-budget">
          예산 · 지출
        </h3>
        {sessionId ? (
          budget || sessionBudget ? (
            <SpendMeter
              label="이 대화의 예산"
              spent={budget?.spent_usd ?? sessionBudget?.spent_usd}
              limit={budget?.limit_usd ?? sessionBudget?.limit_usd}
              remaining={budget?.remaining_usd ?? sessionBudget?.remaining_usd}
              hint={<code className="mono-sm">{budget?.scope_id ?? scope}</code>}
            />
          ) : (
            <p className="g-empty-line">이 대화의 예산을 불러오는 중…</p>
          )
        ) : (
          <p className="g-empty-line">첫 메시지를 보내면 이 대화 전용 예산(scope)이 만들어집니다.</p>
        )}
        <SpendMeter
          label="지갑 24시간 지출"
          spent={stats?.spent_24h_usd ?? wallet?.spent_24h_usd}
          limit={stats?.daily_limit_usd ?? policy?.daily_limit_usd}
          remaining={stats?.daily_remaining_usd}
        />
        {stats && stats.monthly_limit_usd && (
          <SpendMeter label="지갑 30일 지출" spent={stats.spent_30d_usd} limit={stats.monthly_limit_usd} remaining={stats.monthly_remaining_usd} />
        )}
      </section>

      <section className="g-panel-sec" aria-labelledby="gp-decisions">
        <h3 className="g-panel-title" id="gp-decisions">
          이 대화의 가드 결정
          {decisions.loading && decisions.data && <Spinner size={11} />}
        </h3>
        {!sessionId ? (
          <p className="g-empty-line">대화를 시작하면 이 대화에서 일어난 모든 가드 판단이 여기에 쌓입니다.</p>
        ) : decisions.data === null ? (
          decisions.error ? (
            <p className="g-empty-line danger-text">결정 목록을 불러오지 못했습니다: {decisions.error}</p>
          ) : (
            <Spinner size={13} label="불러오는 중…" />
          )
        ) : (
          <>
            {sessionList.length > 0 && <DecisionSplit compact allowed={counts.allowed} approvals={counts.approvals} blocked={counts.blocked} />}
            <DecisionList
              compact
              showSession={false}
              decisions={sessionList}
              onOpen={onOpenDecision}
              label="이 대화의 가드 결정"
              emptyTitle="아직 이 대화의 결정이 없습니다"
              emptyDescription="스킬 구매를 요청하면 서명 직전에 가드가 판단한 결과가 기록됩니다."
            />
            {sessionList.length > 0 && (
              <Link className="ext-link small" to={guardLink({ tab: "decisions", session: sessionId, from: sessionId })}>
                결정 로그에서 전체 보기 →
              </Link>
            )}
          </>
        )}
      </section>

      <section className="g-panel-sec" aria-labelledby="gp-policy">
        <h3 className="g-panel-title" id="gp-policy">
          지출 정책
        </h3>
        <PolicySummary policy={policy} />
        <div className="g-panel-actions">
          <Button size="sm" variant="secondary" icon="✎" onClick={onEditPolicy} disabled={!wallet} aria-haspopup="dialog">
            정책 편집
          </Button>
          <Link className="ext-link small" to="/policy">
            말로 정하기·범위 설정 →
          </Link>
          <Link className="ext-link small" to={guardLink({ tab: "policy", from: sessionId })}>
            규칙 카탈로그 →
          </Link>
        </div>
      </section>

      <AgentReadOnlyNote compact />
    </div>
  );
}
