// Incremental text/event-stream parser for POST streams read with fetch + ReadableStream
// (EventSource cannot POST). Follows the WHATWG SSE field rules: `data:` lines are joined with "\n",
// lines starting with ":" are comments (keepalives), a blank line dispatches the event.

export interface SseMessage {
  event: string | null;
  data: string;
  id: string | null;
}

export class SseParser {
  private buf = "";
  private pendingCR = false;

  constructor(
    private readonly onMessage: (m: SseMessage) => void,
    private readonly onComment?: (text: string) => void,
  ) {}

  /** Feed decoded text (any chunking). */
  feed(text: string): void {
    if (!text) return;
    let t = text;
    if (this.pendingCR) {
      // a "\r" that ended the previous chunk: drop a directly following "\n" (one CRLF line break)
      this.pendingCR = false;
      if (t.startsWith("\n")) t = t.slice(1);
    }
    if (t.endsWith("\r")) {
      this.pendingCR = true;
      t = t.slice(0, -1) + "\n";
    }
    this.buf += t.replace(/\r\n?/g, "\n");
    let idx = this.buf.indexOf("\n\n");
    while (idx >= 0) {
      const block = this.buf.slice(0, idx);
      this.buf = this.buf.slice(idx + 2);
      this.dispatch(block);
      idx = this.buf.indexOf("\n\n");
    }
  }

  /** Flush a trailing event that was not terminated by a blank line. */
  end(): void {
    const rest = this.buf;
    this.buf = "";
    if (rest.trim()) this.dispatch(rest);
  }

  private dispatch(block: string): void {
    let event: string | null = null;
    let id: string | null = null;
    const data: string[] = [];
    for (const line of block.split("\n")) {
      if (!line) continue;
      if (line.startsWith(":")) {
        this.onComment?.(line.slice(1).trim());
        continue;
      }
      const colon = line.indexOf(":");
      const field = colon < 0 ? line : line.slice(0, colon);
      let value = colon < 0 ? "" : line.slice(colon + 1);
      if (value.startsWith(" ")) value = value.slice(1);
      if (field === "data") data.push(value);
      else if (field === "event") event = value;
      else if (field === "id") id = value;
    }
    if (data.length) this.onMessage({ event, data: data.join("\n"), id });
  }
}
