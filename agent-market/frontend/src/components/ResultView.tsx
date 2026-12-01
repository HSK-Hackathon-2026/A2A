// Smart rendering of agent results: images, search hits, translations, summaries, conversions, generic JSON.
import { useState, type ReactNode } from "react";
import { prettyJson } from "../lib/format";
import { useSystem } from "../lib/system";

type Obj = Record<string, unknown>;

function isObj(v: unknown): v is Obj {
  return typeof v === "object" && v !== null && !Array.isArray(v);
}

const LANG_NAMES: Record<string, string> = {
  ko: "Korean",
  en: "English",
  ja: "Japanese",
  zh: "Chinese",
  es: "Spanish",
  fr: "French",
  de: "German",
  vi: "Vietnamese",
};

function langName(code: unknown): string {
  const c = String(code ?? "");
  return LANG_NAMES[c] ? `${LANG_NAMES[c]} (${c})` : c || "?";
}

/** Prefer a same-origin path for media served by this backend (works behind the Vite proxy too). */
function useMediaSrc(): (url: string) => string {
  const { publicUrl } = useSystem();
  return (url: string) => {
    try {
      const u = new URL(url, window.location.origin);
      const pub = new URL(publicUrl, window.location.origin);
      if (u.pathname.startsWith("/media/") && (u.host === pub.host || u.hostname === "localhost")) return u.pathname;
    } catch {
      // keep the original URL
    }
    return url;
  };
}

function safeDecode(url: string): string {
  try {
    return decodeURI(url);
  } catch {
    return url;
  }
}

function isSafeHttp(url: unknown): url is string {
  return typeof url === "string" && /^https?:\/\//i.test(url);
}

export function JsonBlock({ value, maxHeight }: { value: unknown; maxHeight?: number }) {
  return (
    <pre className="json-block" style={maxHeight ? { maxHeight } : undefined}>
      {typeof value === "string" ? value : prettyJson(value)}
    </pre>
  );
}

function RawToggle({ value }: { value: unknown }) {
  const [open, setOpen] = useState(false);
  return (
    <div className="raw-toggle">
      <button type="button" className="link-btn" aria-expanded={open} onClick={() => setOpen((v) => !v)}>
        {open ? "▾ Hide raw JSON" : "▸ Show raw JSON"}
      </button>
      {open && <JsonBlock value={value} maxHeight={320} />}
    </div>
  );
}

function ImageResult({ r, compact }: { r: Obj; compact?: boolean }) {
  const src = useMediaSrc();
  const spec = isObj(r.spec) ? r.spec : {};
  const title = typeof spec.title === "string" ? spec.title : String(r.prompt ?? "Generated image");
  return (
    <figure className={compact ? "result-image compact" : "result-image"}>
      <a href={src(String(r.image_url))} target="_blank" rel="noopener noreferrer" title="View full size">
        <img src={src(String(r.image_url))} alt={title} loading="lazy" />
      </a>
      <figcaption>
        <strong>{title}</strong>
        {typeof spec.subtitle === "string" && <span> · {spec.subtitle}</span>}
        <span className="muted">
          {" "}
          · {String(r.width ?? "?")}×{String(r.height ?? "?")} · {String(r.quality ?? "")} · {String(r.engine ?? "")}
        </span>
        {isSafeHttp(r.png_url) && (
          <>
            {" "}
            ·{" "}
            <a href={src(r.png_url)} target="_blank" rel="noopener noreferrer">
              PNG
            </a>
          </>
        )}
      </figcaption>
    </figure>
  );
}

function SearchResult({ r, compact }: { r: Obj; compact?: boolean }) {
  const results = (Array.isArray(r.results) ? r.results : []).filter(isObj);
  const shown = compact ? results.slice(0, 3) : results;
  return (
    <div className="result-search">
      <p className="result-meta">
        {results.length} {results.length === 1 ? "result" : "results"} for ‘{String(r.query ?? "")}’ · <span className="muted">{String(r.source ?? "")}</span>
      </p>
      <ol className="search-list">
        {shown.map((it, i) => (
          <li key={i}>
            {isSafeHttp(it.url) ? (
              <a href={it.url} target="_blank" rel="noopener noreferrer" className="search-title">
                {String(it.title ?? it.url)}
              </a>
            ) : (
              <span className="search-title">{String(it.title ?? "")}</span>
            )}
            {it.snippet || it.extract ? <p className="search-snippet">{String(it.extract || it.snippet)}</p> : null}
            {isSafeHttp(it.url) && <span className="search-url">{safeDecode(it.url)}</span>}
          </li>
        ))}
      </ol>
      {compact && results.length > shown.length && <p className="muted small">+{results.length - shown.length} more</p>}
    </div>
  );
}

function TranslationResult({ r }: { r: Obj }) {
  return (
    <div className="result-translation">
      <p className="result-meta">
        {langName(r.source_lang)} → <strong>{langName(r.target_lang)}</strong>
        <span className="muted"> · {String(r.engine ?? "")}</span>
      </p>
      <blockquote className="translation-text" lang={String(r.target_lang ?? "")}>
        {String(r.translation ?? "")}
      </blockquote>
      {typeof r.note === "string" && <p className="muted small">{r.note}</p>}
    </div>
  );
}

function SummaryResult({ r }: { r: Obj }) {
  return (
    <div className="result-summary">
      <p className="result-meta">
        Summary <span className="muted">· source {String(r.chars ?? "?")} chars · {String(r.engine ?? "")}</span>
      </p>
      <div className="summary-text">{String(r.summary ?? "")}</div>
    </div>
  );
}

function ConversionResult({ r }: { r: Obj }) {
  return (
    <div className="result-conversion">
      <span className="conv-from">
        {String(r.value)} {String(r.from)}
      </span>
      <span className="conv-arrow" aria-hidden="true">
        →
      </span>
      <span className="conv-to">
        {String(r.result)} {String(r.to)}
      </span>
    </div>
  );
}

function inlineValue(v: unknown): string {
  if (v === null || v === undefined) return "—";
  if (Array.isArray(v)) {
    return v
      .map((x) => (isObj(x) ? Object.values(x).map((y) => String(y)).join(" × ") : String(x)))
      .join(", ");
  }
  if (isObj(v)) return JSON.stringify(v);
  return String(v);
}

function KeyValueResult({ r }: { r: Obj }) {
  return (
    <dl className="result-kv">
      {Object.entries(r).map(([k, v]) => (
        <div key={k} className="kv">
          <dt>{k}</dt>
          <dd>{inlineValue(v)}</dd>
        </div>
      ))}
    </dl>
  );
}

function isFlatish(r: Obj): boolean {
  const entries = Object.entries(r);
  return (
    entries.length > 0 &&
    entries.length <= 14 &&
    entries.every(([, v]) => !isObj(v) && (!Array.isArray(v) || v.length <= 12))
  );
}

export function ResultView({ result, compact }: { result: unknown; compact?: boolean }) {
  if (result === null || result === undefined) return <p className="muted">No result</p>;
  if (typeof result === "string" || typeof result === "number" || typeof result === "boolean") {
    return <div className="result-text">{String(result)}</div>;
  }
  if (!isObj(result)) return <JsonBlock value={result} maxHeight={compact ? 220 : 420} />;

  let body: ReactNode = null;
  if (typeof result.image_url === "string") body = <ImageResult r={result} compact={compact} />;
  else if (Array.isArray(result.results)) body = <SearchResult r={result} compact={compact} />;
  else if (typeof result.translation === "string") body = <TranslationResult r={result} />;
  else if (typeof result.summary === "string") body = <SummaryResult r={result} />;
  else if ("result" in result && "from" in result && "to" in result) body = <ConversionResult r={result} />;
  else if (isFlatish(result)) body = <KeyValueResult r={result} />;
  else return <JsonBlock value={result} maxHeight={compact ? 220 : 420} />;

  return (
    <div className="result-view">
      {body}
      {!compact && <RawToggle value={result} />}
    </div>
  );
}
