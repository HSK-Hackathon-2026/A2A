// AgentPort account wallet & history: the account's testnet wallet (network, address, USDC balance read from the payment
// chain, link to a public faucet, the wallet the account pays HSP orders from), the payment protection it is under
// (Delego's spend guard — one policy for every channel) and the paid call history of every channel (web console, A2A,
// MCP, OpenAI API, HTTP API) with each call's review. Policy, approvals and the decision log live in Delego.
import { useState } from "react";
import { Link, Navigate, useSearchParams } from "react-router-dom";
import { api } from "../api";
import { GuardModeBadge, NetworkBadge } from "../components/guard/GuardBadges";
import { PolicySummary } from "../components/guard/GuardParts";
import { DecisionSplit } from "../components/guard/GuardStats";
import { guardLink } from "../components/guard/links";
import { AddressHash, Hash, TxHash } from "../components/Hash";
import { Money } from "../components/Money";
import { OnchainRecordPanel, OnchainState, ReviewForm, ReviewItem, Stars } from "../components/Reviews";
import { InvocationStatusBadge, RefundBadge, CLIENT_LABEL } from "../components/StatusBadge";
import { Alert, Badge, Button, Card, EmptyState, KV, LinkButton, Modal, PageLoader } from "../components/ui";
import { useAuth } from "../lib/auth";
import { networkName } from "../lib/chain";
import { formatAmount, formatCount, formatDateTime, formatMs, formatUsd, timeAgo, usdcBalance } from "../lib/format";
import { useAsync, useDocumentTitle, usePolling } from "../lib/hooks";
import { DELEGO } from "../lib/service";
import type { Invocation, Review, SpendPolicy, Wallet } from "../types";

/** Below this many USDC the wallet covers only a few calls. */
const LOW_BALANCE_USDC = 0.1;

function sameAddress(a: string | null | undefined, b: string | null | undefined): boolean {
  return !!a && !!b && a.toLowerCase() === b.toLowerCase();
}

/** A paid call that succeeded and has no review yet: its payer can review it (once). */
function reviewable(inv: Invocation): boolean {
  return inv.status === "succeeded" && !inv.review && !!inv.amount && (inv.receipt != null || inv.paid_at != null);
}

/** The call's review as a full `Review` for the review components (the row carries a short one). */
function asReview(inv: Invocation): Review | null {
  const r = inv.review;
  if (!r) return null;
  return {
    id: r.id,
    invocation_id: inv.id,
    agent_id: inv.agent_id,
    provider_id: "",
    score: r.score,
    reason: r.reason,
    status: (r.status as Review["status"]) ?? "recorded",
    source: (r.source as Review["source"]) ?? "human",
    flags: [],
    created_at: inv.completed_at ?? inv.created_at,
    onchain: r.onchain,
  };
}

/** Review dialog of one call: write the review, or see it and (self-custody payers) record it on chain. */
function ReviewDialog({ inv, walletAddress, onClose, onChanged }: { inv: Invocation; walletAddress: string; onClose: () => void; onChanged: () => void }) {
  const custodial = sameAddress(inv.receipt?.payer, walletAddress) || !inv.receipt?.payer;
  const review = asReview(inv);
  return (
    <Modal open title={`Review · ${inv.agent_name}`} onClose={onClose}>
      {review ? (
        <>
          <ul className="review-list">
            <ReviewItem review={review} custodial={custodial} />
          </ul>
          {review.status === "held" ? (
            <p className="muted small">The operator reads this review before it is recorded.</p>
          ) : (
            <OnchainRecordPanel review={review} custodial={custodial} onChange={onChanged} />
          )}
        </>
      ) : (
        <ReviewForm invocationId={inv.id} custodial={custodial} onSubmitted={onChanged} />
      )}
    </Modal>
  );
}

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
        <GuardModeBadge embedded={ov?.embedded} network={ov?.network?.name} />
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

function WalletView() {
  useDocumentTitle("Account wallet & history");
  const [client, setClient] = useState<string>("");
  const { refreshWallet } = useAuth();
  const wallet = useAsync(() => api.wallet(), []);
  const invocations = useAsync(() => api.invocations(), []);
  const [reviewing, setReviewing] = useState<string | null>(null);

  const reloadAll = () => {
    void wallet.reload();
    void invocations.reload();
    void refreshWallet();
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
  const net = w.network ?? wallet.data.network;
  const balances = w.balances ?? wallet.data.balances;
  const usdc = usdcBalance(balances, net?.name);
  const faucet = w.faucet_url ?? wallet.data.faucet_url ?? net?.faucet_url ?? null;
  const payingWallet = w.paying_wallet !== undefined ? w.paying_wallet : wallet.data.paying_wallet;
  const balanceError = w.balances_error ?? null;
  const low = usdc !== null && Number(usdc) < LOW_BALANCE_USDC;
  const all = invocations.data ?? [];
  const reviewInv = reviewing ? all.find((i) => i.id === reviewing) ?? null : null;
  const clients = Array.from(new Set(all.map((i) => i.client ?? "api")));
  const shown = client ? all.filter((i) => (i.client ?? "api") === client) : all;

  return (
    <div className="container page wallet-page">
      <header className="page-head">
        <div>
          <h1>Account wallet & history</h1>
          <p className="page-sub">
            This account's testnet wallet and the calls it paid for on every channel (web console, A2A, MCP, OpenAI API, Delego). Agents hold no
            keys: the wallet key is kept by the Spend Guard built into Delego, which signs an EIP-3009 authorization for an HSP order only after the
            pre-signature checks and your spend policy pass. Manage the policy and human approvals in <Link to={DELEGO.policy}>Delego</Link>.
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
            <span className="wallet-card-actions">
              <NetworkBadge network={net?.name} />
              {faucet && (
                <a className="btn btn-secondary btn-sm" href={faucet} target="_blank" rel="noopener noreferrer" title="Public testnet faucet (opens a new tab)">
                  Get test USDC ↗
                </a>
              )}
            </span>
          }
        >
          <div className="wallet-balance">
            <span className="wallet-balance-label">Balance</span>
            <span className="wallet-balance-value">{usdc !== null ? formatAmount(usdc, 6) : "—"}</span>
            <span className="wallet-balance-coin">{net?.coin ?? "USDC"}</span>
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
          {balanceError && (
            <Alert tone="warning" title="Could not read the balance from the chain">
              {balanceError}
            </Alert>
          )}
          {low && (
            <Alert tone="warning" title="Low balance">
              Under {LOW_BALANCE_USDC.toFixed(2)} {net?.coin ?? "USDC"} covers only a few calls. Send test {net?.coin ?? "USDC"} on {networkName(net?.name)} to the
              address below{faucet ? " — the faucet link above gives it for free" : ""}. Balances are read from the chain, so a transfer shows here
              once it is in a block.
            </Alert>
          )}
          <dl className="kv-grid">
            <KV label="Wallet address">
              {net?.address_url ? (
                <Hash value={w.address} href={net.address_url} label="Wallet address" head={8} tail={6} />
              ) : (
                <AddressHash address={w.address} label="Wallet address" />
              )}
            </KV>
            <KV label="Network">
              {networkName(net?.name)} {net?.chain_id ? <span className="muted">(chain {net.chain_id})</span> : null}
            </KV>
            <KV label="Pays HSP orders from">
              {payingWallet ? (
                sameAddress(payingWallet, w.address) ? (
                  <span>
                    This wallet <span className="muted small">· custodial (the Spend Guard signs)</span>
                  </span>
                ) : (
                  <span>
                    <AddressHash address={payingWallet} chain={net?.chain_id} label="Paying wallet" />{" "}
                    <span className="muted small">· your own wallet</span>
                  </span>
                )
              ) : (
                <span className="muted small">Not chosen yet — the first paid call binds the wallet that pays it</span>
              )}
            </KV>
            <KV label="Spent in 24 h">
              <Money value={w.spent_24h_usd} strong /> <span className="muted">/ {formatUsd(p?.daily_limit_usd)}</span>
            </KV>
            {(balances ?? []).map((b) => (
              <KV key={`${b.token}-${b.network}`} label={`${b.token} · ${networkName(b.network)}`}>
                {formatAmount(b.amount, 6)}{" "}
                {b.contract && <AddressHash address={b.contract} chain={b.chain_id} label={`${b.token} contract`} />}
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
                  <th scope="col">Review</th>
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
                      <TxHash hash={inv.receipt?.tx_hash} chain={inv.receipt?.chain_id ?? "payment"} url={inv.receipt?.explorer_url} />
                    </td>
                    <td>
                      {inv.refund ? (
                        <span className="refund-cell">
                          <RefundBadge status={inv.refund.status} />
                          {inv.refund.tx_hash && <TxHash hash={inv.refund.tx_hash} url={inv.refund.explorer_url} label="Refund transaction" />}
                        </span>
                      ) : (
                        <span className="muted">—</span>
                      )}
                    </td>
                    <td>
                      {inv.review ? (
                        <span className="review-cell">
                          <button type="button" className="link-btn review-cell-btn" onClick={() => setReviewing(inv.id)} title={inv.review.reason}>
                            <Stars score={inv.review.score} />
                          </button>
                          {inv.review.status === "held" ? (
                            <Badge tone="warning">Held for a check</Badge>
                          ) : (
                            <OnchainState
                              onchain={inv.review.onchain}
                              custodial={sameAddress(inv.receipt?.payer, w.address) || !inv.receipt?.payer}
                            />
                          )}
                        </span>
                      ) : reviewable(inv) ? (
                        <Button size="sm" variant="secondary" icon="★" onClick={() => setReviewing(inv.id)}>
                          Review
                        </Button>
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
      {reviewInv && (
        <ReviewDialog
          key={reviewInv.id}
          inv={reviewInv}
          walletAddress={w.address}
          onClose={() => setReviewing(null)}
          onChanged={() => void invocations.reload()}
        />
      )}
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
