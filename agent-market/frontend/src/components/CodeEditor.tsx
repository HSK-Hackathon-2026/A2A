import { useMemo, useRef, type CSSProperties } from "react";
import { handleEditorKeys } from "../lib/editing";
import { tokenizePython } from "../lib/python";

/** Monospace textarea with a line-number gutter. Tab inserts 4 spaces; Enter keeps indentation. */
export function CodeEditor({
  id,
  value,
  onChange,
  label,
  rows = 20,
  describedBy,
}: {
  id?: string;
  value: string;
  onChange: (v: string) => void;
  label: string;
  rows?: number;
  describedBy?: string;
}) {
  const taRef = useRef<HTMLTextAreaElement>(null);
  const gutterRef = useRef<HTMLDivElement>(null);
  const lineCount = useMemo(() => value.split("\n").length, [value]);

  const syncScroll = () => {
    if (gutterRef.current && taRef.current) gutterRef.current.scrollTop = taRef.current.scrollTop;
  };

  return (
    <div className="code-editor" style={{ "--rows": rows } as CSSProperties}>
      <div className="code-gutter" ref={gutterRef} aria-hidden="true">
        {Array.from({ length: lineCount }, (_, i) => (
          <span key={i}>{i + 1}</span>
        ))}
      </div>
      <textarea
        id={id}
        ref={taRef}
        className="code-area"
        value={value}
        onChange={(e) => onChange(e.target.value)}
        onScroll={syncScroll}
        onKeyDown={(e) => {
          handleEditorKeys(e, "    ", ":");
        }}
        onKeyUp={syncScroll}
        spellCheck={false}
        autoCapitalize="off"
        autoCorrect="off"
        autoComplete="off"
        wrap="off"
        aria-label={label}
        aria-describedby={describedBy}
        aria-multiline="true"
        rows={rows}
      />
    </div>
  );
}

/** Read-only Python viewer with line numbers and lightweight highlighting. */
export function CodeViewer({ code, maxHeight = 520 }: { code: string; maxHeight?: number }) {
  const lines = useMemo(() => tokenizePython(code), [code]);
  return (
    <div className="code-view" style={{ maxHeight }} tabIndex={0} aria-label="Source code">
      <pre>
        <code>
          {lines.map((line, i) => (
            <span className="code-line" key={i}>
              <span className="ln" aria-hidden="true">
                {i + 1}
              </span>
              <span className="lc">
                {line.length
                  ? line.map((t, j) =>
                      t.type === "plain" ? (
                        <span key={j}>{t.text}</span>
                      ) : (
                        <span key={j} className={`tok-${t.type}`}>
                          {t.text}
                        </span>
                      ),
                    )
                  : " "}
              </span>
            </span>
          ))}
        </code>
      </pre>
    </div>
  );
}
