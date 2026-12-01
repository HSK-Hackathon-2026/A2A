// Client-side mirror of agent_market/pricing.py used by the price-list builder preview.
// Amounts are handled as integer micro-USD (6 decimals) to avoid float drift.
import type { PriceRow, PricingModel } from "../types";

export const PLATFORM_FEE_RATE = 0.1;
const FEE_BASIS_POINTS = 1000; // 0.10 = 1000 / 10000
const MIN_CHARGE_MICRO = 1000; // $0.001

export interface TierDraft {
  key: string;
  label: string;
  price: string;
}

export interface PricingDraft {
  model: PricingModel;
  price: string;
  field: string;
  unitSize: string;
  unitLabel: string;
  pricePerUnit: string;
  min: string;
  max: string;
  tierField: string;
  tierDefault: string;
  tiers: TierDraft[];
}

export const DEFAULT_PRICING_DRAFT: PricingDraft = {
  model: "per_call",
  price: "0.01",
  field: "text",
  unitSize: "1000",
  unitLabel: "1,000 chars",
  pricePerUnit: "0.01",
  min: "0.005",
  max: "0.50",
  tierField: "quality",
  tierDefault: "standard",
  tiers: [
    { key: "standard", label: "Standard", price: "0.02" },
    { key: "pro", label: "Pro", price: "0.05" },
  ],
};

/** Parses a decimal string into micro-units (ROUND_HALF_UP at 6 places), or null if invalid. */
export function toMicro(value: string): number | null {
  const s = value.trim();
  if (!/^\d+(\.\d*)?$|^\.\d+$/.test(s)) return null;
  const [w, f = ""] = s.split(".");
  const frac7 = (f + "0000000").slice(0, 7);
  let micro = Number(w || "0") * 1_000_000 + Number(frac7.slice(0, 6));
  if (Number(frac7[6]) >= 5) micro += 1;
  return Number.isSafeInteger(micro) ? micro : null;
}

/** Same output as hspkit.canonical.fmt_amount for micro-units. */
export function fromMicro(micro: number): string {
  const whole = Math.floor(micro / 1_000_000);
  let frac = String(micro % 1_000_000).padStart(6, "0").replace(/0+$/, "");
  if (frac.length < 2) frac = frac.padEnd(2, "0");
  return `${whole}.${frac}`;
}

function feeMicro(baseMicro: number): number {
  return Math.ceil((baseMicro * FEE_BASIS_POINTS) / 10_000);
}

function row(label: string, baseMicro: number, note = ""): PriceRow {
  const fee = feeMicro(baseMicro);
  return { label, price: fromMicro(baseMicro), fee: fromMicro(fee), total: fromMicro(baseMicro + fee), note };
}

export interface PricingPreview {
  rows: PriceRow[];
  summary: string;
  errors: string[];
  /** Payload for POST /api/v1/agents `pricing` */
  payload: Record<string, unknown> | null;
}

export function previewPricing(d: PricingDraft): PricingPreview {
  const errors: string[] = [];
  if (d.model === "per_call") {
    const p = toMicro(d.price);
    if (p === null) errors.push("Enter the price per call as a number");
    else if (p < MIN_CHARGE_MICRO) errors.push("The price must be at least $0.001");
    if (errors.length || p === null) return { rows: [], summary: "", errors, payload: null };
    return {
      rows: [row("Per call", p)],
      summary: `$${fromMicro(p)}/call`,
      errors,
      payload: { model: "per_call", price: fromMicro(p) },
    };
  }

  if (d.model === "per_unit") {
    const ppu = toMicro(d.pricePerUnit);
    const size = Number(d.unitSize);
    if (!d.field.trim()) errors.push("Set the metered input field");
    if (ppu === null || ppu <= 0) errors.push("The price per unit must be greater than 0");
    if (!Number.isInteger(size) || size <= 0) errors.push("The unit size must be a whole number of 1 or more");
    const min = d.min.trim() ? toMicro(d.min) : ppu;
    if (d.min.trim() && min === null) errors.push("The minimum charge is not a valid amount");
    const max = d.max.trim() ? toMicro(d.max) : null;
    if (d.max.trim() && max === null) errors.push("The maximum charge is not a valid amount");
    if (min !== null && max !== null && max < min) errors.push("The maximum charge must be at least the minimum charge");
    if (errors.length || ppu === null || min === null) return { rows: [], summary: "", errors, payload: null };
    const unitLabel = d.unitLabel.trim() || `${size} units`;
    const r = row(`per ${unitLabel}`, ppu, `min $${fromMicro(min)}`);
    if (max !== null) r.note += `, max $${fromMicro(max)}`;
    const payload: Record<string, unknown> = {
      model: "per_unit",
      field: d.field.trim(),
      unit_size: size,
      unit_label: unitLabel,
      price_per_unit: fromMicro(ppu),
      min: fromMicro(min),
    };
    if (max !== null) payload.max = fromMicro(max);
    return { rows: [r], summary: `$${fromMicro(ppu)}/${unitLabel}`, errors, payload };
  }

  // tiered
  const tiers = d.tiers.filter((t) => t.key.trim() || t.price.trim() || t.label.trim());
  if (!d.tierField.trim()) errors.push("Set the input field that picks the tier");
  if (tiers.length === 0) errors.push("Add at least one tier");
  const seen = new Set<string>();
  const parsed: { key: string; label: string; micro: number }[] = [];
  tiers.forEach((t, i) => {
    const key = t.key.trim();
    const micro = toMicro(t.price);
    if (!key) errors.push(`Enter a key for tier ${i + 1}`);
    else if (seen.has(key)) errors.push(`Tier key '${key}' is used more than once`);
    seen.add(key);
    if (micro === null) errors.push(`The price of tier '${key || i + 1}' is not a valid amount`);
    else if (micro < MIN_CHARGE_MICRO) errors.push(`The price of tier '${key || i + 1}' must be at least $0.001`);
    if (key && micro !== null) parsed.push({ key, label: t.label.trim() || key, micro });
  });
  if (errors.length) return { rows: [], summary: "", errors, payload: null };
  const def = parsed.some((t) => t.key === d.tierDefault) ? d.tierDefault : parsed[0].key;
  const prices = parsed.map((t) => t.micro).sort((a, b) => a - b);
  return {
    rows: parsed.map((t) => row(t.label, t.micro, t.key)),
    summary: `$${fromMicro(prices[0])}~$${fromMicro(prices[prices.length - 1])}/call`,
    errors,
    payload: {
      model: "tiered",
      field: d.tierField.trim(),
      default: def,
      tiers: Object.fromEntries(parsed.map((t) => [t.key, { price: fromMicro(t.micro), label: t.label }])),
    },
  };
}

/** Highest total in a price list — a sensible default per-call cap for MCP installs. */
export function maxTotal(rows: PriceRow[]): string | null {
  let best: number | null = null;
  for (const r of rows) {
    const m = toMicro(r.total);
    if (m !== null && (best === null || m > best)) best = m;
  }
  return best === null ? null : fromMicro(best);
}
