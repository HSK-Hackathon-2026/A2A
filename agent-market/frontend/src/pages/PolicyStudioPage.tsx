// Delego spend policy — the user decides the scope (what, how much), the sellers (whom: credit tier, rating, on-chain
// review record, merchants) and the method (which channel, when) of the spending Delego (and every other channel of
// the account wallet) may do. Natural language → validated draft (gemma4 or the rule parser), direct parameter controls, a live
// preview from the guard's own policy engine, then a human applies it (PUT /api/v1/me/policy, CSRF on cookies).
import { useEffect, useMemo, useRef, useState, type KeyboardEvent, type ReactNode } from "react";
import { Link } from "react-router-dom";
import { api, errorMessage } from "../api";
import { ChipInput } from "../components/guard/ChipInput";
import { SELLER_TIERS, SELLER_TIER_LABEL } from "../components/guard/labels";
import { TierBadge } from "../components/TierBadge";
import { Alert, Badge, Button, Card, Field, LinkButton, PageLoader, Segmented, Toggle, cx, type Tone } from "../components/ui";
import { formatUsd } from "../lib/format";
import { useAsync, useDocumentTitle } from "../lib/hooks";
import { DELEGO } from "../lib/service";
import { useSystem } from "../lib/system";
import { useToast } from "../lib/toast";
import type {
  AgentSummary,
  SellerTier,
  PolicyAction,
  PolicyChannel,
  PolicyDraft,
  PolicySimulation,
  PolicyStudio,
  PolicyUpdate,
  SimCell,
  SimResult,
  SkillRule,
  SpendPolicy,
  TimeWindow,
} from "../types";

const MONEY_RE = /^\d+(\.\d{1,6})?$/;
const WEEKDAYS = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"];
const ACTIONS: { id: PolicyAction; label: string; short: string; tone: Tone }[] = [
  { id: "allow", label: "Auto-pay", short: "Auto", tone: "success" },
  { id: "approval", label: "Pay after human approval", short: "Approval", tone: "warning" },
  { id: "block", label: "Block", short: "Block", tone: "danger" },
];
const ACTION_BY_ID = Object.fromEntries(ACTIONS.map((a) => [a.id, a])) as Record<PolicyAction, (typeof ACTIONS)[number]>;
const CHANNEL_ACTIONS: { id: PolicyAction; label: string }[] = [
  { id: "allow", label: "Allow" },
  { id: "approval", label: "Approval" },
  { id: "block", label: "Block" },
];
const RESULT: Record<SimResult, { label: string; glyph: string; cls: string }> = {
  allow: { label: "Auto-pay", glyph: "✓", cls: "sim-allow" },
  approval_required: { label: "Needs approval", glyph: "!", cls: "sim-approval" },
  deny: { label: "Blocked", glyph: "✕", cls: "sim-deny" },
};
const SCORE_RE = /^\d(\.\d{1,2})?$/;
const DEFAULT_WINDOW: TimeWindow = { start_hour: 9, end_hour: 18, weekdays: [0, 1, 2, 3, 4], outside: "block", tz_offset_hours: 9 };

type Approval = "none" | "threshold" | "all";

/** Fill the optional scope / method fields so the editor never deals with undefined. */
function normalize(p: SpendPolicy): SpendPolicy {
  return {
    ...p,
    skill_rules: (p.skill_rules ?? []).map((r) => ({ ...r, max_per_tx_usd: r.max_per_tx_usd ?? null })),
    default_skill_action: p.default_skill_action ?? "allow",
    channel_rules: { ...(p.channel_rules ?? {}) },
    time_window: p.time_window ?? null,
    allowed_merchants: [...(p.allowed_merchants ?? [])],
    min_seller_tier: p.min_seller_tier ?? null,
    min_seller_score: p.min_seller_score ?? null,
    min_seller_reviews: p.min_seller_reviews ?? 3,
    new_seller_max_usd: p.new_seller_max_usd ?? null,
    min_onchain_reviews: p.min_onchain_reviews ?? 0,
  };
}

function approvalMode(p: SpendPolicy): Approval {
  const t = p.require_approval_over_usd;
  if (t === null || t === undefined || t === "") return "none";
  return Number(t) === 0 ? "all" : "threshold";
}

function findRule(p: SpendPolicy, match: SkillRule["match"], value: string): SkillRule | undefined {
  return (p.skill_rules ?? []).find((r) => r.match === match && r.value === value);
}

function withRule(p: SpendPolicy, match: SkillRule["match"], value: string, patch: Partial<SkillRule> | null): SpendPolicy {
  const rest = (p.skill_rules ?? []).filter((r) => !(r.match === match && r.value === value));
  if (patch === null) return { ...p, skill_rules: rest };
  const cur = findRule(p, match, value) ?? { match, value, action: "allow" as PolicyAction, max_per_tx_usd: null };
  return { ...p, skill_rules: [...rest, { ...cur, ...patch }] };
}

function effectiveAction(p: SpendPolicy, agentId: string, category: string): { action: PolicyAction; source: string } {
  const a = findRule(p, "agent", agentId);
  if (a) return { action: a.action, source: "Agent rule" };
  const c = findRule(p, "category", category);
  if (c) return { action: c.action, source: "Category rule" };
  return { action: p.default_skill_action ?? "allow", source: "Default action" };
}

function validate(p: SpendPolicy): Record<string, string> {
  const e: Record<string, string> = {};
  if (!MONEY_RE.test(p.max_per_tx_usd ?? "")) e.max_per_tx_usd = "Enter an amount of 0 or more";
  if (!MONEY_RE.test(p.daily_limit_usd ?? "")) e.daily_limit_usd = "Enter an amount of 0 or more";
  if (p.monthly_limit_usd !== null && p.monthly_limit_usd !== undefined && !MONEY_RE.test(p.monthly_limit_usd))
    e.monthly_limit_usd = "Enter an amount or turn off the monthly limit";
  const t = p.require_approval_over_usd;
  if (t !== null && t !== undefined && !MONEY_RE.test(t)) e.require_approval_over_usd = "Enter the approval threshold amount";
  for (const r of p.skill_rules ?? []) {
    if (r.max_per_tx_usd !== null && r.max_per_tx_usd !== "" && !MONEY_RE.test(r.max_per_tx_usd))
      e[`rule:${r.match}:${r.value}`] = "Invalid cap amount";
  }
  if (!(p.allowed_tokens ?? []).length) e.allowed_tokens = "Choose at least one payment token";
  const w = p.time_window;
  if (w) {
    if (w.start_hour === w.end_hour) e.time_window = "Start and end times are the same";
    if (!w.weekdays.length) e.time_window = "Choose at least one day";
  }
  if (!(p.velocity_max_tx >= 1) || !(p.velocity_window_sec >= 1)) e.velocity = "Must be 1 or more";
  const score = p.min_seller_score;
  if (score !== null && score !== undefined && score !== "" && (!SCORE_RE.test(score) || !(Number(score) > 0 && Number(score) <= 5)))
    e.min_seller_score = "Enter a score above 0 and at most 5";
  if (!Number.isInteger(p.min_seller_reviews ?? 3) || (p.min_seller_reviews ?? 3) < 0) e.min_seller_reviews = "Enter a whole number of 0 or more";
  const cap = p.new_seller_max_usd;
  if (cap !== null && cap !== undefined && cap !== "" && !MONEY_RE.test(cap)) e.new_seller_max_usd = "Enter an amount or turn the limit off";
  if (!Number.isInteger(p.min_onchain_reviews ?? 0) || (p.min_onchain_reviews ?? 0) < 0) e.min_onchain_reviews = "Enter a whole number of 0 or more";
  return e;
}

/** Full editable payload (the server validates again; empty caps become null). */
function toUpdate(p: SpendPolicy): PolicyUpdate {
  return {
    enabled: p.enabled,
    max_per_tx_usd: p.max_per_tx_usd,
    daily_limit_usd: p.daily_limit_usd,
    monthly_limit_usd: p.monthly_limit_usd || null,
    require_approval_over_usd: p.require_approval_over_usd === "" ? null : p.require_approval_over_usd,
    allowed_tokens: p.allowed_tokens,
    skill_rules: (p.skill_rules ?? []).map((r) => ({ ...r, max_per_tx_usd: r.max_per_tx_usd || null })),
    default_skill_action: p.default_skill_action ?? "allow",
    channel_rules: p.channel_rules ?? {},
    time_window: p.time_window ?? null,
    velocity_max_tx: p.velocity_max_tx,
    velocity_window_sec: p.velocity_window_sec,
    allowed_merchants: p.allowed_merchants ?? [],
    min_seller_tier: p.min_seller_tier ?? null,
    min_seller_score: p.min_seller_score || null,
    min_seller_reviews: p.min_seller_reviews ?? 3,
    new_seller_max_usd: p.new_seller_max_usd || null,
    min_onchain_reviews: p.min_onchain_reviews ?? 0,
  };
}

const SECTIONS: { key: string; label: string; pick: (p: SpendPolicy) => unknown }[] = [
  { key: "enabled", label: "Policy enabled", pick: (p) => p.enabled },
  { key: "limits", label: "Amount limits", pick: (p) => [p.max_per_tx_usd, p.daily_limit_usd, p.monthly_limit_usd || null] },
  { key: "approval", label: "Approval mode", pick: (p) => p.require_approval_over_usd || null },
  {
    key: "scope",
    label: "Agent scope",
    pick: (p) => [
      p.default_skill_action,
      [...(p.skill_rules ?? [])]
        .map((r) => `${r.match}:${r.value}:${r.action}:${r.max_per_tx_usd || ""}`)
        .sort(),
    ],
  },
  {
    key: "sellers",
    label: "Sellers",
    pick: (p) => [
      p.min_seller_tier ?? null,
      p.min_seller_score || null,
      p.min_seller_reviews ?? 3,
      p.new_seller_max_usd || null,
      p.min_onchain_reviews ?? 0,
      [...(p.allowed_merchants ?? [])].sort(),
    ],
  },
  { key: "channels", label: "Payment channels", pick: (p) => Object.entries(p.channel_rules ?? {}).filter(([, v]) => v !== "allow").sort() },
  { key: "time", label: "Allowed hours", pick: (p) => p.time_window ?? null },
  { key: "tokens", label: "Payment tokens", pick: (p) => [...(p.allowed_tokens ?? [])].sort() },
  { key: "velocity", label: "Payment frequency", pick: (p) => [p.velocity_max_tx, p.velocity_window_sec] },
];

function changedSections(a: SpendPolicy, b: SpendPolicy): string[] {
  return SECTIONS.filter((s) => JSON.stringify(s.pick(a)) !== JSON.stringify(s.pick(b))).map((s) => s.label);
}

export default function PolicyStudioPage() {
  useDocumentTitle("Spend policy");
  const toast = useToast();
  const [studio, setStudio] = useState<PolicyStudio | null>(null);
  const [loadError, setLoadError] = useState<string | null>(null);
  const [saved, setSaved] = useState<SpendPolicy | null>(null);
  const [draft, setDraft] = useState<SpendPolicy | null>(null);
  const [busy, setBusy] = useState<"apply" | "reset" | null>(null);

  useEffect(() => {
    const ac = new AbortController();
    api
      .policyStudio(ac.signal)
      .then((s) => {
        setStudio(s);
        setSaved(normalize(s.policy));
        setDraft(normalize(s.policy));
      })
      .catch((e) => {
        if (!ac.signal.aborted) setLoadError(errorMessage(e));
      });
    return () => ac.abort();
  }, []);

  const errors = useMemo(() => (draft ? validate(draft) : {}), [draft]);
  const changed = useMemo(() => (draft && saved ? changedSections(saved, draft) : []), [draft, saved]);
  const sim = useSimulation(draft, Object.keys(errors).length === 0);

  if (loadError) {
    return (
      <div className="container page policy-page">
        <Alert tone="danger" title="Couldn't load the spend policy">
          {loadError}
        </Alert>
      </div>
    );
  }
  if (!studio || !draft || !saved) return <PageLoader label="Loading spend policy…" />;

  const set = (patch: Partial<SpendPolicy>) => setDraft((d) => (d ? { ...d, ...patch } : d));
  const apply = async () => {
    setBusy("apply");
    try {
      const w = await api.setPolicy(toUpdate(draft));
      const p = normalize(w.policy);
      setSaved(p);
      setDraft(p);
      toast.success("Spend policy applied — from the next payment on, the guard uses it to decide what to sign");
    } catch (e) {
      toast.error(errorMessage(e));
    } finally {
      setBusy(null);
    }
  };
  const reset = async () => {
    setBusy("reset");
    try {
      const w = await api.resetPolicy();
      const p = normalize(w.policy);
      setSaved(p);
      setDraft(p);
      toast.success("Reset to the demo default policy");
    } catch (e) {
      toast.error(errorMessage(e));
    } finally {
      setBusy(null);
    }
  };

  return (
    <div className="container page policy-page">
      <nav className="g-crumb" aria-label="Breadcrumb">
        <Link to={DELEGO.chat}>← Delego chat</Link>
        <span aria-hidden="true">/</span>
        <span>Spend policy</span>
      </nav>
      <header className="page-head policy-head">
        <div>
          <h1>Spend policy</h1>
          <p className="page-sub">
            Decide <strong>what and how much</strong> (scope) and <strong>through which channel and when</strong> (method) Delego can pay for the
            tasks you delegate. The same policy covers the other channels of the account wallet (AgentPort web console, MCP, API and A2A requests).
            The Spend Guard built into Delego checks it right before each payment is signed, and only a signed-in person can change it.
          </p>
        </div>
        <div className="page-head-actions policy-head-actions">
          <Badge tone={studio.llm.available ? "accent" : "neutral"} dot>
            {studio.llm.available ? `Natural language: ${studio.llm.model}` : "Natural language: rule-based"}
          </Badge>
          <LinkButton to={DELEGO.guard} variant="secondary" size="sm" icon="🛡">
            Spend Guard console
          </LinkButton>
        </div>
      </header>

      {studio.wallet.frozen && (
        <Alert tone="danger" title="The wallet is frozen">
          Every payment signature is blocked right now, whatever the policy says. Unfreeze it on the <Link to={DELEGO.wallet}>Wallet</Link> page.
        </Alert>
      )}

      <div className="policy-layout">
        <div className="policy-main">
          <NaturalLanguage studio={studio} draft={draft} onDraft={(p) => setDraft(normalize(p))} />
          <LimitsCard draft={draft} set={set} errors={errors} />
          <ScopeCard studio={studio} draft={draft} setDraft={setDraft} errors={errors} />
          <SellersCard draft={draft} set={set} errors={errors} />
          <MethodCard studio={studio} draft={draft} set={set} errors={errors} />
        </div>
        <aside className="policy-aside">
          <PreviewCard sim={sim} studio={studio} sellerRules={hasSellerRules(draft)} />
        </aside>
      </div>

      <div className={cx("policy-applybar", changed.length > 0 && "has-changes")} role="region" aria-label="Apply policy">
        <div className="policy-applybar-text">
          {changed.length ? (
            <>
              <strong>
                {changed.length} {changed.length === 1 ? "change" : "changes"}
              </strong>
              <span className="muted"> · {changed.join(" · ")} — the saved policy stays in effect until you apply</span>
            </>
          ) : (
            <span className="muted">Matches the saved policy</span>
          )}
          {Object.keys(errors).length > 0 && <span className="policy-error-note"> · some values need fixing</span>}
        </div>
        <div className="policy-applybar-actions">
          <Button variant="ghost" size="sm" disabled={busy !== null} loading={busy === "reset"} onClick={() => void reset()}>
            Reset to defaults
          </Button>
          <Button variant="secondary" size="sm" disabled={!changed.length || busy !== null} onClick={() => setDraft(saved)}>
            Revert
          </Button>
          <Button
            size="sm"
            disabled={!changed.length || Object.keys(errors).length > 0 || busy !== null}
            loading={busy === "apply"}
            onClick={() => void apply()}
          >
            Apply policy
          </Button>
        </div>
      </div>
    </div>
  );
}

// ---------------------------------------------------------------------------------------------- preview (debounced)
function useSimulation(draft: SpendPolicy | null, valid: boolean) {
  const [state, setState] = useState<{ data: PolicySimulation | null; loading: boolean; error: string | null }>({
    data: null,
    loading: true,
    error: null,
  });
  const key = draft ? JSON.stringify(toUpdate(draft)) : "";
  useEffect(() => {
    if (!draft || !valid) return;
    const ac = new AbortController();
    setState((s) => ({ ...s, loading: true }));
    const t = window.setTimeout(() => {
      api
        .simulatePolicy(draft, ac.signal)
        .then((data) => setState({ data, loading: false, error: null }))
        .catch((e) => {
          if (!ac.signal.aborted) setState((s) => ({ ...s, loading: false, error: errorMessage(e) }));
        });
    }, 350);
    return () => {
      window.clearTimeout(t);
      ac.abort();
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps -- `key` captures every field the preview depends on
  }, [key, valid]);
  return { ...state, stale: !valid };
}

// ---------------------------------------------------------------------------------------------- natural language
function NaturalLanguage({
  studio,
  draft,
  onDraft,
}: {
  studio: PolicyStudio;
  draft: SpendPolicy;
  onDraft: (p: SpendPolicy) => void;
}) {
  const toast = useToast();
  const [text, setText] = useState("");
  const [loading, setLoading] = useState(false);
  const [result, setResult] = useState<PolicyDraft | null>(null);
  const ref = useRef<HTMLTextAreaElement>(null);

  const run = async () => {
    const t = text.trim();
    if (!t || loading) return;
    setLoading(true);
    try {
      const r = await api.draftPolicy(t, draft);
      setResult(r);
      onDraft(r.policy);
      if (!r.changes.length) toast.error("Couldn't find anything to change — check the notes below and try rephrasing");
    } catch (e) {
      toast.error(errorMessage(e));
    } finally {
      setLoading(false);
    }
  };
  const onKey = (e: KeyboardEvent<HTMLTextAreaElement>) => {
    if (e.key === "Enter" && (e.metaKey || e.ctrlKey)) {
      e.preventDefault();
      void run();
    }
  };

  return (
    <Card
      title="Describe it in words"
      subtitle="Write how you want Delego to spend in plain words and get a draft policy. The draft shows up right away in the settings and preview below, and is saved only when you apply it."
      className="policy-card"
    >
      <div className="nl-box">
        <label className="sr-only" htmlFor="policy-nl">
          Describe your spend policy
        </label>
        <textarea
          id="policy-nl"
          ref={ref}
          rows={3}
          value={text}
          maxLength={2000}
          placeholder="e.g. Spend up to $3 a day, ask me before any image generation, block external MCP agents and require approval for A2A requests."
          onChange={(e) => setText(e.target.value)}
          onKeyDown={onKey}
        />
        <div className="nl-actions">
          <div className="nl-examples" aria-label="Example sentences">
            {studio.examples.map((ex) => (
              <button
                key={ex}
                type="button"
                className="chip-btn"
                onClick={() => {
                  setText(ex);
                  ref.current?.focus();
                }}
              >
                {ex}
              </button>
            ))}
          </div>
          <Button onClick={() => void run()} loading={loading} disabled={!text.trim()} icon="✨">
            Create draft
          </Button>
        </div>
        {loading && (
          <p className="small muted" role="status">
            {studio.llm.available ? `${studio.llm.model} is turning your sentence into policy settings (10–40 s)…` : "Reading your sentence…"}
          </p>
        )}
      </div>
      {result && <DraftResult r={result} />}
    </Card>
  );
}

function DraftResult({ r }: { r: PolicyDraft }) {
  return (
    <div className="nl-result" role="status">
      <div className="nl-result-head">
        <Badge tone={r.source === "llm" ? "accent" : "neutral"}>{r.source === "llm" ? `Parsed by gemma4 (${r.model})` : "Rule-based parsing"}</Badge>
        <span className="small muted">{(r.elapsed_ms / 1000).toFixed(1)} s</span>
      </div>
      {r.explanation && <p className="nl-explain">{r.explanation}</p>}
      {r.changes.length > 0 ? (
        <ul className="nl-changes">
          {r.changes.map((c) => (
            <li key={c.field}>
              <span className="nl-change-label">{c.label}</span>
              <span className="nl-before">{c.before}</span>
              <span aria-hidden="true">→</span>
              <span className="sr-only">to</span>
              <span className="nl-after">{c.after}</span>
            </li>
          ))}
        </ul>
      ) : (
        <p className="small muted">No changes.</p>
      )}
      {r.notes.length > 0 && (
        <ul className="nl-notes">
          {r.notes.map((n) => (
            <li key={n}>{n}</li>
          ))}
        </ul>
      )}
      <p className="small muted">You can keep adding sentences on top of this draft. To save it, click “Apply policy” below.</p>
    </div>
  );
}

// ---------------------------------------------------------------------------------------------- limits & approval
function MoneyInput({
  id,
  value,
  onChange,
  invalid,
  disabled,
  label,
}: {
  id: string;
  value: string;
  onChange: (v: string) => void;
  invalid?: boolean;
  disabled?: boolean;
  label?: string;
}) {
  return (
    <div className={cx("money-input", invalid && "is-invalid", disabled && "is-disabled")}>
      <span aria-hidden="true">$</span>
      <input
        id={id}
        inputMode="decimal"
        value={value}
        disabled={disabled}
        aria-invalid={invalid || undefined}
        aria-label={label}
        onChange={(e) => onChange(e.target.value.trim())}
      />
    </div>
  );
}

function LimitsCard({ draft, set, errors }: { draft: SpendPolicy; set: (p: Partial<SpendPolicy>) => void; errors: Record<string, string> }) {
  const mode = approvalMode(draft);
  const monthlyOn = draft.monthly_limit_usd !== null && draft.monthly_limit_usd !== undefined;
  return (
    <Card title="Amount limits & approval" subtitle="Payments over a limit are never signed; payments that need approval are signed only after a person approves them." className="policy-card">
      <div className="limits-grid">
        <Field label="Per-transaction limit" htmlFor="pol-tx" error={errors.max_per_tx_usd} hint="Largest amount for a single payment">
          <MoneyInput id="pol-tx" value={draft.max_per_tx_usd} invalid={!!errors.max_per_tx_usd} onChange={(v) => set({ max_per_tx_usd: v })} />
        </Field>
        <Field label="Daily limit" htmlFor="pol-day" error={errors.daily_limit_usd} hint="Total over the last 24 hours">
          <MoneyInput id="pol-day" value={draft.daily_limit_usd} invalid={!!errors.daily_limit_usd} onChange={(v) => set({ daily_limit_usd: v })} />
        </Field>
        <Field label={<span className="field-with-toggle">Monthly limit <Toggle checked={monthlyOn} label="Use a monthly limit" onChange={(on) => set({ monthly_limit_usd: on ? "30.00" : null })} /></span>} htmlFor="pol-month" error={errors.monthly_limit_usd} hint="Total over the last 30 days (optional)">
          <MoneyInput
            id="pol-month"
            value={draft.monthly_limit_usd ?? ""}
            disabled={!monthlyOn}
            invalid={!!errors.monthly_limit_usd}
            onChange={(v) => set({ monthly_limit_usd: v })}
          />
        </Field>
      </div>
      <div className="pol-approval-row">
        <div className="pol-approval-label">
          <strong>Human approval</strong>
          <span className="small muted">Choose which payments a person checks first</span>
        </div>
        <Segmented<Approval>
          label="Approval mode"
          value={mode}
          onChange={(m) =>
            set({ require_approval_over_usd: m === "none" ? null : m === "all" ? "0" : draft.require_approval_over_usd && Number(draft.require_approval_over_usd) > 0 ? draft.require_approval_over_usd : "0.08" })
          }
          options={[
            { id: "none", label: "Auto, no approval" },
            { id: "threshold", label: "Over a threshold" },
            { id: "all", label: "Every payment" },
          ]}
        />
        {mode === "threshold" && (
          <div className="pol-approval-amount">
            <MoneyInput
              id="pol-approval"
              label="Approval threshold amount"
              value={draft.require_approval_over_usd ?? ""}
              invalid={!!errors.require_approval_over_usd}
              onChange={(v) => set({ require_approval_over_usd: v })}
            />
            <span className="small muted">Payments above it are signed after approval</span>
          </div>
        )}
      </div>
    </Card>
  );
}

// ---------------------------------------------------------------------------------------------- scope
function ActionPicker({
  value,
  onChange,
  inherit,
  label,
}: {
  value: PolicyAction | "inherit";
  onChange: (v: PolicyAction | "inherit") => void;
  inherit?: string;
  label: string;
}) {
  return (
    <select className={cx("action-select", `action-${value}`)} value={value} aria-label={label} onChange={(e) => onChange(e.target.value as PolicyAction | "inherit")}>
      {inherit && <option value="inherit">{inherit}</option>}
      {ACTIONS.map((a) => (
        <option key={a.id} value={a.id}>
          {a.label}
        </option>
      ))}
    </select>
  );
}

function ScopeCard({
  studio,
  draft,
  setDraft,
  errors,
}: {
  studio: PolicyStudio;
  draft: SpendPolicy;
  setDraft: (fn: (d: SpendPolicy | null) => SpendPolicy | null) => void;
  errors: Record<string, string>;
}) {
  const agentsById = useMemo(() => Object.fromEntries(studio.catalog.agents.map((a) => [a.id, a])), [studio]);
  const update = (fn: (p: SpendPolicy) => SpendPolicy) => setDraft((d) => (d ? fn(d) : d));
  return (
    <Card
      title="Scope — what Delego can buy"
      subtitle="Choose auto-pay, pay after human approval or block for each category and agent. Agent rules take priority over category rules."
      className="policy-card"
    >
      <div className="scope-default">
        <div className="scope-default-label">
          <strong>Agents without a rule</strong>
          <span className="small muted">Applies to every agent not set below</span>
        </div>
        <Segmented<PolicyAction>
          label="Default action for agents without a rule"
          value={draft.default_skill_action ?? "allow"}
          onChange={(v) => update((p) => ({ ...p, default_skill_action: v }))}
          options={ACTIONS.map((a) => ({ id: a.id, label: a.label }))}
        />
      </div>
      <ul className="scope-list">
        {studio.catalog.categories.map((c) => {
          const rule = findRule(draft, "category", c.name);
          const capErr = errors[`rule:category:${c.name}`];
          return (
            <li key={c.name} className="scope-cat">
              <details>
                <summary>
                  <span className="scope-cat-name">{c.name}</span>
                  <span className="small muted">
                    {c.agents.length} {c.agents.length === 1 ? "agent" : "agents"}
                  </span>
                  <span className="scope-cat-eff">
                    <Badge tone={ACTION_BY_ID[rule?.action ?? draft.default_skill_action ?? "allow"].tone}>
                      {ACTION_BY_ID[rule?.action ?? draft.default_skill_action ?? "allow"].short}
                    </Badge>
                  </span>
                </summary>
                <div className="scope-agents">
                  {c.agents.map((id) => {
                    const a = agentsById[id];
                    if (!a) return null;
                    const ar = findRule(draft, "agent", id);
                    const eff = effectiveAction(draft, id, c.name);
                    const aErr = errors[`rule:agent:${id}`];
                    return (
                      <div key={id} className="scope-agent">
                        <div className="scope-agent-name">
                          <span aria-hidden="true">{a.icon ?? "🤖"}</span>
                          <span>{a.name}</span>
                          <span className="small muted">{a.samples.map((s) => formatUsd(s.amount)).join(" · ")}</span>
                        </div>
                        <ActionPicker
                          label={`${a.name} action`}
                          value={ar?.action ?? "inherit"}
                          inherit="Follow category/default"
                          onChange={(v) => update((p) => (v === "inherit" ? withRule(p, "agent", id, null) : withRule(p, "agent", id, { action: v })))}
                        />
                        <CapInput
                          id={`cap-agent-${id}`}
                          value={ar?.max_per_tx_usd ?? ""}
                          disabled={!ar || ar.action === "block"}
                          invalid={!!aErr}
                          label={`${a.name} per-transaction cap`}
                          onChange={(v) => update((p) => withRule(p, "agent", id, { max_per_tx_usd: v || null }))}
                        />
                        <span className="scope-eff small" title={eff.source}>
                          → <Badge tone={ACTION_BY_ID[eff.action].tone}>{ACTION_BY_ID[eff.action].short}</Badge>
                        </span>
                      </div>
                    );
                  })}
                </div>
              </details>
              <div className="scope-cat-controls">
                <ActionPicker
                  label={`${c.name} category action`}
                  value={rule?.action ?? "inherit"}
                  inherit="Follow default"
                  onChange={(v) => update((p) => (v === "inherit" ? withRule(p, "category", c.name, null) : withRule(p, "category", c.name, { action: v })))}
                />
                <CapInput
                  id={`cap-cat-${c.name}`}
                  value={rule?.max_per_tx_usd ?? ""}
                  disabled={!rule || rule.action === "block"}
                  invalid={!!capErr}
                  label={`${c.name} category per-transaction cap`}
                  onChange={(v) => update((p) => withRule(p, "category", c.name, { max_per_tx_usd: v || null }))}
                />
              </div>
            </li>
          );
        })}
      </ul>
    </Card>
  );
}

function CapInput({
  id,
  value,
  onChange,
  disabled,
  invalid,
  label,
}: {
  id: string;
  value: string;
  onChange: (v: string) => void;
  disabled?: boolean;
  invalid?: boolean;
  label: string;
}) {
  return (
    <div className={cx("cap-input", invalid && "is-invalid", disabled && "is-disabled")} title="Optional per-transaction cap for this item only">
      <span aria-hidden="true">≤ $</span>
      <input
        id={id}
        inputMode="decimal"
        placeholder="Cap"
        value={value}
        disabled={disabled}
        aria-label={label}
        aria-invalid={invalid || undefined}
        onChange={(e) => onChange(e.target.value.trim())}
      />
    </div>
  );
}

// ---------------------------------------------------------------------------------------------- sellers
/** Any seller rule is set (each runs only when set). */
function hasSellerRules(p: SpendPolicy): boolean {
  return !!p.min_seller_tier || !!p.min_seller_score || !!p.new_seller_max_usd || (p.min_onchain_reviews ?? 0) > 0;
}

const TIER_OPTIONS: { id: SellerTier | "any"; label: string }[] = [
  { id: "any", label: "Any" },
  ...SELLER_TIERS.filter((t) => t !== "RESTRICTED").map((t) => ({ id: t, label: SELLER_TIER_LABEL[t] })),
];

/** Rough reading of today's listing under the draft (tier and rating only; the guard decides with live credit). */
function sellerVerdict(p: SpendPolicy, a: AgentSummary): { ok: boolean; why: string } {
  const c = a.credit;
  if (!c) return { ok: true, why: "No credit reported" };
  if (c.exempt || c.tier === "PLATFORM") return { ok: true, why: "Run by the market — seller rules do not apply" };
  const tier = (c.tier ?? "").toUpperCase() as SellerTier;
  if (tier === "RESTRICTED" && p.min_seller_tier) return { ok: false, why: "Restricted sellers are never paid" };
  if (p.min_seller_tier) {
    const have = SELLER_TIERS.indexOf(tier);
    if (have < SELLER_TIERS.indexOf(p.min_seller_tier)) return { ok: false, why: `Below ${SELLER_TIER_LABEL[p.min_seller_tier]}` };
  }
  const reviews = c.counted ?? 0;
  if (p.min_seller_score && reviews >= (p.min_seller_reviews ?? 3) && c.average && Number(c.average) < Number(p.min_seller_score))
    return { ok: false, why: `Average ${c.average} is under ${p.min_seller_score}` };
  if (p.new_seller_max_usd && reviews === 0) return { ok: true, why: `New seller — at most ${formatUsd(p.new_seller_max_usd)} per purchase` };
  return { ok: true, why: "Passes the tier and rating rules" };
}

function SellersCard({ draft, set, errors }: { draft: SpendPolicy; set: (p: Partial<SpendPolicy>) => void; errors: Record<string, string> }) {
  const { system, payment, review } = useSystem();
  const agents = useAsync(() => api.agents(), []);
  const merchant = system?.hsp.merchant ?? null;
  const merchants = draft.allowed_merchants ?? [];
  const payees = draft.allowed_recipients ?? [];
  const scoreOn = draft.min_seller_score !== null && draft.min_seller_score !== undefined;
  const capOn = draft.new_seller_max_usd !== null && draft.new_seller_max_usd !== undefined;
  const onchainOn = (draft.min_onchain_reviews ?? 0) > 0;
  const sellers = useMemo(() => {
    const seen = new Map<string, AgentSummary>();
    for (const a of agents.data ?? []) {
      const key = a.provider?.id ?? a.id;
      if (!seen.has(key)) seen.set(key, a);
    }
    return [...seen.values()];
  }, [agents.data]);

  return (
    <Card
      title="Sellers — who Delego may pay"
      subtitle="Rules about the seller behind each agent: its credit tier and review score on AgentPort, its review record on chain, and which HSP merchants and receiving addresses a payment may go to. Each rule runs only when it is set; sellers run by the market itself always pass."
      className="policy-card sellers-card"
    >
      <div className="seller-row">
        <div className="seller-row-label">
          <strong>Minimum seller tier</strong>
          <span className="small muted">Tiers come from reviews of paid calls. A restricted seller is never paid once this is set.</span>
        </div>
        <Segmented<SellerTier | "any">
          label="Minimum seller tier"
          value={draft.min_seller_tier ?? "any"}
          onChange={(v) => set({ min_seller_tier: v === "any" ? null : v })}
          options={TIER_OPTIONS}
        />
      </div>

      <div className="limits-grid seller-grid">
        <Field
          label={
            <span className="field-with-toggle">
              Minimum rating <Toggle checked={scoreOn} label="Use a minimum rating" onChange={(on) => set({ min_seller_score: on ? "3.5" : null })} />
            </span>
          }
          htmlFor="pol-score"
          error={errors.min_seller_score}
          hint="Average review score out of 5"
        >
          <div className={cx("money-input", errors.min_seller_score && "is-invalid", !scoreOn && "is-disabled")}>
            <span aria-hidden="true">★</span>
            <input
              id="pol-score"
              inputMode="decimal"
              value={draft.min_seller_score ?? ""}
              disabled={!scoreOn}
              aria-invalid={!!errors.min_seller_score || undefined}
              onChange={(e) => set({ min_seller_score: e.target.value.trim() })}
            />
          </div>
        </Field>
        <Field label="Reviews before the rating counts" htmlFor="pol-reviews" error={errors.min_seller_reviews} hint="Sellers with fewer reviews are judged by tier only">
          <input
            id="pol-reviews"
            type="number"
            min={0}
            value={draft.min_seller_reviews ?? 3}
            disabled={!scoreOn}
            onChange={(e) => set({ min_seller_reviews: Number(e.target.value) })}
          />
        </Field>
        <Field
          label={
            <span className="field-with-toggle">
              New-seller limit <Toggle checked={capOn} label="Use a new-seller limit" onChange={(on) => set({ new_seller_max_usd: on ? "0.05" : null })} />
            </span>
          }
          htmlFor="pol-newcap"
          error={errors.new_seller_max_usd}
          hint="Largest purchase from a seller nobody has reviewed yet"
        >
          <div className={cx("money-input", errors.new_seller_max_usd && "is-invalid", !capOn && "is-disabled")}>
            <span aria-hidden="true">$</span>
            <input
              id="pol-newcap"
              inputMode="decimal"
              value={draft.new_seller_max_usd ?? ""}
              disabled={!capOn}
              aria-invalid={!!errors.new_seller_max_usd || undefined}
              onChange={(e) => set({ new_seller_max_usd: e.target.value.trim() })}
            />
          </div>
        </Field>
      </div>

      <div className="seller-row">
        <div className="seller-row-label">
          <strong>
            Reviews on {review.name} <Toggle checked={onchainOn} label="Check the on-chain review record" onChange={(on) => set({ min_onchain_reviews: on ? 1 : 0 })} />
          </strong>
          <span className="small muted">
            The guard reads the seller's reviews from the review contract itself: the market may not claim more than the chain holds, and
            sellers with fewer on-chain reviews than this count as new (the new-seller limit applies).
            {!review.onchain && " On-chain review records are off on this server, so this rule would refuse every seller that is not run by the market."}
          </span>
        </div>
        <div className="seller-count">
          <input
            id="pol-onchain"
            type="number"
            min={0}
            value={draft.min_onchain_reviews ?? 0}
            disabled={!onchainOn}
            aria-label="Minimum reviews on chain"
            aria-invalid={!!errors.min_onchain_reviews || undefined}
            onChange={(e) => set({ min_onchain_reviews: Number(e.target.value) })}
          />
          <span className="small muted">reviews</span>
        </div>
        {errors.min_onchain_reviews && <p className="field-error">{errors.min_onchain_reviews}</p>}
      </div>

      <h3 className="policy-subhead">Merchants and receiving addresses</h3>
      <div className="method-grid seller-merchants">
        <Field
          label="Allowed merchants"
          htmlFor="pol-merchants"
          hint={`The team name HSP attributes the order to${merchant ? ` (AgentPort: ${merchant})` : ""}. Empty = any merchant.`}
        >
          <ChipInput
            id="pol-merchants"
            label="Allowed merchants"
            values={merchants}
            onChange={(next) => set({ allowed_merchants: next })}
            suggestions={merchant ? [merchant] : []}
            placeholder="Merchant name, Enter to add"
          />
        </Field>
        <Field label="Allowed receiving addresses" hint={`Where the ${payment.coin ?? "USDC"} may go on ${payment.name}. Set by the operator; read-only here.`}>
          {payees.length ? (
            <ul className="chips seller-payees">
              {payees.map((a) => (
                <li key={a} className="chip chip-sm mono-sm" title={a}>
                  {a.length > 14 ? `${a.slice(0, 8)}…${a.slice(-4)}` : a}
                </li>
              ))}
            </ul>
          ) : (
            <p className="small muted">Any address the HSP order names, as long as the merchant is allowed.</p>
          )}
        </Field>
      </div>

      {sellers.length > 0 && (
        <details className="seller-preview">
          <summary>
            Sellers on AgentPort today · {sellers.filter((a) => sellerVerdict(draft, a).ok).length} of {sellers.length} pass the tier and rating rules
          </summary>
          <ul className="seller-list">
            {sellers.map((a) => {
              const v = sellerVerdict(draft, a);
              return (
                <li key={a.id} className={cx("seller-item", !v.ok && "is-out")}>
                  <span className="seller-name">{a.provider?.name ?? a.name}</span>
                  <TierBadge tier={a.credit?.tier} seeded={a.credit?.seeded} />
                  <span className="small muted">
                    {a.credit?.counted != null ? `${a.credit.counted} ${a.credit.counted === 1 ? "review" : "reviews"}` : ""}
                    {a.credit?.average ? ` · avg ${a.credit.average}` : ""}
                  </span>
                  <span className={cx("small", v.ok ? "success-text" : "danger-text")}>{v.why}</span>
                </li>
              );
            })}
          </ul>
          <p className="small muted">An estimate from the listing. At payment time the guard checks the seller's live credit and on-chain record.</p>
        </details>
      )}
    </Card>
  );
}

// ---------------------------------------------------------------------------------------------- method
function MethodCard({
  studio,
  draft,
  set,
  errors,
}: {
  studio: PolicyStudio;
  draft: SpendPolicy;
  set: (p: Partial<SpendPolicy>) => void;
  errors: Record<string, string>;
}) {
  const { payment } = useSystem();
  const w = draft.time_window;
  const setW = (patch: Partial<TimeWindow>) => set({ time_window: { ...(w ?? DEFAULT_WINDOW), ...patch } });
  const tokens = draft.allowed_tokens ?? [];
  return (
    <Card title="Method — through which channel and when" subtitle="Choose allow, approval or block for payments based on the channel and time of the request." className="policy-card">
      <h3 className="policy-subhead">Payment channels</h3>
      <ul className="channel-list">
        {studio.channels.map((ch) => {
          const v = (draft.channel_rules ?? {})[ch.id as PolicyChannel] ?? "allow";
          return (
            <li key={ch.id} className={cx("channel-row", `channel-${v}`)}>
              <div>
                <strong>{ch.label}</strong>
                <span className="small muted">{ch.help}</span>
              </div>
              <Segmented<PolicyAction>
                label={`${ch.label} payments`}
                value={v}
                onChange={(nv) => {
                  const next = { ...(draft.channel_rules ?? {}) };
                  if (nv === "allow") delete next[ch.id];
                  else next[ch.id] = nv;
                  set({ channel_rules: next });
                }}
                options={CHANNEL_ACTIONS}
              />
            </li>
          );
        })}
      </ul>

      <h3 className="policy-subhead">
        Allowed hours <Toggle checked={!!w} label="Use allowed hours" onChange={(on) => set({ time_window: on ? DEFAULT_WINDOW : null })} />
      </h3>
      {w ? (
        <div className="window-box">
          <div className="window-hours">
            <label>
              <span className="small muted">Start</span>
              <select value={w.start_hour} onChange={(e) => setW({ start_hour: Number(e.target.value) })} aria-label="Start time">
                {Array.from({ length: 24 }, (_, h) => (
                  <option key={h} value={h}>
                    {String(h).padStart(2, "0")}:00
                  </option>
                ))}
              </select>
            </label>
            <span aria-hidden="true">–</span>
            <label>
              <span className="small muted">End</span>
              <select value={w.end_hour} onChange={(e) => setW({ end_hour: Number(e.target.value) })} aria-label="End time">
                {Array.from({ length: 24 }, (_, i) => i + 1).map((h) => (
                  <option key={h} value={h}>
                    {String(h).padStart(2, "0")}:00
                  </option>
                ))}
              </select>
            </label>
            <span className="small muted">Korea time (KST){w.start_hour > w.end_hour ? " · runs past midnight" : ""}</span>
          </div>
          <div className="weekday-row" role="group" aria-label="Days">
            {WEEKDAYS.map((d, i) => {
              const on = w.weekdays.includes(i);
              return (
                <button
                  key={d}
                  type="button"
                  className={cx("weekday", on && "on")}
                  aria-pressed={on}
                  onClick={() => setW({ weekdays: on ? w.weekdays.filter((x) => x !== i) : [...w.weekdays, i].sort() })}
                >
                  {d}
                </button>
              );
            })}
          </div>
          <div className="window-outside">
            <span className="small">Outside these hours</span>
            <Segmented<TimeWindow["outside"]>
              label="Payments outside allowed hours"
              value={w.outside}
              onChange={(v) => setW({ outside: v })}
              options={[
                { id: "block", label: "Block" },
                { id: "approval", label: "Human approval" },
              ]}
            />
          </div>
          {errors.time_window && <p className="field-error">{errors.time_window}</p>}
        </div>
      ) : (
        <p className="small muted">Payments can happen at any time. Turn this on to auto-pay only on the chosen days and hours.</p>
      )}

      <h3 className="policy-subhead">Payment tokens and frequency</h3>
      <div className="method-grid">
        <Field label="Payment tokens" error={errors.allowed_tokens} hint={`HSP settles ${payment.coin ?? "USDC"} on ${payment.name} (${payment.network})`}>
          <div className="token-checks">
            {["USDC", "USDT"].map((t) => (
              <label key={t} className="checkbox">
                <input
                  type="checkbox"
                  checked={tokens.includes(t)}
                  onChange={(e) => set({ allowed_tokens: e.target.checked ? [...tokens, t] : tokens.filter((x) => x !== t) })}
                />
                {t}
              </label>
            ))}
          </div>
        </Field>
        <Field label="Payment frequency" error={errors.velocity} hint="Stops agents from firing off many payments in a short time">
          <div className="velocity-row">
            <input
              type="number"
              min={1}
              value={draft.velocity_window_sec}
              aria-label="Rate window (seconds)"
              onChange={(e) => set({ velocity_window_sec: Number(e.target.value) })}
            />
            <span className="small">sec, up to</span>
            <input
              type="number"
              min={1}
              value={draft.velocity_max_tx}
              aria-label="Maximum number of payments"
              onChange={(e) => set({ velocity_max_tx: Number(e.target.value) })}
            />
            <span className="small">payments</span>
          </div>
        </Field>
        <Field label="Policy enabled" hint={draft.enabled ? "Signs only payments that match the policy" : "While off, every payment is blocked"}>
          <Toggle checked={draft.enabled} label="Policy enabled" onChange={(on) => set({ enabled: on })} />
        </Field>
      </div>
    </Card>
  );
}

// ---------------------------------------------------------------------------------------------- preview
function PreviewCard({
  sim,
  studio,
  sellerRules,
}: {
  sim: { data: PolicySimulation | null; loading: boolean; error: string | null; stale: boolean };
  studio: PolicyStudio;
  sellerRules: boolean;
}) {
  const [picked, setPicked] = useState<{ row: string; ch: string } | null>(null);
  const data = sim.data;
  const groups = useMemo(() => {
    const out: { category: string; rows: PolicySimulation["rows"] }[] = [];
    for (const r of data?.rows ?? []) {
      const g = out.find((x) => x.category === r.category);
      if (g) g.rows.push(r);
      else out.push({ category: r.category, rows: [r] });
    }
    return out;
  }, [data]);
  const pickedCell: (SimCell & { title: string }) | null = useMemo(() => {
    if (!picked || !data) return null;
    const r = data.rows.find((x) => `${x.agent_id}:${x.label}` === picked.row);
    const ch = data.channels.find((c) => c.id === picked.ch);
    if (!r || !ch) return null;
    return { ...r.cells[ch.id], title: `${r.agent_name} · ${r.label} (${formatUsd(r.amount)}) — ${ch.label}` };
  }, [picked, data]);

  let body: ReactNode;
  if (sim.stale) body = <Alert tone="warning">The preview updates once the values are fixed.</Alert>;
  else if (sim.error) body = <Alert tone="danger">{sim.error}</Alert>;
  else if (!data) body = <p className="small muted">Calculating the preview…</p>;
  else
    body = (
      <>
        <div className="sim-totals" aria-live="polite">
          {(Object.keys(RESULT) as SimResult[]).map((k) => (
            <span key={k} className={cx("sim-total", RESULT[k].cls)}>
              <span aria-hidden="true">{RESULT[k].glyph}</span> {RESULT[k].label} {data.totals[k] ?? 0}
            </span>
          ))}
        </div>
        <div className={cx("sim-table-wrap", sim.loading && "is-loading")}>
          <table className="sim-table">
            <thead>
              <tr>
                <th scope="col">Agent · option</th>
                {data.channels.map((c) => (
                  <th key={c.id} scope="col" title={c.label}>
                    {SHORT_CHANNEL[c.id] ?? c.label}
                  </th>
                ))}
              </tr>
            </thead>
            {groups.map((g) => (
              <tbody key={g.category}>
                <tr className="sim-group">
                  <th colSpan={data.channels.length + 1} scope="rowgroup">
                    {g.category}
                  </th>
                </tr>
                {g.rows.map((r) => {
                  const rowKey = `${r.agent_id}:${r.label}`;
                  return (
                    <tr key={rowKey}>
                      <th scope="row">
                        <span className="sim-name">{r.agent_name}</span>
                        <span className="sim-opt">
                          {r.label} · {formatUsd(r.amount)}
                        </span>
                      </th>
                      {data.channels.map((c) => {
                        const cell = r.cells[c.id];
                        const meta = RESULT[cell.result];
                        const on = picked?.row === rowKey && picked.ch === c.id;
                        return (
                          <td key={c.id}>
                            <button
                              type="button"
                              className={cx("sim-cell", meta.cls, on && "picked")}
                              aria-label={`${r.agent_name} ${r.label}, ${c.label}: ${meta.label}`}
                              aria-pressed={on}
                              title={cell.reasons.join("\n") || meta.label}
                              onClick={() => setPicked(on ? null : { row: rowKey, ch: c.id })}
                            >
                              {meta.glyph}
                            </button>
                          </td>
                        );
                      })}
                    </tr>
                  );
                })}
              </tbody>
            ))}
          </table>
        </div>
        {pickedCell ? (
          <div className={cx("sim-detail", RESULT[pickedCell.result].cls)}>
            <strong>{pickedCell.title}</strong>
            <span>{RESULT[pickedCell.result].label}</span>
            {pickedCell.reasons.length ? (
              <ul>
                {pickedCell.reasons.map((x) => (
                  <li key={x}>{x}</li>
                ))}
              </ul>
            ) : (
              <p className="small">Passes every check.</p>
            )}
          </div>
        ) : (
          <p className="small muted">Click a cell to see the reasons behind the result.</p>
        )}
        {sellerRules && data.rows.some((r) => Object.values(r.cells).some((c) => c.codes.some((x) => x.startsWith("SELLER_")))) && (
          <Alert tone="info">
            Seller rules are marked as failing here because the preview has no seller credit to check. At payment time the guard checks each
            seller's live tier, reviews and on-chain record.
          </Alert>
        )}
        <ul className="sim-describe">
          {data.describe.map((x) => (
            <li key={x}>{x}</li>
          ))}
        </ul>
        <p className="small muted">
          Calculated with {formatUsd(data.context.spent_24h_usd)} already spent in the last 24 hours (daily limit). Real payments are also checked
          against the conversation budget, the seller rules, the HSP order and the pre-signature checks.
        </p>
      </>
    );
  return (
    <Card
      title="Preview"
      subtitle={`With this draft, here is how the market's ${studio.catalog.agents.length} agents would be handled on each channel.`}
      className="policy-card preview-card"
    >
      <div className="sim-legend" aria-hidden="true">
        {(Object.keys(RESULT) as SimResult[]).map((k) => (
          <span key={k} className={cx("sim-legend-item", RESULT[k].cls)}>
            <span className="sim-dot">{RESULT[k].glyph}</span>
            {RESULT[k].label}
          </span>
        ))}
      </div>
      {body}
    </Card>
  );
}

const SHORT_CHANNEL: Record<string, string> = { chat: "Delego", a2a: "A2A", mcp: "MCP", openai: "OpenAI", web: "Web", api: "API" };
