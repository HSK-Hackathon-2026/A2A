// "Guard" tab of the chat inspector: live guard state for this conversation — kill switch, session budget,
// 24 h spend, pending approvals, this session's guard decisions and a policy summary. Human-only controls.
import { useEffect } from "react";
import { Link } from "react-router-dom";
import { DELEGO } from "../../lib/service";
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
        <GuardModeBadge embedded={overview?.embedded} network={overview?.network?.name} />
        <Link className="ext-link small" to={guardLink(sessionId ? { from: sessionId } : {})}>
          Full console →
        </Link>
      </div>
      <KillSwitch wallet={wallet} onChanged={onWalletChange} compact />
      {((stats?.signature_wait_sec ?? 0) > 0 || (stats?.unconfirmed ?? 0) > 0) && (
        <p className="g-panel-note" role="status">
          <span aria-hidden="true">⏳</span>{" "}
          {(stats?.signature_wait_sec ?? 0) > 0
            ? `An earlier signature is valid for about ${Math.max(1, Math.ceil((stats?.signature_wait_sec ?? 0) / 60))} min more — the next payment waits for it (SIGNATURE_OUTSTANDING).`
            : ""}
          {(stats?.unconfirmed ?? 0) > 0 ? ` ${stats?.unconfirmed} waiting for HSP to confirm.` : ""}
        </p>
      )}
      {overviewError && !overview && (
        <Alert tone="warning" title="Couldn't load the guard overview">
          {overviewError}
        </Alert>
      )}

      <section className="g-panel-sec" aria-labelledby="gp-approvals">
        <h3 className="g-panel-title" id="gp-approvals">
          Awaiting approval
          {stats && stats.pending_approvals > 0 && <span className="g-count is-warn">{stats.pending_approvals}</span>}
        </h3>
        <ApprovalInbox compact showHistory={false} pollMs={POLL_MS} refreshKey={refreshKey} onChanged={onRefresh} onOpenDecision={onOpenDecision} />
      </section>

      <section className="g-panel-sec" aria-labelledby="gp-budget">
        <h3 className="g-panel-title" id="gp-budget">
          Budget · spend
        </h3>
        {sessionId ? (
          budget || sessionBudget ? (
            <SpendMeter
              label="This conversation's budget"
              spent={budget?.spent_usd ?? sessionBudget?.spent_usd}
              limit={budget?.limit_usd ?? sessionBudget?.limit_usd}
              remaining={budget?.remaining_usd ?? sessionBudget?.remaining_usd}
              hint={<code className="mono-sm">{budget?.scope_id ?? scope}</code>}
            />
          ) : (
            <p className="g-empty-line">Loading this conversation's budget…</p>
          )
        ) : (
          <p className="g-empty-line">Send the first message to create this conversation's own budget (scope).</p>
        )}
        <SpendMeter
          label="Wallet 24-hour spend"
          spent={stats?.spent_24h_usd ?? wallet?.spent_24h_usd}
          limit={stats?.daily_limit_usd ?? policy?.daily_limit_usd}
          remaining={stats?.daily_remaining_usd}
        />
        {stats && stats.monthly_limit_usd && (
          <SpendMeter label="Wallet 30-day spend" spent={stats.spent_30d_usd} limit={stats.monthly_limit_usd} remaining={stats.monthly_remaining_usd} />
        )}
      </section>

      <section className="g-panel-sec" aria-labelledby="gp-decisions">
        <h3 className="g-panel-title" id="gp-decisions">
          Guard decisions in this conversation
          {decisions.loading && decisions.data && <Spinner size={11} />}
        </h3>
        {!sessionId ? (
          <p className="g-empty-line">Once the conversation starts, every guard decision made in it shows up here.</p>
        ) : decisions.data === null ? (
          decisions.error ? (
            <p className="g-empty-line danger-text">Couldn't load decisions: {decisions.error}</p>
          ) : (
            <Spinner size={13} label="Loading…" />
          )
        ) : (
          <>
            {sessionList.length > 0 && <DecisionSplit compact allowed={counts.allowed} approvals={counts.approvals} blocked={counts.blocked} />}
            <DecisionList
              compact
              showSession={false}
              decisions={sessionList}
              onOpen={onOpenDecision}
              label="Guard decisions in this conversation"
              emptyTitle="No decisions in this conversation yet"
              emptyDescription="When you ask for a paid agent, the guard's decision right before signing is recorded here."
            />
            {sessionList.length > 0 && (
              <Link className="ext-link small" to={guardLink({ tab: "decisions", session: sessionId, from: sessionId })}>
                View all in the decision log →
              </Link>
            )}
          </>
        )}
      </section>

      <section className="g-panel-sec" aria-labelledby="gp-policy">
        <h3 className="g-panel-title" id="gp-policy">
          Spend policy
        </h3>
        <PolicySummary policy={policy} />
        <div className="g-panel-actions">
          <Button size="sm" variant="secondary" icon="✎" onClick={onEditPolicy} disabled={!wallet} aria-haspopup="dialog">
            Edit policy
          </Button>
          <Link className="ext-link small" to={DELEGO.policy}>
            Natural-language policy & scope →
          </Link>
          <Link className="ext-link small" to={guardLink({ tab: "policy", from: sessionId })}>
            Rule catalog →
          </Link>
        </div>
      </section>

      <AgentReadOnlyNote compact />
    </div>
  );
}
