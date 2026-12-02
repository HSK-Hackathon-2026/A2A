// Spend policy editor (human-only): diff-based PUT /api/v1/me/policy, chips for merchants/tokens, the seller rules
// (tier, rating, new-seller limit, on-chain reviews), optional monthly limit and approval threshold, and a reset to the
// demo default policy.
import { useEffect, useId, useMemo, useRef, useState, type FormEvent, type ReactNode } from "react";
import { api, errorMessage } from "../../api";
import { formatDuration, formatUsd } from "../../lib/format";
import { useToast } from "../../lib/toast";
import type { GuardMerchant, PolicyUpdate, SellerTier, SpendPolicy, Wallet } from "../../types";
import { Alert, Button, Modal, Toggle, cx } from "../ui";
import { ChipInput } from "./ChipInput";
import { policyValue } from "./decision";
import { AgentReadOnlyNote } from "./GuardParts";
import { KNOWN_TOKENS, SELLER_TIERS, SELLER_TIER_LABEL } from "./labels";

type MoneyKey = "max_per_tx_usd" | "daily_limit_usd" | "monthly_limit_usd" | "require_approval_over_usd" | "new_seller_max_usd" | "max_quote_fee_usd";
type IntKey = "max_cart_ttl_sec" | "min_remaining_sec" | "velocity_max_tx" | "velocity_window_sec" | "min_seller_reviews" | "min_onchain_reviews";
type ListKey = "allowed_merchants" | "allowed_tokens";
type BoolKey = "enabled" | "block_duplicate_cart" | "require_merchant_signature";
/** seller rules kept as text: "" = not set (null on the server) */
type TextKey = "min_seller_tier" | "min_seller_score";
type Draft = Record<MoneyKey | IntKey | TextKey, string> & Record<ListKey, string[]> & Record<BoolKey, boolean>;
type DraftKey = keyof Draft;

const MONEY_KEYS: MoneyKey[] = ["max_per_tx_usd", "daily_limit_usd", "monthly_limit_usd", "require_approval_over_usd", "new_seller_max_usd", "max_quote_fee_usd"];
const NULLABLE_MONEY = new Set<MoneyKey>(["monthly_limit_usd", "require_approval_over_usd", "new_seller_max_usd"]);
const INT_KEYS: IntKey[] = ["max_cart_ttl_sec", "min_remaining_sec", "velocity_max_tx", "velocity_window_sec", "min_seller_reviews", "min_onchain_reviews"];
const INT_MIN: Record<IntKey, number> = {
  max_cart_ttl_sec: 1,
  min_remaining_sec: 0,
  velocity_max_tx: 1,
  velocity_window_sec: 1,
  min_seller_reviews: 0,
  min_onchain_reviews: 0,
};
/** server defaults of the seller fields (an older policy may not carry them) */
const INT_DEFAULT: Partial<Record<IntKey, number>> = { min_seller_reviews: 3, min_onchain_reviews: 0 };
const SCORE_RE = /^\d(\.\d{1,2})?$/;
const LIST_KEYS: ListKey[] = ["allowed_merchants", "allowed_tokens"];
const BOOL_KEYS: BoolKey[] = ["enabled", "block_duplicate_cart", "require_merchant_signature"];
const MONEY_RE = /^\d+(\.\d{1,6})?$/;

function intText(v: unknown): string {
  return typeof v === "number" && Number.isFinite(v) ? String(v) : "";
}

function toDraft(p: SpendPolicy): Draft {
  return {
    enabled: p.enabled !== false,
    block_duplicate_cart: !!p.block_duplicate_cart,
    require_merchant_signature: !!p.require_merchant_signature,
    max_per_tx_usd: p.max_per_tx_usd ?? "",
    daily_limit_usd: p.daily_limit_usd ?? "",
    monthly_limit_usd: p.monthly_limit_usd ?? "",
    require_approval_over_usd: p.require_approval_over_usd ?? "",
    max_quote_fee_usd: p.max_quote_fee_usd ?? "0.50",
    max_cart_ttl_sec: intText(p.max_cart_ttl_sec),
    min_remaining_sec: intText(p.min_remaining_sec),
    velocity_max_tx: intText(p.velocity_max_tx),
    velocity_window_sec: intText(p.velocity_window_sec),
    new_seller_max_usd: p.new_seller_max_usd ?? "",
    min_seller_reviews: intText(p.min_seller_reviews ?? INT_DEFAULT.min_seller_reviews),
    min_onchain_reviews: intText(p.min_onchain_reviews ?? INT_DEFAULT.min_onchain_reviews),
    min_seller_tier: p.min_seller_tier ?? "",
    min_seller_score: p.min_seller_score ?? "",
    allowed_merchants: [...(p.allowed_merchants ?? [])],
    allowed_tokens: [...(p.allowed_tokens ?? [])],
  };
}

const sameList = (a: string[], b: string[]) => a.length === b.length && [...a].sort().join("\n") === [...b].sort().join("\n");

interface Diff {
  patch: PolicyUpdate;
  errors: Partial<Record<DraftKey, string>>;
  changed: Set<DraftKey>;
}

/** Validates the draft and computes the partial PUT body (changed fields only; null clears an optional limit). */
function diffPolicy(base: SpendPolicy, d: Draft): Diff {
  const patch: Record<string, unknown> = {};
  const errors: Partial<Record<DraftKey, string>> = {};
  const changed = new Set<DraftKey>();
  const raw = base as unknown as Record<string, unknown>;

  for (const k of BOOL_KEYS) {
    const cur = k === "enabled" ? base.enabled !== false : !!base[k];
    if (d[k] !== cur) {
      patch[k] = d[k];
      changed.add(k);
    }
  }
  for (const k of MONEY_KEYS) {
    const v = d[k].trim();
    const cur = raw[k] as string | null | undefined;
    if (!v) {
      if (!NULLABLE_MONEY.has(k)) errors[k] = "Required";
      else if (cur !== null && cur !== undefined && cur !== "") {
        patch[k] = null;
        changed.add(k);
      }
      continue;
    }
    if (!MONEY_RE.test(v)) {
      errors[k] = "Enter an amount of 0 or more (up to 6 decimal places, e.g. 1.50)";
      continue;
    }
    if (cur === null || cur === undefined || cur === "" || Number(v) !== Number(cur)) {
      patch[k] = v;
      changed.add(k);
    }
  }
  for (const k of INT_KEYS) {
    const v = d[k].trim();
    if (!/^\d+$/.test(v) || Number(v) < INT_MIN[k]) {
      errors[k] = `Enter a whole number of ${INT_MIN[k]} or more`;
      continue;
    }
    if (Number(v) !== (raw[k] ?? INT_DEFAULT[k])) {
      patch[k] = Number(v);
      changed.add(k);
    }
  }
  {
    const tier = d.min_seller_tier;
    if (tier !== ((raw.min_seller_tier as string | null | undefined) ?? "")) {
      patch.min_seller_tier = tier || null;
      changed.add("min_seller_tier");
    }
    const score = d.min_seller_score.trim();
    const cur = (raw.min_seller_score as string | null | undefined) ?? "";
    if (score && (!SCORE_RE.test(score) || !(Number(score) > 0 && Number(score) <= 5))) errors.min_seller_score = "Enter a score above 0 and at most 5";
    else if (score ? !cur || Number(score) !== Number(cur) : cur !== "") {
      patch.min_seller_score = score || null;
      changed.add("min_seller_score");
    }
  }
  for (const k of LIST_KEYS) {
    if (!sameList(d[k], (raw[k] as string[] | undefined) ?? [])) {
      patch[k] = d[k];
      changed.add(k);
    }
  }
  return { patch: patch as PolicyUpdate, errors, changed };
}

function PField({
  id,
  label,
  code,
  hint,
  error,
  changed,
  wide,
  asLabel = true,
  children,
}: {
  id: string;
  label: string;
  code?: string;
  hint?: ReactNode;
  error?: string;
  changed?: boolean;
  wide?: boolean;
  /** false for controls that carry their own accessible name (toggles) */
  asLabel?: boolean;
  children: ReactNode;
}) {
  const head = (
    <>
      {label}
      {code && <code className="g-code">{code}</code>}
      {changed && <span className="g-changed">Changed</span>}
    </>
  );
  return (
    <div className={cx("field g-pfield", wide && "is-wide", changed && "is-changed", error && "has-error")}>
      {asLabel ? (
        <label className="field-label" htmlFor={id}>
          {head}
        </label>
      ) : (
        <span className="field-label" id={`${id}-label`}>
          {head}
        </span>
      )}
      {children}
      {error ? (
        <p className="field-error" id={`${id}-msg`}>
          {error}
        </p>
      ) : hint ? (
        <p className="field-hint" id={`${id}-msg`}>
          {hint}
        </p>
      ) : null}
    </div>
  );
}

function defaultSummary(p: SpendPolicy | null | undefined): string {
  if (!p) return "$1.00 per transaction · $10.00 a day · human approval over $0.08 · allowed merchants: AgentPort";
  const parts = [`${formatUsd(p.max_per_tx_usd)} per transaction`, `${formatUsd(p.daily_limit_usd)} a day`];
  parts.push(p.require_approval_over_usd ? `human approval over ${formatUsd(p.require_approval_over_usd)}` : "no human approval");
  if (p.allowed_merchants?.length) parts.push(`allowed merchants: ${p.allowed_merchants.join(", ")}`);
  return parts.join(" · ");
}

export function PolicyEditor({
  wallet,
  merchants = [],
  defaultPolicy,
  onSaved,
  showNote = true,
}: {
  wallet: Wallet;
  merchants?: { name: string }[];
  defaultPolicy?: SpendPolicy | null;
  onSaved: (w: Wallet) => void;
  showNote?: boolean;
}) {
  const toast = useToast();
  const uid = useId();
  const fid = (k: string) => `${uid}-${k}`;
  const serverPolicy = wallet.policy;
  const [base, setBase] = useState<SpendPolicy>(serverPolicy);
  const [draft, setDraft] = useState<Draft>(() => toDraft(serverPolicy));
  const [saving, setSaving] = useState(false);
  const [serverError, setServerError] = useState<string | null>(null);
  const [confirmReset, setConfirmReset] = useState(false);
  const [resetting, setResetting] = useState(false);

  const { patch, errors, changed } = useMemo(() => diffPolicy(base, draft), [base, draft]);
  const dirty = changed.size > 0;
  const errorCount = Object.keys(errors).length;

  // Adopt policy changes made elsewhere (guard page, other tab) while the form is clean.
  const serverKey = JSON.stringify(serverPolicy);
  const external = serverKey !== JSON.stringify(base);
  const dirtyRef = useRef(dirty);
  useEffect(() => {
    dirtyRef.current = dirty;
  });
  useEffect(() => {
    if (!dirtyRef.current) {
      setBase(serverPolicy);
      setDraft(toDraft(serverPolicy));
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [serverKey]);

  const set = <K extends DraftKey>(k: K, v: Draft[K]) => {
    setServerError(null);
    setDraft((d) => ({ ...d, [k]: v }));
  };

  const loadServer = () => {
    setBase(serverPolicy);
    setDraft(toDraft(serverPolicy));
    setServerError(null);
  };

  const adopt = (updated: Wallet | null | undefined, fallback: SpendPolicy) => {
    const p = updated?.policy ?? fallback;
    setBase(p);
    setDraft(toDraft(p));
    if (updated?.policy) onSaved(updated);
    else onSaved({ ...wallet, policy: p });
  };

  const onSubmit = async (e: FormEvent) => {
    e.preventDefault();
    if (!dirty || errorCount) return;
    setSaving(true);
    setServerError(null);
    try {
      const updated = await api.setPolicy(patch);
      adopt(updated, { ...base, ...(patch as Partial<SpendPolicy>) });
      toast.success(`Policy saved · ${changed.size} ${changed.size === 1 ? "change" : "changes"} — applies from the next signing request`);
    } catch (err) {
      const msg = errorMessage(err);
      setServerError(msg);
      toast.error(`Couldn't save the policy: ${msg}`);
    } finally {
      setSaving(false);
    }
  };

  const doReset = async () => {
    setResetting(true);
    setServerError(null);
    try {
      const updated = await api.resetPolicy();
      adopt(updated, defaultPolicy ?? base);
      setConfirmReset(false);
      toast.success("Reset to the demo default policy");
    } catch (err) {
      const msg = errorMessage(err);
      setServerError(msg);
      toast.error(`Couldn't restore the defaults: ${msg}`);
    } finally {
      setResetting(false);
    }
  };

  /** shows the demo default next to a field whose (edited) value differs from it */
  const defaultHint = (k: MoneyKey | IntKey): string => {
    if (!defaultPolicy) return "";
    const dv = (defaultPolicy as unknown as Record<string, unknown>)[k];
    const cur = draft[k].trim();
    const same = (dv === null || dv === undefined || dv === "") ? cur === "" : cur !== "" && Number(cur) === Number(dv);
    return same ? "" : ` · demo default ${policyValue(defaultPolicy, k)}`;
  };

  const moneyField = (k: MoneyKey, title: string, code: string, hint: string) => (
    <PField id={fid(k)} label={title} code={code} hint={`${hint}${defaultHint(k)}`} error={errors[k]} changed={changed.has(k)}>
      <div className="input-affix">
        <span aria-hidden="true">$</span>
        <input
          id={fid(k)}
          inputMode="decimal"
          value={draft[k]}
          placeholder={NULLABLE_MONEY.has(k) ? "Leave empty to turn off" : "0.00"}
          aria-describedby={`${fid(k)}-msg`}
          aria-invalid={errors[k] ? true : undefined}
          onChange={(e) => set(k, e.target.value)}
        />
      </div>
    </PField>
  );

  const intField = (k: IntKey, title: string, code: string, unit: string, hint: string) => {
    const n = Number(draft[k]);
    const human = unit === "sec" && Number.isFinite(n) && n >= 60 ? ` (= ${formatDuration(n)})` : "";
    return (
      <PField id={fid(k)} label={title} code={code} hint={`${hint}${human}${defaultHint(k)}`} error={errors[k]} changed={changed.has(k)}>
        <div className="g-unit">
          <input
            id={fid(k)}
            inputMode="numeric"
            value={draft[k]}
            aria-describedby={`${fid(k)}-msg`}
            aria-invalid={errors[k] ? true : undefined}
            onChange={(e) => set(k, e.target.value)}
          />
          <span aria-hidden="true">{unit}</span>
        </div>
      </PField>
    );
  };

  const toggleField = (k: BoolKey, title: string, code: string, onText: string, offText: string, hint: string) => (
    <PField id={fid(k)} label={title} code={code} hint={hint} changed={changed.has(k)} asLabel={false}>
      <div className="g-toggle-row">
        <Toggle checked={draft[k]} onChange={(v) => set(k, v)} label={title} />
        <span className={cx("g-toggle-text", !draft[k] && k === "enabled" && "danger-text")}>{draft[k] ? onText : offText}</span>
      </div>
    </PField>
  );

  const merchantNames = merchants.map((m) => m.name).filter(Boolean);
  const fixed: { field: keyof SpendPolicy; label: string }[] = [
    { field: "allowed_networks", label: "Allowed networks" },
    { field: "allowed_recipients", label: "Allowed recipient addresses" },
    { field: "blocked_recipients", label: "Blocked recipient addresses" },
    { field: "allowed_purposes", label: "Allowed purposes" },
    { field: "max_signature_validity_sec", label: "Signature validity" },
  ];

  return (
    <form className="g-policy" onSubmit={onSubmit} noValidate aria-label="Edit spend policy">
      {showNote && <AgentReadOnlyNote compact />}
      {external && dirty && (
        <Alert tone="warning" title="The policy was changed elsewhere">
          <p>Saving overwrites only the fields you changed.</p>
          <div>
            <Button size="sm" variant="secondary" onClick={loadServer}>
              Load server values
            </Button>
          </div>
        </Alert>
      )}

      <fieldset className="g-fieldset">
        <legend>General</legend>
        <div className="g-fields">
          {toggleField("enabled", "Policy enabled", "POLICY_DISABLED", "On — checks the rules below", "Off — refuses to sign any payment", "When off, the wallet refuses to sign any payment")}
        </div>
      </fieldset>

      <fieldset className="g-fieldset">
        <legend>Amount limits</legend>
        <div className="g-fields">
          {moneyField("max_per_tx_usd", "Per-transaction limit", "PER_TX_LIMIT", "Largest amount it can sign at once")}
          {moneyField("daily_limit_usd", "Daily limit (24 hours)", "DAILY_LIMIT", "Total of the last 24 hours plus this payment")}
          {moneyField("monthly_limit_usd", "Monthly limit (30 days)", "MONTHLY_LIMIT", "Leave empty for no limit")}
          {moneyField("require_approval_over_usd", "Approval threshold", "APPROVAL_THRESHOLD", "Above this amount, waits for human approval before signing · leave empty to turn off")}
          {moneyField("max_quote_fee_usd", "Quote fee cap", "TYPED_DATA_AMOUNT_OVER", "How much more than the agreed price HSP's quote may ask it to sign (conversion and network fee) · 0 refuses every HSP payment")}
        </div>
      </fieldset>

      <fieldset className="g-fieldset">
        <legend>Merchants & tokens</legend>
        <div className="g-fields">
          <PField
            id={fid("allowed_merchants")}
            wide
            label="Allowed merchants"
            code="RECIPIENT_NOT_ALLOWED"
            hint="Pays only to the pay_to address registered for these merchants in the guard directory · leave empty for no merchant restriction"
            changed={changed.has("allowed_merchants")}
          >
            <ChipInput
              id={fid("allowed_merchants")}
              label="Allowed merchants"
              describedBy={`${fid("allowed_merchants")}-msg`}
              values={draft.allowed_merchants}
              onChange={(v) => set("allowed_merchants", v)}
              suggestions={merchantNames}
              placeholder="Type a merchant name and press Enter"
            />
          </PField>
          <PField
            id={fid("allowed_tokens")}
            wide
            label="Allowed tokens"
            code="TOKEN_NOT_ALLOWED"
            hint="Signs only payments in these tokens"
            changed={changed.has("allowed_tokens")}
          >
            <ChipInput
              id={fid("allowed_tokens")}
              label="Allowed tokens"
              describedBy={`${fid("allowed_tokens")}-msg`}
              values={draft.allowed_tokens}
              onChange={(v) => set("allowed_tokens", v)}
              normalize={(v) => v.toUpperCase()}
              suggestions={KNOWN_TOKENS}
              placeholder="USDC"
            />
          </PField>
        </div>
      </fieldset>

      <fieldset className="g-fieldset">
        <legend>Sellers</legend>
        <div className="g-fields">
          <PField
            id={fid("min_seller_tier")}
            label="Minimum seller tier"
            code="SELLER_TIER"
            hint="Pays only sellers at or above this credit tier (a restricted seller never) · sellers run by the market pass"
            changed={changed.has("min_seller_tier")}
          >
            <select
              id={fid("min_seller_tier")}
              value={draft.min_seller_tier}
              aria-describedby={`${fid("min_seller_tier")}-msg`}
              onChange={(e) => set("min_seller_tier", e.target.value as SellerTier | "")}
            >
              <option value="">Any tier</option>
              {SELLER_TIERS.filter((t) => t !== "RESTRICTED").map((t) => (
                <option key={t} value={t}>
                  {SELLER_TIER_LABEL[t]} or better
                </option>
              ))}
            </select>
          </PField>
          <PField
            id={fid("min_seller_score")}
            label="Minimum seller rating"
            code="SELLER_SCORE"
            hint="Average score out of 5, once the seller has the number of reviews below · leave empty to turn off"
            error={errors.min_seller_score}
            changed={changed.has("min_seller_score")}
          >
            <div className="input-affix">
              <span aria-hidden="true">★</span>
              <input
                id={fid("min_seller_score")}
                inputMode="decimal"
                value={draft.min_seller_score}
                placeholder="Leave empty to turn off"
                aria-describedby={`${fid("min_seller_score")}-msg`}
                aria-invalid={errors.min_seller_score ? true : undefined}
                onChange={(e) => set("min_seller_score", e.target.value)}
              />
            </div>
          </PField>
          {intField("min_seller_reviews", "Reviews before the rating counts", "SELLER_SCORE", "reviews", "Sellers with fewer reviews are judged by tier only")}
          {moneyField("new_seller_max_usd", "New-seller limit", "SELLER_NEW_CAP", "Largest purchase from a seller nobody has reviewed yet · leave empty to turn off")}
          {intField(
            "min_onchain_reviews",
            "Minimum on-chain reviews",
            "SELLER_ONCHAIN",
            "reviews",
            "Above 0, the guard also reads the seller's review record on chain; sellers with fewer count as new",
          )}
        </div>
      </fieldset>

      <fieldset className="g-fieldset">
        <legend>HSP order expiry & checks</legend>
        <div className="g-fields">
          {intField("max_cart_ttl_sec", "Maximum order validity", "CART_TTL_TOO_LONG", "sec", "Blocks HSP orders valid for longer than this from issue to expiry")}
          {intField("min_remaining_sec", "Minimum remaining validity", "CART_EXPIRING", "sec", "Blocks orders with less time than this left before expiry")}
          {toggleField(
            "require_merchant_signature",
            "Require a known merchant",
            "MERCHANT_SIGNATURE",
            "The HSP order checks must pass and the merchant must be in the guard directory",
            "Unknown merchants allowed (logged as info)",
            "The guard reads each order at HSP and checks its merchant, recipient, amount and token",
          )}
        </div>
      </fieldset>

      <fieldset className="g-fieldset">
        <legend>Frequency & duplicates</legend>
        <div className="g-fields">
          {intField("velocity_max_tx", "Max payments per window", "VELOCITY", "tx", "Most payments allowed within the window below")}
          {intField("velocity_window_sec", "Rate window", "VELOCITY", "sec", "Counts the payments made in this recent period")}
          {toggleField("block_duplicate_cart", "Block duplicate orders", "DUPLICATE_CART", "Blocked", "Allowed", "Stops an HSP order that was already signed from being signed again")}
        </div>
      </fieldset>

      <fieldset className="g-fieldset is-readonly">
        <legend>Fixed settings (read-only)</legend>
        <dl className="g-fixed">
          {fixed.map(({ field, label }) => (
            <div key={field}>
              <dt>{label}</dt>
              <dd>{policyValue(base, field)}</dd>
            </div>
          ))}
        </dl>
      </fieldset>

      {dirty && (
        <details className="g-patch">
          <summary>Request preview — PUT /api/v1/me/policy</summary>
          <pre className="json-block">{JSON.stringify(patch, null, 2)}</pre>
        </details>
      )}
      {serverError && (
        <Alert tone="danger" title="The guard rejected the policy">
          <p>{serverError}</p>
        </Alert>
      )}

      <div className="g-savebar">
        <span className={cx("g-savebar-status", errorCount ? "is-error" : dirty ? "is-dirty" : "")} role="status" aria-live="polite">
          {errorCount
            ? `${errorCount} ${errorCount === 1 ? "input error" : "input errors"}`
            : dirty
              ? `${changed.size} unsaved ${changed.size === 1 ? "change" : "changes"}`
              : "Matches the saved policy"}
        </span>
        <span className="g-spacer" />
        <Button variant="ghost" disabled={!dirty || saving} onClick={loadServer}>
          Discard changes
        </Button>
        <Button type="submit" loading={saving} disabled={!dirty || errorCount > 0}>
          Save policy
        </Button>
      </div>

      <div className="g-reset">
        {confirmReset ? (
          <div className="g-confirm" role="group" aria-label="Confirm reset to demo defaults">
            <p>
              Reset the whole policy to the demo defaults? <span className="muted">({defaultSummary(defaultPolicy)})</span>
            </p>
            <div className="g-confirm-actions">
              <Button size="sm" variant="danger" loading={resetting} onClick={() => void doReset()}>
                Reset to defaults
              </Button>
              <Button size="sm" variant="ghost" disabled={resetting} onClick={() => setConfirmReset(false)}>
                Cancel
              </Button>
            </div>
          </div>
        ) : (
          <Button size="sm" variant="secondary" icon="↺" onClick={() => setConfirmReset(true)}>
            Reset to demo defaults
          </Button>
        )}
      </div>
    </form>
  );
}

/** PolicyEditor in a wide modal (opened from the chat guard panel). */
export function PolicyModal({
  open,
  onClose,
  wallet,
  merchants,
  defaultPolicy,
  onSaved,
}: {
  open: boolean;
  onClose: () => void;
  wallet: Wallet | null | undefined;
  merchants?: GuardMerchant[];
  defaultPolicy?: SpendPolicy | null;
  onSaved: (w: Wallet) => void;
}) {
  return (
    <Modal open={open} onClose={onClose} className="modal-wide" title="Edit spend policy">
      {wallet?.policy ? (
        <PolicyEditor wallet={wallet} merchants={merchants} defaultPolicy={defaultPolicy} onSaved={onSaved} />
      ) : (
        <p className="muted">Loading guard info…</p>
      )}
    </Modal>
  );
}
