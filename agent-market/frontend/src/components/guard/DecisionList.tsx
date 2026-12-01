// Compact rows of guard decisions; each row opens the decision detail.
import { formatDateTime, timeAgo } from "../../lib/format";
import type { GuardDecision } from "../../types";
import { Money } from "../Money";
import { DecisionBadge } from "../StatusBadge";
import { EmptyState, cx } from "../ui";
import { activeViolations, channelLabelOf, decisionTitle, isBlocked } from "./decision";
import { ExecBadge } from "./GuardBadges";
import { ViolationChips } from "./GuardCheckList";

function resultClass(result: string): string {
  return result === "allow" ? "allow" : result === "deny" ? "deny" : result === "approval_required" ? "approval" : "other";
}

export function DecisionList({
  decisions,
  onOpen,
  compact = false,
  highlightId,
  showSession = true,
  emptyTitle = "No guard decisions yet",
  emptyDescription,
  label = "Guard decisions",
}: {
  decisions: GuardDecision[];
  onOpen: (id: string) => void;
  compact?: boolean;
  highlightId?: string | null;
  showSession?: boolean;
  emptyTitle?: string;
  emptyDescription?: string;
  label?: string;
}) {
  if (!decisions.length) return <EmptyState compact icon="🛡" title={emptyTitle} description={emptyDescription} />;
  return (
    <ul className={cx("g-list", compact && "is-compact")} aria-label={label}>
      {decisions.map((d) => {
        const vs = activeViolations(d);
        const title = decisionTitle(d);
        return (
          <li key={d.id}>
            <button
              type="button"
              className={cx("g-row", `is-${resultClass(d.result)}`, d.id === highlightId && "is-hl")}
              onClick={() => onOpen(d.id)}
              aria-haspopup="dialog"
            >
              <span className="g-row-main">
                <span className="g-row-line">
                  <DecisionBadge result={d.result} />
                  <span className="g-row-title">{title}</span>
                </span>
                <span className="g-row-sub">
                  <time dateTime={d.created_at} title={formatDateTime(d.created_at)}>
                    {timeAgo(d.created_at)}
                  </time>
                  {" · "}
                  {channelLabelOf(d)}
                  {showSession && d.session_title ? ` · ${d.session_title}` : ""}
                  {isBlocked(d) && <span className="g-row-nosig"> · not signed</span>}
                </span>
                {vs.length > 0 ? (
                  <ViolationChips violations={vs} max={compact ? 2 : 3} />
                ) : (
                  !compact && d.summary && <span className="g-row-summary">{d.summary}</span>
                )}
              </span>
              <span className="g-row-side">
                <Money value={d.amount_usd} strong />
                <ExecBadge status={d.execution_status} />
              </span>
            </button>
          </li>
        );
      })}
    </ul>
  );
}
