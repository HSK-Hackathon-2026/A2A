import { useState } from "react";
import type { PolicyCheck } from "../types";

/** Violations returned by the embedded spend guard (red = blocking, amber = needs human approval). */
export function ViolationList({ violations }: { violations: PolicyCheck[] }) {
  if (!violations.length) return null;
  return (
    <ul className="violations" aria-label="Policy violations">
      {violations.map((v, i) => {
        const approval = v.severity === "approval";
        return (
          <li key={`${v.code}-${i}`} className={approval ? "violation is-approval" : "violation"}>
            <code className="violation-code">{v.code}</code>
            <div className="violation-text">
              <strong>{v.name}</strong>
              {approval && <span className="violation-tag">Needs approval</span>}
              <span className="violation-detail">{v.detail}</span>
            </div>
          </li>
        );
      })}
    </ul>
  );
}

/** Full list of guard checks, collapsed behind a toggle. */
export function CheckList({ checks, defaultOpen = false }: { checks: PolicyCheck[]; defaultOpen?: boolean }) {
  const [open, setOpen] = useState(defaultOpen);
  if (!checks.length) return null;
  const passed = checks.filter((c) => c.ok).length;
  return (
    <div className="checks">
      <button type="button" className="link-btn" aria-expanded={open} onClick={() => setOpen((v) => !v)}>
        {open ? "▾" : "▸"} {passed} of {checks.length} policy rules passed · {open ? "Hide" : "Details"}
      </button>
      {open && (
        <ul className="check-grid">
          {checks.map((c, i) => {
            const cls = c.ok ? "ok" : c.severity === "approval" ? "warn" : c.severity === "info" ? "info" : "fail";
            return (
              <li key={`${c.code}-${i}`} className={`check is-${cls}`}>
                <span className="check-icon" aria-hidden="true">
                  {c.ok ? "✓" : c.severity === "approval" ? "!" : "✕"}
                </span>
                <span className="check-name">{c.name}</span>
                <code className="check-code">{c.code}</code>
                <span className="check-detail">{c.detail}</span>
              </li>
            );
          })}
        </ul>
      )}
    </div>
  );
}
