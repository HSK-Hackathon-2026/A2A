import DOMPurify from "dompurify";
import { Marked, marked } from "marked";

let hooked = false;

function escapeHtml(s: string): string {
  return s.replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[c] ?? c);
}

function purifierReady(): boolean {
  return typeof DOMPurify.sanitize === "function" && DOMPurify.isSupported !== false;
}

function ensureHooks(): void {
  if (hooked) return;
  hooked = true;
  DOMPurify.addHook("afterSanitizeAttributes", (node) => {
    const href = node.tagName === "A" ? node.getAttribute("href") : null;
    // external links open in a new tab; in-page anchors (#section) stay in place
    if (href && !href.startsWith("#")) {
      node.setAttribute("target", "_blank");
      node.setAttribute("rel", "noopener noreferrer");
    }
    if (node.tagName === "IMG") {
      node.setAttribute("loading", "lazy");
      node.setAttribute("decoding", "async");
    }
  });
}

/**
 * CommonMark cannot close `**` when the closing run follows punctuation and precedes a letter,
 * which is very common in Korean (e.g. a particle written right after `**"Thank you"**`). Convert such bold spans to
 * <strong> outside code; the result is sanitized by DOMPurify afterwards.
 */
function fixCjkEmphasis(md: string): string {
  return md
    .split(/(```[\s\S]*?```|`[^`\n]*`)/g)
    .map((part, i) => (i % 2 === 1 ? part : part.replace(/\*\*(?=\S)([^*\n]*?\S)\*\*/g, "<strong>$1</strong>")))
    .join("");
}

function sanitize(html: string): string {
  return DOMPurify.sanitize(html, { USE_PROFILES: { html: true } });
}

/** Markdown → sanitized HTML (assistant messages from the LLM are untrusted). */
export function renderMarkdown(md: string): string {
  // Never inject unsanitized HTML: without a working sanitizer, show the text escaped.
  if (!purifierReady()) return `<p>${escapeHtml(md ?? "").replace(/\n/g, "<br>")}</p>`;
  ensureHooks();
  const html = marked.parse(fixCjkEmphasis(md ?? ""), { async: false, gfm: true, breaks: true });
  return sanitize(html);
}

// ------------------------------------------------------------------ documents (headings with anchors + TOC)
export interface TocItem {
  id: string;
  text: string;
  depth: number;
}

const ENTITIES: Record<string, string> = { "&amp;": "&", "&lt;": "<", "&gt;": ">", "&quot;": '"', "&#39;": "'" };

function plainText(html: string): string {
  return html
    .replace(/<[^>]*>/g, "")
    .replace(/&(amp|lt|gt|quot|#39);/g, (m) => ENTITIES[m] ?? m)
    .trim();
}

/** Stable, clobbering-safe heading id (`sec-…`), unique within one document. */
function slugify(text: string, used: Map<string, number>): string {
  const base =
    text
      .toLowerCase()
      .replace(/[^\p{L}\p{N}]+/gu, "-")
      .replace(/^-+|-+$/g, "")
      .slice(0, 64) || "section";
  const n = used.get(base) ?? 0;
  used.set(base, n + 1);
  return `sec-${n ? `${base}-${n + 1}` : base}`;
}

/**
 * Long-form markdown (specs, docs) → sanitized HTML whose headings carry ids, plus a table of contents
 * built from `##` / `###` headings. GFM tables and fenced code blocks are supported.
 */
export function renderMarkdownDoc(md: string): { html: string; toc: TocItem[] } {
  if (!purifierReady()) return { html: `<pre>${escapeHtml(md ?? "")}</pre>`, toc: [] };
  ensureHooks();
  const used = new Map<string, number>();
  const toc: TocItem[] = [];
  const doc = new Marked({ gfm: true, breaks: false });
  doc.use({
    renderer: {
      heading({ tokens, depth }) {
        const inner = this.parser.parseInline(tokens);
        const text = plainText(inner);
        const id = slugify(text, used);
        if (depth === 2 || depth === 3) toc.push({ id, text, depth });
        const anchor = depth >= 2 ? `<a class="md-anchor" href="#${id}" aria-label="Link to this section">#</a>` : "";
        return `<h${depth} id="${id}">${inner}${anchor}</h${depth}>\n`;
      },
    },
  });
  const html = doc.parse(fixCjkEmphasis(md ?? ""), { async: false });
  return { html: sanitize(html), toc };
}
