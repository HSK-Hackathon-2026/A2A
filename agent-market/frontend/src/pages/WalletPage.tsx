// AgentPort account wallet & history: the account's custodied wallet (address, balances, 24 h spend, faucet), the payment
// protection it is under (Delego's spend guard — one policy for every channel) and the paid call history of every
// channel (web console, A2A, MCP, OpenAI API, HTTP API). Policy, approvals and the decision log live in Delego.
import { useState } from "react";
import { Link, Navigate, useSearchParams } from "react-router-dom";
import { api, errorMessage } from "../api";
import { GuardModeBadge } from "../components/guard/GuardBadges";
import { PolicySummary } from "../components/guard/GuardParts";
import { DecisionSplit } from "../components/guard/GuardStats";
import { guardLink } from "../components/guard/links";
import { Hash, TxHash } from "../components/Hash";
import { Money } from "../components/Money";
import { InvocationStatusBadge } from "../components/StatusBadge";
import { Alert, Badge, Button, Card, EmptyState, KV, LinkButton, PageLoader } from "../components/ui";
import { useAuth } from "../lib/auth";
import { formatAmount, formatCount, formatDateTime, formatMs, formatUsd, timeAgo, usdcBalance } from "../lib/format";
import { useAsync, useDocumentTitle, usePolling } from "../lib/hooks";
import { DELEGO } from "../lib/service";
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
          <span aria-hidden="true">🛡</span> Payment protection · Spend policy
        </>
      }
      subtitle="Delego's Spend Guard checks payments from every channel right before the wallet signs"
      actions={
        <LinkButton to={DELEGO.policy} size="sm" variant="secondary">
          Manage in Delego →
        </LinkButton>
      }
    >
      <div className="g-inline">
        {wallet.frozen ? (
          <Badge tone="danger" dot>
            Frozen — all signing blocked
          </Badge>
        ) : policy?.enabled === false ? (
          <Badge tone="danger" dot>
            Policy disabled
          </Badge>
        ) : (
          <Badge tone="success" dot>
            Active
          </Badge>
        )}
        <GuardModeBadge mode={ov?.mode} embedded={ov?.embedded} />
      </div>
      {pending > 0 && (
        <Alert tone="warning" title={`${pending} ${pending === 1 ? "payment" : "payments"} awaiting human approval`}>
          <Link to={DELEGO.wallet}>Approve or reject in the Delego wallet →</Link>
        </Alert>
      )}
      <PolicySummary policy={policy} />
      {stats && stats.decisions > 0 && (
        <>
          <p className="subhead">
            {formatCount(stats.decisions)} guard {stats.decisions === 1 ? "decision" : "decisions"} · {formatUsd(stats.blocked_usd)} blocked
          </p>
          <DecisionSplit compact allowed={stats.allowed ?? 0} approvals={stats.approvals ?? 0} blocked={stats.blocked ?? 0} />
        </>
      )}
      {guard.error && !ov && <p className="muted small">Could not load guard stats — {guard.error}</p>}
      <nav className="g-quicklinks" aria-label="Payment protection shortcuts">
        <Link to={DELEGO.policy}>Spend policy</Link>
        <Link to={DELEGO.wallet}>Approvals & freeze</Link>
        <Link to={guardLink({ tab: "decisions" })}>Decision log</Link>
        <Link to={DELEGO.history}>Delego delegation history</Link>
      </nav>
    </Card>
  );
}

const CLIENT_LABEL: Record<string, string> = {
  web: "Web console",
  a2a: "A2A",
  mcp: "MCP",
  openai: "OpenAI API",
  api: "HTTP API",
};

function WalletView() {
  useDocumentTitle("Account wallet & history");
  const [client, setClient] = useState<string>("");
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
      const res = await api.faucet();
      if (res.skipped) {
        // HashKey testnet mode: the gateway relayer pays the top-up and could not (no gas or no test USDC)
        toast.error(`Top-up failed. On-chain top-ups are sent from the gateway relayer's test USDC — ${res.reason ?? "relayer balance too low"}`);
        return;
      }
      toast.success(
        res.amount
          ? `Sent ${res.amount} test USDC on chain${res.capped ? " (per-request limit)" : ""}`
          : "Topped up 10 test USDC",
      );
      await wallet.reload();
      void refreshWallet();
    } catch (e) {
      toast.error(errorMessage(e));
    } finally {
      setFauceting(false);
    }
  };

  if (wallet.loading && !wallet.data) return <PageLoader label="Loading wallet…" />;
  if (wallet.error && !wallet.data)
    return (
      <div className="container page">
        <Alert tone="danger" title="Could not load the wallet">
          {wallet.error}
        </Alert>
      </div>
    );
  if (!wallet.data) return null;

  const w = wallet.data.wallet;
  const p = w.policy;
  const usdc = usdcBalance(w.balances);
  const all = invocations.data ?? [];
  const clients = Array.from(new Set(all.map((i) => i.client ?? "api")));
  const shown = client ? all.filter((i) => (i.client ?? "api") === client) : all;

  return (
    <div className="container page wallet-page">
      <header className="page-head">
        <div>
          <h1>Account wallet & history</h1>
          <p className="page-sub">
            This account's wallet and the calls it paid for on every channel (web console, A2A, MCP, OpenAI API, Delego). Agents hold no
            keys: the wallet key is kept by the Spend Guard built into Delego, which signs (EIP-712) only payments that pass the policy.
            Manage the policy and human approvals in <Link to={DELEGO.policy}>Delego</Link>.
          </p>
        </div>
        <div className="page-head-actions">
          <Button variant="secondary" onClick={reloadAll} icon="↻">
            Refresh
          </Button>
        </div>
      </header>

      <div className="wallet-top">
        <Card
          className="wallet-card"
          title="Account wallet"
          subtitle={w.label}
          actions={
            <Button onClick={faucet} loading={fauceting} icon="💧">
              Top up test USDC
            </Button>
          }
        >
          <div className="wallet-balance">
            <span className="wallet-balance-label">Balance</span>
            <span className="wallet-balance-value">{usdc !== null ? formatAmount(usdc, 6) : "—"}</span>
            <span className="wallet-balance-coin">USDC</span>
            {w.frozen ? (
              <Badge tone="danger" dot>
                Frozen
              </Badge>
            ) : (
              <Badge tone="success" dot>
                Active
              </Badge>
            )}
          </div>
          <dl className="kv-grid">
            <KV label="Wallet address">
              <Hash value={w.address} label="Wallet address" head={8} tail={6} />
            </KV>
            <KV label="Spent in 24 h">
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

      <Card
        title="Call history"
        subtitle="Calls paid from the web console, A2A (including Delego delegations), MCP and the OpenAI API"
        actions={
          clients.length > 1 ? (
            <div className="chips" role="group" aria-label="Channel filter">
              <button type="button" className={!client ? "chip chip-sm active" : "chip chip-sm"} aria-pressed={!client} onClick={() => setClient("")}>
                All {all.length}
              </button>
              {clients.map((c) => (
                <button
                  key={c}
                  type="button"
                  className={client === c ? "chip chip-sm active" : "chip chip-sm"}
                  aria-pressed={client === c}
                  onClick={() => setClient(client === c ? "" : c)}
                >
                  {CLIENT_LABEL[c] ?? c} {all.filter((i) => (i.client ?? "api") === c).length}
                </button>
              ))}
            </div>
          ) : undefined
        }
      >
        {invocations.loading && !invocations.data ? (
          <PageLoader />
        ) : shown.length === 0 ? (
          <EmptyState
            compact
            icon="⚡"
            title="You haven't called any agents yet"
            action={
              <Link to="/market" className="ext-link">
                Find agents in the market →
              </Link>
            }
          />
        ) : (
          <div className="table-wrap">
            <table className="table">
              <thead>
                <tr>
                  <th scope="col">Time</th>
                  <th scope="col">Agent</th>
                  <th scope="col">Status</th>
                  <th scope="col" className="num">
                    Amount
                  </th>
                  <th scope="col">Channel</th>
                  <th scope="col" className="num">
                    Run time
                  </th>
                  <th scope="col">Transaction</th>
                  <th scope="col">Refund</th>
                </tr>
              </thead>
              <tbody>
                {shown.map((inv) => (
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
                      <Badge tone={inv.client === "a2a" ? "info" : "neutral"}>{CLIENT_LABEL[inv.client ?? "api"] ?? inv.client}</Badge>
                    </td>
                    <td className="num">{formatMs(inv.duration_ms)}</td>
                    <td>
                      <TxHash hash={inv.receipt?.tx_hash} flowId={inv.receipt?.flow_id ?? inv.flow_id} />
                    </td>
                    <td>
                      {inv.refund ? (
                        <span className="refund-cell">
                          <Badge tone={inv.refund.status === "executed" ? "warning" : "danger"}>
                            {inv.refund.status === "executed" ? "Refunded" : `Refund ${inv.refund.status ?? "failed"}`}
                          </Badge>
                          {inv.refund.tx_hash && <TxHash hash={inv.refund.tx_hash} label="Refund transaction" />}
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
