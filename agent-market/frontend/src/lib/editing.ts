// Keyboard helpers for plain <textarea> code editors: Tab / Shift+Tab indentation and Enter auto-indent.
import type { KeyboardEvent } from "react";

/** Inserts text at the caret, keeping the browser's undo stack when possible. */
function insertText(ta: HTMLTextAreaElement, text: string): void {
  ta.focus();
  let ok = false;
  try {
    ok = document.execCommand("insertText", false, text);
  } catch {
    ok = false;
  }
  if (!ok) {
    ta.setRangeText(text, ta.selectionStart, ta.selectionEnd, "end");
    ta.dispatchEvent(new Event("input", { bubbles: true }));
  }
}

function lineStartOf(value: string, pos: number): number {
  return value.lastIndexOf("\n", pos - 1) + 1;
}

/**
 * Handles Tab, Shift+Tab and Enter. Returns true when the event was consumed.
 * `openers` are characters that increase indentation on the next line (":" for Python, "{[" for JSON).
 */
export function handleEditorKeys(e: KeyboardEvent<HTMLTextAreaElement>, indent: string, openers: string): boolean {
  const ta = e.currentTarget;
  const { value, selectionStart: start, selectionEnd: end } = ta;
  if (e.nativeEvent.isComposing || e.altKey || e.ctrlKey || e.metaKey) return false;

  if (e.key === "Tab") {
    e.preventDefault();
    const multiLine = value.slice(start, end).includes("\n");
    if (!e.shiftKey && !multiLine) {
      insertText(ta, indent);
      return true;
    }
    // Indent or dedent every line touched by the selection.
    const blockStart = lineStartOf(value, start);
    const blockEnd = end > start && value[end - 1] === "\n" ? end - 1 : end;
    const lines = value.slice(blockStart, blockEnd).split("\n");
    const changed = lines.map((line) => {
      if (!e.shiftKey) return indent + line;
      const lead = line.match(/^ */)?.[0].length ?? 0;
      return line.slice(Math.min(lead, indent.length));
    });
    const replacement = changed.join("\n");
    if (replacement === value.slice(blockStart, blockEnd)) return true;
    ta.setSelectionRange(blockStart, blockEnd);
    insertText(ta, replacement);
    ta.setSelectionRange(blockStart, blockStart + replacement.length);
    return true;
  }

  if (e.key === "Enter" && !e.shiftKey) {
    const lineStart = lineStartOf(value, start);
    const before = value.slice(lineStart, start);
    const lead = before.match(/^[ \t]*/)?.[0] ?? "";
    const trimmed = before.trimEnd();
    const extra = trimmed && openers.includes(trimmed[trimmed.length - 1]) ? indent : "";
    if (!lead && !extra) return false;
    e.preventDefault();
    insertText(ta, `\n${lead}${extra}`);
    return true;
  }
  return false;
}
