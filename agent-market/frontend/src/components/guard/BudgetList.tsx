// Budget scopes of the wallet: one per chat session (chat:<session_id>, SCOPE_BUDGET) plus API / MCP scopes.
import { Link } from "react-router-dom";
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
        title="아직 예산 범위가 없습니다"
        description="대화형 에이전트에서 새 대화를 만들면 그 대화 전용 예산(scope)이 생기고, 누적 결제가 예산을 넘으면 서명 전에 SCOPE_BUDGET 으로 차단됩니다."
      />
    );
  }
  const sorted = [...list].sort((a, b) => (b.created_at || "").localeCompare(a.created_at || ""));
  return (
    <ul className="g-budgets" aria-label="예산 범위 목록">
      {sorted.map((b) => {
        const expired = !!b.expires_at && Date.parse(b.expires_at) < Date.now();
        return (
          <li key={b.scope_id} className={cx("g-budget", b.session_id && b.session_id === currentSessionId && "is-current", expired && "is-expired")}>
            <div className="g-budget-head">
              <div className="g-budget-title">
                <span className="g-budget-name">{budgetTitle(b)}</span>
                <span className="g-budget-tags">
                  <Badge tone={b.kind === "chat" ? "accent" : "neutral"}>{labelOf(BUDGET_KIND_LABEL, b.kind, "기타")}</Badge>
                  {expired && <Badge tone="neutral">만료</Badge>}
                </span>
              </div>
              <code className="mono-sm g-budget-scope">{b.scope_id}</code>
            </div>
            <SpendMeter label="사용 / 예산" spent={b.spent_usd} limit={b.limit_usd} remaining={b.remaining_usd} />
            <p className="g-budget-meta">
              결정 {formatCount(b.decisions ?? 0)}건 · 생성 <span title={formatDateTime(b.created_at)}>{timeAgo(b.created_at)}</span>
              {b.expires_at && <> · 만료 {formatDateTime(b.expires_at)}</>}
            </p>
            <div className="g-budget-actions">
              {b.kind === "chat" && b.session_id && (
                <Link className="ext-link" to={`/chat/${encodeURIComponent(b.session_id)}`}>
                  대화 열기 →
                </Link>
              )}
              {onShowDecisions && (b.decisions ?? 0) > 0 && (
                <button type="button" className="link-btn" onClick={() => onShowDecisions(b)}>
                  이 예산의 결정 보기
                </button>
              )}
            </div>
          </li>
        );
      })}
    </ul>
  );
}
