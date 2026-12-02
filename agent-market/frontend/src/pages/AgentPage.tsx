import { useEffect, useMemo, useState, type FormEvent } from "react";
import { Link, useLocation, useParams } from "react-router-dom";
import { ApiError, api, errorMessage } from "../api";
import { AgentIcon } from "../components/AgentCard";
import { CallOutcome } from "../components/CallOutcome";
import { CodeViewer } from "../components/CodeEditor";
import { AddressHash, Hash, OrderId } from "../components/Hash";
import { JsonEditor, parseJsonObject } from "../components/JsonEditor";
import { Money } from "../components/Money";
import { PaymentRail, PaymentStepper, deriveSteps, type ApprovalHandler } from "../components/PaymentStepper";
import { PriceTable } from "../components/PriceTable";
import { ReviewForm, ReviewList } from "../components/Reviews";
import { JsonBlock } from "../components/ResultView";
import { HspStatusBadge, InvocationStatusBadge, KindBadge, CLIENT_LABEL } from "../components/StatusBadge";
import { TierBadge, holdText } from "../components/TierBadge";
import { Alert, Badge, Button, Card, CopyButton, EmptyState, Field, KV, LinkButton, PageLoader, Segmented } from "../components/ui";
import { useAuth } from "../lib/auth";
import { useCallJob } from "../lib/callJob";
import { networkName } from "../lib/chain";
import { formatCount, formatDateTime, formatMs, formatPercent, prettyJson, skillToolName, timeAgo } from "../lib/format";
import { useAsync, useDebounced, useDocumentTitle } from "../lib/hooks";
import { fromMicro, maxTotal, toMicro } from "../lib/pricing";
import { DELEGO } from "../lib/service";
import { useSystem } from "../lib/system";
import { useToast } from "../lib/toast";
import type { AgentDetail, CallJob, Credit, CreditExcluded, HspOrder, Pricing, Quote, RailError, Review } from "../types";

/** Every AgentPort agent is an A2A agent: its card, its JSON-RPC endpoint, and who can delegate to it. */
function A2aPanel({ agent }: { agent: AgentDetail }) {
  const { publicUrl } = useSystem();
  const endpoint = `${publicUrl}/a2a/agents/${agent.id}`;
  const card = `${endpoint}/.well-known/agent-card.json`;
  return (
    <Card title="A2A agent" subtitle="Delegate to this agent directly over A2A · paid per task through MandatePay on the HSP rail">
      <dl className="kv-grid">
        <KV label="Agent Card">
          <span className="a2a-url">
            <a href={card} target="_blank" rel="noopener noreferrer" className="mono-sm">
              …/a2a/agents/{agent.id}/.well-known/agent-card.json ↗
            </a>
            <CopyButton text={card} label="Copy" />
          </span>
        </KV>
        <KV label="JSON-RPC">
          <span className="a2a-url">
            <code className="mono-sm">POST …/a2a/agents/{agent.id}</code>
            <CopyButton text={endpoint} label="Copy" />
          </span>
        </KV>
        <KV label="Flow">
          <span className="small">
            message/send → input-required (payment-required · HSP order) → pre-signature checks · EIP-3009 signature · HSP settles →
            payment-submitted → completed
          </span>
        </KV>
      </dl>
      <p className="small muted">
        <Link to={DELEGO.home}>Delego</Link> reads this card and delegates work to the agent. To integrate directly, see the{" "}
        <Link to="/integrations">A2A integration guide</Link>.
      </p>
    </Card>
  );
}

function pricingExplain(p: Pricing): string {
  if (p.model === "per_call") return "Fixed price per call.";
  if (p.model === "per_unit")
    return `Charged per ${p.unit_label} of input field '${p.field}', rounded up (min $${p.min}${p.max ? `, max $${p.max}` : ""}).`;
  return `The tier is picked from input field '${p.field}' (default: ${p.default}).`;
}

const approvalHandler: ApprovalHandler = async (approvalId, approve) => {
  if (approve) await api.approve(approvalId, "Approved in the web console");
  else await api.reject(approvalId, "Rejected in the web console");
};

/** Seller price per call (before the platform fee) as micro-USD: lowest and highest; hi null = no upper bound. */
function priceBounds(p: Pricing): { lo: number; hi: number | null } | null {
  if (p.model === "per_call") {
    const m = toMicro(p.price);
    return m === null ? null : { lo: m, hi: m };
  }
  if (p.model === "per_unit") {
    const lo = toMicro(p.min) ?? toMicro(p.price_per_unit);
    return lo === null ? null : { lo, hi: p.max ? toMicro(p.max) : null };
  }
  const prices = Object.values(p.tiers)
    .map((t) => toMicro(t.price))
    .filter((m): m is number => m !== null);
  return prices.length ? { lo: Math.min(...prices), hi: Math.max(...prices) } : null;
}

/** The seller's per-call ceiling in micro-USD, or null when no ceiling applies (platform seller / unknown). */
function ceilingMicro(credit: Credit | null | undefined): number | null {
  if (!credit || credit.exempt || !credit.max_price_usd) return null;
  return toMicro(credit.max_price_usd);
}

const ADDRESS_RE = /^0x[0-9a-fA-F]{40}$/;

function railError(e: unknown): RailError | null {
  return e instanceof ApiError && e.detail && typeof e.detail === "object" && "error" in e.detail ? (e.detail as RailError) : null;
}

/** Self-custody payment as a call job, so the console shows it like any other call (`CallOutcome`). */
function selfPayJob(order: HspOrder, patch: Partial<CallJob>): CallJob {
  return {
    id: order.invocation_id,
    user_id: "",
    status: "running",
    events: [],
    created_at: "",
    agent_id: order.agent.id,
    invocation_id: order.invocation_id,
    quote: order.quote,
    ...patch,
  };
}

/**
 * "Pay from your own wallet": the market opens the HSP order bound to the buyer's wallet (POST …/hsp-order), the
 * buyer pays it outside the browser with its own key (`scripts/hsp-mcp-pay.py`, or HSP's checkout page), then asks
 * for the result (POST /api/v1/invocations/{id}/redeem). The market runs the agent only once HSP reports exactly
 * this payment; asking again never pays again.
 */
function SelfPayFlow({
  agent,
  input,
  disabled,
  onFinished,
  onReviewed,
}: {
  agent: AgentDetail;
  input: Record<string, unknown> | null;
  disabled: boolean;
  onFinished: () => void;
  onReviewed?: () => void;
}) {
  const { wallet } = useAuth();
  const toast = useToast();
  const bound = wallet?.paying_wallet && wallet.paying_wallet.toLowerCase() !== wallet.address.toLowerCase() ? wallet.paying_wallet : null;
  const custodialBound = !!wallet?.paying_wallet && !bound;
  const [payer, setPayer] = useState(bound ?? "");
  const [order, setOrder] = useState<HspOrder | null>(null);
  const [ordering, setOrdering] = useState(false);
  const [orderError, setOrderError] = useState<{ message: string; rail: RailError | null } | null>(null);
  const [job, setJob] = useState<CallJob | null>(null);
  const [pending, setPending] = useState<{ status: string | null; message: string | null; at: string } | null>(null);
  const [redeeming, setRedeeming] = useState(false);

  // the wallet view arrives after the first render: fill in the bound wallet once it is known
  useEffect(() => {
    if (bound) setPayer((p) => p || bound);
  }, [bound]);

  const payerValid = ADDRESS_RE.test(payer.trim());
  const open = async (e: FormEvent) => {
    e.preventDefault();
    if (!input || !payerValid || ordering) return;
    setOrdering(true);
    setOrderError(null);
    setOrder(null);
    setJob(null);
    setPending(null);
    try {
      const o = await api.hspOrder(agent.id, input, payer.trim());
      setOrder(o);
      toast.success("HSP order opened — pay it from your wallet");
    } catch (err) {
      setOrderError({ message: errorMessage(err), rail: railError(err) });
    } finally {
      setOrdering(false);
    }
  };

  const redeem = async () => {
    if (!order) return;
    setRedeeming(true);
    try {
      const r = await api.redeem(order.invocation_id);
      setPending(null);
      setJob(selfPayJob(order, { status: "succeeded", result: r.result, receipt: r.receipt, duration_ms: r.duration_ms, quote: r.quote ?? order.quote }));
      toast.success(`Payment confirmed · paid $${r.receipt?.amount ?? order.amount_usd}`);
      onFinished();
    } catch (err) {
      const re = railError(err);
      if (re?.error === "payment_not_confirmed" || re?.error === "hsp_unreachable") {
        // not paid yet, or HSP has not confirmed it, or HSP could not be asked: the order stands, ask again later
        setPending({ status: re.hsp_status ?? null, message: re.message ?? null, at: new Date().toISOString() });
        toast.info(re.hsp_status ? `HSP has not confirmed it yet (${re.hsp_status})` : "HSP has not confirmed the payment yet");
      } else if (re?.error === "agent_failed") {
        setJob(selfPayJob(order, { status: "agent_failed", error: re.message ?? null, refund: re.refund ?? null, receipt: re.receipt ?? null }));
        onFinished();
      } else {
        setJob(
          selfPayJob(order, { status: "error", code: re?.error ?? null, error: errorMessage(err), refund: re?.refund ?? null, receipt: re?.receipt ?? null }),
        );
        onFinished();
      }
    } finally {
      setRedeeming(false);
    }
  };

  const reset = () => {
    setOrder(null);
    setJob(null);
    setPending(null);
    setOrderError(null);
  };

  const command = order?.pay_with ? `${order.pay_with} --key-file <your key file>` : null;
  const done = !!job;

  return (
    <div className="selfpay">
      <ol className="selfpay-steps" aria-label="Paying from your own wallet">
        <li className={order ? "is-done" : "is-next"}>Open the HSP order</li>
        <li className={job?.status === "succeeded" ? "is-done" : order && !done ? "is-next" : undefined}>Pay it from your wallet</li>
        <li className={job?.status === "succeeded" ? "is-done" : undefined}>Check payment and get the result</li>
      </ol>

      {!order && (
        <form className="selfpay-form" onSubmit={open}>
          <Field
            label="Paying wallet address"
            htmlFor="selfpay-payer"
            error={payer.trim() !== "" && !payerValid ? "Enter a 0x address (40 hex digits)" : undefined}
            hint={
              bound
                ? "This account pays HSP orders from this wallet. An account pays from one wallet only."
                : custodialBound
                  ? "This account already pays from its account wallet. An account pays from one wallet only, so an order for another wallet is refused."
                  : "The first order binds this wallet to your account: later orders must come from the same wallet."
            }
          >
            <input
              id="selfpay-payer"
              className="mono-sm"
              value={payer}
              onChange={(e) => setPayer(e.target.value)}
              placeholder="0x…"
              spellCheck={false}
              autoComplete="off"
            />
          </Field>
          <div className="console-actions">
            <Button type="submit" icon="🧾" loading={ordering} disabled={disabled || !input || !payerValid}>
              Open HSP order
            </Button>
          </div>
          {orderError && (
            <Alert tone="danger" title="HSP order not opened, so nothing was paid">
              <p>{orderError.message}</p>
              {orderError.rail?.bound_payer && (
                <p className="small">
                  This account pays from <AddressHash address={orderError.rail.bound_payer} label="Bound paying wallet" />.
                </p>
              )}
            </Alert>
          )}
        </form>
      )}

      {order && (
        <div className="selfpay-order">
          <div className="console-flow-head">
            <span>HSP order</span>
            <button type="button" className="link-btn" onClick={reset} disabled={redeeming}>
              New order
            </button>
          </div>
          <dl className="kv-grid kv-compact">
            <KV label="Amount">
              <Money value={order.amount_usd} strong /> <span className="muted">{order.coin}</span>
            </KV>
            <KV label="HSP order">
              <OrderId flowId={order.flow_id} />
            </KV>
            <KV label="Call ID">
              <Hash value={order.invocation_id} label="Call ID" head={8} tail={4} />
            </KV>
            <KV label="Merchant">{order.merchant_name}</KV>
            <KV label="Pay to">
              <AddressHash address={order.pay_to} chain={order.chain_id} label="Pay-to address" />
            </KV>
            <KV label="Paying wallet">
              <AddressHash address={order.payer} chain={order.chain_id} label="Paying wallet" />
            </KV>
            <KV label="Network">
              {order.coin} on {networkName(order.network)} <span className="muted">(chain {order.chain_id})</span>
            </KV>
            <KV label="Token">
              <AddressHash address={order.token} chain={order.chain_id} label="Token contract" />
            </KV>
            <KV label="Expires">
              {order.expires_at ? (
                <>
                  {formatDateTime(order.expires_at)} <span className="muted small">· {timeAgo(order.expires_at)}</span>
                </>
              ) : (
                "—"
              )}
            </KV>
            <KV label="Released at">
              <code className="mono-sm">{order.confirmation}</code>
            </KV>
          </dl>
          <p className="small">
            Pay this order from <AddressHash address={order.payer} chain={order.chain_id} label="Paying wallet" /> only. Your wallet runs the
            pre-signature checks, signs an EIP-3009 authorization for exactly this order, and HSP settles it on {networkName(order.network)}.
          </p>
          {command && (
            <div className="snippet-wrap">
              <p className="small muted snippet-hint">Pay it with the command-line payer (your key never leaves your machine):</p>
              <div className="snippet">
                <pre className="json-block snippet-code">{command}</pre>
                <div className="snippet-copy">
                  <CopyButton text={command} />
                </div>
              </div>
            </div>
          )}
          <div className="console-actions">
            {order.payment_url && (
              <a className="btn btn-secondary btn-md" href={order.payment_url} target="_blank" rel="noopener noreferrer">
                Open the order on HSP ↗
              </a>
            )}
            {!done && (
              <Button icon="↻" loading={redeeming} onClick={() => void redeem()}>
                Check payment and get the result
              </Button>
            )}
          </div>
        </div>
      )}

      {pending && !job && (
        <Alert tone="warning" title="HSP has not confirmed a payment for this order yet">
          <p>
            {pending.status ? (
              <>
                HSP status <HspStatusBadge status={pending.status} />.{" "}
              </>
            ) : null}
            If you have paid, check again in a moment — the market runs the agent once HSP confirms. If not, pay the order first. Checking never pays.
          </p>
          {pending.message && <p className="muted small">{pending.message}</p>}
          <p className="muted small">Last checked {timeAgo(pending.at)}</p>
        </Alert>
      )}
      {job && <CallOutcome job={job} />}
      {job?.status === "succeeded" && job.invocation_id && (
        <ReviewForm key={job.invocation_id} invocationId={job.invocation_id} onSubmitted={() => onReviewed?.()} />
      )}
    </div>
  );
}

function TryConsole({
  agent,
  onFinished,
  onTierChange,
  onReviewed,
}: {
  agent: AgentDetail;
  onFinished: () => void;
  onTierChange?: (tier: string | null) => void;
  onReviewed?: () => void;
}) {
  const { user, refreshWallet } = useAuth();
  const toast = useToast();
  const location = useLocation();
  const [text, setText] = useState(() => prettyJson(agent.sample_input ?? {}));
  const [maxPrice, setMaxPrice] = useState("");
  const [quote, setQuote] = useState<Quote | null>(null);
  const [quoteError, setQuoteError] = useState<string | null>(null);
  const [quoting, setQuoting] = useState(false);
  const [quoteNonce, setQuoteNonce] = useState(0);
  const [payMode, setPayMode] = useState<"account" | "own">("account");
  const parsed = useMemo(() => parseJsonObject(text), [text]);
  const debouncedText = useDebounced(text, 450);

  const call = useCallJob((job) => {
    void refreshWallet();
    onFinished();
    if (job.status === "succeeded") toast.success(`Call succeeded · paid $${job.receipt?.amount ?? "?"}`);
    else if (job.status === "blocked") toast.error("Spend Guard blocked the payment");
    else if (job.status === "agent_failed")
      toast.error(job.refund?.status === "manual" ? "Agent run failed — the operator refunds the payment" : "Agent run failed — the payment is refunded");
    else if (job.status === "payment_unconfirmed") toast.info("HSP has not confirmed the payment yet — collect the result in a moment");
  });

  useEffect(() => {
    const input = parseJsonObject(debouncedText);
    if (!input) {
      setQuote(null);
      setQuoteError(null);
      return;
    }
    const ctrl = new AbortController();
    setQuoting(true);
    api
      .quote(agent.id, input, ctrl.signal)
      .then((q) => {
        setQuote(q);
        setQuoteError(null);
      })
      .catch((e) => {
        if (ctrl.signal.aborted) return;
        setQuote(null);
        setQuoteError(errorMessage(e));
      })
      .finally(() => {
        if (!ctrl.signal.aborted) setQuoting(false);
      });
    return () => ctrl.abort();
  }, [debouncedText, agent.id, quoteNonce]);

  const enumProps = Object.entries(agent.input_schema?.properties ?? {}).filter(([, p]) => (p.enum?.length ?? 0) > 0);
  const setField = (key: string, value: string) => {
    const obj = parseJsonObject(text) ?? {};
    obj[key] = value;
    setText(prettyJson(obj));
  };

  const maxPriceInvalid = maxPrice.trim() !== "" && toMicro(maxPrice) === null;
  const tierKey =
    agent.pricing.model === "tiered" ? String(parsed?.[agent.pricing.field] ?? agent.pricing.default) : null;
  useEffect(() => {
    onTierChange?.(tierKey);
  }, [tierKey, onTierChange]);

  const pay = () => {
    if (!parsed) return;
    void call.start({
      agent_id: agent.id,
      input: parsed,
      max_price_usd: maxPrice.trim() ? maxPrice.trim() : null,
    });
  };

  const job = call.job;
  const idleViews = deriveSteps([], false).map((v) => ({ ...v, state: "pending" as const }));
  const ceiling = ceilingMicro(agent.credit);
  const quoteBase = quote ? toMicro(quote.base) : null;
  const quoteOverCap = ceiling !== null && quoteBase !== null && quoteBase > ceiling;

  return (
    <Card
      className="console-card"
      title={
        <>
          <span aria-hidden="true">⚡</span> Call console
        </>
      }
      subtitle="Edit the input and the quote updates automatically. Each call opens an HSP order; your wallet pays it after the pre-signature checks and your spend policy, and HSP settles it on chain."
      actions={
        user ? (
          <Segmented
            label="Pay from"
            value={payMode}
            onChange={setPayMode}
            options={[
              { id: "account", label: "Account wallet" },
              { id: "own", label: "Your own wallet" },
            ]}
          />
        ) : undefined
      }
    >
      <Field label="Input (JSON)" htmlFor="console-input">
        <JsonEditor id="console-input" value={text} onChange={setText} rows={7} label="Call input JSON" />
      </Field>

      {enumProps.length > 0 && (
        <div className="enum-pickers">
          {enumProps.map(([key, prop]) => (
            <div key={key} className="enum-row" role="group" aria-label={`Choose ${key}`}>
              <span className="enum-key">{key}</span>
              {prop.enum!.map((opt) => (
                <button
                  key={opt}
                  type="button"
                  className={parsed?.[key] === opt ? "chip chip-sm active" : "chip chip-sm"}
                  aria-pressed={parsed?.[key] === opt}
                  onClick={() => setField(key, opt)}
                  disabled={!parsed}
                >
                  {opt}
                </button>
              ))}
            </div>
          ))}
        </div>
      )}

      <div className="quote-box" aria-live="polite">
        {quote ? (
          <>
            <div className="quote-main">
              <span className="quote-label">Quote</span>
              <Money value={quote.total} strong className="quote-total" />
              <span className="muted small">USDC</span>
            </div>
            <div className="quote-sub">
              Base <Money value={quote.base} /> + fee <Money value={quote.fee} /> · {quote.detail}
            </div>
            {quoteOverCap && (
              <div className="quote-cap danger-text small">
                The base price is above this seller's price ceiling of <Money value={agent.credit?.max_price_usd} strong /> per call, so the
                call is refused before payment.
              </div>
            )}
          </>
        ) : quoteError ? (
          <span className="danger-text small">Quote unavailable: {quoteError}</span>
        ) : (
          <span className="muted small">{quoting ? "Calculating quote…" : parsed ? "Getting a quote…" : "Enter valid JSON"}</span>
        )}
      </div>

      {payMode === "account" && (
      <Field
        label="Max price (optional)"
        htmlFor="console-max"
        hint="No payment is made if the quote exceeds this amount."
        error={maxPriceInvalid ? "Enter a number (e.g. 0.05)" : undefined}
      >
        <div className="input-affix">
          <span aria-hidden="true">$</span>
          <input
            id="console-max"
            inputMode="decimal"
            value={maxPrice}
            onChange={(e) => setMaxPrice(e.target.value)}
            placeholder={quote ? quote.total : "0.05"}
          />
        </div>
      </Field>
      )}

      {payMode === "own" && user ? (
        <SelfPayFlow
          agent={agent}
          input={parsed}
          disabled={quoteOverCap}
          onFinished={() => {
            void refreshWallet();
            onFinished();
          }}
          onReviewed={onReviewed}
        />
      ) : (
        <>
      <div className="console-actions">
        <Button variant="secondary" onClick={() => setQuoteNonce((n) => n + 1)} disabled={!parsed} loading={quoting}>
          Quote
        </Button>
        {user ? (
          <Button onClick={pay} disabled={!parsed || maxPriceInvalid || quoteOverCap || call.running} loading={call.running} icon="⚡">
            {call.running ? "Paying and running…" : `Pay and call${quote ? ` · $${quote.total}` : ""}`}
          </Button>
        ) : (
          <LinkButton to={`/login?next=${encodeURIComponent(location.pathname)}`}>Sign in to call</LinkButton>
        )}
      </div>

      {call.error && (
        <Alert tone="danger" title="Could not start the call">
          {call.error}
        </Alert>
      )}

      <div className="console-flow">
        {job || call.starting ? (
          <>
            <div className="console-flow-head">
              <span>Payment flow</span>
              {job && job.status !== "running" && (
                <button type="button" className="link-btn" onClick={call.reset}>
                  Reset
                </button>
              )}
            </div>
            <PaymentStepper
              events={job?.events ?? []}
              running={call.running}
              finalStatus={job?.status}
              onDecide={approvalHandler}
            />
            {job && job.status !== "running" && (
              <CallOutcome job={job} onCollect={() => void call.collect()} collecting={call.collecting} />
            )}
            {job?.status === "succeeded" && job.invocation_id && (
              <ReviewForm key={job.invocation_id} invocationId={job.invocation_id} onSubmitted={() => onReviewed?.()} custodial />
            )}
          </>
        ) : (
          <div className="flow-idle">
            <PaymentRail views={idleViews} size="sm" />
            <p className="muted small">Press ‘Pay and call’ to watch the five steps above run live.</p>
          </div>
        )}
      </div>
        </>
      )}
    </Card>
  );
}

function InstallPanel({ agent }: { agent: AgentDetail }) {
  const { user } = useAuth();
  const toast = useToast();
  const installs = useAsync(() => api.installs(), [user?.id], !!user);
  const mine = installs.data?.find((a) => a.id === agent.id) ?? null;
  const [cap, setCap] = useState(() => maxTotal(agent.price_list) ?? "");
  const [busy, setBusy] = useState(false);

  useEffect(() => {
    if (mine?.max_price_usd) setCap(mine.max_price_usd);
  }, [mine?.max_price_usd]);

  const capInvalid = cap.trim() !== "" && toMicro(cap) === null;
  const install = async () => {
    setBusy(true);
    try {
      await api.install(agent.id, cap.trim() || null);
      toast.success(`Installed ${agent.name} — call it in Claude as ${skillToolName(agent.id)}`);
      await installs.reload();
    } catch (e) {
      toast.error(errorMessage(e));
    } finally {
      setBusy(false);
    }
  };
  const uninstall = async () => {
    setBusy(true);
    try {
      await api.uninstall(agent.id);
      toast.info("Agent uninstalled");
      await installs.reload();
    } catch (e) {
      toast.error(errorMessage(e));
    } finally {
      setBusy(false);
    }
  };

  return (
    <Card
      className="install-card"
      title={
        <>
          <span aria-hidden="true">🧩</span> Add to MCP
        </>
      }
      subtitle={
        <>
          Once installed, Claude calls it directly as the <code className="mono-sm">{skillToolName(agent.id)}</code> tool. Every call is
          paid over HSP.
        </>
      }
    >
      {!user ? (
        <LinkButton to={`/login?next=${encodeURIComponent(`/agents/${agent.id}`)}`} variant="secondary" size="sm">
          Sign in to install
        </LinkButton>
      ) : (
        <>
          {mine && (
            <p className="install-state">
              <Badge tone="success" dot>
                Installed
              </Badge>{" "}
              Per-call cap {mine.max_price_usd ? <Money value={mine.max_price_usd} strong /> : "none"}
            </p>
          )}
          <Field label="Max price per call" htmlFor="install-cap" error={capInvalid ? "Enter a number" : undefined} hint="Leave empty for no cap; only the Spend Guard policy applies.">
            <div className="input-affix">
              <span aria-hidden="true">$</span>
              <input id="install-cap" inputMode="decimal" value={cap} onChange={(e) => setCap(e.target.value)} placeholder="0.05" />
            </div>
          </Field>
          <div className="install-actions">
            <Button onClick={install} loading={busy} disabled={capInvalid} variant={mine ? "secondary" : "primary"} icon="🧩">
              {mine ? "Save cap" : "Add to MCP (install)"}
            </Button>
            {mine && (
              <Button variant="ghost" onClick={uninstall} disabled={busy}>
                Uninstall
              </Button>
            )}
          </div>
          <Link to="/integrations" className="ext-link small">
            See Claude connection setup →
          </Link>
        </>
      )}
    </Card>
  );
}

const EXCLUDED_LABEL: Record<keyof CreditExcluded, string> = {
  self_dealing: "self-dealing",
  below_minimum: "payment too small",
  per_payer_cap: "over one buyer's share",
  duplicate: "duplicate",
};

/** Notice when the listed price is above the seller's ceiling: such calls are refused before payment. */
function CeilingNotice({ agent, credit }: { agent: AgentDetail; credit: Credit }) {
  const cap = ceilingMicro(credit);
  const bounds = priceBounds(agent.pricing);
  if (cap === null || !bounds) return null;
  const capMoney = <Money value={credit.max_price_usd} strong />;
  if (bounds.lo > cap) {
    const price = bounds.hi !== null && bounds.hi !== bounds.lo ? `$${fromMicro(bounds.lo)}–$${fromMicro(bounds.hi)}` : `$${fromMicro(bounds.lo)}`;
    return (
      <Alert tone="danger" title="This agent cannot be called right now">
        <p>
          This seller's price ceiling is {capMoney} per call, but the listed price is {price}. Any call is refused before payment.
        </p>
      </Alert>
    );
  }
  if (bounds.hi === null || bounds.hi <= cap) return null;
  const p = agent.pricing;
  const over =
    p.model === "tiered"
      ? Object.values(p.tiers)
          .filter((t) => (toMicro(t.price) ?? 0) > cap)
          .map((t) => t.label)
      : [];
  return (
    <Alert tone="warning" title="Some calls are refused before payment">
      {over.length > 0 ? (
        <p>
          The ‘{over.join("’, ‘")}’ {over.length === 1 ? "option is" : "options are"} above this seller's price ceiling of {capMoney} per call.
          Such calls are refused before payment.
        </p>
      ) : (
        <p>Calls priced above this seller's price ceiling of {capMoney} per call are refused before payment.</p>
      )}
    </Alert>
  );
}

function CreditPanel({ agent, credit }: { agent: AgentDetail; credit: Credit }) {
  if (credit.exempt) {
    return (
      <Card title="Seller credit" actions={<TierBadge tier={credit.tier} />}>
        <p className="muted small">Run by the market itself, so tier rules (price ceiling, payout hold) do not apply.</p>
      </Card>
    );
  }
  const excluded = Object.entries(credit.excluded ?? {})
    .filter(([, n]) => n > 0)
    .map(([k, n]) => `${EXCLUDED_LABEL[k as keyof CreditExcluded] ?? k} ${formatCount(n)}`);
  return (
    <Card title="Seller credit" subtitle="Reviews from buyers who paid set the tier. Each tier has its own price ceiling per call and payout hold.">
      <CeilingNotice agent={agent} credit={credit} />
      <dl className="kv-grid kv-compact credit-kv">
        <KV label="Tier">
          <TierBadge tier={credit.tier} />
          {credit.seeded && <span className="credit-seeded muted small">Built from seeded demo history</span>}
        </KV>
        <KV label="Price ceiling per call">
          <Money value={credit.max_price_usd} strong /> <span className="muted small">before the platform fee</span>
        </KV>
        <KV label="Payout hold">{holdText(credit.hold_hours)}</KV>
        <KV label="Average score">
          {credit.average ? (
            <>
              <span className="star on" aria-hidden="true">
                ★
              </span>{" "}
              <strong>{credit.average}</strong> <span className="muted">/ 5</span>
            </>
          ) : (
            <span className="muted">None yet</span>
          )}
        </KV>
        <KV label="Reviews counted">{formatCount(credit.counted ?? 0)}</KV>
        <KV label="Buyers who reviewed">{formatCount(credit.distinct_payers ?? 0)}</KV>
      </dl>
      {excluded.length > 0 && <p className="muted small">Reviews not counted · {excluded.join(" · ")}</p>}
    </Card>
  );
}

function ReviewsCard({ agentId, reviews, sellerReviews = [] }: { agentId: string; reviews: Review[]; sellerReviews?: Review[] }) {
  const toast = useToast();
  // the longer list (up to 50) belongs to the `reviews` it was opened from: a refresh collapses it again
  const [more, setMore] = useState<{ from: Review[]; list: Review[] } | null>(null);
  const [loadingMore, setLoadingMore] = useState(false);
  const shown = more && more.from === reviews ? more.list : reviews;

  const loadMore = async () => {
    setLoadingMore(true);
    try {
      const r = await api.agentReviews(agentId);
      setMore({ from: reviews, list: r.reviews });
    } catch (e) {
      toast.error(errorMessage(e));
    } finally {
      setLoadingMore(false);
    }
  };

  return (
    <Card title="Reviews" subtitle="Written by buyers who paid for this agent">
      {shown.length > 0 ? (
        <ReviewList reviews={shown} />
      ) : (
        <EmptyState compact title="No reviews of this agent yet" description="Only someone who paid for a call can review it." />
      )}
      {sellerReviews.length > 0 && (
        <div className="seller-reviews">
          <h4 className="seller-reviews-title">Reviews of this seller's other agents</h4>
          <p className="muted small">The credit tier counts every agent of the seller.</p>
          <ReviewList reviews={sellerReviews} />
        </div>
      )}
      {shown === reviews && reviews.length >= 10 && (
        <button type="button" className="link-btn review-more" onClick={() => void loadMore()} disabled={loadingMore}>
          {loadingMore ? "Loading…" : "Show more reviews"}
        </button>
      )}
    </Card>
  );
}

export default function AgentPage() {
  const { id = "" } = useParams();
  const agent = useAsync(() => api.agent(id), [id]);
  const a = agent.data;
  const [activeTier, setActiveTier] = useState<string | null>(null);
  useDocumentTitle(a?.name ?? "Agent");

  if (agent.loading && !a) return <PageLoader />;
  if (agent.error && !a)
    return (
      <div className="container page">
        <EmptyState
          icon="🤖"
          title="Agent not found"
          description={agent.error}
          action={<LinkButton to="/market">Back to market</LinkButton>}
        />
      </div>
    );
  if (!a) return null;

  const schemaProps = Object.entries(a.input_schema?.properties ?? {});
  const required = new Set(a.input_schema?.required ?? []);

  return (
    <div className="container page agent-page">
      <nav className="breadcrumb" aria-label="Breadcrumb">
        <Link to="/market">Market</Link> <span aria-hidden="true">/</span> {a.category && <span>{a.category}</span>}
      </nav>

      <header className="agent-hero">
        <AgentIcon icon={a.icon} size="lg" />
        <div className="agent-hero-text">
          <div className="agent-hero-badges">
            <KindBadge kind={a.kind} />
            {a.category && <Badge>{a.category}</Badge>}
            {a.featured && <Badge tone="accent">★ Featured</Badge>}
            {a.status !== "active" && <Badge tone="danger">Inactive</Badge>}
            {a.credit && <TierBadge tier={a.credit.tier} seeded={!a.credit.exempt && !!a.credit.seeded} />}
          </div>
          <h1>{a.name}</h1>
          <p className="agent-hero-summary">{a.summary}</p>
          <p className="agent-hero-provider">
            Provider <strong>{a.provider.name ?? a.provider.id}</strong> · payout address <Hash value={a.provider.payout_address} label="Payout address" />
          </p>
        </div>
        <div className="agent-hero-stats">
          <div>
            <span className="muted small">Price</span>
            <strong>{a.price_summary}</strong>
          </div>
          <div>
            <span className="muted small">Calls</span>
            <strong>{formatCount(a.stats.calls)}</strong>
          </div>
          <div>
            <span className="muted small">Success rate</span>
            <strong>{formatPercent(a.stats.success_rate)}</strong>
          </div>
          <div>
            <span className="muted small">Avg. time</span>
            <strong>{formatMs(a.stats.avg_ms)}</strong>
          </div>
        </div>
      </header>

      <div className="agent-layout">
        <div className="agent-primary">
          <TryConsole
            key={a.id}
            agent={a}
            onFinished={() => void agent.reload()}
            onTierChange={setActiveTier}
            onReviewed={() => void agent.reload()}
          />
          {a.reviews && <ReviewsCard agentId={a.id} reviews={a.reviews} sellerReviews={a.seller_reviews} />}
        </div>
        <aside className="agent-aside" aria-label="Price list and integrations">
          <Card title="Price list" subtitle={pricingExplain(a.pricing)}>
            <PriceTable rows={a.price_list} caption={`${a.name} price list`} highlight={activeTier} />
            <p className="muted small">
              The {Math.round(Number(a.fee_rate) * 100)}% platform fee is included in the HSP order total (one payment per call).
            </p>
          </Card>
          {a.credit && <CreditPanel agent={a} credit={a.credit} />}
          <A2aPanel agent={a} />
          <InstallPanel agent={a} />
          <Card title="Input format">
            {schemaProps.length > 0 ? (
              <div className="table-wrap">
                <table className="table">
                  <thead>
                    <tr>
                      <th scope="col">Field</th>
                      <th scope="col">Type</th>
                      <th scope="col">Required</th>
                      <th scope="col">Description / allowed values</th>
                    </tr>
                  </thead>
                  <tbody>
                    {schemaProps.map(([k, p]) => (
                      <tr key={k}>
                        <th scope="row">
                          <code className="mono-sm">{k}</code>
                        </th>
                        <td>{p.type ?? "any"}</td>
                        <td>{required.has(k) ? <Badge tone="accent">Required</Badge> : <span className="muted">Optional</span>}</td>
                        <td>
                          {p.description && <span>{p.description} </span>}
                          {p.enum && (
                            <span className="enum-list">
                              {p.enum.map((e) => (
                                <code key={e} className="mono-sm">
                                  {e}
                                </code>
                              ))}
                            </span>
                          )}
                          {!p.description && !p.enum && <span className="muted">—</span>}
                        </td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            ) : (
              <p className="muted">No schema defined.</p>
            )}
            <p className="subhead">Sample input</p>
            <JsonBlock value={a.sample_input} maxHeight={220} />
          </Card>
        </aside>
      </div>

      <div className="agent-details">
        <Card title="About">
          <p className="prose">{a.description || a.summary || "No description."}</p>
          {a.tags.length > 0 && (
            <div className="tag-row">
              {a.tags.map((t) => (
                <span key={t} className="tag">
                  #{t}
                </span>
              ))}
            </div>
          )}
          <dl className="kv-grid kv-compact">
            <KV label="Agent ID">
              <code className="mono-sm">{a.id}</code>
            </KV>
            <KV label="Version">v{a.version ?? 1}</KV>
            <KV label="Published">{formatDateTime(a.created_at)}</KV>
            <KV label="Total revenue">
              <Money value={a.stats.revenue_usd} />
            </KV>
          </dl>
          <div className="invoke-url">
            <span className="muted small">HTTP endpoint (402 · HSP order)</span>
            <code className="mono-sm">POST {a.invoke_url}</code>
            <CopyButton text={a.invoke_url} label="Copy URL" />
          </div>
        </Card>

        {a.kind === "python" && a.code && (
          <Card
            title="Python source"
            subtitle="Runs in an isolated sandbox (no network or file access; only allowed modules can be imported)."
            actions={<CopyButton text={a.code} label="Copy code" />}
          >
            <CodeViewer code={a.code} />
            {a.code_sha256 && (
              <p className="muted small code-hash">
                SHA-256 <Hash value={a.code_sha256} label="Code hash" head={12} tail={8} />
              </p>
            )}
          </Card>
        )}

        {a.kind === "http" && (
          <Card title="API endpoint" subtitle="Once payment is verified, the market calls the provider's API with HMAC signature headers.">
            {a.endpoint ? <code className="mono-sm endpoint">{a.endpoint}</code> : <p className="muted">Private</p>}
            <ul className="bullet small">
              <li>
                <code className="mono-sm">X-Market-Signature</code> = HMAC-SHA256(secret, <code className="mono-sm">{"`${timestamp}.${body}`"}</code>)
              </li>
              <li>
                <code className="mono-sm">X-Market-Timestamp</code>, <code className="mono-sm">X-Market-Agent</code>,{" "}
                <code className="mono-sm">X-Market-Invocation</code>
              </li>
            </ul>
          </Card>
        )}

        <Card title="Recent calls" subtitle="The last 10 paid calls to this agent">
          {a.recent && a.recent.length > 0 ? (
            <div className="table-wrap">
              <table className="table">
                <thead>
                  <tr>
                    <th scope="col">Time</th>
                    <th scope="col">Status</th>
                    <th scope="col" className="num">
                      Amount
                    </th>
                    <th scope="col" className="num">
                      Run time
                    </th>
                    <th scope="col">Channel</th>
                  </tr>
                </thead>
                <tbody>
                  {a.recent.map((r) => (
                    <tr key={r.id}>
                      <td title={formatDateTime(r.created_at)}>{timeAgo(r.created_at)}</td>
                      <td>
                        <InvocationStatusBadge status={r.status} />
                      </td>
                      <td className="num">
                        <Money value={r.amount} />
                      </td>
                      <td className="num">{formatMs(r.duration_ms)}</td>
                      <td>
                        <Badge>{CLIENT_LABEL[r.client ?? "api"] ?? r.client}</Badge>
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          ) : (
            <EmptyState compact icon="⚡" title="No calls yet" description="Make the first call from the console above." />
          )}
        </Card>
      </div>
    </div>
  );
}
