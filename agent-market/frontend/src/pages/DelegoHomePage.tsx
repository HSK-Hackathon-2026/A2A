// Delego home: the front door of the A2A AI agent service, laid out like an AI assistant — one centred ask box (the
// request opens a conversation with the chosen budget and is sent right away), suggestions, and below it the state of
// the wallet and the spend guard, recent delegations and conversations, the AgentPort agents Delego reaches over A2A,
// and how other agents reach Delego over A2A.
import { useLayoutEffect, useRef, useState, type FormEvent } from "react";
import { Link, useNavigate } from "react-router-dom";
import { api } from "../api";
import { DelegoMark } from "../components/Brand";
import { QUICK_PROMPTS } from "../components/chat/prompts";
import { Icon } from "../components/Icon";
import { creditFacts, creditView, mpStatusInfo } from "../components/chat/thread";
import { TierBadge } from "../components/TierBadge";
import { Money } from "../components/Money";
import { Alert, Badge, Card, EmptyState, LinkButton, Skeleton, Stat, cx } from "../components/ui";
import { useAuth } from "../lib/auth";
import { formatAmount, formatCount, formatUsd, timeAgo } from "../lib/format";
import { useAsync, useDocumentTitle } from "../lib/hooks";
import { DELEGO, delegoChat, loginFor } from "../lib/service";
import { useSystem } from "../lib/system";
import type { A2aRegistryEntry } from "../types";

// Think, Delegate, and Execute — the six steps of one delegation, by phase
const HOW: { phase: "Think" | "Delegate" | "Execute"; title: string; desc: string }[] = [
  { phase: "Think", title: "Understand the request", desc: "The LLM decides what to delegate" },
  { phase: "Think", title: "Find agents", desc: "Agent Cards from the AgentPort A2A registry, with each seller's credit tier" },
  { phase: "Delegate", title: "Delegate over A2A", desc: "message/send → payment-required with an HSP order" },
  { phase: "Execute", title: "Checks & signature", desc: "Pre-signature checks and your spend policy, then an EIP-3009 signature" },
  { phase: "Execute", title: "HSP settles on chain", desc: "HSP submits the payment and confirms it on chain" },
  { phase: "Execute", title: "Result, receipt & review", desc: "The task's result, the HSP receipt and Delego's review of the seller" },
];

// budgets a new conversation can open with (same presets as "New conversation · set budget" in the chat)
const BUDGETS = ["0.10", "0.50", "1.00", "2.00", "5.00"];

function pricingOf(e: A2aRegistryEntry): string | null {
  const ext = e.card.capabilities.extensions?.find((x) => x.uri === "urn:agentport:pricing:v1");
  const summary = ext?.params?.priceSummary;
  return typeof summary === "string" ? summary : null;
}

/** The seller's credit: the registry entry's own block, else the credit extension of its Agent Card. */
function creditOf(e: A2aRegistryEntry) {
  const ext = e.card.capabilities.extensions?.find((x) => x.uri === "urn:agentport:credit:v1");
  return creditView(e.credit ?? ext?.params ?? null);
}

function AgentChip({ entry }: { entry: A2aRegistryEntry }) {
  const credit = creditOf(entry);
  return (
    <Link to={`/agents/${encodeURIComponent(entry.id)}`} className="dg-agent" title={entry.card.description}>
      <span className="dg-agent-icon" aria-hidden="true">
        {entry.icon || "🤖"}
      </span>
      <span className="dg-agent-text">
        <strong className="dg-agent-name">
          {entry.name}
          {credit?.tier && <TierBadge tier={credit.tier} seeded={credit.seeded} />}
        </strong>
        {credit && creditFacts(credit) && <span className="muted small">{creditFacts(credit)}</span>}
        <span className="muted small">
          {entry.category} · {pricingOf(entry) ?? "See the card for prices"}
        </span>
      </span>
    </Link>
  );
}

export default function DelegoHomePage() {
  useDocumentTitle("");
  const { user, balance, wallet, loading } = useAuth();
  const { publicUrl, system } = useSystem();
  const navigate = useNavigate();
  const [draft, setDraft] = useState("");
  const [budget, setBudget] = useState("1.00");
  const inputRef = useRef<HTMLTextAreaElement>(null);
  const uid = user?.id ?? null;
  const registry = useAsync(() => api.a2aRegistry(), []);
  const history = useAsync(() => (uid ? api.delegoHistory(6) : Promise.resolve(null)), [uid]);
  const guard = useAsync(() => (uid ? api.guard() : Promise.resolve(null)), [uid]);
  const sessions = useAsync(() => (uid ? api.chatSessions() : Promise.resolve(null)), [uid]);

  const policy = guard.data?.wallet?.policy ?? wallet?.policy;
  const pending = guard.data?.stats?.pending_approvals ?? 0;
  const frozen = !!(guard.data?.wallet ?? wallet)?.frozen;
  const agents = registry.data?.agents ?? [];

  const start = (text: string) => {
    const t = text.trim();
    if (!t) return;
    if (!user) {
      navigate(loginFor(DELEGO.home));
      return;
    }
    navigate(DELEGO.chat, { state: { prompt: t, budget } });
  };

  // the ask box grows with the request, up to a limit
  useLayoutEffect(() => {
    const el = inputRef.current;
    if (!el) return;
    el.style.height = "auto";
    el.style.height = `${Math.min(el.scrollHeight, 240)}px`;
  }, [draft]);

  const suggest = (text: string) => {
    setDraft(text);
    inputRef.current?.focus();
  };

  const onSubmit = (e: FormEvent) => {
    e.preventDefault();
    start(draft);
  };

  return (
    <div className="dg-home">
      <section className="dg-ask" aria-labelledby="dg-ask-title">
        <div className="dg-ask-inner">
          {user && (frozen || pending > 0) && (
            <Link to={DELEGO.wallet} className={cx("dg-ask-alert", frozen && "is-danger")}>
              {frozen
                ? "🧊 The wallet is frozen — every payment is blocked"
                : `${pending} ${pending === 1 ? "payment awaits" : "payments await"} your approval`}{" "}
              →
            </Link>
          )}
          <DelegoMark size={48} />
          <h1 id="dg-ask-title" className="dg-title">
            Think, Delegate, and <span className="grad-text">Execute</span>
          </h1>
          <p className="dg-ask-sub">
            Delego <strong>thinks</strong> through your request, <strong>delegates</strong> the work to AgentPort agents over <strong>A2A</strong>,
            and <strong>executes</strong> it — paying each <strong>HSP order</strong> only within your spend policy, then reviewing the seller.
          </p>

          <form className="dg-ask-box" onSubmit={onSubmit} aria-label="Delegate to Delego">
            <label htmlFor="dg-ask-input" className="sr-only">
              What should Delego take care of?
            </label>
            <textarea
              id="dg-ask-input"
              ref={inputRef}
              rows={2}
              value={draft}
              onChange={(e) => setDraft(e.target.value)}
              onKeyDown={(e) => {
                if (e.key === "Enter" && !e.shiftKey && !e.nativeEvent.isComposing) {
                  e.preventDefault();
                  start(draft);
                }
              }}
              placeholder="What should Delego take care of?"
            />
            <div className="dg-ask-bar">
              <div className="dg-ask-tools">
                <label className="dg-pill dg-pill-select" title="Budget of the new conversation: payments beyond it are blocked before signing">
                  <Icon name="budget" size={16} />
                  <span className="sr-only">Conversation budget</span>
                  <select value={budget} onChange={(e) => setBudget(e.target.value)}>
                    {BUDGETS.map((b) => (
                      <option key={b} value={b}>
                        Budget {formatUsd(b)}
                      </option>
                    ))}
                  </select>
                  <Icon name="chevron" size={14} />
                </label>
                <Link to={DELEGO.policy} className="dg-pill" title="Spend Guard checks every payment right before the wallet signs">
                  <Icon name="shield" size={16} />
                  {policy ? (
                    <>
                      {formatUsd(policy.max_per_tx_usd)}
                      <span className="dg-pill-long"> per payment</span>
                    </>
                  ) : (
                    "Spend Guard"
                  )}
                </Link>
              </div>
              <div className="dg-ask-send">
                <span className="dg-model" title={system?.llm ? `Model delego/auto · LLM ${system.llm.model}` : "Model delego/auto"}>
                  delego/auto
                </span>
                <button type="submit" className="dg-send" aria-label={user ? "Delegate" : "Sign in to delegate"} disabled={!!user && !draft.trim()}>
                  <Icon name="send" size={18} />
                </button>
              </div>
            </div>
          </form>

          <div className="dg-ask-chips" role="group" aria-label="Example requests">
            {QUICK_PROMPTS.map((p) => (
              <button key={p.text} type="button" className={`dg-ask-chip tone-${p.tone}`} onClick={() => start(p.text)} title={p.text}>
                {p.tag}
              </button>
            ))}
          </div>

          <div className="dg-ask-cards">
            <button type="button" className="dg-ask-card" onClick={() => suggest(QUICK_PROMPTS[0].text)}>
              <span className="dg-ask-card-title">
                <Icon name="agents" size={18} /> Delegate anything
              </span>
              <span className="dg-ask-card-desc">Translation, search, summaries and images — Delego picks AgentPort agents over A2A and pays per call.</span>
            </button>
            <Link to={DELEGO.policy} className="dg-ask-card">
              <span className="dg-ask-card-title">
                <Icon name="shield" size={18} /> Pay within your policy <span className="dg-new">Spend Guard</span>
              </span>
              <span className="dg-ask-card-desc">
                Every HSP order is checked against your limits, seller rules, the conversation budget and approvals before the wallet signs.
              </span>
            </Link>
          </div>

          <p className="dg-ask-note">
            {user
              ? "The conversation opens with the budget above. Payments over the budget or limits are blocked before signing, and payments over the approval threshold wait for you."
              : "Sign in with your AgentPort account to delegate. Delego shares its account and wallet."}
          </p>
        </div>
      </section>

      <section className="container dg-narrow dg-how" aria-label="How Delego works: think, delegate, and execute">
        <ol className="dg-how-list">
          {HOW.map((h, i) => (
            <li key={h.title}>
              <span className="dg-how-num">{i + 1}</span>
              <span>
                <span className={`dg-how-phase phase-${h.phase.toLowerCase()}`}>{h.phase}</span>
                <strong>{h.title}</strong>
                <span className="muted small">{h.desc}</span>
              </span>
            </li>
          ))}
        </ol>
      </section>

      {user && (
        <section className="container dg-narrow dg-status" aria-label="Wallet and spend policy">
          {frozen && (
            <Alert tone="danger" title="The wallet is frozen">
              All payment signatures are blocked. You can unfreeze it in <Link to={DELEGO.wallet}>Wallet</Link>.
            </Alert>
          )}
          {pending > 0 && (
            <Alert tone="warning" title={`${pending} ${pending === 1 ? "payment" : "payments"} awaiting human approval`}>
              <Link to={DELEGO.wallet}>Approve or reject in Wallet →</Link>
            </Alert>
          )}
          <div className="kpi-strip dg-kpis">
            <Stat label="Delego wallet" value={balance !== null ? `${formatAmount(balance, 4)} USDC` : <Skeleton width={80} height={22} />} />
            <Stat
              label="Per-transaction limit · approval threshold"
              value={
                policy ? (
                  <>
                    {formatUsd(policy.max_per_tx_usd)} · {policy.require_approval_over_usd ? formatUsd(policy.require_approval_over_usd) : "none"}
                  </>
                ) : (
                  <Skeleton width={90} height={22} />
                )
              }
              hint={<Link to={DELEGO.policy}>Change spend policy →</Link>}
            />
            <Stat
              label="Spent in 24 h"
              value={guard.data ? <Money value={guard.data.stats.spent_24h_usd} strong /> : <Skeleton width={60} height={22} />}
              hint={policy ? `Daily limit ${formatUsd(policy.daily_limit_usd)}` : undefined}
            />
            <Stat
              label="Delegations · total paid"
              value={
                history.data ? (
                  <>
                    {formatCount(history.data.stats.delegations)} · <Money value={history.data.stats.paid_usd} />
                  </>
                ) : (
                  <Skeleton width={90} height={22} />
                )
              }
              hint={<Link to={DELEGO.history}>View history →</Link>}
            />
          </div>
        </section>
      )}

      {user && (
        <section className="container dg-narrow dg-grid">
          <Card title="Recent delegations" subtitle="Tasks Delego delegated to AgentPort agents" actions={<LinkButton to={DELEGO.history} size="sm" variant="ghost">All →</LinkButton>}>
            {history.loading && !history.data ? (
              <Skeleton height={80} />
            ) : !history.data?.items.length ? (
              <EmptyState compact icon="🤝" title="No delegated tasks yet" description="Type a task above to get started." />
            ) : (
              <ul className="dg-list">
                {history.data.items.map((it) => {
                  const st = mpStatusInfo(it.status);
                  return (
                    <li key={it.id}>
                      <Link to={delegoChat(it.session_id)} className="dg-list-main">
                        <strong>{it.agent ?? it.agent_id}</strong>
                        <span className="muted small">
                          {it.session_title || "Conversation"} · {timeAgo(it.at)}
                        </span>
                      </Link>
                      <span className="dg-list-side">
                        <Badge tone={st.tone}>{st.label}</Badge>
                        {it.amount_usd && <Money value={it.amount_usd} />}
                      </span>
                    </li>
                  );
                })}
              </ul>
            )}
          </Card>
          <Card title="Recent conversations" subtitle="Each conversation has its own budget" actions={<LinkButton to={DELEGO.chat} size="sm" variant="ghost">Open chat →</LinkButton>}>
            {sessions.loading && !sessions.data ? (
              <Skeleton height={80} />
            ) : !sessions.data?.length ? (
              <EmptyState compact icon="💬" title="No conversations yet" />
            ) : (
              <ul className="dg-list">
                {sessions.data.slice(0, 6).map((s) => (
                  <li key={s.id}>
                    <Link to={delegoChat(s.id)} className="dg-list-main">
                      <strong>{s.title || "New conversation"}</strong>
                      <span className="muted small">{timeAgo(s.updated_at)}</span>
                    </Link>
                    <span className="dg-list-side">
                      {s.title?.startsWith("A2A") && <Badge tone="info">A2A request</Badge>}
                      <span className="muted small">Budget {formatUsd(s.budget_usd)}</span>
                    </span>
                  </li>
                ))}
              </ul>
            )}
          </Card>
        </section>
      )}

      {!user && !loading && (
        <section className="container dg-narrow dg-signin">
          <Alert tone="info" title="Get started with your AgentPort account">
            Delego shares your AgentPort account and wallet. <Link to={loginFor(DELEGO.home)}>Sign in</Link> to see your wallet, spend policy and
            delegation history.
          </Alert>
        </section>
      )}

      <section className="container dg-narrow dg-section">
        <div className="section-head">
          <div>
            <h2>AgentPort agents Delego can delegate to over A2A</h2>
            <p className="section-sub">
              For every request Delego reads the Agent Cards in the AgentPort A2A registry (<code className="mono-sm">/a2a/agents</code>) to choose
              where to delegate. A newly published agent becomes a delegation target right away.
            </p>
          </div>
          <LinkButton to="/market" variant="secondary" size="sm">
            AgentPort Market →
          </LinkButton>
        </div>
        {registry.error && !registry.data ? (
          <Alert tone="danger" title="Could not load the registry">
            {registry.error}
          </Alert>
        ) : (
          <div className="dg-agents">
            {registry.data
              ? agents.map((e) => <AgentChip key={e.id} entry={e} />)
              : Array.from({ length: 6 }, (_, i) => <Skeleton key={i} height={58} />)}
          </div>
        )}
      </section>

      <section className="container dg-narrow dg-section">
        <Card
          className="dg-connect-card"
          title={
            <>
              <DelegoMark size={20} /> Let other agents delegate to Delego
            </>
          }
          subtitle="Delego is an A2A agent too. Work sent by external agents is handled within the spend policy of the 'A2A' payment channel."
          actions={<LinkButton to={DELEGO.connect} size="sm">A2A connect guide →</LinkButton>}
        >
          <dl className="kv-grid">
            <div className="kv">
              <dt>Agent Card</dt>
              <dd>
                <code className="mono-sm">{publicUrl}/a2a/delego/.well-known/agent-card.json</code>
              </dd>
            </div>
            <div className="kv">
              <dt>JSON-RPC</dt>
              <dd>
                <code className="mono-sm">POST {publicUrl}/a2a/delego</code> · message/send · tasks/get
              </dd>
            </div>
          </dl>
        </Card>
      </section>
    </div>
  );
}
