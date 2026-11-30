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
      const g = labelOf(RULE_GROUP_LABEL, r.group || "기타", "기타");
      const list = map.get(g);
      if (list) list.push(r);
      else map.set(g, [r]);
    }
    return [...map.entries()];
  }, [rules]);

  if (!groups.length) return <EmptyState compact icon="📜" title="규칙 목록을 불러오지 못했습니다" />;

  const total = groups.reduce((n, [, list]) => n + list.length, 0);
  return (
    <div className="g-rules">
      <p className="muted small">
        서명 직전에 <strong>{total}개 규칙</strong>을 순서대로 검사합니다. 차단 규칙을 하나라도 어기면 서명하지 않고, 승인 규칙만 걸리면 사람 승인을
        기다립니다.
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
                  <ul className="g-rule-fields" aria-label="사용하는 정책 값">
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
