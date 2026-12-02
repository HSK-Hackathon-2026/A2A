// Human approvals: payments over the approval threshold wait here unsigned until a person approves or rejects.
import { useEffect, useRef, useState } from "react";
import { Link } from "react-router-dom";
import { delegoChat } from "../../lib/service";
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
    toast.info("Rejected — the wallet key will not sign");
    return;
  }
  if (r && (r.result === "deny" || r.execution_status === "blocked")) {
    toast.error(`Blocked by the re-check after approval: ${r.summary || "policy violation"}`);
    return;
  }
  if (r && r.execution_status === "failed") {
    toast.error(`Approved, but the payment failed: ${r.error || r.summary || "HSP did not settle it"}`);
    return;
  }
  if (r && r.execution_status === "unconfirmed") {
    toast.info("Approved and submitted — waiting for HSP to confirm (nothing is paid twice)");
    return;
  }
  toast.success(`Approved — the guard signed the order and HSP settled it${r?.tx_hash ? ` · tx ${shortHash(r.tx_hash)}` : ""}`);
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
  const title = d ? decisionTitle(d) : "Payment";
  const decisionId = d?.id || d?.decision_id || approval.decision_id;

  const act = async (approve: boolean) => {
    setBusy(approve ? "approve" : "reject");
    try {
      const memo = note.trim() || (approve ? "Approved in Spend Guard" : "Rejected in Spend Guard");
      const r = approve ? await api.approve(approval.id, memo) : await api.reject(approval.id, memo);
      reportOutcome(toast, approve, r);
    } catch (e) {
      toast.error(`Couldn't ${approve ? "approve" : "reject"}: ${errorMessage(e)}`);
    } finally {
      setBusy(null);
      onDone();
    }
  };

  return (
    <article
      className={cx("g-approval", highlighted && "is-hl", !pending && "is-decided", compact && "is-compact")}
      data-approval={approval.id}
      aria-label={`Approval request: ${title}${d?.amount_usd ? ` $${d.amount_usd}` : ""}`}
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
            <Link to={delegoChat(d.session_id)}>{d.session_title || "Open conversation"}</Link>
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
        <ul className="g-approval-reasons" aria-label="Why approval is needed">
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
        <ul className="g-approval-items" aria-label="Cart items">
          {items.map((it, i) => (
            <li key={`${it.label}-${i}`}>
              <span>
                {it.label}
                {it.fee && <span className="g-fee-tag">Fee</span>}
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
              placeholder="Note (optional) — reason for approving or rejecting"
              aria-label="Approval or rejection note (optional)"
              value={note}
              onChange={(e) => setNote(e.target.value)}
              maxLength={300}
            />
          )}
          <div className="g-approval-actions">
            {onOpenDecision && decisionId && (
              <button type="button" className="link-btn" onClick={() => onOpenDecision(decisionId)} aria-haspopup="dialog">
                Decision details
              </button>
            )}
            <span className="g-spacer" />
            <Button size="sm" variant="danger" loading={busy === "reject"} disabled={!!busy} onClick={() => void act(false)}>
              Reject
            </Button>
            <Button size="sm" variant="success" loading={busy === "approve"} disabled={!!busy} onClick={() => void act(true)}>
              {compact ? "Approve" : "Approve, sign and submit"}
            </Button>
          </div>
        </>
      ) : (
        <div className="g-approval-decided">
          <span>
            {approval.decided_by ? `${approval.decided_by} · ` : ""}
            {approval.decided_at ? formatDateTime(approval.decided_at) : "Decided at —"}
            {approval.note ? ` · “${approval.note}”` : ""}
          </span>
          {d && <ExecBadge status={d.execution_status} />}
          {onOpenDecision && decisionId && (
            <button type="button" className="link-btn" onClick={() => onOpenDecision(decisionId)} aria-haspopup="dialog">
              Decision details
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
            label="Approval list view"
            value={view}
            onChange={setView}
            options={[
              { id: "pending", label: `Awaiting approval${pending.data ? ` ${pendingList.length}` : ""}` },
              { id: "history", label: "History" },
            ]}
          />
          {!compact && <span className="muted small">{view === "pending" ? `Auto-refresh every ${pollMs / 1000} s` : "Latest 50"}</span>}
        </div>
      )}

      {highlightId && view === "pending" && !highlightPending && (
        highlighted ? (
          <div className="g-inbox-focus">
            <p className="g-inbox-focus-title">Requested approval — already decided</p>
            <ApprovalCard approval={highlighted} highlighted compact={compact} onDone={done} onOpenDecision={onOpenDecision} />
          </div>
        ) : needAll && all.data !== null ? (
          <Alert tone="warning" title="Couldn't find the requested approval">
            <p>
              Approval ID <code className="mono-sm">{highlightId}</code> is not an approval request for this wallet, or it has already been cleaned up.
            </p>
          </Alert>
        ) : null
      )}

      {view === "pending" ? (
        pending.data === null ? (
          pending.error ? (
            <Alert tone="danger" title="Couldn't load approvals">
              {pending.error}
            </Alert>
          ) : (
            <Spinner size={14} label="Loading pending approvals…" />
          )
        ) : pendingList.length === 0 ? (
          compact ? (
            <p className="g-empty-line">No payments are waiting for approval.</p>
          ) : (
            <EmptyState
              compact
              icon="✋"
              title="No payments waiting for approval"
              description="Payments over the human approval threshold, such as an HD image ($0.088), wait here unsigned."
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
          <Alert tone="danger" title="Couldn't load approval history">
            {all.error}
          </Alert>
        ) : (
          <Spinner size={14} label="Loading approval history…" />
        )
      ) : history.length === 0 ? (
        <EmptyState compact icon="🗂" title="No approval history yet" />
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
