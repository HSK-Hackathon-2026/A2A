// Spend Guard console (/delego/guard): the spend-policy guard built into Delego — overview, decision log, human approvals,
// policy editor + rule catalog and per-session budgets. Only the signed-in human can change anything here.
import { useCallback, useMemo, type ReactNode } from "react";
import { Link, useSearchParams } from "react-router-dom";
import { api } from "../api";
import { ApprovalInbox } from "../components/guard/ApprovalInbox";
import { BudgetList, budgetTitle } from "../components/guard/BudgetList";
import { DecisionModal } from "../components/guard/DecisionDetail";
import { DecisionList } from "../components/guard/DecisionList";
import { GuardModeBadge } from "../components/guard/GuardBadges";
import { AgentReadOnlyNote, SpendMeter } from "../components/guard/GuardParts";
import { ChannelBreakdown, DecisionSplit, GuardKpis, ViolationBars } from "../components/guard/GuardStats";
import { KillSwitch } from "../components/guard/KillSwitch";
import { CHANNEL_LABEL, labelOf } from "../components/guard/labels";
import { guardLink, type GuardTab } from "../components/guard/links";
import { PolicyEditor } from "../components/guard/PolicyEditor";
import { RuleCatalog } from "../components/guard/RuleCatalog";
import { Hash } from "../components/Hash";
import { Alert, Button, Card, LinkButton, PageLoader, Segmented, Spinner, Tabs, cx } from "../components/ui";
import { useAuth } from "../lib/auth";
import { formatCount } from "../lib/format";
import { DELEGO, delegoChat } from "../lib/service";
import { useDocumentTitle, usePolling } from "../lib/hooks";
import { useSystem } from "../lib/system";
import type { GuardDecision, GuardOverview, Wallet } from "../types";

const TAB_IDS: GuardTab[] = ["overview", "decisions", "approvals", "policy", "budgets"];
const POLL_MS = 4000;
const LIMITS = [50, 100, 200];

type ResultFilter = "" | "allow" | "approval_required" | "deny";

function isTab(v: string | null): v is GuardTab {
  return !!v && (TAB_IDS as string[]).includes(v);
}

function TabPanel({ id, label, children }: { id: string; label: string; children: ReactNode }) {
  return (
    <div role="tabpanel" id={`guard-panel-${id}`} aria-label={label} className="g-tabpanel">
      {children}
    </div>
  );
}

function countResults(list: GuardDecision[]) {
  const c = { allow: 0, approval: 0, deny: 0 };
  for (const d of list) {
    if (d.result === "allow") c.allow += 1;
    else if (d.result === "deny") c.deny += 1;
    else if (d.result === "approval_required") c.approval += 1;
  }
  return c;
}

// ------------------------------------------------------------------ signature state
/** One live signature per wallet: while an earlier EIP-3009 authorization could still be used, the guard signs
 *  nothing new (SIGNATURE_OUTSTANDING); payments HSP has not confirmed keep their spend reserved. */
function SignatureState({ overview, onOpenDecisions }: { overview: GuardOverview | null; onOpenDecisions: () => void }) {
  const wait = overview?.stats.signature_wait_sec ?? overview?.wallet.signature_wait_sec ?? 0;
  const open = overview?.stats.unconfirmed ?? 0;
  if (!overview || (!(wait && wait > 0) && !open)) return null;
  const mins = wait && wait > 0 ? Math.max(1, Math.ceil(wait / 60)) : 0;
  return (
    <Alert tone="warning" title={wait && wait > 0 ? "An earlier signature is still valid" : "Payments waiting for HSP"} className="g-sig-state">
      <p>
        {wait && wait > 0 && (
          <>
            This wallet's last EIP-3009 authorization can still be used for about {mins} {mins === 1 ? "minute" : "minutes"}. The guard signs
            nothing new until the chain shows it used or it expires — new payments are refused with <code>SIGNATURE_OUTSTANDING</code> meanwhile.{" "}
          </>
        )}
        {open > 0 && (
          <>
            {open} {open === 1 ? "payment is" : "payments are"} signed and submitted but not confirmed by HSP yet; the spend stays reserved and
            nothing is paid twice.{" "}
          </>
        )}
        <button type="button" className="link-btn" onClick={onOpenDecisions}>
          Open the decision log →
        </button>
      </p>
    </Alert>
  );
}

// ------------------------------------------------------------------ overview
function OverviewTab({
  overview,
  from,
  onOpenDecision,
  onFilterChannel,
}: {
  overview: GuardOverview;
  from: string | null;
  onOpenDecision: (id: string) => void;
  onFilterChannel: (channel: string) => void;
}) {
  const recent = usePolling(() => api.decisions({ limit: 8 }), [], { interval: POLL_MS });
  const s = overview.stats;
  const policy = overview.wallet?.policy;
  return (
    <div className="g-overview">
      <GuardKpis
        stats={s}
        links={{
          decisions: guardLink({ tab: "decisions", from }),
          allow: guardLink({ tab: "decisions", result: "allow", from }),
          deny: guardLink({ tab: "decisions", result: "deny", from }),
          approvals: guardLink({ tab: "approvals", from }),
        }}
      />
      <div className="g-grid">
        <Card title="Decision breakdown" subtitle="Every payment is decided right before signing: Allowed · Approval · Blocked">
          <DecisionSplit allowed={s.allowed ?? 0} approvals={s.approvals ?? 0} blocked={s.blocked ?? 0} />
          <ol className="g-flow" aria-label="Guard decision flow">
            <li>
              <strong>Allowed</strong> → HSP order read and pre-signature checks passed → EIP-3009 signature with the custodied key → HSP submits
              and settles on chain
            </li>
            <li>
              <strong>Approval</strong> → waits unsigned → once a person approves, it is re-checked and signed (approved payments count as Allowed)
            </li>
            <li>
              <strong>Blocked</strong> → refused without touching the key → nothing is submitted
            </li>
          </ol>
        </Card>
        <Card title="Spend limits" subtitle="Running total of executed payments (verified refunds are credited back)">
          <SpendMeter
            label="24-hour spend"
            spent={s.spent_24h_usd}
            limit={s.daily_limit_usd ?? policy?.daily_limit_usd}
            remaining={s.daily_remaining_usd}
            hint="DAILY_LIMIT if exceeded"
          />
          <SpendMeter
            label="30-day spend"
            spent={s.spent_30d_usd}
            limit={s.monthly_limit_usd}
            remaining={s.monthly_remaining_usd}
            hint={s.monthly_limit_usd ? "MONTHLY_LIMIT if exceeded" : undefined}
          />
          <Link className="ext-link small" to={guardLink({ tab: "budgets", from })}>
            View conversation budgets →
          </Link>
        </Card>
        <Card title="Violation codes" subtitle="Rules broken in blocked decisions">
          <ViolationBars data={s.violation_codes ?? []} />
        </Card>
        <Card title="Decisions by channel" subtitle="Where payment requests came from · select a channel to open its decision log">
          <ChannelBreakdown channels={s.channels ?? []} onSelect={onFilterChannel} />
        </Card>
        <Card
          className="g-span-2"
          title="Recent decisions"
          subtitle="Select one to view the guard decision"
          actions={
            <Link className="ext-link small" to={guardLink({ tab: "decisions", from })}>
              Decision log →
            </Link>
          }
        >
          {recent.data === null ? (
            recent.error ? (
              <Alert tone="danger" title="Couldn't load recent decisions">
                {recent.error}
              </Alert>
            ) : (
              <Spinner size={14} label="Loading…" />
            )
          ) : (
            <DecisionList
              decisions={recent.data}
              onOpen={onOpenDecision}
              emptyDescription="Delegate a task to Delego or call an agent on AgentPort, and every guard decision is recorded here."
            />
          )}
        </Card>
        <Card className="g-span-2" title="Safeguards" subtitle="What the agent can and can't do">
          <AgentReadOnlyNote />
          <ul className="g-bullets">
            <li>The guard holds the wallet key and never hands it to the agent.</li>
            <li>On a policy violation the key is never touched, so no signature exists at all.</li>
            <li>Each conversation can spend only its own budget (scope) — SCOPE_BUDGET.</li>
            <li>Turning on the kill switch blocks every signature at once with WALLET_FROZEN.</li>
          </ul>
        </Card>
      </div>
    </div>
  );
}

// ------------------------------------------------------------------ decision log
function DecisionsTab({
  overview,
  params,
  patch,
  focusId,
  onOpenDecision,
}: {
  overview: GuardOverview | null;
  params: URLSearchParams;
  patch: (p: Record<string, string | null>) => void;
  focusId: string | null;
  onOpenDecision: (id: string) => void;
}) {
  const result = (params.get("result") ?? "") as ResultFilter;
  const channel = params.get("channel") ?? "";
  const session = params.get("session") ?? "";
  const scope = params.get("scope") ?? "";
  const limitParam = Number(params.get("limit"));
  const limit = LIMITS.includes(limitParam) ? limitParam : 50;

  const list = usePolling(
    () => api.decisions({ result: result || null, channel: channel || null, session_id: session || null, scope_id: scope || null, limit }),
    [result, channel, session, scope, limit],
    { interval: POLL_MS },
  );
  const rows = Array.isArray(list.data) ? list.data : [];
  const counts = countResults(rows);

  const channelOptions = useMemo(() => {
    const map = new Map<string, string>();
    for (const c of overview?.stats?.channels ?? []) if (c?.channel) map.set(c.channel, c.label || labelOf(CHANNEL_LABEL, c.channel));
    if (channel && !map.has(channel)) map.set(channel, labelOf(CHANNEL_LABEL, channel));
    return [...map.entries()];
  }, [overview, channel]);

  const sessionOptions = useMemo(() => {
    const map = new Map<string, string>();
    for (const b of overview?.budgets ?? []) if (b?.session_id) map.set(b.session_id, budgetTitle(b));
    for (const d of rows) if (d.session_id && !map.has(d.session_id)) map.set(d.session_id, d.session_title || d.session_id);
    if (session && !map.has(session)) map.set(session, session);
    return [...map.entries()];
  }, [overview, rows, session]);

  const filtered = !!(result || channel || session || scope);

  return (
    <div className="stack">
      <div className="g-toolbar" role="group" aria-label="Decision log filters">
        <Segmented<ResultFilter>
          label="Result"
          value={result}
          onChange={(v) => patch({ result: v || null })}
          options={[
            { id: "", label: "All" },
            { id: "allow", label: "Allowed" },
            { id: "approval_required", label: "Approval" },
            { id: "deny", label: "Blocked" },
          ]}
        />
        <select aria-label="Channel" value={channel} onChange={(e) => patch({ channel: e.target.value || null })} className="g-select">
          <option value="">All channels</option>
          {channelOptions.map(([id, label]) => (
            <option key={id} value={id}>
              {label}
            </option>
          ))}
        </select>
        <select aria-label="Conversation" value={session} onChange={(e) => patch({ session: e.target.value || null })} className="g-select">
          <option value="">All conversations</option>
          {sessionOptions.map(([id, label]) => (
            <option key={id} value={id}>
              {label}
            </option>
          ))}
        </select>
        <select
          aria-label="Rows to show"
          value={limit}
          onChange={(e) => patch({ limit: e.target.value === "50" ? null : e.target.value })}
          className="g-select g-select-sm"
        >
          {LIMITS.map((l) => (
            <option key={l} value={l}>
              Latest {l}
            </option>
          ))}
        </select>
        {scope && (
          <button type="button" className="chip chip-sm active" onClick={() => patch({ scope: null })} title="Clear budget scope filter">
            Budget {scope} ×
          </button>
        )}
        {filtered && (
          <Button size="sm" variant="ghost" onClick={() => patch({ result: null, channel: null, session: null, scope: null })}>
            Reset filters
          </Button>
        )}
      </div>

      <div className="g-summary-bar" aria-live="polite">
        <span>
          Showing <strong>{formatCount(rows.length)}</strong>
        </span>
        <span className="g-sum is-allow">Allowed {formatCount(counts.allow)}</span>
        <span className="g-sum is-approval">Approval {formatCount(counts.approval)}</span>
        <span className="g-sum is-block">Blocked {formatCount(counts.deny)}</span>
        <span className="g-spacer" />
        <span className="muted small">Auto-refresh every {POLL_MS / 1000} s</span>
        {list.loading && list.data !== null && <Spinner size={12} />}
      </div>

      <div className={cx("g-refetch", list.loading && list.data !== null && "is-refetching")}>
        {list.data === null ? (
          list.error ? (
            <Alert tone="danger" title="Couldn't load the decision log">
              <p>{list.error}</p>
              <div>
                <Button size="sm" variant="secondary" onClick={() => void list.reload()}>
                  Retry
                </Button>
              </div>
            </Alert>
          ) : (
            <PageLoader label="Loading decision log…" />
          )
        ) : (
          <DecisionList
            decisions={rows}
            onOpen={onOpenDecision}
            highlightId={focusId}
            emptyTitle={filtered ? "No decisions match these filters" : "No guard decisions yet"}
            emptyDescription={filtered ? "Change or reset the filters." : "When an agent requests a payment, every decision is recorded here."}
          />
        )}
      </div>
    </div>
  );
}

// ------------------------------------------------------------------ page
export default function GuardPage() {
  useDocumentTitle("Spend Guard");
  const [params, setParams] = useSearchParams();
  const { refreshWallet } = useAuth();
  const { system } = useSystem();
  const tabParam = params.get("tab");
  const approvalId = params.get("approval");
  const decisionId = params.get("decision");
  const from = params.get("from");
  const tab: GuardTab = isTab(tabParam) ? tabParam : approvalId ? "approvals" : decisionId ? "decisions" : "overview";

  const ov = usePolling(() => api.guard(), [], { interval: POLL_MS });
  const overview = ov.data;
  const wallet = overview?.wallet ?? null;
  const pending = overview?.stats?.pending_approvals ?? 0;

  const patch = useCallback(
    (p: Record<string, string | null>) => {
      setParams(
        (prev) => {
          const next = new URLSearchParams(prev);
          for (const [k, v] of Object.entries(p)) {
            if (v) next.set(k, v);
            else next.delete(k);
          }
          return next;
        },
        { replace: true },
      );
    },
    [setParams],
  );

  const openDecision = useCallback((id: string) => patch({ tab, decision: id }), [patch, tab]);

  const onWalletChange = (w: Wallet) => {
    ov.setData((prev) => (prev ? { ...prev, wallet: { ...prev.wallet, ...w } } : prev));
    void ov.refresh();
    void refreshWallet();
  };

  const tabs = [
    { id: "overview" as const, label: "Overview" },
    { id: "decisions" as const, label: "Decision log" },
    {
      id: "approvals" as const,
      label: (
        <>
          Approvals
          {pending > 0 && (
            <span className="g-tab-count">
              {pending}
              <span className="sr-only"> pending</span>
            </span>
          )}
        </>
      ),
    },
    { id: "policy" as const, label: "Policy" },
    { id: "budgets" as const, label: "Budgets" },
  ];
  const tabLabel: Record<GuardTab, string> = { overview: "Overview", decisions: "Decision log", approvals: "Approvals", policy: "Policy", budgets: "Budgets" };

  const backTo = delegoChat(from);

  return (
    <div className="container page guard-page">
      <nav className="g-crumb" aria-label="Breadcrumb">
        <Link to={backTo}>
          <span aria-hidden="true">←</span> Delego chat{from ? " (back to the conversation)" : ""}
        </Link>
        <span aria-hidden="true">/</span>
        <span aria-current="page">Spend Guard</span>
      </nav>

      <header className="page-head g-page-head">
        <div>
          <h1>
            <span aria-hidden="true">🛡</span> Spend Guard
          </h1>
          <p className="page-sub">
            The spend policy guard built into Delego. For every payment made for delegated tasks (and through the account wallet's other channels), it checks
            reads the HSP order, runs the pre-signature checks (merchant, recipient, amount, token, typed data) and your policy (limits, conversation
            budgets, seller rules, expiry, frequency) <strong>right before</strong> the wallet's EIP-3009 signature, and refuses to sign on any
            violation.
          </p>
        </div>
        <div className="page-head-actions g-head-actions">
          <GuardModeBadge embedded={overview?.embedded ?? system?.hsp.guard?.embedded} network={overview?.network?.name} />
          <LinkButton to={DELEGO.policy} size="sm" icon="🧭">
            Spend policy settings
          </LinkButton>
          <Button variant="secondary" size="sm" icon="↻" onClick={() => void ov.reload()} loading={ov.loading && ov.data !== null}>
            Refresh
          </Button>
        </div>
      </header>

      <KillSwitch wallet={wallet} onChanged={onWalletChange} />
      {wallet && (
        <p className="g-wallet-line">
          Protected wallet <strong>{wallet.label}</strong> <Hash value={wallet.address} label="Wallet address" head={8} tail={6} />
          {wallet.policy?.enabled === false && <span className="danger-text"> · Policy disabled (all payments refused)</span>}
          <Link to={DELEGO.wallet} className="ext-link small">
            Wallet →
          </Link>
          <Link to={DELEGO.history} className="ext-link small">
            History →
          </Link>
        </p>
      )}

      <SignatureState overview={overview} onOpenDecisions={() => patch({ tab: "decisions", decision: null })} />

      <Tabs<GuardTab>
        label="Spend Guard views"
        value={tab}
        onChange={(id) => patch({ tab: id, decision: null, approval: id === "approvals" ? approvalId : null })}
        tabs={tabs}
        className="g-tabs"
      />

      {ov.data === null && ov.error && tab !== "approvals" && tab !== "decisions" ? (
        <Alert tone="danger" title="Couldn't load guard data">
          <p>{ov.error}</p>
          <div>
            <Button size="sm" variant="secondary" onClick={() => void ov.reload()}>
              Retry
            </Button>
          </div>
        </Alert>
      ) : (
        <TabPanel id={tab} label={tabLabel[tab]}>
          {tab === "overview" &&
            (overview ? (
              <OverviewTab overview={overview} from={from} onOpenDecision={openDecision} onFilterChannel={(c) => patch({ tab: "decisions", channel: c })} />
            ) : (
              <PageLoader label="Loading guard overview…" />
            ))}

          {tab === "decisions" && <DecisionsTab overview={overview} params={params} patch={patch} focusId={decisionId} onOpenDecision={openDecision} />}

          {tab === "approvals" && (
            <div className="stack">
              <Alert tone="warning" title="Human approval">
                <p>
                  Payments over the approval threshold wait here unsigned. If you <strong>approve</strong>, the guard reads the HSP order again, re-runs
                  the checks and the policy (and blocks on any other violation), signs with the custodied key and submits to HSP; if you{" "}
                  <strong>reject</strong>, it ends without a signature. An approval expires with its HSP order. The chat agent cannot make this decision
                  for you.
                </p>
              </Alert>
              <ApprovalInbox highlightId={approvalId} onOpenDecision={openDecision} onChanged={() => void ov.refresh()} />
            </div>
          )}

          {tab === "policy" &&
            (overview && wallet?.policy ? (
              <>
              <Alert tone="info" title="Natural-language policy · agent scope · payment channels · allowed hours">
                To write the policy in plain language and set auto-pay / approval / block per agent and category, payment channels and allowed hours with a
                preview, use the <Link to={DELEGO.policy}>Spend policy</Link> page. This tab edits the existing limits, merchants and safeguards directly.
              </Alert>
              <div className="g-policy-layout">
                <Card title="Spend policy" subtitle="Applies from the next signing request after you save · only changed fields are sent with PUT">
                  <PolicyEditor wallet={wallet} merchants={overview.merchants ?? []} defaultPolicy={overview.default_policy} onSaved={onWalletChange} />
                </Card>
                <Card title="Rule catalog" subtitle="Rules the guard checks before signing, with the current policy values">
                  <RuleCatalog rules={overview.rules ?? []} policy={wallet.policy} />
                </Card>
              </div>
              </>
            ) : (
              <PageLoader label="Loading policy…" />
            ))}

          {tab === "budgets" &&
            (overview ? (
              <Card title="Budget scopes" subtitle="Each conversation has its own budget; once total payments would exceed it, signing is blocked with SCOPE_BUDGET">
                <BudgetList
                  budgets={overview.budgets ?? []}
                  currentSessionId={from}
                  onShowDecisions={(b) =>
                    patch(b.session_id ? { tab: "decisions", session: b.session_id, scope: null } : { tab: "decisions", scope: b.scope_id, session: null })
                  }
                />
              </Card>
            ) : (
              <PageLoader label="Loading budgets…" />
            ))}
        </TabPanel>
      )}

      <DecisionModal id={decisionId} onClose={() => patch({ decision: null })} showLogLink={tab !== "decisions"} />
    </div>
  );
}
