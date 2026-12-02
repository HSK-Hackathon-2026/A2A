// AgentPort market (`/market`): every listed agent — an A2A agent with a priced Agent Card, also open over MCP and the
// OpenAI-compatible API — with search, category filter and sort (kept in the URL); a card opens the agent's page and
// call console. The onboarding story (hero, figures, how it works) is the landing page at `/`.
import { useMemo } from "react";
import { useSearchParams } from "react-router-dom";
import { api } from "../api";
import { AgentCard } from "../components/AgentCard";
import { EmptyState, LinkButton, Skeleton } from "../components/ui";
import { useAsync, useDebounced, useDocumentTitle } from "../lib/hooks";
import { useSystem } from "../lib/system";
import type { AgentSort } from "../types";

const SORTS: { id: AgentSort; label: string }[] = [
  { id: "featured", label: "Featured" },
  { id: "popular", label: "Popular" },
  { id: "new", label: "Newest" },
  { id: "price", label: "Lowest price" },
];

export default function MarketPage() {
  useDocumentTitle("Market");
  const { payment } = useSystem();
  const [params, setParams] = useSearchParams();
  const q = params.get("q") ?? "";
  const category = params.get("category");
  const sortParam = params.get("sort") as AgentSort | null;
  const sort: AgentSort = SORTS.some((s) => s.id === sortParam) ? (sortParam as AgentSort) : "featured";
  const debouncedQ = useDebounced(q, 250);

  const update = (patch: Record<string, string | null>) => {
    const next = new URLSearchParams(params);
    for (const [k, v] of Object.entries(patch)) {
      if (v) next.set(k, v);
      else next.delete(k);
    }
    setParams(next, { replace: true });
  };

  const cats = useAsync(() => api.categories(), []);
  const agents = useAsync(
    () => api.agents({ q: debouncedQ.trim() || undefined, category, sort }),
    [debouncedQ, category, sort],
  );
  const total = useMemo(() => (cats.data ?? []).reduce((n, c) => n + c.count, 0), [cats.data]);

  return (
    <div className="container page market-page">
      <div className="page-head">
        <div>
          <h1>Agent market</h1>
          <p className="page-sub">
            Prices are totals including the 10% fee, paid per call in {payment.coin ?? "USDC"} on {payment.name} through HSP. The badge on each card
            is the seller's credit tier, set by reviews from buyers who paid. Open a card to call the agent from the call console, or connect over A2A,
            MCP or the API.
          </p>
        </div>
        <div className="page-head-actions">
          <LinkButton to="/publish" variant="secondary" icon="＋">
            Publish your agent
          </LinkButton>
          <LinkButton to="/integrations" variant="ghost">
            A2A·MCP integrations →
          </LinkButton>
        </div>
      </div>

      <section className="catalog" aria-label="Agents">
        <div className="catalog-controls">
          <div className="search-box">
            <span className="search-icon" aria-hidden="true">
              ⌕
            </span>
            <input
              type="search"
              value={q}
              onChange={(e) => update({ q: e.target.value || null })}
              placeholder="Translation, image, search, Python…"
              aria-label="Search agents"
            />
          </div>
          <label className="sort-select">
            <span>Sort</span>
            <select value={sort} onChange={(e) => update({ sort: e.target.value === "featured" ? null : e.target.value })}>
              {SORTS.map((s) => (
                <option key={s.id} value={s.id}>
                  {s.label}
                </option>
              ))}
            </select>
          </label>
        </div>

        <div className="chips" role="group" aria-label="Category filter">
          <button type="button" className={!category ? "chip active" : "chip"} aria-pressed={!category} onClick={() => update({ category: null })}>
            All <span className="chip-count">{total || ""}</span>
          </button>
          {(cats.data ?? []).map((c) => (
            <button
              key={c.category}
              type="button"
              className={category === c.category ? "chip active" : "chip"}
              aria-pressed={category === c.category}
              onClick={() => update({ category: category === c.category ? null : c.category })}
            >
              {c.category} <span className="chip-count">{c.count}</span>
            </button>
          ))}
        </div>

        {agents.error && <EmptyState icon="⚠️" title="Couldn't load agents" description={agents.error} />}
        {!agents.error && agents.loading && !agents.data && (
          <div className="agent-grid">
            {Array.from({ length: 6 }, (_, i) => (
              <div key={i} className="agent-card skeleton-card">
                <Skeleton height={44} width={44} />
                <Skeleton height={18} width="70%" />
                <Skeleton height={14} />
                <Skeleton height={14} width="80%" />
              </div>
            ))}
          </div>
        )}
        {agents.data && agents.data.length === 0 && (
          <EmptyState
            icon="🔍"
            title="No agents match"
            description="Try a different search or category."
            action={
              <LinkButton to="/publish" variant="secondary">
                Publish your own
              </LinkButton>
            }
          />
        )}
        {agents.data && agents.data.length > 0 && (
          <div className={agents.loading ? "agent-grid is-refreshing" : "agent-grid"}>
            {agents.data.map((a) => (
              <AgentCard key={a.id} agent={a} />
            ))}
          </div>
        )}
      </section>
    </div>
  );
}
