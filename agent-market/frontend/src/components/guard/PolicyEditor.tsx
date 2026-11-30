// Spend policy editor (human-only): diff-based PUT /api/v1/me/policy, chips for merchants/tokens,
// optional monthly limit and approval threshold, and a reset to the demo default policy.
import { useEffect, useId, useMemo, useRef, useState, type FormEvent, type ReactNode } from "react";
import { api, errorMessage } from "../../api";
import { formatDuration, formatUsd } from "../../lib/format";
import { useToast } from "../../lib/toast";
import type { GuardMerchant, PolicyUpdate, SpendPolicy, Wallet } from "../../types";
import { Alert, Button, Modal, Toggle, cx } from "../ui";
import { ChipInput } from "./ChipInput";
import { policyValue } from "./decision";
import { AgentReadOnlyNote } from "./GuardParts";
import { KNOWN_TOKENS } from "./labels";

type MoneyKey = "max_per_tx_usd" | "daily_limit_usd" | "monthly_limit_usd" | "require_approval_over_usd";
type IntKey = "max_cart_ttl_sec" | "min_remaining_sec" | "velocity_max_tx" | "velocity_window_sec";
type ListKey = "allowed_merchants" | "allowed_tokens";
type BoolKey = "enabled" | "block_duplicate_cart" | "require_merchant_signature";
type Draft = Record<MoneyKey | IntKey, string> & Record<ListKey, string[]> & Record<BoolKey, boolean>;
type DraftKey = keyof Draft;

const MONEY_KEYS: MoneyKey[] = ["max_per_tx_usd", "daily_limit_usd", "monthly_limit_usd", "require_approval_over_usd"];
const NULLABLE_MONEY = new Set<MoneyKey>(["monthly_limit_usd", "require_approval_over_usd"]);
const INT_KEYS: IntKey[] = ["max_cart_ttl_sec", "min_remaining_sec", "velocity_max_tx", "velocity_window_sec"];
const INT_MIN: Record<IntKey, number> = { max_cart_ttl_sec: 1, min_remaining_sec: 0, velocity_max_tx: 1, velocity_window_sec: 1 };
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
    max_cart_ttl_sec: intText(p.max_cart_ttl_sec),
    min_remaining_sec: intText(p.min_remaining_sec),
    velocity_max_tx: intText(p.velocity_max_tx),
    velocity_window_sec: intText(p.velocity_window_sec),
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
      if (!NULLABLE_MONEY.has(k)) errors[k] = "필수 값입니다";
      else if (cur !== null && cur !== undefined && cur !== "") {
        patch[k] = null;
        changed.add(k);
      }
      continue;
    }
    if (!MONEY_RE.test(v)) {
      errors[k] = "0 이상의 금액을 숫자로 입력하세요 (소수점 6자리까지, 예: 1.50)";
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
      errors[k] = `${INT_MIN[k]} 이상의 정수를 입력하세요`;
      continue;
    }
    if (Number(v) !== raw[k]) {
      patch[k] = Number(v);
      changed.add(k);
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
      {changed && <span className="g-changed">변경됨</span>}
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
  if (!p) return "건당 $1.00 · 일일 $10.00 · $0.08 초과 사람 승인 · 허용 가맹점 Agent Market";
  const parts = [`건당 ${formatUsd(p.max_per_tx_usd)}`, `일일 ${formatUsd(p.daily_limit_usd)}`];
  parts.push(p.require_approval_over_usd ? `${formatUsd(p.require_approval_over_usd)} 초과 사람 승인` : "사람 승인 없음");
  if (p.allowed_merchants?.length) parts.push(`허용 가맹점 ${p.allowed_merchants.join(", ")}`);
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
      toast.success(`정책을 저장했습니다 · 변경 ${changed.size}개 — 다음 서명 요청부터 적용됩니다`);
    } catch (err) {
      const msg = errorMessage(err);
      setServerError(msg);
      toast.error(`정책 저장 실패: ${msg}`);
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
      toast.success("데모 기본 정책으로 되돌렸습니다");
    } catch (err) {
      const msg = errorMessage(err);
      setServerError(msg);
      toast.error(`기본값 복원 실패: ${msg}`);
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
    return same ? "" : ` · 데모 기본값 ${policyValue(defaultPolicy, k)}`;
  };

  const moneyField = (k: MoneyKey, title: string, code: string, hint: string) => (
    <PField id={fid(k)} label={title} code={code} hint={`${hint}${defaultHint(k)}`} error={errors[k]} changed={changed.has(k)}>
      <div className="input-affix">
        <span aria-hidden="true">$</span>
        <input
          id={fid(k)}
          inputMode="decimal"
          value={draft[k]}
          placeholder={NULLABLE_MONEY.has(k) ? "비워 두면 사용 안 함" : "0.00"}
          aria-describedby={`${fid(k)}-msg`}
          aria-invalid={errors[k] ? true : undefined}
          onChange={(e) => set(k, e.target.value)}
        />
      </div>
    </PField>
  );

  const intField = (k: IntKey, title: string, code: string, unit: string, hint: string) => {
    const n = Number(draft[k]);
    const human = unit === "초" && Number.isFinite(n) && n >= 60 ? ` (= ${formatDuration(n)})` : "";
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
    { field: "allowed_networks", label: "허용 네트워크" },
    { field: "allowed_recipients", label: "허용 수신 주소" },
    { field: "blocked_recipients", label: "차단 수신 주소" },
    { field: "allowed_purposes", label: "허용 용도" },
    { field: "max_signature_validity_sec", label: "서명 유효시간" },
  ];

  return (
    <form className="g-policy" onSubmit={onSubmit} noValidate aria-label="지출 정책 편집">
      {showNote && <AgentReadOnlyNote compact />}
      {external && dirty && (
        <Alert tone="warning" title="다른 곳에서 정책이 바뀌었습니다">
          <p>저장하면 내가 바꾼 항목만 덮어씁니다.</p>
          <div>
            <Button size="sm" variant="secondary" onClick={loadServer}>
              서버 값 불러오기
            </Button>
          </div>
        </Alert>
      )}

      <fieldset className="g-fieldset">
        <legend>기본</legend>
        <div className="g-fields">
          {toggleField("enabled", "정책 활성", "POLICY_DISABLED", "활성 — 아래 규칙으로 검사", "비활성 — 모든 결제 서명 거부", "끄면 지갑의 모든 결제 서명을 거부합니다")}
        </div>
      </fieldset>

      <fieldset className="g-fieldset">
        <legend>금액 한도</legend>
        <div className="g-fields">
          {moneyField("max_per_tx_usd", "건당 한도", "PER_TX_LIMIT", "한 번에 서명할 수 있는 최대 금액")}
          {moneyField("daily_limit_usd", "일일 한도 (24시간)", "DAILY_LIMIT", "최근 24시간 누적 + 이번 결제 기준")}
          {moneyField("monthly_limit_usd", "월 한도 (30일)", "MONTHLY_LIMIT", "비워 두면 제한 없음")}
          {moneyField("require_approval_over_usd", "사람 승인 기준", "APPROVAL_THRESHOLD", "이 금액을 넘으면 서명 전에 사람 승인 대기 · 비워 두면 사용 안 함")}
        </div>
      </fieldset>

      <fieldset className="g-fieldset">
        <legend>가맹점 · 토큰</legend>
        <div className="g-fields">
          <PField
            id={fid("allowed_merchants")}
            wide
            label="허용 가맹점"
            code="RECIPIENT_NOT_ALLOWED"
            hint="가드 디렉터리에 등록된 이 가맹점의 pay_to 주소로만 결제합니다 · 비워 두면 가맹점 제한 없음"
            changed={changed.has("allowed_merchants")}
          >
            <ChipInput
              id={fid("allowed_merchants")}
              label="허용 가맹점"
              describedBy={`${fid("allowed_merchants")}-msg`}
              values={draft.allowed_merchants}
              onChange={(v) => set("allowed_merchants", v)}
              suggestions={merchantNames}
              placeholder="가맹점 이름 입력 후 Enter"
            />
          </PField>
          <PField
            id={fid("allowed_tokens")}
            wide
            label="허용 토큰"
            code="TOKEN_NOT_ALLOWED"
            hint="이 토큰으로 표시된 결제만 서명합니다"
            changed={changed.has("allowed_tokens")}
          >
            <ChipInput
              id={fid("allowed_tokens")}
              label="허용 토큰"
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
        <legend>Cart Mandate 만료 · 가맹점 서명</legend>
        <div className="g-fields">
          {intField("max_cart_ttl_sec", "최대 카트 유효기간", "CART_TTL_TOO_LONG", "초", "발행부터 만료까지가 이보다 길면 차단")}
          {intField("min_remaining_sec", "최소 잔여 유효시간", "CART_EXPIRING", "초", "만료까지 남은 시간이 이보다 짧으면 차단")}
          {toggleField(
            "require_merchant_signature",
            "가맹점 서명 필수",
            "MERCHANT_SIGNATURE",
            "ES256K JWT 검증 필수",
            "검증 불가 시에도 허용 (정보로 기록)",
            "Cart Mandate 의 가맹점 서명을 검증합니다",
          )}
        </div>
      </fieldset>

      <fieldset className="g-fieldset">
        <legend>빈도 · 중복</legend>
        <div className="g-fields">
          {intField("velocity_max_tx", "구간 내 최대 결제", "VELOCITY", "건", "아래 구간 안에서 허용하는 최대 결제 횟수")}
          {intField("velocity_window_sec", "빈도 측정 구간", "VELOCITY", "초", "최근 이 시간 동안의 결제 횟수를 셉니다")}
          {toggleField("block_duplicate_cart", "중복 카트 차단", "DUPLICATE_CART", "차단", "허용", "이미 서명한 Cart Mandate 의 재서명을 막습니다")}
        </div>
      </fieldset>

      <fieldset className="g-fieldset is-readonly">
        <legend>고정 항목 (읽기 전용)</legend>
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
          <summary>요청 미리보기 — PUT /api/v1/me/policy</summary>
          <pre className="json-block">{JSON.stringify(patch, null, 2)}</pre>
        </details>
      )}
      {serverError && (
        <Alert tone="danger" title="가드가 정책을 거부했습니다">
          <p>{serverError}</p>
        </Alert>
      )}

      <div className="g-savebar">
        <span className={cx("g-savebar-status", errorCount ? "is-error" : dirty ? "is-dirty" : "")} role="status" aria-live="polite">
          {errorCount ? `입력 오류 ${errorCount}개` : dirty ? `저장하지 않은 변경 ${changed.size}개` : "저장된 정책과 같습니다"}
        </span>
        <span className="g-spacer" />
        <Button variant="ghost" disabled={!dirty || saving} onClick={loadServer}>
          변경 취소
        </Button>
        <Button type="submit" loading={saving} disabled={!dirty || errorCount > 0}>
          정책 저장
        </Button>
      </div>

      <div className="g-reset">
        {confirmReset ? (
          <div className="g-confirm" role="group" aria-label="데모 기본값 복원 확인">
            <p>
              정책 전체를 데모 기본값으로 되돌릴까요? <span className="muted">({defaultSummary(defaultPolicy)})</span>
            </p>
            <div className="g-confirm-actions">
              <Button size="sm" variant="danger" loading={resetting} onClick={() => void doReset()}>
                기본값으로 되돌리기
              </Button>
              <Button size="sm" variant="ghost" disabled={resetting} onClick={() => setConfirmReset(false)}>
                취소
              </Button>
            </div>
          </div>
        ) : (
          <Button size="sm" variant="secondary" icon="↺" onClick={() => setConfirmReset(true)}>
            데모 기본값으로 되돌리기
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
    <Modal open={open} onClose={onClose} className="modal-wide" title="지출 정책 편집">
      {wallet?.policy ? (
        <PolicyEditor wallet={wallet} merchants={merchants} defaultPolicy={defaultPolicy} onSaved={onSaved} />
      ) : (
        <p className="muted">가드 정보를 불러오는 중…</p>
      )}
    </Modal>
  );
}
