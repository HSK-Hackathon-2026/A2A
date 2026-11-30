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
  unitLabel: "1,000자",
  pricePerUnit: "0.01",
  min: "0.005",
  max: "0.50",
  tierField: "quality",
  tierDefault: "standard",
  tiers: [
    { key: "standard", label: "표준", price: "0.02" },
    { key: "pro", label: "고급", price: "0.05" },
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
    if (p === null) errors.push("호출당 가격을 숫자로 입력하세요");
    else if (p < MIN_CHARGE_MICRO) errors.push("가격은 $0.001 이상이어야 합니다");
    if (errors.length || p === null) return { rows: [], summary: "", errors, payload: null };
    return {
      rows: [row("1회 호출", p)],
      summary: `$${fromMicro(p)}/회`,
      errors,
      payload: { model: "per_call", price: fromMicro(p) },
    };
  }

  if (d.model === "per_unit") {
    const ppu = toMicro(d.pricePerUnit);
    const size = Number(d.unitSize);
    if (!d.field.trim()) errors.push("과금 기준 입력 필드를 지정하세요");
    if (ppu === null || ppu <= 0) errors.push("단위당 가격은 0보다 커야 합니다");
    if (!Number.isInteger(size) || size <= 0) errors.push("단위 크기는 1 이상의 정수여야 합니다");
    const min = d.min.trim() ? toMicro(d.min) : ppu;
    if (d.min.trim() && min === null) errors.push("최소 금액이 올바르지 않습니다");
    const max = d.max.trim() ? toMicro(d.max) : null;
    if (d.max.trim() && max === null) errors.push("최대 금액이 올바르지 않습니다");
    if (min !== null && max !== null && max < min) errors.push("최대 금액은 최소 금액 이상이어야 합니다");
    if (errors.length || ppu === null || min === null) return { rows: [], summary: "", errors, payload: null };
    const unitLabel = d.unitLabel.trim() || `${size} units`;
    const r = row(`${unitLabel}당`, ppu, `최소 $${fromMicro(min)}`);
    if (max !== null) r.note += `, 최대 $${fromMicro(max)}`;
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
  if (!d.tierField.trim()) errors.push("등급을 고르는 입력 필드를 지정하세요");
  if (tiers.length === 0) errors.push("등급을 하나 이상 추가하세요");
  const seen = new Set<string>();
  const parsed: { key: string; label: string; micro: number }[] = [];
  tiers.forEach((t, i) => {
    const key = t.key.trim();
    const micro = toMicro(t.price);
    if (!key) errors.push(`${i + 1}번째 등급의 키를 입력하세요`);
    else if (seen.has(key)) errors.push(`등급 키 '${key}' 가 중복됩니다`);
    seen.add(key);
    if (micro === null) errors.push(`등급 '${key || i + 1}' 의 가격이 올바르지 않습니다`);
    else if (micro < MIN_CHARGE_MICRO) errors.push(`등급 '${key || i + 1}' 의 가격은 $0.001 이상이어야 합니다`);
    if (key && micro !== null) parsed.push({ key, label: t.label.trim() || key, micro });
  });
  if (errors.length) return { rows: [], summary: "", errors, payload: null };
  const def = parsed.some((t) => t.key === d.tierDefault) ? d.tierDefault : parsed[0].key;
  const prices = parsed.map((t) => t.micro).sort((a, b) => a - b);
  return {
    rows: parsed.map((t) => row(t.label, t.micro, t.key)),
    summary: `$${fromMicro(prices[0])}~$${fromMicro(prices[prices.length - 1])}/회`,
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
