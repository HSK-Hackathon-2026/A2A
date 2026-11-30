// Smaller chat building blocks: protocol badges, spend summary, budget gauge, composer.
import { useLayoutEffect, useRef, type FormEvent, type KeyboardEvent } from "react";
import { Link } from "react-router-dom";
import { formatUsd } from "../../lib/format";
import { useSystem } from "../../lib/system";
import type { Budget, SpendItem } from "../../types";
import { TxHash } from "../Hash";
import { Money } from "../Money";
import { Badge } from "../ui";
import { mpStatusInfo } from "./thread";

/** Header badges: which LLM API, payment protocol and settlement rail this chat uses. */
export function ProtocolBadges({ llmModel }: { llmModel: string | null }) {
  const { system, gatewayUrl } = useSystem();
  const available = system ? system.llm.available && !system.llm.disabled : true;
  const model = llmModel ?? system?.llm.model ?? "gemma4";
  const short = model === "rule-based-fallback" ? "규칙 기반 폴백" : model.split(":")[0];
  return (
    <div className="proto-badges" aria-label="사용 중인 프로토콜">
      <span
        className={available && model !== "rule-based-fallback" ? "proto-badge" : "proto-badge is-warn"}
        title={`사용자 에이전트 LLM: ${model} — OpenAI 호환 Chat Completions API 로 호출`}
      >
        <span className="proto-key">LLM</span> {short} · OpenAI 호환 API
      </span>
      <Link to="/standards/mandatepay" className="proto-badge" title="스킬 구매: MCP tools/call + MandatePay 결제 확장 (org.hsp2026/mandatepay v0.1)">
        <span className="proto-key">Protocol</span> MCP + MandatePay
      </Link>
      <a
        href={`${gatewayUrl}/`}
        target="_blank"
        rel="noopener noreferrer"
        className="proto-badge"
        title={`정산: HSP Gateway (${system?.hsp.mode ?? "sandbox"}) — Cart Mandate → Payment Mandate → 온체인`}
      >
        <span className="proto-key">Settlement</span> HSP
      </a>
    </div>
  );
}

export function SpendCard({ items, total }: { items: SpendItem[]; total: string | null }) {
  return (
    <article className="spend-card" aria-label="지출 요약">
      <header className="spend-head">
        <span>
          <span aria-hidden="true">💳</span> 이번 요청 지출 요약 <span className="muted small">(HSP 영수증 기준)</span>
        </span>
        <Money value={total ?? "0"} strong />
      </header>
      <ul className="spend-list">
        {items.map((it, i) => {
          const s = mpStatusInfo(it.status);
          return (
            <li key={`${it.call_id ?? it.tx_hash ?? i}`}>
              <span className="spend-agent">{it.agent ?? it.agent_id}</span>
              <Badge tone={s.tone}>{s.label}</Badge>
              {it.refunded && <Badge tone="warning">환불됨</Badge>}
              <Money value={it.amount} />
              <TxHash hash={it.tx_hash} flowId={it.flow_id} />
            </li>
          );
        })}
      </ul>
    </article>
  );
}

export function BudgetGauge({ budget }: { budget: Budget | null }) {
  if (!budget) return null;
  const limit = Number(budget.limit_usd) || 0;
  const spent = Number(budget.spent_usd) || 0;
  const pct = limit > 0 ? Math.min(100, (spent / limit) * 100) : 0;
  const tone = pct >= 85 ? "danger" : pct >= 60 ? "warn" : "";
  return (
    <div
      className="budget-gauge"
      title={`세션 예산(가드 scope): 사용 ${formatUsd(budget.spent_usd)} / 한도 ${formatUsd(budget.limit_usd)} · 남은 ${formatUsd(budget.remaining_usd)}`}
    >
      <div className="budget-text">
        <span className="budget-label">세션 예산</span>
        <span>
          <Money value={budget.spent_usd} strong /> <span className="muted">/ {formatUsd(budget.limit_usd)}</span>
        </span>
      </div>
      <div
        className="budget-bar"
        role="progressbar"
        aria-label="세션 예산 사용률"
        aria-valuemin={0}
        aria-valuemax={100}
        aria-valuenow={Math.round(pct)}
      >
        <span className={tone} style={{ width: `${Math.max(pct, spent > 0 ? 2 : 0)}%` }} />
      </div>
    </div>
  );
}

export function Composer({
  value,
  onChange,
  onSend,
  busy,
  placeholder,
}: {
  value: string;
  onChange: (v: string) => void;
  onSend: () => void;
  busy: boolean;
  placeholder: string;
}) {
  const ref = useRef<HTMLTextAreaElement>(null);

  useLayoutEffect(() => {
    const el = ref.current;
    if (!el) return;
    el.style.height = "auto";
    el.style.height = `${Math.min(el.scrollHeight, 220)}px`;
  }, [value]);

  const onKeyDown = (e: KeyboardEvent<HTMLTextAreaElement>) => {
    if (e.key !== "Enter" || e.shiftKey) return;
    // Do not send while an IME (Korean/Japanese) composition is in progress.
    if (e.nativeEvent.isComposing || e.keyCode === 229) return;
    e.preventDefault();
    if (!busy && value.trim()) onSend();
  };
  const onSubmit = (e: FormEvent) => {
    e.preventDefault();
    if (!busy && value.trim()) onSend();
  };

  return (
    <form className="composer" onSubmit={onSubmit}>
      <textarea
        ref={ref}
        rows={1}
        value={value}
        onChange={(e) => onChange(e.target.value)}
        onKeyDown={onKeyDown}
        placeholder={placeholder}
        aria-label="메시지 입력 (Enter 전송, Shift+Enter 줄바꿈)"
      />
      <button type="submit" className="send-btn" disabled={busy || !value.trim()} aria-label="보내기">
        {busy ? <span className="spinner" style={{ width: 16, height: 16 }} aria-hidden="true" /> : <span aria-hidden="true">↑</span>}
      </button>
    </form>
  );
}
