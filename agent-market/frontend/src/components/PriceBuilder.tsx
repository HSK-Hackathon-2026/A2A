// Price list builder: per_call | per_unit | tiered with live preview (incl. 10% platform fee).
import type { PricingDraft, PricingPreview, TierDraft } from "../lib/pricing";
import type { PricingModel } from "../types";
import { PriceTable } from "./PriceTable";
import { Button, Field, Segmented } from "./ui";

const MODELS: { id: PricingModel; label: string }[] = [
  { id: "per_call", label: "Flat per call" },
  { id: "per_unit", label: "Per unit (length)" },
  { id: "tiered", label: "Tiered" },
];

function MoneyInput({ id, value, onChange, placeholder }: { id: string; value: string; onChange: (v: string) => void; placeholder?: string }) {
  return (
    <div className="input-affix">
      <span aria-hidden="true">$</span>
      <input id={id} inputMode="decimal" value={value} onChange={(e) => onChange(e.target.value)} placeholder={placeholder} />
    </div>
  );
}

export function PriceBuilder({
  draft,
  onChange,
  preview,
}: {
  draft: PricingDraft;
  onChange: (d: PricingDraft) => void;
  preview: PricingPreview;
}) {
  const set = <K extends keyof PricingDraft>(k: K, v: PricingDraft[K]) => onChange({ ...draft, [k]: v });
  const setTier = (i: number, patch: Partial<TierDraft>) =>
    onChange({ ...draft, tiers: draft.tiers.map((t, j) => (j === i ? { ...t, ...patch } : t)) });
  const removeTier = (i: number) => onChange({ ...draft, tiers: draft.tiers.filter((_, j) => j !== i) });
  const addTier = () =>
    onChange({ ...draft, tiers: [...draft.tiers, { key: `tier${draft.tiers.length + 1}`, label: "", price: "0.01" }] });

  return (
    <div className="price-builder">
      <Segmented label="Pricing model" options={MODELS} value={draft.model} onChange={(m) => set("model", m)} />

      {draft.model === "per_call" && (
        <div className="form-grid">
          <Field label="Price per call (USD)" htmlFor="pb-price" hint="Minimum $0.001">
            <MoneyInput id="pb-price" value={draft.price} onChange={(v) => set("price", v)} placeholder="0.01" />
          </Field>
        </div>
      )}

      {draft.model === "per_unit" && (
        <div className="form-grid">
          <Field label="Metered input field" htmlFor="pb-field" hint="Charges by the length (characters) of this field's value">
            <input id="pb-field" value={draft.field} onChange={(e) => set("field", e.target.value)} placeholder="text" />
          </Field>
          <Field label="Unit size (characters)" htmlFor="pb-size">
            <input id="pb-size" inputMode="numeric" value={draft.unitSize} onChange={(e) => set("unitSize", e.target.value)} placeholder="1000" />
          </Field>
          <Field label="Unit name" htmlFor="pb-ulabel">
            <input id="pb-ulabel" value={draft.unitLabel} onChange={(e) => set("unitLabel", e.target.value)} placeholder="1,000 chars" />
          </Field>
          <Field label="Price per unit" htmlFor="pb-ppu">
            <MoneyInput id="pb-ppu" value={draft.pricePerUnit} onChange={(v) => set("pricePerUnit", v)} placeholder="0.01" />
          </Field>
          <Field label="Minimum charge" htmlFor="pb-min" hint="Defaults to the price per unit">
            <MoneyInput id="pb-min" value={draft.min} onChange={(v) => set("min", v)} placeholder="0.005" />
          </Field>
          <Field label="Maximum charge (optional)" htmlFor="pb-max">
            <MoneyInput id="pb-max" value={draft.max} onChange={(v) => set("max", v)} placeholder="0.50" />
          </Field>
        </div>
      )}

      {draft.model === "tiered" && (
        <div className="stack">
          <div className="form-grid">
            <Field label="Tier input field" htmlFor="pb-tfield" hint="The value of this call input field picks the tier">
              <input id="pb-tfield" value={draft.tierField} onChange={(e) => set("tierField", e.target.value)} placeholder="quality" />
            </Field>
            <Field label="Default tier" htmlFor="pb-tdefault">
              <select id="pb-tdefault" value={draft.tierDefault} onChange={(e) => set("tierDefault", e.target.value)}>
                {draft.tiers.map((t, i) => (
                  <option key={i} value={t.key}>
                    {t.key || `(tier ${i + 1})`}
                  </option>
                ))}
              </select>
            </Field>
          </div>
          <div className="tier-table" role="table" aria-label="Tiers">
            <div className="tier-row tier-head" role="row">
              <span role="columnheader">Key</span>
              <span role="columnheader">Display name</span>
              <span role="columnheader">Price</span>
              <span role="columnheader">
                <span className="sr-only">Remove</span>
              </span>
            </div>
            {draft.tiers.map((t, i) => (
              <div className="tier-row" role="row" key={i}>
                <input aria-label={`Tier ${i + 1} key`} value={t.key} onChange={(e) => setTier(i, { key: e.target.value })} placeholder="standard" />
                <input aria-label={`Tier ${i + 1} name`} value={t.label} onChange={(e) => setTier(i, { label: e.target.value })} placeholder="Standard 512px" />
                <MoneyInput id={`pb-tier-${i}`} value={t.price} onChange={(v) => setTier(i, { price: v })} />
                <button type="button" className="icon-btn" aria-label={`Remove tier ${i + 1}`} onClick={() => removeTier(i)} disabled={draft.tiers.length <= 1}>
                  ×
                </button>
              </div>
            ))}
          </div>
          <div>
            <Button size="sm" variant="secondary" icon="＋" onClick={addTier}>
              Add tier
            </Button>
          </div>
        </div>
      )}

      <div className="price-preview" aria-live="polite">
        <div className="price-preview-head">
          <span>Price list preview</span>
          {preview.summary && <span className="price-summary">{preview.summary}</span>}
        </div>
        {preview.errors.length > 0 ? (
          <ul className="error-list">
            {preview.errors.map((e) => (
              <li key={e}>{e}</li>
            ))}
          </ul>
        ) : (
          <PriceTable rows={preview.rows} caption="Price list preview" />
        )}
        <p className="muted small">
          Total = price + 10% platform fee (rounded up to 6 decimals). Users pay the total over HSP, and the price is settled to the provider.
        </p>
      </div>
    </div>
  );
}
