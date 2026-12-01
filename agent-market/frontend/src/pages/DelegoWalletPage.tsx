// Delego wallet: the wallet Delego pays from on the user's behalf — balance and top-up, the kill switch, payments
// waiting for a human decision, per-conversation budgets and the spend limits. The key never leaves the built-in
// spend guard; only the signed-in human can approve, freeze or change anything here.
import { useState } from "react";
import { Link, useNavigate, useSearchParams } from "react-router-dom";
import { api, errorMessage } from "../api";
import { ApprovalInbox } from "../components/guard/ApprovalInbox";
import { BudgetList } from "../components/guard/BudgetList";
import { DecisionModal } from "../components/guard/DecisionDetail";
import { GuardModeBadge } from "../components/guard/GuardBadges";
import { PolicySummary, SpendMeter } from "../components/guard/GuardParts";
import { guardLink } from "../components/guard/links";
import { KillSwitch } from "../components/guard/KillSwitch";
import { Hash } from "../components/Hash";
import { Alert, Badge, Button, Card, KV, LinkButton, PageLoader } from "../components/ui";
import { useAuth } from "../lib/auth";
import { formatAmount, usdcBalance } from "../lib/format";
import { useDocumentTitle, usePolling } from "../lib/hooks";
import { DELEGO } from "../lib/service";
import { useToast } from "../lib/toast";
import type { Wallet } from "../types";

export default function DelegoWalletPage() {
  useDocumentTitle("Wallet");
  const { refreshWallet } = useAuth();
  const toast = useToast();
  const navigate = useNavigate();
  const [params] = useSearchParams();
  const highlight = params.get("approval");
  const ov = usePolling(() => api.guard(), [], { interval: 5000 });
  const [openDecision, setOpenDecision] = useState<string | null>(null);
  const [fauceting, setFauceting] = useState(false);
  const data = ov.data;
  const w = data?.wallet;

  const onWalletChange = (next: Wallet) => {
    ov.setData((prev) => (prev ? { ...prev, wallet: { ...prev.wallet, ...next } } : prev));
    void ov.refresh();
    void refreshWallet();
  };

  const faucet = async () => {
    setFauceting(true);
    try {
      const res = await api.faucet();
      if (res.skipped) {
        toast.error(`Could not top up. On a live chain, top-ups are sent from the gateway relayer's test USDC — ${res.reason ?? "relayer balance too low"}`);
        return;
      }
      toast.success(res.amount ? `Sent ${res.amount} test USDC on chain${res.capped ? " (per-request cap)" : ""}` : "Topped up 10 test USDC");
      void ov.refresh();
      void refreshWallet();
    } catch (e) {
      toast.error(errorMessage(e));
    } finally {
      setFauceting(false);
    }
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

  const usdc = usdcBalance(w.balances);
  const s = data.stats;

  return (
    <div className="container page dg-wallet-page">
      <header className="page-head">
        <div>
          <h1>Wallet</h1>
          <p className="page-sub">
            The wallet Delego pays from on your behalf. The key is held by the <strong>Spend Guard</strong> built into Delego, which makes an
            EIP-712 signature only when a delegated task's payment request passes the policy. The same account wallet is used in AgentPort (
            <Link to="/wallet">Account wallet &amp; history</Link>).
          </p>
        </div>
        <div className="page-head-actions">
          <GuardModeBadge mode={data.mode} embedded={data.embedded} />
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
            {(w.balances ?? []).map((b) => (
              <KV key={`${b.coin}-${b.network}`} label={`${b.coin} · ${b.network ?? ""}`}>
                {formatAmount(b.balance, 6)}
              </KV>
            ))}
          </dl>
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

      <DecisionModal id={openDecision} onClose={() => setOpenDecision(null)} gatewayUrl={data.gateway_url} />
    </div>
  );
}
