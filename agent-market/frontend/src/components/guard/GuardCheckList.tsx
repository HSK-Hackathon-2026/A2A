// Full guard rule evaluation for one decision: pass / block / approval / info, violations highlighted.
import { useMemo, useState } from "react";
import type { PolicyCheck } from "../../types";
import { Segmented, cx } from "../ui";
import { CHECK_STATE_TEXT, checkState, violationName, type CheckState } from "./decision";
import { SeverityBadge } from "./GuardBadges";

const ICON: Record<CheckState, string> = { ok: "✓", fail: "✕", warn: "!", info: "i" };
/** violations first (block → approval → info), passed rules after, each group in evaluation order */
const RANK: Record<CheckState, number> = { fail: 0, warn: 1, info: 2, ok: 3 };

type View = "all" | "issues";

export function GuardCheckList({ checks, initialView }: { checks: PolicyCheck[]; initialView?: View }) {
  const counts = useMemo(() => {
    const c = { ok: 0, fail: 0, warn: 0, info: 0 };
    for (const x of checks) c[checkState(x)] += 1;
    return c;
  }, [checks]);
  const issues = counts.fail + counts.warn + counts.info;
  const [view, setView] = useState<View>(initialView ?? "all");
  const ordered = useMemo(
    () =>
      checks
        .map((c, i) => ({ c, i }))
        .sort((a, b) => RANK[checkState(a.c)] - RANK[checkState(b.c)] || a.i - b.i)
        .map((x) => x.c),
    [checks],
  );
  const shown = view === "issues" ? ordered.filter((c) => !c.ok) : ordered;

  if (!checks.length) return <p className="muted small">No checks recorded.</p>;

  return (
    <div className="g-checks-wrap">
      <div className="g-checks-bar">
        <p className="g-checks-summary">
          <strong>{counts.ok}</strong> of <strong>{checks.length}</strong> rules passed
          {counts.fail > 0 && <span className="g-count is-fail">Blocked {counts.fail}</span>}
          {counts.warn > 0 && <span className="g-count is-warn">Needs approval {counts.warn}</span>}
          {counts.info > 0 && <span className="g-count is-info">Info {counts.info}</span>}
        </p>
        {issues > 0 && checks.length > issues && (
          <Segmented<View>
            label="Check results view"
            value={view}
            onChange={setView}
            options={[
              { id: "all", label: "All" },
              { id: "issues", label: `Violations only ${issues}` },
            ]}
          />
        )}
      </div>
      <ul className="g-checks" aria-label="Policy rule check results">
        {shown.map((c, i) => {
          const st = checkState(c);
          return (
            <li key={`${c.code}-${i}`} className={cx("g-check", `is-${st}`)}>
              <span className="g-check-icon" aria-hidden="true">
                {ICON[st]}
              </span>
              <div className="g-check-main">
                <div className="g-check-head">
                  <span className="g-check-name">{c.name || violationName(c)}</span>
                  <code className="g-check-code">{c.code}</code>
                  {c.ok && c.detail && !/^(passed|\uD1B5\uACFC)$/i.test(c.detail) && <span className="g-check-inline">{c.detail}</span>}
                  <span className="g-check-sev">
                    <SeverityBadge severity={c.severity} passed={c.ok} />
                  </span>
                  <span className="sr-only">Result: {CHECK_STATE_TEXT[st]}</span>
                </div>
                {!c.ok && c.detail && <p className="g-check-detail">{c.detail}</p>}
              </div>
            </li>
          );
        })}
      </ul>
    </div>
  );
}

/** Compact violation chips (code name, severity in the chip style + title). */
export function ViolationChips({ violations, max = 3 }: { violations: PolicyCheck[]; max?: number }) {
  if (!violations.length) return null;
  const head = violations.slice(0, max);
  const rest = violations.length - head.length;
  return (
    <span className="g-vchips">
      {head.map((v, i) => {
        const kind = v.severity === "approval" ? "approval" : v.severity === "info" ? "info" : "block";
        return (
          <span key={`${v.code}-${i}`} className={cx("g-vchip", `is-${kind}`)} title={`${v.code} — ${v.detail || violationName(v)}`}>
            {kind !== "info" && (
              <span aria-hidden="true" className="g-vchip-icon">
                {kind === "approval" ? "✋" : "⛔"}
              </span>
            )}
            <span className="sr-only">{kind === "approval" ? "Needs approval: " : kind === "block" ? "Blocked: " : "Info: "}</span>
            {violationName(v)}
          </span>
        );
      })}
      {rest > 0 && <span className="g-vchip is-more">+{rest}</span>}
    </span>
  );
}
