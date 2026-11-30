import { useMemo } from "react";
import { handleEditorKeys } from "../lib/editing";
import { cx } from "./ui";

/** Returns an error message when `text` is not a JSON object (empty allowed when `optional`). */
export function jsonObjectError(text: string, optional = false): string | null {
  if (!text.trim()) return optional ? null : "JSON 객체를 입력하세요";
  try {
    const v: unknown = JSON.parse(text);
    if (typeof v !== "object" || v === null || Array.isArray(v)) return "최상위 값은 JSON 객체({ … })여야 합니다";
    return null;
  } catch (e) {
    return e instanceof Error ? e.message : "JSON 형식 오류";
  }
}

export function parseJsonObject(text: string): Record<string, unknown> | null {
  try {
    const v: unknown = JSON.parse(text);
    return typeof v === "object" && v !== null && !Array.isArray(v) ? (v as Record<string, unknown>) : null;
  } catch {
    return null;
  }
}

export function JsonEditor({
  id,
  value,
  onChange,
  rows = 8,
  label,
  optional,
  describedBy,
}: {
  id?: string;
  value: string;
  onChange: (v: string) => void;
  rows?: number;
  label: string;
  optional?: boolean;
  describedBy?: string;
}) {
  const error = useMemo(() => jsonObjectError(value, optional), [value, optional]);
  const errId = id ? `${id}-err` : undefined;
  const format = () => {
    const v = parseJsonObject(value);
    if (v) onChange(JSON.stringify(v, null, 2));
  };
  return (
    <div className="json-editor">
      <textarea
        id={id}
        className={cx("code-input", error && "invalid")}
        value={value}
        onChange={(e) => onChange(e.target.value)}
        onKeyDown={(e) => {
          handleEditorKeys(e, "  ", "{[");
        }}
        rows={rows}
        spellCheck={false}
        autoCapitalize="off"
        autoCorrect="off"
        autoComplete="off"
        aria-label={label}
        aria-invalid={!!error}
        aria-describedby={[describedBy, error ? errId : undefined].filter(Boolean).join(" ") || undefined}
      />
      <div className="json-editor-foot">
        {error ? (
          <span className="field-error" id={errId}>
            JSON 오류: {error}
          </span>
        ) : (
          <span className="field-ok">{value.trim() ? "✓ 올바른 JSON" : "비워 두면 자동 생성"}</span>
        )}
        <button type="button" className="link-btn" onClick={format} disabled={!!error || !value.trim()}>
          정렬
        </button>
      </div>
    </div>
  );
}
