// Tag input for policy lists: Enter / comma / paste adds, Backspace on an empty input removes the last chip.
import { useRef, useState, type ClipboardEvent, type KeyboardEvent } from "react";
import { cx } from "../ui";

export function ChipInput({
  id,
  values,
  onChange,
  placeholder,
  suggestions = [],
  normalize,
  validate,
  label,
  describedBy,
}: {
  id: string;
  values: string[];
  onChange: (next: string[]) => void;
  placeholder?: string;
  suggestions?: string[];
  normalize?: (raw: string) => string;
  /** return an error message to reject a value */
  validate?: (value: string) => string | null;
  /** accessible name of the list (the visible label is associated with the text input via `id`) */
  label: string;
  describedBy?: string;
}) {
  const [text, setText] = useState("");
  const [error, setError] = useState<string | null>(null);
  const inputRef = useRef<HTMLInputElement>(null);

  const norm = (v: string) => (normalize ? normalize(v) : v);

  const add = (raw: string): boolean => {
    const parts = raw
      .split(/[,;\n]+/)
      .map((s) => s.trim())
      .filter(Boolean);
    if (!parts.length) return false;
    const next = [...values];
    for (const p of parts) {
      const v = norm(p);
      const err = validate ? validate(v) : null;
      if (err) {
        setError(`${p} — ${err}`);
        return false;
      }
      if (!next.includes(v)) next.push(v);
    }
    onChange(next);
    setText("");
    setError(null);
    return true;
  };

  const onKeyDown = (e: KeyboardEvent<HTMLInputElement>) => {
    if (e.nativeEvent.isComposing || e.keyCode === 229) return; // IME (Korean) composition in progress
    if (e.key === "Enter" || e.key === ",") {
      e.preventDefault();
      if (text.trim()) add(text);
    } else if (e.key === "Backspace" && !text && values.length) {
      onChange(values.slice(0, -1));
    }
  };

  const onPaste = (e: ClipboardEvent<HTMLInputElement>) => {
    const pasted = e.clipboardData.getData("text");
    if (/[,;\n]/.test(pasted.trim())) {
      e.preventDefault();
      add(text + pasted);
    }
  };

  const remaining = suggestions.filter((s) => !values.includes(norm(s)));

  return (
    <div className={cx("g-chipinput", error && "has-error")}>
      <div className="g-chipbox" onClick={() => inputRef.current?.focus()}>
        <ul className="g-chiplist" aria-label={`${label} list`}>
          {values.map((v) => (
            <li key={v} className="g-chip">
              <span className="g-chip-text" title={v}>
                {v}
              </span>
              <button
                type="button"
                className="g-chip-x"
                onClick={(e) => {
                  e.stopPropagation();
                  onChange(values.filter((x) => x !== v));
                }}
                aria-label={`Remove ${v}`}
              >
                ×
              </button>
            </li>
          ))}
        </ul>
        <input
          ref={inputRef}
          id={id}
          value={text}
          placeholder={values.length ? "Add…" : placeholder}
          aria-describedby={describedBy}
          aria-invalid={error ? true : undefined}
          onChange={(e) => {
            setText(e.target.value);
            setError(null);
          }}
          onKeyDown={onKeyDown}
          onPaste={onPaste}
          onBlur={() => {
            if (text.trim()) add(text);
          }}
          autoComplete="off"
          spellCheck={false}
        />
      </div>
      {remaining.length > 0 && (
        <div className="g-chip-suggest" role="group" aria-label={`${label} suggestions`}>
          {remaining.slice(0, 8).map((s) => (
            <button type="button" key={s} onClick={() => add(s)}>
              + {s}
            </button>
          ))}
        </div>
      )}
      {error && (
        <p className="field-error" role="alert">
          {error}
        </p>
      )}
    </div>
  );
}
