import { Link } from "react-router-dom";
import { formatCount, formatMs, formatPercent } from "../lib/format";
import type { AgentSummary } from "../types";
import { Money } from "./Money";
import { KindBadge } from "./StatusBadge";
import { TierBadge } from "./TierBadge";
import { Badge } from "./ui";

export function AgentIcon({ icon, size = "md" }: { icon: string | null | undefined; size?: "sm" | "md" | "lg" }) {
  return (
    <span className={`agent-icon agent-icon-${size}`} aria-hidden="true">
      {icon || "🤖"}
    </span>
  );
}

export function AgentCard({ agent }: { agent: AgentSummary }) {
  const rows = agent.price_list.slice(0, 3);
  const credit = agent.credit;
  const rated = credit?.average && (credit.counted ?? 0) > 0 ? { average: credit.average, counted: credit.counted ?? 0 } : null;
  return (
    <Link to={`/agents/${encodeURIComponent(agent.id)}`} className="agent-card" aria-label={`View ${agent.name} details`}>
      <div className="agent-card-top">
        <AgentIcon icon={agent.icon} />
        <div className="agent-card-title">
          <h3>{agent.name}</h3>
          <p className="agent-card-provider">{agent.provider.name ?? agent.provider.id}</p>
        </div>
        {agent.featured && (
          <span className="featured-star" title="Featured agent" aria-label="Featured">
            ★
          </span>
        )}
      </div>
      <div className="agent-card-badges">
        <KindBadge kind={agent.kind} />
        {agent.category && <Badge>{agent.category}</Badge>}
        {agent.status !== "active" && <Badge tone="danger">Inactive</Badge>}
        {credit && <TierBadge tier={credit.tier} seeded={!credit.exempt && !!credit.seeded} />}
        {rated && (
          <span
            className="card-rating"
            title={`Review average ${rated.average} · ${formatCount(rated.counted)} ${rated.counted === 1 ? "review" : "reviews"} counted`}
          >
            <span className="star on" aria-hidden="true">
              ★
            </span>{" "}
            {rated.average} <span className="muted">({formatCount(rated.counted)})</span>
          </span>
        )}
      </div>
      <p className="agent-card-summary">{agent.summary || "No description."}</p>
      <div className="agent-card-price">
        <span className="price-summary">{agent.price_summary}</span>
        <span className="muted small">+ {Math.round(Number(agent.fee_rate) * 100)}% fee</span>
      </div>
      <ul className="mini-prices" aria-label="Price list summary">
        {rows.map((r, i) => (
          <li key={i}>
            <span className="mini-label">{r.label}</span>
            <Money value={r.total} />
          </li>
        ))}
        {agent.price_list.length > rows.length && <li className="muted small">+{agent.price_list.length - rows.length} more</li>}
      </ul>
      <div className="agent-card-stats">
        <span title="Paid calls">
          <span aria-hidden="true">⚡</span> {formatCount(agent.stats.calls)} {agent.stats.calls === 1 ? "call" : "calls"}
        </span>
        <span title="Success rate">
          <span aria-hidden="true">✓</span> {formatPercent(agent.stats.success_rate)}
        </span>
        <span title="Average run time">
          <span aria-hidden="true">⏱</span> {formatMs(agent.stats.avg_ms)}
        </span>
      </div>
    </Link>
  );
}
