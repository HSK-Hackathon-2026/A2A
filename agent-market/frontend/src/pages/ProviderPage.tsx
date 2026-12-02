// Providers & settlement: my agents (status toggle), market ledger, on-chain settlement payouts.
import { useState } from "react";
import { Link, useNavigate } from "react-router-dom";
import { api, errorMessage } from "../api";
import { AgentIcon } from "../components/AgentCard";
import { Hash, TxHash } from "../components/Hash";
import { Money } from "../components/Money";
import { ReviewItem, Stars } from "../components/Reviews";
import { KindBadge, SettlementBadge } from "../components/StatusBadge";
import { TierBadge, holdText } from "../components/TierBadge";
import { Alert, Badge, Button, Card, EmptyState, LinkButton, PageLoader, Stat, Toggle, type Tone } from "../components/ui";
import { useAuth } from "../lib/auth";
import {
  formatCount,
  formatDateTime,
  formatDuration,
  formatMs,
  formatPercent,
  formatUsd,
  timeAgo,
  toNumber,
} from "../lib/format";
import { useAsync, useDocumentTitle, useNow } from "../lib/hooks";
import { useToast } from "../lib/toast";
import type { AgentDetail, Dispute, DisputeAction, DisputeStatus, ProviderPayout, Review, Settlement } from "../types";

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

function releaseIn(iso: string, now: number): string {
  const t = new Date(iso).getTime();
  if (Number.isNaN(t)) return "—";
  const sec = (t - now) / 1000;
  return sec <= 60 ? "releasing soon" : `in ${formatDuration(Math.ceil(sec / 60) * 60)}`;
}

function PayoutBlock({ payout: p, name, now }: { payout: ProviderPayout; name: string; now: number }) {
  const c = p.credit;
  const held = p.held ?? [];
  const disputed = p.disputed ?? [];
  return (
    <section className="payout" aria-label={`${name} awaiting payout`}>
      <div className="payout-head">
        <strong>{name}</strong>
        <TierBadge tier={c?.tier ?? (p.exempt ? "PLATFORM" : null)} />
        {!p.exempt && c && (
          <span className="muted small">
            Price ceiling per call <Money value={c.max_price_usd} /> ·{" "}
            {c.hold_hours === 0 ? "no payout hold" : `payout hold ${holdText(c.hold_hours)}`}
          </span>
        )}
      </div>
      {p.exempt ? (
        <p className="muted small">Run by the market itself: all unsettled revenue is paid at the next settlement, with no hold.</p>
      ) : (
        <>
          <div className="payout-amounts">
            <Stat label="Ready for payout" value={<Money value={p.releasable_usd} />} tone="accent" hint="Paid at the next settlement" />
            <Stat
              label="On hold"
              value={<Money value={p.held_usd} />}
              hint={c?.hold_hours === 0 ? "This tier has no hold" : `Tier hold ${holdText(c?.hold_hours)}`}
            />
            <Stat
              label="Held by a bad review"
              value={<Money value={p.disputed_usd} />}
              tone={(toNumber(p.disputed_usd) ?? 0) > 0 ? "danger" : undefined}
              hint="Payments reviewed 2 or lower"
            />
          </div>
          {held.length > 0 && (
            <div className="payout-list">
              <p className="payout-list-title">
                On hold · {formatCount(held.length)} {held.length === 1 ? "payment" : "payments"}
              </p>
              <div className="table-wrap">
                <table className="table">
                  <thead>
                    <tr>
                      <th scope="col">Call</th>
                      <th scope="col" className="num">
                        Amount
                      </th>
                      <th scope="col">Release time</th>
                    </tr>
                  </thead>
                  <tbody>
                    {held.map((h) => (
                      <tr key={h.invocation_id}>
                        <td>
                          <Hash value={h.invocation_id} label="Call ID" head={8} tail={4} />
                        </td>
                        <td className="num">
                          <Money value={h.amount} />
                        </td>
                        <td>
                          {formatDateTime(h.release_at)} <span className="muted small">· {releaseIn(h.release_at, now)}</span>
                        </td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            </div>
          )}
          {disputed.length > 0 && (
            <div className="payout-list">
              <p className="payout-list-title">
                Held by a bad review · {formatCount(disputed.length)} {disputed.length === 1 ? "payment" : "payments"}
              </p>
              <div className="table-wrap">
                <table className="table">
                  <thead>
                    <tr>
                      <th scope="col">Call</th>
                      <th scope="col" className="num">
                        Amount
                      </th>
                    </tr>
                  </thead>
                  <tbody>
                    {disputed.map((d) => (
                      <tr key={d.invocation_id}>
                        <td>
                          <Hash value={d.invocation_id} label="Call ID" head={8} tail={4} />
                          {d.refund && d.refund !== "blocked" && (
                            <>
                              {" "}
                              <Badge tone="info">Refund in progress</Badge>
                            </>
                          )}
                        </td>
                        <td className="num">
                          <Money value={d.amount} />
                        </td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            </div>
          )}
        </>
      )}
    </section>
  );
}

/** Operator queue: reviews held for a human look (suspected hidden instructions in the reason). */
function HeldReviewQueue({ refreshKey, onChanged }: { refreshKey: number; onChanged: () => void }) {
  const toast = useToast();
  const held = useAsync(() => api.heldReviews(), [refreshKey]);
  const [busy, setBusy] = useState<{ id: string; action: "accept" | "drop" } | null>(null);

  const decide = async (r: Review, accept: boolean) => {
    setBusy({ id: r.id, action: accept ? "accept" : "drop" });
    try {
      await (accept ? api.acceptReview(r.id) : api.dropReview(r.id));
      toast.success(accept ? "Review recorded" : "Review dropped");
    } catch (e) {
      toast.error(errorMessage(e));
    } finally {
      setBusy(null);
      onChanged(); // reloads this queue, the dispute queue and the payout card
    }
  };

  return (
    <Card
      title="Reviews awaiting a check"
      subtitle="Held because the reason may hide instructions. Recording a review counts it toward the seller's credit; dropping it does not."
      actions={
        <Button size="sm" variant="ghost" onClick={() => void held.reload()} loading={held.loading && !!held.data}>
          Refresh
        </Button>
      }
    >
      {held.error ? (
        <Alert tone="danger">{held.error}</Alert>
      ) : !held.data ? (
        <PageLoader />
      ) : held.data.length === 0 ? (
        <EmptyState compact title="No reviews to check" />
      ) : (
        <ul className="review-list">
          {held.data.map((r) => (
            <ReviewItem key={r.id} review={r}>
              <div className="review-admin">
                <span className="small muted">
                  Agent <Link to={`/agents/${encodeURIComponent(r.agent_id)}`}>{r.agent_id}</Link>
                </span>
                {r.flags.length > 0 && (
                  <span className="code-chips">
                    {r.flags.map((f) => (
                      <code key={f} className="chip-code warn">
                        {f}
                      </code>
                    ))}
                  </span>
                )}
                <span className="review-admin-actions">
                  <Button
                    size="sm"
                    variant="success"
                    loading={busy?.id === r.id && busy.action === "accept"}
                    disabled={!!busy}
                    onClick={() => void decide(r, true)}
                  >
                    Record
                  </Button>
                  <Button
                    size="sm"
                    variant="danger"
                    loading={busy?.id === r.id && busy.action === "drop"}
                    disabled={!!busy}
                    onClick={() => void decide(r, false)}
                  >
                    Drop
                  </Button>
                </span>
              </div>
            </ReviewItem>
          ))}
        </ul>
      )}
    </Card>
  );
}

const DISPUTE_STATE: Record<DisputeStatus, { label: string; tone: Tone }> = {
  approval: { label: "Awaiting human approval in Spend Guard", tone: "warning" },
  unconfirmed: { label: "Refund sent, awaiting block confirmation", tone: "info" },
  unknown: { label: "Refund outcome needs a check", tone: "warning" },
  sending: { label: "Refund outcome needs a check", tone: "warning" },
  blocked: { label: "Refund refused — can be retried", tone: "danger" },
  done: { label: "Refunded", tone: "success" },
};

function disputeState(status: DisputeStatus | null): { label: string; tone: Tone } {
  return status ? (DISPUTE_STATE[status] ?? { label: status, tone: "neutral" }) : { label: "Not decided yet", tone: "neutral" };
}

/** Actions that ask first: what the operator is about to do, and the button that does it. */
const DISPUTE_CONFIRM: Partial<Record<DisputeAction, { question: (d: Dispute) => string; label: string }>> = {
  refund: { question: (d) => `Refund the full ${formatUsd(d.refund_usd)} to the buyer?`, label: "Refund" },
  sent: { question: () => "Have you confirmed that the buyer was refunded?", label: "Mark as refunded" },
  "not-sent": { question: () => "Have you confirmed that no transfer went out?", label: "Mark as not sent" },
};

/** Operator queue: payments a bad review (score ≤ 2) keeps back from the seller — refund the buyer or pay the seller. */
function DisputeQueue({ refreshKey, onChanged }: { refreshKey: number; onChanged: () => void }) {
  const toast = useToast();
  const list = useAsync(() => api.disputes(), [refreshKey]);
  const [busy, setBusy] = useState<{ id: string; action: DisputeAction } | null>(null);
  const [confirming, setConfirming] = useState<{ id: string; action: DisputeAction } | null>(null);

  const act = async (d: Dispute, action: DisputeAction) => {
    setBusy({ id: d.invocation_id, action });
    try {
      const res = await api.decideDispute(d.invocation_id, action);
      const status = ("dispute" in res ? res.dispute : res).status;
      if (action === "release") toast.success("Released to the seller — it settles after the hold");
      else if (action === "not-sent") toast.info("Marked as not sent — you can refund or release it again");
      else if (status === "done") toast.success(action === "sent" ? "Marked as refunded" : `Refunded ${formatUsd(d.refund_usd)} to the buyer`);
      else toast.info(`Refund in progress — ${disputeState(status).label}`); // 202: out, not finished
    } catch (e) {
      toast.error(errorMessage(e));
    } finally {
      setBusy(null);
      setConfirming(null);
      onChanged();
    }
  };

  const button = (d: Dispute, action: DisputeAction, label: string, variant: "primary" | "secondary", ask = false) => (
    <Button
      key={`${action}-${label}`}
      size="sm"
      variant={variant}
      loading={busy?.id === d.invocation_id && busy.action === action}
      disabled={!!busy}
      onClick={() => (ask ? setConfirming({ id: d.invocation_id, action }) : void act(d, action))}
    >
      {label}
    </Button>
  );

  const actions = (d: Dispute) => {
    const s = d.dispute_status;
    if (s === null || s === "blocked") return [button(d, "refund", "Refund", "primary", true), button(d, "release", "Release", "secondary")];
    if (s === "done") return [];
    // `refund` again only looks up the earlier transfer, it never sends twice: no confirmation needed
    const out = [button(d, "refund", "Check again", "primary")];
    if (s === "unknown" || s === "sending" || s === "unconfirmed") out.push(button(d, "sent", "Mark as refunded", "secondary", true));
    if (s === "unknown" || s === "sending") out.push(button(d, "not-sent", "Mark as not sent", "secondary", true));
    return out;
  };

  return (
    <Card
      title="Payments held by a bad review"
      subtitle="Payments reviewed 2 or lower are kept back from the seller. Refund returns the whole payment, fee included, to the buyer; Release settles it to the seller after the hold."
      actions={
        <Button size="sm" variant="ghost" onClick={() => void list.reload()} loading={list.loading && !!list.data}>
          Refresh
        </Button>
      }
    >
      {list.error ? (
        <Alert tone="danger">{list.error}</Alert>
      ) : !list.data ? (
        <PageLoader />
      ) : list.data.length === 0 ? (
        <EmptyState compact title="No payments held by a bad review" />
      ) : (
        <ul className="review-list">
          {list.data.map((d) => {
            const st = disputeState(d.dispute_status);
            const ask = confirming?.id === d.invocation_id ? confirming.action : null;
            const confirm = ask ? DISPUTE_CONFIRM[ask] : undefined;
            return (
              <li key={d.invocation_id} className="review-item">
                <div className="review-head">
                  {d.score !== null ? (
                    <>
                      <Stars score={d.score} />
                      <span className="review-score">{d.score}/5</span>
                    </>
                  ) : (
                    <span className="muted small">No review</span>
                  )}
                  <span className="small muted">
                    Agent <Link to={`/agents/${encodeURIComponent(d.agent_id)}`}>{d.agent_id}</Link>
                  </span>
                  <span className="muted small" title={formatDateTime(d.paid_at)}>
                    Paid {timeAgo(d.paid_at)}
                  </span>
                  <span className="review-chain">
                    <Badge tone={st.tone} dot>
                      {st.label}
                    </Badge>
                  </span>
                </div>
                {d.reason ? (
                  <p className="review-reason">{d.reason}</p>
                ) : (
                  <p className="muted small">The review was dropped, but a refund is still in progress.</p>
                )}
                <p className="dispute-amounts small">
                  Refund amount <Money value={d.refund_usd} strong /> <span className="muted">(fee included)</span> · seller's share{" "}
                  <Money value={d.net} />
                </p>
                {d.error && <p className={d.dispute_status === "blocked" ? "danger-text small" : "muted small"}>{d.error}</p>}
                <div className="review-admin">
                  <Hash value={d.invocation_id} label="Call ID" head={8} tail={4} />
                  <span className="review-admin-actions">
                    {ask && confirm ? (
                      <span className="inline-confirm" role="group" aria-label={`Confirm: ${confirm.label}`}>
                        <span className="small dispute-question">{confirm.question(d)}</span>
                        <Button size="sm" variant="primary" loading={!!busy} onClick={() => void act(d, ask)}>
                          {confirm.label}
                        </Button>
                        <Button size="sm" variant="ghost" disabled={!!busy} onClick={() => setConfirming(null)}>
                          Cancel
                        </Button>
                      </span>
                    ) : (
                      actions(d)
                    )}
                  </span>
                </div>
              </li>
            );
          })}
        </ul>
      )}
    </Card>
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
  const payouts = useAsync(() => api.providerPayouts(), [user?.id], !!user);
  const now = useNow(30_000, !!payouts.data?.length);
  const [settling, setSettling] = useState(false);
  const [settleResult, setSettleResult] = useState<Settlement[] | null>(null);
  // operator actions on reviews or disputes reload both queues, the payout card and the ledger
  const [adminTick, setAdminTick] = useState(0);
  const adminChanged = () => {
    setAdminTick((n) => n + 1);
    void payouts.reload();
    void ledger.reload();
  };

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
      void payouts.reload();
    } catch (e) {
      toast.error(errorMessage(e));
    } finally {
      setSettling(false);
    }
  };

  const totals = ledger.data?.totals;
  const providerNames = new Map<string, string>();
  for (const l of [...(ledger.data?.providers ?? []), ...(dash.data?.ledger ?? [])]) {
    if (l.provider_name) providerNames.set(l.provider_id, l.provider_name);
  }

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

      {isAdmin && <HeldReviewQueue refreshKey={adminTick} onChanged={adminChanged} />}
      {isAdmin && <DisputeQueue refreshKey={adminTick} onChanged={adminChanged} />}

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

      {user && (payouts.error || (payouts.data && payouts.data.length > 0)) && (
        <Card
          className="payout-card"
          title="Awaiting payout"
          subtitle="Revenue is held for a while, depending on the seller's tier. Amounts released from hold are paid at the next settlement."
        >
          {payouts.error ? (
            <Alert tone="danger">{payouts.error}</Alert>
          ) : (
            payouts.data?.map((p) => (
              <PayoutBlock key={p.provider_id} payout={p} name={providerNames.get(p.provider_id) ?? p.provider_id} now={now} />
            ))
          )}
        </Card>
      )}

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
