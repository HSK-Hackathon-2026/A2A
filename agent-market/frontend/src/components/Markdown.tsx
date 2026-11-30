import { useEffect, useMemo, useRef, type RefObject } from "react";
import { copyText } from "../lib/hooks";
import { renderMarkdown } from "../lib/markdown";

function markBroken(img: HTMLImageElement): void {
  if (img.dataset.broken) return;
  img.dataset.broken = "1";
  const note = document.createElement("span");
  note.className = "md-img-broken";
  note.textContent = `🖼️ 이미지를 불러오지 못했습니다${img.alt ? ` — ${img.alt}` : ""}`;
  img.replaceWith(note);
}

/** Broken images (e.g. hallucinated URLs) become a short note instead of a broken icon. */
function useBrokenImages(ref: RefObject<HTMLElement | null>, html: string): void {
  useEffect(() => {
    const el = ref.current;
    if (!el) return;
    el.querySelectorAll("img").forEach((img) => {
      if (img.complete && img.naturalWidth === 0) markBroken(img);
    });
    const onError = (e: Event) => {
      if (e.target instanceof HTMLImageElement) markBroken(e.target);
    };
    el.addEventListener("error", onError, true);
    return () => el.removeEventListener("error", onError, true);
  }, [ref, html]);
}

/** Wraps tables for horizontal scrolling and gives code blocks a language label and a copy button. */
function useDocEnhancements(ref: RefObject<HTMLElement | null>, html: string): void {
  useEffect(() => {
    const el = ref.current;
    if (!el) return;
    el.querySelectorAll("table").forEach((table) => {
      if (table.parentElement?.classList.contains("md-table")) return;
      const wrap = document.createElement("div");
      wrap.className = "md-table";
      table.replaceWith(wrap);
      wrap.appendChild(table);
    });
    const timers: number[] = [];
    el.querySelectorAll("pre").forEach((pre) => {
      if (pre.parentElement?.classList.contains("md-code")) return;
      const code = pre.querySelector("code");
      const lang = /language-([\w+#.-]+)/.exec(code?.className ?? "")?.[1] ?? null;
      const wrap = document.createElement("div");
      wrap.className = "md-code";
      const bar = document.createElement("div");
      bar.className = "md-code-bar";
      const label = document.createElement("span");
      label.className = "md-code-lang";
      label.textContent = lang ?? "code";
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = "md-code-copy";
      btn.textContent = "복사";
      btn.setAttribute("aria-label", `${lang ?? "코드"} 블록 복사`);
      btn.addEventListener("click", async () => {
        const ok = await copyText(code?.textContent ?? pre.textContent ?? "");
        btn.textContent = ok ? "복사됨" : "복사 실패";
        timers.push(window.setTimeout(() => (btn.textContent = "복사"), 1500));
      });
      bar.append(label, btn);
      pre.replaceWith(wrap);
      wrap.append(bar, pre);
    });
    return () => timers.forEach((t) => window.clearTimeout(t));
  }, [ref, html]);
}

/** Renders LLM markdown through marked + DOMPurify. Broken images (e.g. hallucinated URLs) become a short note. */
export function Markdown({ content, className }: { content: string; className?: string }) {
  const html = useMemo(() => renderMarkdown(content), [content]);
  const ref = useRef<HTMLDivElement>(null);
  useBrokenImages(ref, html);
  return <div ref={ref} className={["md", className].filter(Boolean).join(" ")} dangerouslySetInnerHTML={{ __html: html }} />;
}

/**
 * Long-form document view for HTML produced by `renderMarkdownDoc` (already sanitized):
 * scrollable tables, labelled code blocks with copy buttons, heading anchors.
 */
export function MarkdownDoc({ html, className }: { html: string; className?: string }) {
  const ref = useRef<HTMLDivElement>(null);
  useBrokenImages(ref, html);
  useDocEnhancements(ref, html);
  return <div ref={ref} className={["md", "md-doc", className].filter(Boolean).join(" ")} dangerouslySetInnerHTML={{ __html: html }} />;
}
