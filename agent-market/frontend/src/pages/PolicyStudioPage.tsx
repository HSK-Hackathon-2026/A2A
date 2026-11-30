// 지출 정책 — the user decides the scope (what, how much) and the method (which channel, when) of the agent's
// spending. Natural language → validated draft (gemma4 or the rule parser), direct parameter controls, a live
// preview from the guard's own policy engine, then a human applies it (PUT /api/v1/me/policy, CSRF on cookies).
import { useEffect, useMemo, useRef, useState, type KeyboardEvent, type ReactNode } from "react";
import { Link } from "react-router-dom";
import { api, errorMessage } from "../api";
import { Alert, Badge, Button, Card, Field, LinkButton, PageLoader, Segmented, Toggle, cx, type Tone } from "../components/ui";
import { formatUsd } from "../lib/format";
import { useToast } from "../lib/toast";
import type {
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
const WEEKDAYS = ["월", "화", "수", "목", "금", "토", "일"];
const ACTIONS: { id: PolicyAction; label: string; short: string; tone: Tone }[] = [
  { id: "allow", label: "자동 결제", short: "자동", tone: "success" },
  { id: "approval", label: "사람 승인", short: "승인", tone: "warning" },
  { id: "block", label: "구매 금지", short: "금지", tone: "danger" },
];
const ACTION_BY_ID = Object.fromEntries(ACTIONS.map((a) => [a.id, a])) as Record<PolicyAction, (typeof ACTIONS)[number]>;
const CHANNEL_ACTIONS: { id: PolicyAction; label: string }[] = [
  { id: "allow", label: "허용" },
  { id: "approval", label: "승인" },
  { id: "block", label: "금지" },
];
const RESULT: Record<SimResult, { label: string; glyph: string; cls: string }> = {
  allow: { label: "자동 결제", glyph: "✓", cls: "sim-allow" },
  approval_required: { label: "승인 필요", glyph: "!", cls: "sim-approval" },
  deny: { label: "차단", glyph: "✕", cls: "sim-deny" },
};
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
  if (a) return { action: a.action, source: "에이전트 규칙" };
  const c = findRule(p, "category", category);
  if (c) return { action: c.action, source: "카테고리 규칙" };
  return { action: p.default_skill_action ?? "allow", source: "기본 동작" };
}

function validate(p: SpendPolicy): Record<string, string> {
  const e: Record<string, string> = {};
  if (!MONEY_RE.test(p.max_per_tx_usd ?? "")) e.max_per_tx_usd = "0 이상의 금액을 입력하세요";
  if (!MONEY_RE.test(p.daily_limit_usd ?? "")) e.daily_limit_usd = "0 이상의 금액을 입력하세요";
  if (p.monthly_limit_usd !== null && p.monthly_limit_usd !== undefined && !MONEY_RE.test(p.monthly_limit_usd))
    e.monthly_limit_usd = "금액을 입력하거나 월 한도를 끄세요";
  const t = p.require_approval_over_usd;
  if (t !== null && t !== undefined && !MONEY_RE.test(t)) e.require_approval_over_usd = "승인 기준 금액을 입력하세요";
  for (const r of p.skill_rules ?? []) {
    if (r.max_per_tx_usd !== null && r.max_per_tx_usd !== "" && !MONEY_RE.test(r.max_per_tx_usd))
      e[`rule:${r.match}:${r.value}`] = "상한 금액이 올바르지 않습니다";
  }
  if (!(p.allowed_tokens ?? []).length) e.allowed_tokens = "결제 토큰을 하나 이상 고르세요";
  const w = p.time_window;
  if (w) {
    if (w.start_hour === w.end_hour) e.time_window = "시작과 끝 시간이 같습니다";
    if (!w.weekdays.length) e.time_window = "요일을 하나 이상 고르세요";
  }
  if (!(p.velocity_max_tx >= 1) || !(p.velocity_window_sec >= 1)) e.velocity = "1 이상이어야 합니다";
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
  };
}

const SECTIONS: { key: string; label: string; pick: (p: SpendPolicy) => unknown }[] = [
  { key: "enabled", label: "정책 사용", pick: (p) => p.enabled },
  { key: "limits", label: "금액 한도", pick: (p) => [p.max_per_tx_usd, p.daily_limit_usd, p.monthly_limit_usd || null] },
  { key: "approval", label: "승인 방식", pick: (p) => p.require_approval_over_usd || null },
  {
    key: "scope",
    label: "스킬 범위",
    pick: (p) => [
      p.default_skill_action,
      [...(p.skill_rules ?? [])]
        .map((r) => `${r.match}:${r.value}:${r.action}:${r.max_per_tx_usd || ""}`)
        .sort(),
    ],
  },
  { key: "channels", label: "결제 경로", pick: (p) => Object.entries(p.channel_rules ?? {}).filter(([, v]) => v !== "allow").sort() },
  { key: "time", label: "허용 시간대", pick: (p) => p.time_window ?? null },
  { key: "tokens", label: "결제 토큰", pick: (p) => [...(p.allowed_tokens ?? [])].sort() },
  { key: "velocity", label: "결제 빈도", pick: (p) => [p.velocity_max_tx, p.velocity_window_sec] },
];

function changedSections(a: SpendPolicy, b: SpendPolicy): string[] {
  return SECTIONS.filter((s) => JSON.stringify(s.pick(a)) !== JSON.stringify(s.pick(b))).map((s) => s.label);
}

export default function PolicyStudioPage() {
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
        <Alert tone="danger" title="지출 정책을 불러오지 못했습니다">
          {loadError}
        </Alert>
      </div>
    );
  }
  if (!studio || !draft || !saved) return <PageLoader label="지출 정책을 불러오는 중…" />;

  const set = (patch: Partial<SpendPolicy>) => setDraft((d) => (d ? { ...d, ...patch } : d));
  const apply = async () => {
    setBusy("apply");
    try {
      const w = await api.setPolicy(toUpdate(draft));
      const p = normalize(w.policy);
      setSaved(p);
      setDraft(p);
      toast.success("지출 정책을 적용했습니다 — 다음 결제부터 가드가 이 정책으로 서명 여부를 정합니다");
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
      toast.success("데모 기본 정책으로 되돌렸습니다");
    } catch (e) {
      toast.error(errorMessage(e));
    } finally {
      setBusy(null);
    }
  };

  return (
    <div className="container page policy-page">
      <nav className="g-crumb" aria-label="위치">
        <Link to="/chat">← 대화형 에이전트</Link>
        <span aria-hidden="true">/</span>
        <span>지출 정책</span>
      </nav>
      <header className="page-head policy-head">
        <div>
          <h1>지출 정책</h1>
          <p className="page-sub">
            에이전트가 <strong>무엇을, 얼마까지</strong>(범위) 그리고 <strong>어느 경로로, 언제</strong>(방식) 살 수 있는지
            정합니다. 정책은 결제 서명 직전에 내장 지출 가드가 검사하고, 정책을 바꾸는 일은 로그인한 사람만 할 수 있습니다.
          </p>
        </div>
        <div className="page-head-actions policy-head-actions">
          <Badge tone={studio.llm.available ? "accent" : "neutral"} dot>
            {studio.llm.available ? `자연어 해석: ${studio.llm.model}` : "자연어 해석: 규칙 기반"}
          </Badge>
          <LinkButton to="/chat/guard" variant="secondary" size="sm" icon="🛡">
            지출 가드(결정·승인)
          </LinkButton>
        </div>
      </header>

      {studio.wallet.frozen && (
        <Alert tone="danger" title="지갑이 동결되어 있습니다">
          지금은 정책과 관계없이 모든 결제 서명이 막혀 있습니다. <Link to="/chat/guard">지출 가드</Link>에서 동결을 해제하세요.
        </Alert>
      )}

      <div className="policy-layout">
        <div className="policy-main">
          <NaturalLanguage studio={studio} draft={draft} onDraft={(p) => setDraft(normalize(p))} />
          <LimitsCard draft={draft} set={set} errors={errors} />
          <ScopeCard studio={studio} draft={draft} setDraft={setDraft} errors={errors} />
          <MethodCard studio={studio} draft={draft} set={set} errors={errors} />
        </div>
        <aside className="policy-aside">
          <PreviewCard sim={sim} studio={studio} />
        </aside>
      </div>

      <div className={cx("policy-applybar", changed.length > 0 && "has-changes")} role="region" aria-label="정책 적용">
        <div className="policy-applybar-text">
          {changed.length ? (
            <>
              <strong>변경 {changed.length}곳</strong>
              <span className="muted"> · {changed.join(" · ")} — 적용 전까지는 저장된 정책이 그대로 쓰입니다</span>
            </>
          ) : (
            <span className="muted">저장된 정책과 같습니다</span>
          )}
          {Object.keys(errors).length > 0 && <span className="policy-error-note"> · 고쳐야 할 값이 있습니다</span>}
        </div>
        <div className="policy-applybar-actions">
          <Button variant="ghost" size="sm" disabled={busy !== null} loading={busy === "reset"} onClick={() => void reset()}>
            기본값으로
          </Button>
          <Button variant="secondary" size="sm" disabled={!changed.length || busy !== null} onClick={() => setDraft(saved)}>
            되돌리기
          </Button>
          <Button
            size="sm"
            disabled={!changed.length || Object.keys(errors).length > 0 || busy !== null}
            loading={busy === "apply"}
            onClick={() => void apply()}
          >
            정책 적용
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
      if (!r.changes.length) toast.error("바꿀 항목을 찾지 못했습니다 — 아래 안내를 참고해 다시 적어 주세요");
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
      title="말로 정하기"
      subtitle="원하는 지출 방식을 평소 말투로 적으면 정책 초안을 만듭니다. 초안은 아래 설정과 미리보기에 바로 반영되고, 적용을 눌러야 저장됩니다."
      className="policy-card"
    >
      <div className="nl-box">
        <label className="sr-only" htmlFor="policy-nl">
          지출 정책 설명
        </label>
        <textarea
          id="policy-nl"
          ref={ref}
          rows={3}
          value={text}
          maxLength={2000}
          placeholder="예: 하루 3달러까지 쓰고, 이미지 생성은 매번 내 승인을 받아. 외부 MCP 에이전트는 결제 금지."
          onChange={(e) => setText(e.target.value)}
          onKeyDown={onKey}
        />
        <div className="nl-actions">
          <div className="nl-examples" aria-label="예시 문장">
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
            초안 만들기
          </Button>
        </div>
        {loading && (
          <p className="small muted" role="status">
            {studio.llm.available ? `${studio.llm.model}가 문장을 정책 항목으로 바꾸는 중입니다 (10~40초)…` : "문장을 해석하는 중…"}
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
        <Badge tone={r.source === "llm" ? "accent" : "neutral"}>{r.source === "llm" ? `gemma4 해석 (${r.model})` : "규칙 기반 해석"}</Badge>
        <span className="small muted">{(r.elapsed_ms / 1000).toFixed(1)}초</span>
      </div>
      {r.explanation && <p className="nl-explain">{r.explanation}</p>}
      {r.changes.length > 0 ? (
        <ul className="nl-changes">
          {r.changes.map((c) => (
            <li key={c.field}>
              <span className="nl-change-label">{c.label}</span>
              <span className="nl-before">{c.before}</span>
              <span aria-hidden="true">→</span>
              <span className="sr-only">에서</span>
              <span className="nl-after">{c.after}</span>
            </li>
          ))}
        </ul>
      ) : (
        <p className="small muted">바뀌는 항목이 없습니다.</p>
      )}
      {r.notes.length > 0 && (
        <ul className="nl-notes">
          {r.notes.map((n) => (
            <li key={n}>{n}</li>
          ))}
        </ul>
      )}
      <p className="small muted">이전 문장으로 만든 초안 위에 이어서 적을 수 있습니다. 저장하려면 아래 ‘정책 적용’을 누르세요.</p>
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
    <Card title="금액 한도 · 승인 방식" subtitle="한도를 넘는 결제는 서명하지 않고, 승인 대상은 사람이 승인해야 서명합니다." className="policy-card">
      <div className="limits-grid">
        <Field label="건당 한도" htmlFor="pol-tx" error={errors.max_per_tx_usd} hint="한 번에 결제할 수 있는 최대 금액">
          <MoneyInput id="pol-tx" value={draft.max_per_tx_usd} invalid={!!errors.max_per_tx_usd} onChange={(v) => set({ max_per_tx_usd: v })} />
        </Field>
        <Field label="일일 한도" htmlFor="pol-day" error={errors.daily_limit_usd} hint="최근 24시간 누적">
          <MoneyInput id="pol-day" value={draft.daily_limit_usd} invalid={!!errors.daily_limit_usd} onChange={(v) => set({ daily_limit_usd: v })} />
        </Field>
        <Field label={<span className="field-with-toggle">월 한도 <Toggle checked={monthlyOn} label="월 한도 사용" onChange={(on) => set({ monthly_limit_usd: on ? "30.00" : null })} /></span>} htmlFor="pol-month" error={errors.monthly_limit_usd} hint="최근 30일 누적 (선택)">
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
          <strong>사람 승인</strong>
          <span className="small muted">어떤 결제를 사람이 확인할지 정합니다</span>
        </div>
        <Segmented<Approval>
          label="승인 방식"
          value={mode}
          onChange={(m) =>
            set({ require_approval_over_usd: m === "none" ? null : m === "all" ? "0" : draft.require_approval_over_usd && Number(draft.require_approval_over_usd) > 0 ? draft.require_approval_over_usd : "0.08" })
          }
          options={[
            { id: "none", label: "승인 없이 자동" },
            { id: "threshold", label: "기준 금액 초과 시" },
            { id: "all", label: "모든 결제" },
          ]}
        />
        {mode === "threshold" && (
          <div className="pol-approval-amount">
            <MoneyInput
              id="pol-approval"
              label="승인 기준 금액"
              value={draft.require_approval_over_usd ?? ""}
              invalid={!!errors.require_approval_over_usd}
              onChange={(v) => set({ require_approval_over_usd: v })}
            />
            <span className="small muted">초과 결제는 승인 후 서명</span>
          </div>
        )}
      </div>
    </Card>
  );
}

// ---------------------------------------------------------------------------------------------- scope (범위)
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
      title="범위 — 무엇을 살 수 있나"
      subtitle="카테고리와 에이전트마다 자동 결제·사람 승인·구매 금지를 고릅니다. 에이전트 규칙이 카테고리 규칙보다 우선합니다."
      className="policy-card"
    >
      <div className="scope-default">
        <div className="scope-default-label">
          <strong>규칙이 없는 스킬</strong>
          <span className="small muted">아래에서 따로 정하지 않은 모든 스킬에 적용</span>
        </div>
        <Segmented<PolicyAction>
          label="규칙이 없는 스킬의 기본 동작"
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
                  <span className="small muted">에이전트 {c.agents.length}개</span>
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
                          label={`${a.name} 동작`}
                          value={ar?.action ?? "inherit"}
                          inherit="카테고리·기본 따름"
                          onChange={(v) => update((p) => (v === "inherit" ? withRule(p, "agent", id, null) : withRule(p, "agent", id, { action: v })))}
                        />
                        <CapInput
                          id={`cap-agent-${id}`}
                          value={ar?.max_per_tx_usd ?? ""}
                          disabled={!ar || ar.action === "block"}
                          invalid={!!aErr}
                          label={`${a.name} 건당 상한`}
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
                  label={`${c.name} 카테고리 동작`}
                  value={rule?.action ?? "inherit"}
                  inherit="기본 따름"
                  onChange={(v) => update((p) => (v === "inherit" ? withRule(p, "category", c.name, null) : withRule(p, "category", c.name, { action: v })))}
                />
                <CapInput
                  id={`cap-cat-${c.name}`}
                  value={rule?.max_per_tx_usd ?? ""}
                  disabled={!rule || rule.action === "block"}
                  invalid={!!capErr}
                  label={`${c.name} 카테고리 건당 상한`}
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
    <div className={cx("cap-input", invalid && "is-invalid", disabled && "is-disabled")} title="이 대상만 따로 두는 건당 상한(선택)">
      <span aria-hidden="true">≤ $</span>
      <input
        id={id}
        inputMode="decimal"
        placeholder="상한"
        value={value}
        disabled={disabled}
        aria-label={label}
        aria-invalid={invalid || undefined}
        onChange={(e) => onChange(e.target.value.trim())}
      />
    </div>
  );
}

// ---------------------------------------------------------------------------------------------- method (방식)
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
  const w = draft.time_window;
  const setW = (patch: Partial<TimeWindow>) => set({ time_window: { ...(w ?? DEFAULT_WINDOW), ...patch } });
  const tokens = draft.allowed_tokens ?? [];
  return (
    <Card title="방식 — 어느 경로로, 언제 결제하나" subtitle="결제 요청이 들어온 경로와 시간에 따라 허용·승인·금지를 정합니다." className="policy-card">
      <h3 className="policy-subhead">결제 경로</h3>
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
                label={`${ch.label} 결제`}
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
        허용 시간대 <Toggle checked={!!w} label="허용 시간대 사용" onChange={(on) => set({ time_window: on ? DEFAULT_WINDOW : null })} />
      </h3>
      {w ? (
        <div className="window-box">
          <div className="window-hours">
            <label>
              <span className="small muted">시작</span>
              <select value={w.start_hour} onChange={(e) => setW({ start_hour: Number(e.target.value) })} aria-label="시작 시각">
                {Array.from({ length: 24 }, (_, h) => (
                  <option key={h} value={h}>
                    {String(h).padStart(2, "0")}:00
                  </option>
                ))}
              </select>
            </label>
            <span aria-hidden="true">~</span>
            <label>
              <span className="small muted">끝</span>
              <select value={w.end_hour} onChange={(e) => setW({ end_hour: Number(e.target.value) })} aria-label="끝 시각">
                {Array.from({ length: 24 }, (_, i) => i + 1).map((h) => (
                  <option key={h} value={h}>
                    {String(h).padStart(2, "0")}:00
                  </option>
                ))}
              </select>
            </label>
            <span className="small muted">한국 시간(KST){w.start_hour > w.end_hour ? " · 자정을 넘기는 시간대" : ""}</span>
          </div>
          <div className="weekday-row" role="group" aria-label="요일">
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
            <span className="small">시간대 밖의 결제는</span>
            <Segmented<TimeWindow["outside"]>
              label="시간대 밖의 결제"
              value={w.outside}
              onChange={(v) => setW({ outside: v })}
              options={[
                { id: "block", label: "차단" },
                { id: "approval", label: "사람 승인" },
              ]}
            />
          </div>
          {errors.time_window && <p className="field-error">{errors.time_window}</p>}
        </div>
      ) : (
        <p className="small muted">언제든 결제할 수 있습니다. 켜면 정한 요일·시간에만 자동 결제합니다.</p>
      )}

      <h3 className="policy-subhead">결제 수단과 빈도</h3>
      <div className="method-grid">
        <Field label="결제 토큰" error={errors.allowed_tokens} hint="HashKey Chain 테스트넷(hashkey-testnet)">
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
        <Field label="결제 빈도" error={errors.velocity} hint="에이전트가 짧은 시간에 결제를 몰아 하지 못하게 합니다">
          <div className="velocity-row">
            <input
              type="number"
              min={1}
              value={draft.velocity_window_sec}
              aria-label="빈도 기준 시간(초)"
              onChange={(e) => set({ velocity_window_sec: Number(e.target.value) })}
            />
            <span className="small">초에 최대</span>
            <input
              type="number"
              min={1}
              value={draft.velocity_max_tx}
              aria-label="최대 결제 건수"
              onChange={(e) => set({ velocity_max_tx: Number(e.target.value) })}
            />
            <span className="small">건</span>
          </div>
        </Field>
        <Field label="정책 사용" hint={draft.enabled ? "정책에 맞는 결제만 서명합니다" : "꺼져 있으면 모든 결제를 막습니다"}>
          <Toggle checked={draft.enabled} label="정책 사용" onChange={(on) => set({ enabled: on })} />
        </Field>
      </div>
    </Card>
  );
}

// ---------------------------------------------------------------------------------------------- preview
function PreviewCard({
  sim,
  studio,
}: {
  sim: { data: PolicySimulation | null; loading: boolean; error: string | null; stale: boolean };
  studio: PolicyStudio;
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
  if (sim.stale) body = <Alert tone="warning">값을 고치면 미리보기가 다시 계산됩니다.</Alert>;
  else if (sim.error) body = <Alert tone="danger">{sim.error}</Alert>;
  else if (!data) body = <p className="small muted">미리보기를 계산하는 중…</p>;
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
                <th scope="col">스킬 · 옵션</th>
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
              <p className="small">모든 검사를 통과합니다.</p>
            )}
          </div>
        ) : (
          <p className="small muted">칸을 누르면 그렇게 판정한 이유를 볼 수 있습니다.</p>
        )}
        <ul className="sim-describe">
          {data.describe.map((x) => (
            <li key={x}>{x}</li>
          ))}
        </ul>
        <p className="small muted">
          오늘 24시간 지출 {formatUsd(data.context.spent_24h_usd)}을 반영해 계산했습니다(일일 한도). 실제 결제는 세션 예산·카트 만료·가맹점 서명까지 함께
          검사합니다.
        </p>
      </>
    );
  return (
    <Card
      title="미리보기"
      subtitle={`지금 정책 초안이면 마켓의 스킬 ${studio.catalog.agents.length}개를 경로별로 이렇게 처리합니다.`}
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

const SHORT_CHANNEL: Record<string, string> = { chat: "대화", mcp: "MCP", openai: "OpenAI", web: "웹", api: "API" };
