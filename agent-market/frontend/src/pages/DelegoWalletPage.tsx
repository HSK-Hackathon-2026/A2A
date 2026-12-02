// Delego wallet: the wallet Delego pays from on the user's behalf — its testnet network, address and USDC balance
// read from the payment chain (test USDC comes from the public faucet), the kill switch, payments waiting for a human
// decision, per-conversation budgets and the spend limits. The key never leaves the built-in
// spend guard; only the signed-in human can approve, freeze or change anything here.
import { useState } from "react";
import { Link, useNavigate, useSearchParams } from "react-router-dom";
import { api } from "../api";
import { ApprovalInbox } from "../components/guard/ApprovalInbox";
import { BudgetList } from "../components/guard/BudgetList";
import { DecisionModal } from "../components/guard/DecisionDetail";
import { GuardModeBadge } from "../components/guard/GuardBadges";
import { PolicySummary, SpendMeter } from "../components/guard/GuardParts";
import { guardLink } from "../components/guard/links";
import { KillSwitch } from "../components/guard/KillSwitch";
import { AddressHash } from "../components/Hash";
import { Alert, Badge, Button, Card, KV, LinkButton, PageLoader } from "../components/ui";
import { useAuth } from "../lib/auth";
import { networkName } from "../lib/chain";
import { formatAmount, formatUsd, usdcBalance } from "../lib/format";
import { useAsync, useDocumentTitle, usePolling } from "../lib/hooks";
import { DELEGO } from "../lib/service";
import { useSystem } from "../lib/system";
import type { Wallet } from "../types";

export default function DelegoWalletPage() {
  useDocumentTitle("Wallet");
  const { refreshWallet } = useAuth();
  const navigate = useNavigate();
  const [params] = useSearchParams();
  const highlight = params.get("approval");
  const ov = usePolling(() => api.guard(), [], { interval: 5000 });
  // the account's paying wallet (the address its HSP orders are bound to) comes with the wallet view
  const acct = useAsync(() => api.wallet(), []);
  const { payment } = useSystem();
  const [openDecision, setOpenDecision] = useState<string | null>(null);
  const data = ov.data;
  const w = data?.wallet;

  const onWalletChange = (next: Wallet) => {
    ov.setData((prev) => (prev ? { ...prev, wallet: { ...prev.wallet, ...next } } : prev));
    void ov.refresh();
    void refreshWallet();
  };


  if (!data && ov.loading) return <PageLoader label="Loading the wallet…" />;
  if (!data || !w)
    return (
      <div className="container page">
        <Alert tone="danger" title="Could not load the wallet">
          {ov.error}
        </Alert>
      </div>
    );

  const net = data.network ?? w.network ?? null;
  const usdc = usdcBalance(w.balances, net?.name ?? payment.network);
  const s = data.stats;
  const coin = net?.coin ?? payment.coin ?? "USDC";
  const faucet = w.faucet_url ?? net?.faucet_url ?? acct.data?.faucet_url ?? payment.faucetUrl;
  const balanceError = w.balances_error ?? acct.data?.wallet.balances_error ?? null;
  const payingWallet = acct.data?.paying_wallet ?? acct.data?.wallet.paying_wallet ?? w.paying_wallet ?? null;
  // low: less than one payment at the per-transaction limit (or under $0.10 when the limit is larger)
  const perTx = Number(w.policy?.max_per_tx_usd ?? "0") || 0;
  const low = usdc !== null && Number(usdc) < Math.min(perTx || 0.1, 0.1);
  const sigWait = s.signature_wait_sec ?? w.signature_wait_sec ?? 0;

  return (
    <div className="container page dg-wallet-page">
      <header className="page-head">
        <div>
          <h1>Wallet</h1>
          <p className="page-sub">
            The wallet Delego pays from on your behalf, on the {networkName(net?.name ?? payment.network)} testnet. The key is held by the{" "}
            <strong>Spend Guard</strong> built into Delego, which signs an EIP-3009 authorization only when a delegated task's HSP order passes
            the pre-signature checks and your policy. The same account wallet is used in AgentPort (
            <Link to="/wallet">Account wallet &amp; history</Link>).
          </p>
        </div>
        <div className="page-head-actions">
          <GuardModeBadge embedded={data.embedded} network={data.network?.name} />
          <Button variant="secondary" icon="↻" onClick={() => void ov.reload()}>
            Refresh
          </Button>
        </div>
      </header>

      <KillSwitch wallet={w} onChanged={onWalletChange} />

      <div className="dg-wallet-top">
        <Card
          className="wallet-card"
          title="Delego wallet"
          subtitle={w.label}
          actions={
            faucet ? (
              <a
                className="btn btn-secondary btn-md"
                href={faucet}
                target="_blank"
                rel="noopener noreferrer"
                title={`Public testnet faucet: send test ${coin} on ${networkName(net?.name ?? payment.network)} to this wallet's address`}
              >
                Get test {coin} ↗
              </a>
            ) : undefined
          }
        >
          <div className="wallet-balance">
            <span className="wallet-balance-label">Balance</span>
            <span className="wallet-balance-value">{usdc !== null ? formatAmount(usdc, 6) : "—"}</span>
            <span className="wallet-balance-coin">{coin}</span>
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
          {low && !balanceError && (
            <Alert tone="warning" title={`Low ${coin} balance`}>
              Delego cannot pay for the next delegation with {formatAmount(usdc, 6)} {coin}. Send test {coin} on{" "}
              {networkName(net?.name ?? payment.network)} to the address below{faucet ? " from the public faucet" : ""}; the balance updates once
              the transfer is on chain.
            </Alert>
          )}
          <dl className="kv-grid">
            <KV label="Network">
              {networkName(net?.name ?? payment.network)}
              {(net?.chain_id ?? payment.chainId) ? <span className="muted"> · chain {net?.chain_id ?? payment.chainId}</span> : null}
            </KV>
            <KV label="Wallet address" className="g-kv-wide">
              <AddressHash address={w.address} chain={net?.chain_id ?? "payment"} label="Wallet address" full />
            </KV>
            {(w.balances ?? []).map((b) => (
              <KV key={`${b.token}-${b.network}`} label={`${b.token} · ${networkName(b.network)}`}>
                {formatAmount(b.amount, 6)}
              </KV>
            ))}
            <KV label="Paying wallet for HSP orders">
              {payingWallet ? (
                payingWallet.toLowerCase() === w.address.toLowerCase() ? (
                  <span>This wallet</span>
                ) : (
                  <AddressHash address={payingWallet} chain={net?.chain_id ?? "payment"} label="Paying wallet" />
                )
              ) : (
                <span className="muted" title="Bound with the account's first paid order">
                  Not bound yet
                </span>
              )}
            </KV>
            {w.signed_24h_usd !== undefined && (
              <KV label="Signed in 24 h">
                <span title="Authorizations signed in the last 24 hours, settled or not">{formatUsd(w.signed_24h_usd)}</span>
              </KV>
            )}
          </dl>
          {sigWait > 0 && (
            <p className="small warning-text">
              An earlier signature stays valid for about {Math.max(1, Math.ceil(sigWait / 60))} min — the next payment waits until it is used or
              expires.
            </p>
          )}
          <SpendMeter label="Spent in 24 h" spent={s.spent_24h_usd} limit={s.daily_limit_usd ?? w.policy?.daily_limit_usd} remaining={s.daily_remaining_usd} hint="DAILY_LIMIT when exceeded" />
        </Card>

        <Card
          title="Spend policy summary"
          subtitle="Payments for delegated tasks are checked against this policy right before signing"
          actions={
            <LinkButton to={DELEGO.policy} size="sm" variant="secondary">
              Change →
            </LinkButton>
          }
        >
          <PolicySummary policy={w.policy} />
          <p className="small">
            <Link to={guardLink({ tab: "decisions" })}>Guard decision log</Link> · <Link to={guardLink({ tab: "policy" })}>Edit limits &amp; merchants</Link> ·{" "}
            <Link to={DELEGO.history}>Delegation history</Link>
          </p>
        </Card>
      </div>

      <Card
        title={`Human approval ${s.pending_approvals ? `· ${s.pending_approvals} waiting` : ""}`}
        subtitle="Payments over the approval threshold wait here unsigned. Approve and the guard re-checks the policy, then signs; reject and it ends without a signature. Delego cannot make this decision for you."
      >
        <ApprovalInbox highlightId={highlight} onOpenDecision={setOpenDecision} onChanged={() => void ov.refresh()} />
      </Card>

      <Card title="Budgets per conversation" subtitle="Every conversation (and every inbound A2A request) has its own budget; once its payments add up past the budget, the next one is blocked with SCOPE_BUDGET before signing">
        <BudgetList
          budgets={data.budgets ?? []}
          onShowDecisions={(b) => navigate(b.session_id ? guardLink({ tab: "decisions", session: b.session_id }) : guardLink({ tab: "decisions", scope: b.scope_id }))}
        />
      </Card>

      <DecisionModal id={openDecision} onClose={() => setOpenDecision(null)} />
    </div>
  );
}
