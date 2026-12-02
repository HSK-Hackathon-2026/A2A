// Providers & settlement: my agents (status toggle), payouts awaiting their tier's hold, market ledger, on-chain
// settlement payouts, and for the operator one console with every queue that needs a person: held reviews, disputes,
// the HSP rail (refunds and funds the market cannot move itself), settlements with an unknown outcome and on-chain
// review records.
import { useState, type FormEvent, type ReactNode } from "react";
import { Link, useNavigate } from "react-router-dom";
import { api, errorMessage } from "../api";
import { AgentIcon } from "../components/AgentCard";
import { AddressHash, Hash, OrderId, TxHash } from "../components/Hash";
import { Money } from "../components/Money";
import { OnchainState, ReviewItem, Stars } from "../components/Reviews";
import { HspStatusBadge, InvocationStatusBadge, KindBadge, RefundBadge, SETTLEMENT_OPEN, SettlementBadge } from "../components/StatusBadge";
import { TierBadge, holdText } from "../components/TierBadge";
import { Alert, Badge, Button, Card, EmptyState, LinkButton, PageLoader, Stat, Tabs, Toggle, type Tone } from "../components/ui";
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
import { useAsync, useDocumentTitle, useNow, type AsyncState } from "../lib/hooks";
import { useSystem } from "../lib/system";
import { useToast } from "../lib/toast";
import type {
  AgentDetail,
  Dispute,
  DisputeAction,
  DisputeStatus,
  ProviderPayout,
  RailAttention,
  Review,
  ReviewOnchain,
  Settlement,
} from "../types";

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
            <th scope="col">Run by</th>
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
              <td>{s.mode === "auto" ? <Badge>Automatic</Badge> : s.mode === "manual" ? <Badge>Operator</Badge> : <span className="muted">—</span>}</td>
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

/** One tab of the operator console: what the queue is for, a refresh button, the rows. */
function OpPane({ intro, onRefresh, refreshing, children }: { intro: ReactNode; onRefresh?: () => void; refreshing?: boolean; children: ReactNode }) {
  return (
    <div className="op-pane" role="tabpanel">
      <div className="op-pane-head">
        <p className="muted small">{intro}</p>
        {onRefresh && (
          <Button size="sm" variant="ghost" icon="↻" onClick={onRefresh} loading={refreshing}>
            Refresh
          </Button>
        )}
      </div>
      {children}
    </div>
  );
}

/** Operator queue: reviews held for a human look (suspected hidden instructions in the reason). */
function HeldReviewQueue({ held, onChanged }: { held: AsyncState<Review[]>; onChanged: () => void }) {
  const toast = useToast();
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
    <OpPane
      intro="Held because the reason may hide instructions. Recording a review counts it toward the seller's credit; dropping it does not."
      onRefresh={() => void held.reload()}
      refreshing={held.loading && !!held.data}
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
    </OpPane>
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
function DisputeQueue({ list, onChanged }: { list: AsyncState<Dispute[]>; onChanged: () => void }) {
  const toast = useToast();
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
    <OpPane
      intro="Payments reviewed 2 or lower are kept back from the seller. Refund returns the whole payment, fee included, to the buyer; Release settles it to the seller after the hold."
      onRefresh={() => void list.reload()}
      refreshing={list.loading && !!list.data}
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
    </OpPane>
  );
}

/** Why a rail row needs the operator. */
function railReason(r: RailAttention): { text: string; tone: Tone } {
  if (r.order_status === "mismatch") return { text: "HSP reports a payment that does not match this order", tone: "danger" };
  if (r.call_status === "unredeemed") return { text: "Paid, but nobody collected the result", tone: "warning" };
  if (r.call_status === "failed" || r.call_status === "refund_failed") return { text: "Paid, and the agent failed", tone: "danger" };
  if (r.call_status === "running") return { text: "Paid, and the run was cut off", tone: "warning" };
  if (r.ledger_status === "rail") return { text: "Sale's money is still at the receiving address", tone: "info" };
  return { text: r.call_status, tone: "neutral" };
}

/** Operator queue: the HSP MCP rail — refunds the market cannot send itself, cut-off runs, mismatched payments, and
 *  sales whose money has not been moved to the treasury yet ("Mark as funded" once it has). */
function RailQueue({ list, custodial, onChanged }: { list: AsyncState<RailAttention[]>; custodial: boolean; onChanged: () => void }) {
  const toast = useToast();
  const [busy, setBusy] = useState<string | null>(null);
  const [confirming, setConfirming] = useState<string | null>(null);

  const funded = async (r: RailAttention) => {
    setBusy(r.invocation_id);
    try {
      await api.markRailFunded(r.invocation_id);
      toast.success("Marked as funded — the seller's share joins the next settlement");
    } catch (e) {
      toast.error(errorMessage(e));
    } finally {
      setBusy(null);
      setConfirming(null);
      onChanged();
    }
  };

  return (
    <OpPane
      intro={
        custodial
          ? "Paid calls whose refund did not go out by itself, runs that were cut off, and payments that do not match their order."
          : "The market holds no key for the receiving address: refunds of failed calls are sent by hand from it, and each sale waits here until you move its money to the treasury and mark it as funded."
      }
      onRefresh={() => void list.reload()}
      refreshing={list.loading && !!list.data}
    >
      {list.error ? (
        <Alert tone="danger">{list.error}</Alert>
      ) : !list.data ? (
        <PageLoader />
      ) : list.data.length === 0 ? (
        <EmptyState compact icon="✓" title="Nothing on the HSP rail needs you" />
      ) : (
        <ul className="review-list">
          {list.data.map((r) => {
            const why = railReason(r);
            return (
              <li key={`${r.flow_id}-${r.invocation_id}`} className="review-item">
                <div className="review-head">
                  <Badge tone={why.tone} dot>
                    {why.text}
                  </Badge>
                  <span className="small muted">
                    Agent <Link to={`/agents/${encodeURIComponent(r.agent_id)}`}>{r.agent_id}</Link>
                  </span>
                  <span className="muted small" title={formatDateTime(r.created_at)}>
                    {timeAgo(r.created_at)}
                  </span>
                  <span className="review-chain">
                    <InvocationStatusBadge status={r.call_status} />
                  </span>
                </div>
                <p className="rail-row small">
                  <Money value={r.amount_usd} strong /> <span className="muted">{r.coin ?? ""}</span> · from{" "}
                  <AddressHash address={r.payer} chain={r.network} label="Payer" /> · HSP <HspStatusBadge status={r.hsp_status} /> · transaction{" "}
                  <TxHash hash={r.tx_hash} chain={r.network} />
                </p>
                {r.refund && (
                  <p className="rail-row small">
                    <RefundBadge status={r.refund.status} />
                    {r.refund.status === "manual" && <span className="muted"> Send the refund by hand from the receiving address to the payer.</span>}
                    {r.refund.tx_hash && <TxHash hash={r.refund.tx_hash} url={r.refund.explorer_url} label="Refund transaction" />}
                  </p>
                )}
                {r.error && <p className="muted small">{r.error}</p>}
                <div className="review-admin">
                  <span className="small muted">
                    HSP order <OrderId flowId={r.flow_id} /> · call <Hash value={r.invocation_id} label="Call ID" head={8} tail={4} />
                  </span>
                  {r.ledger_status === "rail" && (
                    <span className="review-admin-actions">
                      {confirming === r.invocation_id ? (
                        <span className="inline-confirm" role="group" aria-label="Confirm: mark as funded">
                          <span className="small dispute-question">Have you moved this sale's money to the treasury?</span>
                          <Button size="sm" loading={busy === r.invocation_id} onClick={() => void funded(r)}>
                            Mark as funded
                          </Button>
                          <Button size="sm" variant="ghost" disabled={!!busy} onClick={() => setConfirming(null)}>
                            Cancel
                          </Button>
                        </span>
                      ) : (
                        <Button size="sm" variant="secondary" disabled={!!busy} onClick={() => setConfirming(r.invocation_id)}>
                          Mark as funded
                        </Button>
                      )}
                    </span>
                  )}
                </div>
              </li>
            );
          })}
        </ul>
      )}
    </OpPane>
  );
}

/** Operator queue: settlements whose transfer the market could not follow — the operator says how they ended. */
function SettlementQueue({ rows, onChanged }: { rows: Settlement[]; onChanged: () => void }) {
  const toast = useToast();
  const [busy, setBusy] = useState<{ id: string; outcome: "sent" | "not-sent" } | null>(null);
  const [confirming, setConfirming] = useState<{ id: string; outcome: "sent" | "not-sent" } | null>(null);
  const open = rows.filter((s) => SETTLEMENT_OPEN.has(s.status));

  const resolve = async (s: Settlement, outcome: "sent" | "not-sent") => {
    setBusy({ id: s.id, outcome });
    try {
      await api.resolveSettlement(s.id, outcome);
      toast.success(outcome === "sent" ? "Marked as paid out" : "Marked as not sent — its entries are owed again");
    } catch (e) {
      toast.error(errorMessage(e));
    } finally {
      setBusy(null);
      setConfirming(null);
      onChanged();
    }
  };

  return (
    <OpPane intro="A payout whose outcome the market could not see. Check the payout wallet on the explorer, then say whether the money arrived. A payout with a transaction can only be followed or marked as sent.">
      {open.length === 0 ? (
        <EmptyState compact icon="✓" title="No settlements to resolve" />
      ) : (
        <ul className="review-list">
          {open.map((s) => {
            // "not sent" cannot be claimed while an approval may still let it go out, or once a transaction exists
            const canNotSent = s.status !== "approval" && s.status !== "unconfirmed" && !s.tx_hash;
            const ask = confirming?.id === s.id ? confirming.outcome : null;
            return (
              <li key={s.id} className="review-item">
                <div className="review-head">
                  <strong>{s.provider_name ?? s.provider_id}</strong>
                  <Money value={s.amount} strong />
                  <span className="muted small">
                    {s.entries ?? 0} {s.entries === 1 ? "call" : "calls"} · {timeAgo(s.created_at)}
                  </span>
                  <span className="review-chain">
                    <SettlementBadge status={s.status} />
                  </span>
                </div>
                {s.error && <p className="muted small">{s.error}</p>}
                <div className="review-admin">
                  <span className="small muted">
                    {s.tx_hash ? (
                      <>
                        Transaction <TxHash hash={s.tx_hash} label="Settlement transaction" />
                      </>
                    ) : (
                      "No transaction recorded"
                    )}
                  </span>
                  <span className="review-admin-actions">
                    {ask ? (
                      <span className="inline-confirm" role="group" aria-label="Confirm the settlement outcome">
                        <span className="small dispute-question">
                          {ask === "sent" ? "Have you confirmed the provider received this payout?" : "Have you confirmed that nothing went out?"}
                        </span>
                        <Button size="sm" loading={!!busy} onClick={() => void resolve(s, ask)}>
                          {ask === "sent" ? "Mark as sent" : "Mark as not sent"}
                        </Button>
                        <Button size="sm" variant="ghost" disabled={!!busy} onClick={() => setConfirming(null)}>
                          Cancel
                        </Button>
                      </span>
                    ) : (
                      <>
                        <Button size="sm" variant="secondary" disabled={!!busy} onClick={() => setConfirming({ id: s.id, outcome: "sent" })}>
                          Mark as sent
                        </Button>
                        {canNotSent && (
                          <Button size="sm" variant="ghost" disabled={!!busy} onClick={() => setConfirming({ id: s.id, outcome: "not-sent" })}>
                            Mark as not sent
                          </Button>
                        )}
                      </>
                    )}
                  </span>
                </div>
              </li>
            );
          })}
        </ul>
      )}
    </OpPane>
  );
}

/** On-chain record states the operator acts on (check where it stands, or start it over). */
const ONCHAIN_ATTENTION = new Set(["failed", "skipped", "stuck", "revoke_failed", "revoke_stuck", "waiting", "pending", "revoke_pending"]);
const ONCHAIN_RETRY = new Set(["failed", "skipped", "stuck", "revoke_failed", "revoke_stuck"]);

/** Recorded and held reviews whose on-chain record needs a look. There is no operator list of records, so they are
 *  gathered from each agent's reviews (up to 50 per agent) and the held queue. */
async function loadOnchainAttention(): Promise<Review[]> {
  const agents = await api.agents();
  const lists = await Promise.all(agents.map((a) => api.agentReviews(a.id).then((r) => r.reviews).catch(() => [] as Review[])));
  const held = await api.heldReviews().catch(() => [] as Review[]);
  const seen = new Set<string>();
  const out: Review[] = [];
  for (const r of [...lists.flat(), ...held]) {
    if (seen.has(r.id) || !r.onchain || !ONCHAIN_ATTENTION.has(r.onchain.status)) continue;
    seen.add(r.id);
    out.push(r);
  }
  return out;
}

/** Operator queue: on-chain review records that failed, were skipped, got stuck, or are still on their way. */
function OnchainQueue({ list, onChanged }: { list: AsyncState<Review[]>; onChanged: () => void }) {
  const toast = useToast();
  const { review: chain } = useSystem();
  const [busy, setBusy] = useState<{ id: string; retry: boolean } | null>(null);
  const [confirming, setConfirming] = useState<string | null>(null);
  const [detail, setDetail] = useState<Record<string, ReviewOnchain | null>>({});
  const [lookup, setLookup] = useState("");

  const attest = async (id: string, retry: boolean) => {
    setBusy({ id, retry });
    try {
      const r = await api.attestReview(id, retry);
      setDetail((d) => ({ ...d, [id]: r.onchain }));
      toast.info(retry ? "Started the record over" : `On-chain record: ${r.onchain?.status ?? "off"}`);
    } catch (e) {
      toast.error(errorMessage(e));
    } finally {
      setBusy(null);
      setConfirming(null);
      onChanged();
    }
  };

  const check = (e: FormEvent) => {
    e.preventDefault();
    const id = lookup.trim();
    if (id) void attest(id, false);
  };

  const looked = Object.entries(detail).filter(([id]) => !list.data?.some((r) => r.id === id));

  const actions = (id: string, status: string | undefined) => {
    const ask = confirming === id;
    return (
      <span className="review-admin-actions">
        {ask ? (
          <span className="inline-confirm" role="group" aria-label="Confirm: retry the record">
            <span className="small dispute-question">The old transaction may still land; retrying can send a second one. Retry?</span>
            <Button size="sm" loading={busy?.id === id && busy.retry} onClick={() => void attest(id, true)}>
              Retry
            </Button>
            <Button size="sm" variant="ghost" disabled={!!busy} onClick={() => setConfirming(null)}>
              Cancel
            </Button>
          </span>
        ) : (
          <>
            <Button size="sm" variant="secondary" loading={busy?.id === id && !busy.retry} disabled={!!busy} onClick={() => void attest(id, false)}>
              Check
            </Button>
            {status && ONCHAIN_RETRY.has(status) && (
              <Button
                size="sm"
                variant="ghost"
                disabled={!!busy}
                onClick={() => (status === "stuck" || status === "revoke_stuck" ? setConfirming(id) : void attest(id, true))}
              >
                Retry
              </Button>
            )}
          </>
        )}
      </span>
    );
  };

  const detailLine = (o: ReviewOnchain | null | undefined) =>
    o ? (
      <p className="muted small">
        <OnchainState onchain={o} />
        {o.attempts != null && ` · ${o.attempts} ${o.attempts === 1 ? "attempt" : "attempts"}`}
        {o.error && <span className="danger-text"> · {o.error}</span>}
      </p>
    ) : null;

  return (
    <OpPane
      intro={`Reviews written to ${chain.name} that failed, were skipped, got stuck or are still on their way. Check asks the chain where a record stands; Retry starts a failed one over.`}
      onRefresh={() => void list.reload()}
      refreshing={list.loading && !!list.data}
    >
      <form className="op-lookup" onSubmit={check}>
        <label className="sr-only" htmlFor="op-review-id">
          Review ID
        </label>
        <input id="op-review-id" className="mono-sm" value={lookup} onChange={(e) => setLookup(e.target.value)} placeholder="Review ID" spellCheck={false} />
        <Button type="submit" size="sm" variant="secondary" disabled={!lookup.trim() || !!busy}>
          Check a review
        </Button>
      </form>
      {looked.map(([id, o]) => (
        <div key={id} className="op-looked">
          <span className="small">
            Review <Hash value={id} label="Review ID" head={8} tail={4} />
          </span>
          {detailLine(o)}
          {actions(id, o?.status)}
        </div>
      ))}
      {list.error ? (
        <Alert tone="danger">{list.error}</Alert>
      ) : !list.data ? (
        <PageLoader label="Gathering review records…" />
      ) : list.data.length === 0 ? (
        <EmptyState compact icon="✓" title="Every on-chain record is in place" />
      ) : (
        <ul className="review-list">
          {list.data.map((r) => (
            <ReviewItem key={r.id} review={{ ...r, onchain: detail[r.id] ?? r.onchain }}>
              <div className="review-admin">
                <span className="small muted">
                  Agent <Link to={`/agents/${encodeURIComponent(r.agent_id)}`}>{r.agent_id}</Link>
                </span>
                {detailLine(detail[r.id])}
                {actions(r.id, (detail[r.id] ?? r.onchain)?.status)}
              </div>
            </ReviewItem>
          ))}
        </ul>
      )}
    </OpPane>
  );
}

type OpTab = "held" | "disputes" | "rail" | "settlements" | "onchain";

function TabLabel({ text, count }: { text: string; count: number | null | undefined }) {
  return (
    <>
      {text}
      {!!count && (
        <span className="g-tab-count">
          {count}
          <span className="sr-only"> waiting</span>
        </span>
      )}
    </>
  );
}

/** Everything that waits for the operator, in one card with a tab per queue. */
function OperatorConsole({ settlements, tick, onChanged }: { settlements: Settlement[]; tick: number; onChanged: () => void }) {
  const { system, payment, review } = useSystem();
  const [tab, setTab] = useState<OpTab>("held");
  const held = useAsync(() => api.heldReviews(), [tick]);
  const disputes = useAsync(() => api.disputes(), [tick]);
  const rail = useAsync(() => api.adminRail(), [tick]);
  const onchainOn = review.onchain;
  const onchain = useAsync(() => loadOnchainAttention(), [tick], onchainOn && tab === "onchain");
  const custodial = !!system?.hsp.treasury_custodial;
  const openDisputes = (disputes.data ?? []).filter((d) => d.dispute_status !== "done").length;
  const openSettlements = settlements.filter((s) => SETTLEMENT_OPEN.has(s.status)).length;

  const tabs: { id: OpTab; label: ReactNode }[] = [
    { id: "held", label: <TabLabel text="Held reviews" count={held.data?.length} /> },
    { id: "disputes", label: <TabLabel text="Disputes" count={openDisputes} /> },
    { id: "rail", label: <TabLabel text="HSP rail" count={rail.data?.length} /> },
    { id: "settlements", label: <TabLabel text="Settlements" count={openSettlements} /> },
    ...(onchainOn ? [{ id: "onchain" as const, label: <TabLabel text="On-chain records" count={onchain.data?.length} /> }] : []),
  ];

  return (
    <Card
      className="op-console"
      title={
        <>
          <span aria-hidden="true">🛠</span> Operator console
        </>
      }
      subtitle="Queues that need a person. Every action here is recorded and none of them sends money twice."
    >
      <Alert tone={custodial ? "info" : "warning"} title={custodial ? "The market holds the receiving address's key" : "The market does not hold the receiving address's key"}>
        {custodial ? (
          <p>
            Payments arrive at the market treasury <AddressHash address={system?.hsp.pay_to} label="Receiving address" /> on {payment.name}. Refunds of failed
            calls and provider payouts go out from it automatically, each signed by the Spend Guard{system?.hsp.auto_transfers === false ? " — once a payment-chain node is configured" : ""}.
          </p>
        ) : (
          <p>
            Payments arrive at <AddressHash address={system?.hsp.pay_to} label="Receiving address" /> on {payment.name}, whose key the market does not hold.
            Refunds are left to you (sent by hand), and each sale waits in the HSP rail tab until you move its money to the treasury and mark it as funded.
          </p>
        )}
      </Alert>
      <Tabs tabs={tabs} value={tab} onChange={setTab} label="Operator queues" className="op-tabs" />
      {tab === "held" && <HeldReviewQueue held={held} onChanged={onChanged} />}
      {tab === "disputes" && <DisputeQueue list={disputes} onChanged={onChanged} />}
      {tab === "rail" && <RailQueue list={rail} custodial={custodial} onChanged={onChanged} />}
      {tab === "settlements" && <SettlementQueue rows={settlements} onChanged={onChanged} />}
      {tab === "onchain" && onchainOn && <OnchainQueue list={onchain} onChanged={onChanged} />}
    </Card>
  );
}

/** "Automatic settlement every 15 min · last run 3 min ago" from the system payload. */
function AutoSettleNote() {
  const { system } = useSystem();
  const st = system?.settlement;
  if (!st) return null;
  if (!st.possible) return <p className="small muted auto-settle-note">No treasury to pay out from yet — settlement is off.</p>;
  if (!st.auto) return <p className="small muted auto-settle-note">Automatic settlement is off: the operator runs it.</p>;
  return (
    <p className="small muted auto-settle-note">
      Automatic settlement every {formatDuration(st.interval_sec)} (from {formatUsd(st.min_usd)} per provider)
      {st.last_run_at ? ` · last run ${timeAgo(st.last_run_at)}` : " · not run yet"}
      {st.last_settled ? ` · ${st.last_settled} paid out` : ""}
      {!st.auto_transfers && " · payouts wait for the operator (no payment-chain node or key)"}
    </p>
  );
}

export default function ProviderPage() {
  useDocumentTitle("Providers & settlement");
  const { user, loading, isAdmin } = useAuth();
  const toast = useToast();
  const navigate = useNavigate();
  const { payment } = useSystem();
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
            Buyers pay each call through an HSP order to the market's receiving address on {payment.name}. Net revenue after the 10% fee is paid
            out on chain to each provider's payout wallet once the payout hold of the seller's credit tier has passed. Payouts, too, are signed
            only after passing the Spend Guard policy (registered payout addresses only).
          </p>
          <AutoSettleNote />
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

      {isAdmin && <OperatorConsole settlements={ledger.data?.settlements ?? []} tick={adminTick} onChanged={adminChanged} />}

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

      <Card title="Settlement history" subtitle={`On-chain payouts from the treasury to provider payout wallets (${payment.coin ?? "USDC"} on ${payment.name})`}>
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
