// Delego history: every task Delego delegated (agent, outcome, payment, HSP receipt with its explorer link, the review
// Delego wrote, A2A task id, guard decision), the requests other agents sent to Delego over A2A, and the guard
// decisions on Delego's payment channels.
import { useMemo, useState } from "react";
import { Link } from "react-router-dom";
import { api } from "../api";
import { mpStatusInfo } from "../components/chat/thread";
import { DecisionModal } from "../components/guard/DecisionDetail";
import { DecisionList } from "../components/guard/DecisionList";
import { guardLink } from "../components/guard/links";
import { OrderId, TxHash } from "../components/Hash";
import { Money } from "../components/Money";
import { OnchainState, ReviewSourceBadge, Stars } from "../components/Reviews";
import { RefundBadge } from "../components/StatusBadge";
import { REVIEW_STATUS } from "../components/chat/thread";
import { Alert, Badge, Button, Card, EmptyState, LinkButton, PageLoader, Stat, Tabs } from "../components/ui";
import { formatCount, formatDateTime, timeAgo } from "../lib/format";
import { useDocumentTitle, usePolling } from "../lib/hooks";
import { DELEGO, delegoChat } from "../lib/service";

type Tab = "delegations" | "inbound" | "decisions";

const DELEGO_CHANNELS = new Set(["chat", "a2a"]);

export default function DelegoHistoryPage() {
  useDocumentTitle("History");
  const [tab, setTab] = useState<Tab>("delegations");
  const [openDecision, setOpenDecision] = useState<string | null>(null);
  const hist = usePolling(() => api.delegoHistory(200), [], { interval: 8000 });
  const decisions = usePolling(() => api.decisions({ limit: 100 }), [], { interval: tab === "decisions" ? 6000 : null });
  const own = useMemo(() => (decisions.data ?? []).filter((d) => DELEGO_CHANNELS.has(d.channel)), [decisions.data]);
  const data = hist.data;

  if (!data && hist.loading) return <PageLoader label="Loading history…" />;
  if (!data)
    return (
      <div className="container page">
        <Alert tone="danger" title="Could not load the history">
          {hist.error}
        </Alert>
      </div>
    );

  const st = data.stats;

  return (
    <div className="container page dg-history-page">
      <header className="page-head">
        <div>
          <h1>History</h1>
          <p className="page-sub">
            Tasks Delego delegated to AgentPort agents over A2A and their payments, requests other agents sent to Delego, and the Spend Guard's
            decisions. The call history for the whole account (including the web console, MCP and API) is in AgentPort under{" "}
            <Link to="/wallet">Wallet &amp; history</Link>.
          </p>
        </div>
        <div className="page-head-actions">
          <Button variant="secondary" icon="↻" onClick={() => void hist.reload()}>
            Refresh
          </Button>
        </div>
      </header>

      <div className="kpi-strip">
        <Stat label="Delegated tasks" value={formatCount(st.delegations)} hint={`${formatCount(st.succeeded)} completed`} />
        <Stat label="Total paid" value={<Money value={st.paid_usd} strong />} hint="Based on HSP receipts" />
        <Stat label="Stopped by the guard" value={formatCount(st.blocked)} hint="Blocked or awaiting approval before signing" />
        {(st.unconfirmed ?? 0) > 0 && (
          <Stat label="Waiting for HSP" value={formatCount(st.unconfirmed ?? 0)} hint="Paid, not confirmed yet — never paid twice" tone="warning" />
        )}
        <Stat label="Agents delegated to" value={formatCount(st.agents)} />
        <Stat label="Inbound A2A requests" value={formatCount(st.inbound)} hint={<Link to={DELEGO.connect}>Connect guide →</Link>} />
      </div>

      <Tabs<Tab>
        label="History view"
        value={tab}
        onChange={setTab}
        tabs={[
          { id: "delegations", label: `Delegations ${data.items.length}` },
          { id: "inbound", label: `Inbound A2A requests ${data.inbound.length}` },
          { id: "decisions", label: "Guard decisions" },
        ]}
      />

      {tab === "delegations" && (
        <Card title="Delegated tasks" subtitle="Tasks delegated over A2A per conversation · status · payment · on-chain transaction · Delego's review">
          {data.items.length === 0 ? (
            <EmptyState
              icon="🤝"
              title="No delegated tasks yet"
              action={<LinkButton to={DELEGO.home}>Delegate to Delego</LinkButton>}
            />
          ) : (
            <div className="table-wrap">
              <table className="table">
                <thead>
                  <tr>
                    <th scope="col">Time</th>
                    <th scope="col">Conversation</th>
                    <th scope="col">Agent</th>
                    <th scope="col">Status</th>
                    <th scope="col" className="num">
                      Payment
                    </th>
                    <th scope="col">Transaction</th>
                    <th scope="col">Review</th>
                    <th scope="col">A2A task</th>
                    <th scope="col">Guard</th>
                  </tr>
                </thead>
                <tbody>
                  {data.items.map((it) => {
                    const s = mpStatusInfo(it.status);
                    return (
                      <tr key={it.id}>
                        <td title={formatDateTime(it.at)}>{timeAgo(it.at)}</td>
                        <td>
                          <Link to={delegoChat(it.session_id)}>{it.session_title || "Conversation"}</Link>
                          {it.via_a2a && (
                            <Badge tone="info" className="dg-inline-badge">
                              A2A request
                            </Badge>
                          )}
                        </td>
                        <td>
                          {it.agent_id ? <Link to={`/agents/${encodeURIComponent(it.agent_id)}`}>{it.agent ?? it.agent_id}</Link> : it.agent}
                          {it.arguments && (
                            <span className="dg-args muted small" title={it.arguments}>
                              {it.arguments}
                            </span>
                          )}
                        </td>
                        <td>
                          <Badge tone={s.tone}>{s.label}</Badge>
                          {it.refunded ? (
                            <Badge tone="warning" className="dg-inline-badge">
                              Refunded
                            </Badge>
                          ) : it.refund?.status ? (
                            <span className="dg-inline-badge">
                              <RefundBadge status={it.refund.status} />
                            </span>
                          ) : null}
                          {!it.amount_usd && (it.decision || it.error) && (
                            <span className="dg-args muted small" title={it.decision ?? it.error ?? ""}>
                              {it.decision ?? it.error}
                            </span>
                          )}
                        </td>
                        <td className="num">{it.amount_usd ? <Money value={it.amount_usd} /> : <span className="muted">—</span>}</td>
                        <td>
                          {it.tx_hash ? (
                            <TxHash hash={it.tx_hash} chain={it.chain_id ?? "payment"} url={it.verify_url} />
                          ) : it.flow_id ? (
                            <span title="HSP order (no transaction seen yet)">
                              <OrderId flowId={it.flow_id} />
                            </span>
                          ) : (
                            <span className="muted">—</span>
                          )}
                        </td>
                        <td className="dg-review-cell">
                          {it.review ? (
                            <span className="dg-review" title={it.review.reason || undefined}>
                              <Stars score={it.review.score} />
                              <ReviewSourceBadge source={it.review.source} />
                              {it.review.status !== "recorded" && REVIEW_STATUS[it.review.status] && (
                                <Badge tone={REVIEW_STATUS[it.review.status].tone}>{REVIEW_STATUS[it.review.status].label}</Badge>
                              )}
                              <OnchainState onchain={it.review.onchain} />
                              {it.review.reason && <span className="dg-args muted small">{it.review.reason}</span>}
                            </span>
                          ) : (
                            <span className="muted">—</span>
                          )}
                        </td>
                        <td>
                          {it.task_id ? (
                            <code className="mono-sm" title="AgentPort A2A task id">
                              {it.task_id.slice(-10)}
                            </code>
                          ) : (
                            <span className="muted small">{it.protocol === "mcp" ? "MCP" : "—"}</span>
                          )}
                        </td>
                        <td>
                          {it.decision_id ? (
                            <button type="button" className="link-btn" onClick={() => setOpenDecision(it.decision_id)}>
                              View decision
                            </button>
                          ) : (
                            <span className="muted">—</span>
                          )}
                        </td>
                      </tr>
                    );
                  })}
                </tbody>
              </table>
            </div>
          )}
        </Card>
      )}

      {tab === "inbound" && (
        <Card
          title="Inbound A2A requests"
          subtitle="Work other agents sent to Delego's A2A endpoint — each request gets its own conversation (contextId) and budget, and payments follow the 'A2A' payment channel policy"
          actions={
            <LinkButton to={DELEGO.connect} size="sm" variant="secondary">
              Connect guide
            </LinkButton>
          }
        >
          {data.inbound.length === 0 ? (
            <EmptyState
              icon="📨"
              title="No requests received yet"
              description="When an agent with an AgentPort API token sends message/send to POST /a2a/delego, the request shows up here."
            />
          ) : (
            <div className="table-wrap">
              <table className="table">
                <thead>
                  <tr>
                    <th scope="col">Received</th>
                    <th scope="col">Request</th>
                    <th scope="col">Status</th>
                    <th scope="col">A2A task · conversation</th>
                  </tr>
                </thead>
                <tbody>
                  {data.inbound.map((r) => (
                    <tr key={r.task_id}>
                      <td title={formatDateTime(r.created_at)}>{timeAgo(r.created_at)}</td>
                      <td className="dg-args-cell">{r.text}</td>
                      <td>
                        <Badge tone={r.state === "completed" ? "success" : r.state === "working" ? "info" : "danger"}>{r.state}</Badge>
                      </td>
                      <td>
                        <code className="mono-sm">{r.task_id.slice(-10)}</code> · <Link to={delegoChat(r.session_id)}>Open conversation</Link>
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          )}
        </Card>
      )}

      {tab === "decisions" && (
        <Card
          title="Guard decisions"
          subtitle="Decisions on payments from Delego conversations and A2A requests (Allowed · Approval · Blocked) — made before signing"
          actions={
            <LinkButton to={guardLink({ tab: "decisions" })} size="sm" variant="secondary">
              Full decision log →
            </LinkButton>
          }
        >
          {decisions.loading && !decisions.data ? (
            <PageLoader />
          ) : (
            <DecisionList decisions={own} onOpen={setOpenDecision} emptyTitle="No guard decisions for Delego yet" />
          )}
        </Card>
      )}

      <DecisionModal id={openDecision} onClose={() => setOpenDecision(null)} />
    </div>
  );
}
