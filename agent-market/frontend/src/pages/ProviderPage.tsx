// Providers & settlement: my agents (status toggle), market ledger, on-chain settlement payouts.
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
      toast.success(on ? `${agent.name} is live again` : `${agent.name} paused (hidden from the market)`);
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
          <Toggle checked={active} onChange={toggle} disabled={busy} label={`${agent.name} listing status`} />
          <span className={active ? "success-text small" : "muted small"}>{active ? "Live" : "Paused"}</span>
        </span>
      </td>
    </tr>
  );
}

function SettlementTable({ rows }: { rows: Settlement[] }) {
  if (!rows.length) return <EmptyState compact icon="🏦" title="No settlements yet" description="Press ‘Run settlement’ to pay unsettled revenue out on chain to provider wallets." />;
  return (
    <div className="table-wrap">
      <table className="table">
        <thead>
          <tr>
            <th scope="col">Time</th>
            <th scope="col">Provider</th>
            <th scope="col" className="num">
              Payout
            </th>
            <th scope="col" className="num">
              Calls
            </th>
            <th scope="col">Status</th>
            <th scope="col">Transaction</th>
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
              <td>{s.tx_hash ? <TxHash hash={s.tx_hash} label="Settlement transaction" /> : <span className="muted">—</span>}</td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}

export default function ProviderPage() {
  useDocumentTitle("Providers & settlement");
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
      if (r.length === 0) toast.info("Nothing to pay out (payouts start at $0.01 per provider)");
      else toast.success(`Ran settlement for ${r.length} ${r.length === 1 ? "provider" : "providers"}`);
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
          <h1>Providers & settlement</h1>
          <p className="page-sub">
            Call revenue is paid into the market treasury over HSP, and net revenue after the 10% fee is paid out on chain to each
            provider's payout wallet. Payouts, too, are signed only after passing the Spend Guard policy (registered payout addresses only).
          </p>
        </div>
        <div className="page-head-actions">
          {isAdmin ? (
            <Button onClick={settle} loading={settling} icon="🏦" size="lg">
              Run settlement
            </Button>
          ) : (
            <p className="small muted settle-note">
              Only the operator (admin) account can run settlement.
              {!user && (
                <>
                  {" "}
                  <Link to="/login?next=/provider">Sign in</Link>
                </>
              )}
            </p>
          )}
        </div>
      </header>

      <section className="kpi-strip kpi-strip-flat" aria-label="Settlement summary">
        <Stat label="Billable calls" value={totals ? formatCount(totals.calls) : "—"} />
        <Stat label="Gross payments" value={totals ? <Money value={totals.gross} /> : "—"} />
        <Stat label="Platform fees" value={totals ? <Money value={totals.fees} /> : "—"} />
        <Stat label="Unsettled net revenue" value={totals ? <Money value={totals.unsettled} /> : "—"} tone="accent" />
      </section>

      {settleResult && (
        <Card className="settle-result" title="On-chain settlement payouts" actions={<Button size="sm" variant="ghost" onClick={() => setSettleResult(null)}>Close</Button>}>
          {settleResult.length === 0 ? (
            <p className="muted">Nothing to pay out.</p>
          ) : (
            <ul className="settle-list">
              {settleResult.map((s) => (
                <li key={s.id} className={`settle-item is-${s.status}`}>
                  <div>
                    <strong>{s.provider_name ?? s.provider_id}</strong>
                    <span className="muted small"> · {s.entries ?? 0} {s.entries === 1 ? "call" : "calls"}</span>
                  </div>
                  <Money value={s.amount} strong />
                  <SettlementBadge status={s.status} />
                  {s.tx_hash ? <TxHash hash={s.tx_hash} label="Settlement transaction" /> : <span className="danger-text small">{s.error ?? "—"}</span>}
                </li>
              ))}
            </ul>
          )}
        </Card>
      )}

      <Card
        title="My agents"
        subtitle="Pausing an agent hides it from the market list and stops calls to it."
        actions={
          <LinkButton to="/publish" size="sm" icon="＋">
            Publish new agent
          </LinkButton>
        }
      >
        {loading ? (
          <PageLoader />
        ) : !user ? (
          <EmptyState
            compact
            icon="🔐"
            title="Sign in to see your agents and revenue"
            description="Demo provider account: provider / provider1234"
            action={<LinkButton to="/login?next=/provider">Sign in</LinkButton>}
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
                    <th scope="col">Agent</th>
                    <th scope="col">Type</th>
                    <th scope="col">Price</th>
                    <th scope="col" className="num">
                      Calls
                    </th>
                    <th scope="col" className="num">
                      Success rate
                    </th>
                    <th scope="col" className="num">
                      Avg. time
                    </th>
                    <th scope="col" className="num">
                      Revenue (base price)
                    </th>
                    <th scope="col">Listing</th>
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
                  <strong>{l.provider_name}</strong> payout wallet <Hash value={l.payout_address} label="Payout address" />
                </span>
                <span>
                  Unsettled <Money value={l.unsettled} strong />
                </span>
                <span>
                  Settled <Money value={l.settled} />
                </span>
                <span className="muted small">
                  {l.calls} {l.calls === 1 ? "call" : "calls"} · fees <Money value={l.fees} />
                </span>
              </div>
            ))}
          </>
        ) : (
          <EmptyState
            compact
            icon="🛠️"
            title="No agents published yet"
            description="Publish your first agent from Python code or an API endpoint."
            action={<LinkButton to="/publish">Publish agent</LinkButton>}
          />
        )}
      </Card>

      <Card
        title="Ledger by provider"
        subtitle={ledger.data?.scope === "all" ? "Revenue, fees and settlement for every provider (operator view)" : "Revenue, fees and settlement for the providers you run"}
      >
        {!user && !loading ? (
          <EmptyState
            compact
            icon="🔒"
            title="Sign-in required"
            description="Signed-in providers see only their own revenue; the operator sees everything."
            action={<LinkButton to="/login?next=/provider">Sign in</LinkButton>}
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
                  <th scope="col">Provider</th>
                  <th scope="col">Payout wallet</th>
                  <th scope="col" className="num">
                    Calls
                  </th>
                  <th scope="col" className="num">
                    Gross
                  </th>
                  <th scope="col" className="num">
                    Fees
                  </th>
                  <th scope="col" className="num">
                    Net
                  </th>
                  <th scope="col" className="num">
                    Unsettled
                  </th>
                  <th scope="col" className="num">
                    Settled
                  </th>
                </tr>
              </thead>
              <tbody>
                {ledger.data.providers.map((p) => (
                  <tr key={p.provider_id}>
                    <th scope="row">{p.provider_name ?? p.provider_id}</th>
                    <td>
                      <Hash value={p.payout_address} label="Payout address" />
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
          <EmptyState compact icon="📒" title="No ledger entries yet" description="Revenue builds up per provider as paid calls succeed." />
        )}
      </Card>

      <Card title="Settlement history" subtitle="On-chain payouts from the treasury to provider payout wallets">
        {ledger.data ? (
          <SettlementTable rows={ledger.data.settlements} />
        ) : !user && !loading ? (
          <p className="muted small">Sign in to see your providers' settlement history.</p>
        ) : ledger.error ? (
          <Alert tone="danger">{ledger.error}</Alert>
        ) : (
          <PageLoader />
        )}
      </Card>
    </div>
  );
}
