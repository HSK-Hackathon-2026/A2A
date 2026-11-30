// 가격표 빌더: per_call | per_unit | tiered with live preview (incl. 10% platform fee).
import type { PricingDraft, PricingPreview, TierDraft } from "../lib/pricing";
import type { PricingModel } from "../types";
import { PriceTable } from "./PriceTable";
import { Button, Field, Segmented } from "./ui";

const MODELS: { id: PricingModel; label: string }[] = [
  { id: "per_call", label: "호출당 정액" },
  { id: "per_unit", label: "단위당 (길이)" },
  { id: "tiered", label: "등급별" },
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
      <Segmented label="과금 모델" options={MODELS} value={draft.model} onChange={(m) => set("model", m)} />

      {draft.model === "per_call" && (
        <div className="form-grid">
          <Field label="호출 1회 가격 (USD)" htmlFor="pb-price" hint="최소 $0.001">
            <MoneyInput id="pb-price" value={draft.price} onChange={(v) => set("price", v)} placeholder="0.01" />
          </Field>
        </div>
      )}

      {draft.model === "per_unit" && (
        <div className="form-grid">
          <Field label="과금 기준 입력 필드" htmlFor="pb-field" hint="이 필드 값의 길이(문자 수)로 과금합니다">
            <input id="pb-field" value={draft.field} onChange={(e) => set("field", e.target.value)} placeholder="text" />
          </Field>
          <Field label="단위 크기 (문자)" htmlFor="pb-size">
            <input id="pb-size" inputMode="numeric" value={draft.unitSize} onChange={(e) => set("unitSize", e.target.value)} placeholder="1000" />
          </Field>
          <Field label="단위 이름" htmlFor="pb-ulabel">
            <input id="pb-ulabel" value={draft.unitLabel} onChange={(e) => set("unitLabel", e.target.value)} placeholder="1,000자" />
          </Field>
          <Field label="단위당 가격" htmlFor="pb-ppu">
            <MoneyInput id="pb-ppu" value={draft.pricePerUnit} onChange={(v) => set("pricePerUnit", v)} placeholder="0.01" />
          </Field>
          <Field label="최소 금액" htmlFor="pb-min" hint="비우면 단위당 가격">
            <MoneyInput id="pb-min" value={draft.min} onChange={(v) => set("min", v)} placeholder="0.005" />
          </Field>
          <Field label="최대 금액 (선택)" htmlFor="pb-max">
            <MoneyInput id="pb-max" value={draft.max} onChange={(v) => set("max", v)} placeholder="0.50" />
          </Field>
        </div>
      )}

      {draft.model === "tiered" && (
        <div className="stack">
          <div className="form-grid">
            <Field label="등급 선택 입력 필드" htmlFor="pb-tfield" hint="호출 입력의 이 필드 값으로 등급을 고릅니다">
              <input id="pb-tfield" value={draft.tierField} onChange={(e) => set("tierField", e.target.value)} placeholder="quality" />
            </Field>
            <Field label="기본 등급" htmlFor="pb-tdefault">
              <select id="pb-tdefault" value={draft.tierDefault} onChange={(e) => set("tierDefault", e.target.value)}>
                {draft.tiers.map((t, i) => (
                  <option key={i} value={t.key}>
                    {t.key || `(${i + 1}번째)`}
                  </option>
                ))}
              </select>
            </Field>
          </div>
          <div className="tier-table" role="table" aria-label="등급 목록">
            <div className="tier-row tier-head" role="row">
              <span role="columnheader">키</span>
              <span role="columnheader">표시 이름</span>
              <span role="columnheader">가격</span>
              <span role="columnheader">
                <span className="sr-only">삭제</span>
              </span>
            </div>
            {draft.tiers.map((t, i) => (
              <div className="tier-row" role="row" key={i}>
                <input aria-label={`${i + 1}번째 등급 키`} value={t.key} onChange={(e) => setTier(i, { key: e.target.value })} placeholder="standard" />
                <input aria-label={`${i + 1}번째 등급 이름`} value={t.label} onChange={(e) => setTier(i, { label: e.target.value })} placeholder="표준 512px" />
                <MoneyInput id={`pb-tier-${i}`} value={t.price} onChange={(v) => setTier(i, { price: v })} />
                <button type="button" className="icon-btn" aria-label={`${i + 1}번째 등급 삭제`} onClick={() => removeTier(i)} disabled={draft.tiers.length <= 1}>
                  ×
                </button>
              </div>
            ))}
          </div>
          <div>
            <Button size="sm" variant="secondary" icon="＋" onClick={addTier}>
              등급 추가
            </Button>
          </div>
        </div>
      )}

      <div className="price-preview" aria-live="polite">
        <div className="price-preview-head">
          <span>가격표 미리보기</span>
          {preview.summary && <span className="price-summary">{preview.summary}</span>}
        </div>
        {preview.errors.length > 0 ? (
          <ul className="error-list">
            {preview.errors.map((e) => (
              <li key={e}>{e}</li>
            ))}
          </ul>
        ) : (
          <PriceTable rows={preview.rows} caption="가격표 미리보기" />
        )}
        <p className="muted small">
          합계 = 단가 + 플랫폼 수수료 10%(소수점 6자리 올림). 사용자는 합계를 HSP 로 결제하고, 공급자에게는 단가가 정산됩니다.
        </p>
      </div>
    </div>
  );
}
