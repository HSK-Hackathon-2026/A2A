// Rule catalog of the embedded guard, grouped, with the policy fields (and current values) each rule reads.
import { useMemo } from "react";
import type { GuardRule, SpendPolicy } from "../../types";
import { Badge, EmptyState } from "../ui";
import { policyFieldLabel, policyValue } from "./decision";
import { RULE_GROUP_LABEL, SEVERITY_RULE_LABEL, labelOf } from "./labels";

export function RuleCatalog({ rules, policy }: { rules: GuardRule[]; policy?: SpendPolicy | null }) {
  const groups = useMemo(() => {
    const map = new Map<string, GuardRule[]>();
    for (const r of rules ?? []) {
      if (!r || !r.code) continue;
      const g = labelOf(RULE_GROUP_LABEL, r.group || "Other", "Other");
      const list = map.get(g);
      if (list) list.push(r);
      else map.set(g, [r]);
    }
    return [...map.entries()];
  }, [rules]);

  if (!groups.length) return <EmptyState compact icon="📜" title="Couldn't load the rule list" />;

  const total = groups.reduce((n, [, list]) => n + list.length, 0);
  return (
    <div className="g-rules">
      <p className="muted small">
        Right before signing, the guard checks <strong>{total} rules</strong> in order. If any blocking rule fails, nothing is signed; if only
        approval rules are hit, it waits for human approval.
      </p>
      {groups.map(([group, list]) => (
        <section key={group} className="g-rule-group" aria-label={group}>
          <h3 className="g-rule-group-title">
            {group} <span className="muted">{list.length}</span>
          </h3>
          <ul className="g-rule-list">
            {list.map((r) => (
              <li key={r.code} className="g-rule">
                <div className="g-rule-head">
                  <span className="g-rule-name">{r.name || r.code}</span>
                  <code className="g-code">{r.code}</code>
                  <Badge tone={r.severity === "approval" ? "warning" : "danger"} className="g-sev">
                    {labelOf(SEVERITY_RULE_LABEL, r.severity)}
                  </Badge>
                </div>
                {r.description && <p className="g-rule-desc">{r.description}</p>}
                {Array.isArray(r.policy_fields) && r.policy_fields.length > 0 && (
                  <ul className="g-rule-fields" aria-label="Policy values used">
                    {r.policy_fields.map((f) => (
                      <li key={f}>
                        <span className="g-rule-field">{policyFieldLabel(f)}</span>
                        {policy && <strong>{policyValue(policy, f)}</strong>}
                      </li>
                    ))}
                  </ul>
                )}
              </li>
            ))}
          </ul>
        </section>
      ))}
    </div>
  );
}
