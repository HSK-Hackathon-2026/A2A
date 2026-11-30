// Human approvals: payments over the approval threshold wait here unsigned until a person approves or rejects.
import { useEffect, useRef, useState } from "react";
import { Link } from "react-router-dom";
import { api, errorMessage } from "../../api";
import { formatDateTime, timeAgo } from "../../lib/format";
import { usePolling } from "../../lib/hooks";
import { useToast } from "../../lib/toast";
import type { Approval, GuardDecision } from "../../types";
import { Money } from "../Money";
import { Alert, Button, EmptyState, Segmented, Spinner, cx } from "../ui";
import { activeViolations, channelLabelOf, decisionTitle, violationName } from "./decision";
import { ApprovalStatusBadge, ExecBadge, SeverityBadge } from "./GuardBadges";

type View = "pending" | "history";

function shortHash(v: string): string {
  return v.length > 16 ? `${v.slice(0, 10)}…${v.slice(-6)}` : v;
}

function reportOutcome(toast: ReturnType<typeof useToast>, approve: boolean, r: GuardDecision | null | undefined) {
  if (!approve) {
    toast.info("거절했습니다 — 지갑 키는 서명하지 않습니다");
    return;
  }
  if (r && (r.result === "deny" || r.execution_status === "blocked")) {
    toast.error(`승인 후 재검사에서 차단되었습니다: ${r.summary || "정책 위반"}`);
    return;
  }
  if (r && r.execution_status === "failed") {
    toast.error(`서명했지만 실행에 실패했습니다: ${r.error || r.summary || "HSP Gateway 제출 실패"}`);
    return;
  }
  toast.success(`승인했습니다 — 가드가 서명해 HSP Gateway 에 제출합니다${r?.tx_hash ? ` · tx ${shortHash(r.tx_hash)}` : ""}`);
}

export function ApprovalCard({
  approval,
  highlighted = false,
  compact = false,
  onDone,
  onOpenDecision,
}: {
  approval: Approval;
  highlighted?: boolean;
  compact?: boolean;
  onDone: () => void;
  onOpenDecision?: (decisionId: string) => void;
}) {
  const toast = useToast();
  const [note, setNote] = useState("");
  const [busy, setBusy] = useState<"approve" | "reject" | null>(null);
  const d = approval.decision ?? null;
  const pending = approval.status === "pending";
  const reasons = d ? activeViolations(d) : [];
  const items = d && Array.isArray(d.items) ? d.items : [];
  const title = d ? decisionTitle(d) : "결제";
  const decisionId = d?.id || d?.decision_id || approval.decision_id;

  const act = async (approve: boolean) => {
    setBusy(approve ? "approve" : "reject");
    try {
      const memo = note.trim() || (approve ? "지출 가드에서 승인" : "지출 가드에서 거절");
      const r = approve ? await api.approve(approval.id, memo) : await api.reject(approval.id, memo);
      reportOutcome(toast, approve, r);
    } catch (e) {
      toast.error(`${approve ? "승인" : "거절"} 처리 실패: ${errorMessage(e)}`);
    } finally {
      setBusy(null);
      onDone();
    }
  };

  return (
    <article
      className={cx("g-approval", highlighted && "is-hl", !pending && "is-decided", compact && "is-compact")}
      data-approval={approval.id}
      aria-label={`${title} ${d?.amount_usd ? `$${d.amount_usd}` : ""} 승인 요청`}
    >
      <header className="g-approval-head">
        <div className="g-approval-what">
          <span className="g-approval-amount">
            <Money value={d?.amount_usd} strong /> <span className="muted small">{d?.token ?? "USDC"}</span>
          </span>
          <span className="g-approval-title">
            {title}
            {d?.merchant_name && d.merchant_name !== title && <span className="muted"> → {d.merchant_name}</span>}
          </span>
        </div>
        <ApprovalStatusBadge status={approval.status} />
      </header>

      <p className="g-approval-meta">
        <time dateTime={approval.created_at} title={formatDateTime(approval.created_at)}>
          {timeAgo(approval.created_at)}
        </time>
        {d && <> · {channelLabelOf(d)}</>}
        {d?.session_id && (
          <>
            {" · "}
            <Link to={`/chat/${encodeURIComponent(d.session_id)}`}>{d.session_title || "대화 열기"}</Link>
          </>
        )}
        {!compact && d?.agent && (
          <>
            {" · "}
            <code className="mono-sm">{d.agent}</code>
          </>
        )}
      </p>

      {reasons.length > 0 ? (
        <ul className="g-approval-reasons" aria-label="승인이 필요한 이유">
          {reasons.map((v, i) => (
            <li key={`${v.code}-${i}`}>
              <SeverityBadge severity={v.severity} />
              <span className="g-approval-reason-name">{violationName(v)}</span>
              {!compact && v.detail && <span className="g-approval-reason-detail">{v.detail}</span>}
            </li>
          ))}
        </ul>
      ) : (
        d?.summary && <p className="g-approval-summary">{d.summary}</p>
      )}

      {!compact && items.length > 0 && (
        <ul className="g-approval-items" aria-label="카트 항목">
          {items.map((it, i) => (
            <li key={`${it.label}-${i}`}>
              <span>
                {it.label}
                {it.fee && <span className="g-fee-tag">수수료</span>}
              </span>
              <Money value={it.amount} />
            </li>
          ))}
        </ul>
      )}

      {pending ? (
        <>
          {!compact && (
            <textarea
              rows={2}
              className="g-approval-note"
              placeholder="메모 (선택) — 승인 또는 거절 사유"
              aria-label="승인·거절 메모 (선택)"
              value={note}
              onChange={(e) => setNote(e.target.value)}
              maxLength={300}
            />
          )}
          <div className="g-approval-actions">
            {onOpenDecision && decisionId && (
              <button type="button" className="link-btn" onClick={() => onOpenDecision(decisionId)} aria-haspopup="dialog">
                판단 상세
              </button>
            )}
            <span className="g-spacer" />
            <Button size="sm" variant="danger" loading={busy === "reject"} disabled={!!busy} onClick={() => void act(false)}>
              거절
            </Button>
            <Button size="sm" variant="success" loading={busy === "approve"} disabled={!!busy} onClick={() => void act(true)}>
              {compact ? "승인" : "승인 후 서명·제출"}
            </Button>
          </div>
        </>
      ) : (
        <div className="g-approval-decided">
          <span>
            {approval.decided_by ? `${approval.decided_by} · ` : ""}
            {approval.decided_at ? formatDateTime(approval.decided_at) : "처리 시각 —"}
            {approval.note ? ` · “${approval.note}”` : ""}
          </span>
          {d && <ExecBadge status={d.execution_status} />}
          {onOpenDecision && decisionId && (
            <button type="button" className="link-btn" onClick={() => onOpenDecision(decisionId)} aria-haspopup="dialog">
              판단 상세
            </button>
          )}
        </div>
      )}
    </article>
  );
}

export function ApprovalInbox({
  highlightId,
  onOpenDecision,
  onChanged,
  pollMs = 3000,
  compact = false,
  showHistory = true,
  refreshKey = 0,
}: {
  highlightId?: string | null;
  onOpenDecision?: (decisionId: string) => void;
  onChanged?: () => void;
  pollMs?: number;
  compact?: boolean;
  showHistory?: boolean;
  /** bump to refresh right away (e.g. a chat run emitted approval events) */
  refreshKey?: number;
}) {
  const [view, setView] = useState<View>("pending");
  const pending = usePolling(() => api.approvals("pending"), [], { interval: pollMs });
  const pendingList = Array.isArray(pending.data) ? pending.data : [];
  const highlightPending = !!highlightId && pendingList.some((a) => a.id === highlightId);
  const needAll = (showHistory && view === "history") || (!!highlightId && pending.data !== null && !highlightPending);
  const all = usePolling(() => api.approvals("all"), [], { interval: needAll ? 5000 : null, enabled: needAll });
  const allList = Array.isArray(all.data) ? all.data : [];
  const highlighted = highlightId && !highlightPending ? (allList.find((a) => a.id === highlightId) ?? null) : null;

  useEffect(() => {
    if (!refreshKey) return;
    const t = window.setTimeout(() => {
      void pending.refresh();
      if (needAll) void all.refresh();
    }, 350);
    return () => window.clearTimeout(t);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [refreshKey]);

  // bring a highlighted pending approval into view once
  const scrolled = useRef<string | null>(null);
  const listRef = useRef<HTMLDivElement>(null);
  useEffect(() => {
    if (!highlightId || scrolled.current === highlightId || !highlightPending) return;
    const el = listRef.current?.querySelector<HTMLElement>(`[data-approval="${CSS.escape(highlightId)}"]`);
    if (el) {
      el.scrollIntoView({ block: "center", behavior: "smooth" });
      scrolled.current = highlightId;
    }
  });

  const done = () => {
    void pending.refresh();
    if (needAll) void all.refresh();
    onChanged?.();
  };

  const history = [...allList].sort((a, b) => (b.created_at || "").localeCompare(a.created_at || "")).slice(0, 50);

  return (
    <div className="g-inbox" ref={listRef}>
      {showHistory && (
        <div className="g-inbox-bar">
          <Segmented<View>
            label="승인 목록 보기"
            value={view}
            onChange={setView}
            options={[
              { id: "pending", label: `승인 대기${pending.data ? ` ${pendingList.length}` : ""}` },
              { id: "history", label: "처리 이력" },
            ]}
          />
          {!compact && <span className="muted small">{view === "pending" ? `${pollMs / 1000}초마다 자동 갱신` : "최근 50건"}</span>}
        </div>
      )}

      {highlightId && view === "pending" && !highlightPending && (
        highlighted ? (
          <div className="g-inbox-focus">
            <p className="g-inbox-focus-title">요청한 승인 건 — 이미 처리되었습니다</p>
            <ApprovalCard approval={highlighted} highlighted compact={compact} onDone={done} onOpenDecision={onOpenDecision} />
          </div>
        ) : needAll && all.data !== null ? (
          <Alert tone="warning" title="요청한 승인 건을 찾을 수 없습니다">
            <p>
              승인 ID <code className="mono-sm">{highlightId}</code> 는 이 지갑의 승인 요청이 아니거나 이미 정리되었습니다.
            </p>
          </Alert>
        ) : null
      )}

      {view === "pending" ? (
        pending.data === null ? (
          pending.error ? (
            <Alert tone="danger" title="승인 목록을 불러오지 못했습니다">
              {pending.error}
            </Alert>
          ) : (
            <Spinner size={14} label="승인 대기 목록을 불러오는 중…" />
          )
        ) : pendingList.length === 0 ? (
          compact ? (
            <p className="g-empty-line">승인을 기다리는 결제가 없습니다.</p>
          ) : (
            <EmptyState
              compact
              icon="✋"
              title="승인을 기다리는 결제가 없습니다"
              description="HD 이미지($0.088)처럼 사람 승인 기준을 넘는 결제가 들어오면 서명하지 않고 여기서 기다립니다."
            />
          )
        ) : (
          <div className={cx("g-approval-grid", compact && "is-compact")}>
            {pendingList.map((a) => (
              <ApprovalCard
                key={a.id}
                approval={a}
                highlighted={a.id === highlightId}
                compact={compact}
                onDone={done}
                onOpenDecision={onOpenDecision}
              />
            ))}
          </div>
        )
      ) : all.data === null ? (
        all.error ? (
          <Alert tone="danger" title="처리 이력을 불러오지 못했습니다">
            {all.error}
          </Alert>
        ) : (
          <Spinner size={14} label="처리 이력을 불러오는 중…" />
        )
      ) : history.length === 0 ? (
        <EmptyState compact icon="🗂" title="처리 이력이 없습니다" />
      ) : (
        <div className={cx("g-approval-grid", compact && "is-compact")}>
          {history.map((a) => (
            <ApprovalCard
              key={a.id}
              approval={a}
              highlighted={a.id === highlightId}
              compact={compact}
              onDone={done}
              onOpenDecision={onOpenDecision}
            />
          ))}
        </div>
      )}
    </div>
  );
}
