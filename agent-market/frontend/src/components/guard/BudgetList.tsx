// Budget scopes of the wallet: one per chat session (chat:<session_id>, SCOPE_BUDGET) plus API / MCP scopes.
import { Link } from "react-router-dom";
import { delegoChat } from "../../lib/service";
import { formatCount, formatDateTime, timeAgo } from "../../lib/format";
import type { GuardBudget } from "../../types";
import { Badge, EmptyState, cx } from "../ui";
import { SpendMeter } from "./GuardParts";
import { BUDGET_KIND_LABEL, labelOf } from "./labels";

export function budgetTitle(b: GuardBudget): string {
  return b.session_title || b.label || b.scope_id;
}

export function BudgetList({
  budgets,
  onShowDecisions,
  currentSessionId,
}: {
  budgets: GuardBudget[];
  onShowDecisions?: (b: GuardBudget) => void;
  currentSessionId?: string | null;
}) {
  const list = (budgets ?? []).filter(Boolean);
  if (!list.length) {
    return (
      <EmptyState
        compact
        icon="🧮"
        title="No budget scopes yet"
        description="Each new conversation in Delego gets its own budget (scope); once total payments would exceed it, signing is blocked with SCOPE_BUDGET."
      />
    );
  }
  const sorted = [...list].sort((a, b) => (b.created_at || "").localeCompare(a.created_at || ""));
  return (
    <ul className="g-budgets" aria-label="Budget scopes">
      {sorted.map((b) => {
        const expired = !!b.expires_at && Date.parse(b.expires_at) < Date.now();
        return (
          <li key={b.scope_id} className={cx("g-budget", b.session_id && b.session_id === currentSessionId && "is-current", expired && "is-expired")}>
            <div className="g-budget-head">
              <div className="g-budget-title">
                <span className="g-budget-name">{budgetTitle(b)}</span>
                <span className="g-budget-tags">
                  <Badge tone={b.kind === "chat" ? "accent" : "neutral"}>{labelOf(BUDGET_KIND_LABEL, b.kind, "Other")}</Badge>
                  {expired && <Badge tone="neutral">Expired</Badge>}
                </span>
              </div>
              <code className="mono-sm g-budget-scope">{b.scope_id}</code>
            </div>
            <SpendMeter label="Spent / budget" spent={b.spent_usd} limit={b.limit_usd} remaining={b.remaining_usd} />
            <p className="g-budget-meta">
              Decisions: {formatCount(b.decisions ?? 0)} · created <span title={formatDateTime(b.created_at)}>{timeAgo(b.created_at)}</span>
              {b.expires_at && <> · expires {formatDateTime(b.expires_at)}</>}
            </p>
            <div className="g-budget-actions">
              {b.kind === "chat" && b.session_id && (
                <Link className="ext-link" to={delegoChat(b.session_id)}>
                  Open conversation →
                </Link>
              )}
              {onShowDecisions && (b.decisions ?? 0) > 0 && (
                <button type="button" className="link-btn" onClick={() => onShowDecisions(b)}>
                  View decisions for this budget
                </button>
              )}
            </div>
          </li>
        );
      })}
    </ul>
  );
}
