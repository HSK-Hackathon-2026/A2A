// /standards/mandatepay — the MandatePay specification rendered from GET /api/v1/standards/mandatepay,
// with a table of contents built from the `##` / `###` headings.
import { useEffect, useMemo, useState } from "react";
import { Link, useLocation } from "react-router-dom";
import { api } from "../api";
import { MarkdownDoc } from "../components/Markdown";
import { Alert, Badge, Button, CopyButton, LinkButton, PageLoader, cx } from "../components/ui";
import { useAsync, useDocumentTitle } from "../lib/hooks";
import { renderMarkdownDoc, type TocItem } from "../lib/markdown";
import { useSystem } from "../lib/system";

/** Highlights the TOC entry of the section currently at the top of the viewport. */
function useActiveHeading(toc: TocItem[]): string | null {
  const [active, setActive] = useState<string | null>(null);
  useEffect(() => {
    if (!toc.length || typeof IntersectionObserver === "undefined") return;
    const els = toc.map((t) => document.getElementById(t.id)).filter((e): e is HTMLElement => !!e);
    if (!els.length) return;
    const visible = new Map<string, boolean>();
    const io = new IntersectionObserver(
      (entries) => {
        for (const e of entries) visible.set(e.target.id, e.isIntersecting);
        const first = els.find((el) => visible.get(el.id));
        if (first) setActive(first.id);
      },
      { rootMargin: "-70px 0px -65% 0px", threshold: 0 },
    );
    els.forEach((el) => io.observe(el));
    return () => io.disconnect();
  }, [toc]);
  return active;
}

function Toc({ toc, active, onNavigate }: { toc: TocItem[]; active: string | null; onNavigate?: () => void }) {
  return (
    <ol className="toc-list">
      {toc.map((t) => (
        <li key={t.id} className={cx(`toc-d${t.depth}`, active === t.id && "active")}>
          <a href={`#${t.id}`} onClick={onNavigate} aria-current={active === t.id ? "location" : undefined}>
            {t.text}
          </a>
        </li>
      ))}
    </ol>
  );
}

export default function StandardsPage() {
  useDocumentTitle("MandatePay standard");
  const { payment } = useSystem();
  const spec = useAsync(() => api.mandatepaySpec(), []);
  const location = useLocation();
  const [tocOpen, setTocOpen] = useState(false);
  const doc = useMemo(() => (spec.data ? renderMarkdownDoc(spec.data.markdown) : null), [spec.data]);
  const toc = doc?.toc ?? [];
  const active = useActiveHeading(toc);
  const draft = !!spec.data && spec.data.markdown.trim().length < 400;

  // deep links (#sec-…) work once the document has rendered
  useEffect(() => {
    if (!doc || !location.hash) return;
    const t = window.setTimeout(() => {
      const el = document.getElementById(decodeURIComponent(location.hash.slice(1)));
      el?.scrollIntoView({ block: "start" });
    }, 30);
    return () => window.clearTimeout(t);
  }, [doc, location.hash]);

  return (
    <div className="container page standards-page">
      <header className="page-head">
        <div>
          <p className="eyebrow">Payment standard · Protocol extension</p>
          <h1>MandatePay</h1>
          <p className="page-sub">
            A per-call payment extension shared by A2A (agent-to-agent delegation), MCP (protocol) and the OpenAI-compatible API. Its x402
            v2-compatible PaymentRequired describes an HSP order opened through HSP's Agentic Payment MCP; the payer runs the pre-signature checks and
            its Spend Guard policy before the wallet signs an EIP-3009 authorization, and HSP settles {payment.coin ?? "USDC"} on {payment.name}. On A2A
            it travels in the payment status keys of the A2A x402 extension.
          </p>
          {spec.data && (
            <div className="spec-badges">
              <code className="mp-identifier">{spec.data.identifier}</code>
              <Badge tone="accent">v{spec.data.version}</Badge>
              {draft && <Badge tone="warning">Draft in progress</Badge>}
            </div>
          )}
        </div>
        <div className="page-head-actions">
          {spec.data && <CopyButton text={spec.data.markdown} label="Copy Markdown" />}
          <LinkButton to="/integrations" variant="secondary" size="sm">
            A2A · MCP · API integrations
          </LinkButton>
        </div>
      </header>

      {spec.loading && !spec.data ? (
        <PageLoader label="Loading the specification…" />
      ) : spec.error || !doc ? (
        <Alert tone="danger" title="Couldn't load the specification">
          {spec.error}
        </Alert>
      ) : (
        <div className={cx("spec-layout", toc.length === 0 && "no-toc")}>
          {toc.length > 0 && (
            <nav className="spec-toc" aria-label="Contents">
              <p className="spec-toc-title">Contents</p>
              <Toc toc={toc} active={active} />
            </nav>
          )}
          <article className="spec-body card">
            {toc.length > 0 && (
              <div className="spec-toc-mobile">
                <Button size="sm" variant="secondary" aria-expanded={tocOpen} onClick={() => setTocOpen((v) => !v)}>
                  {tocOpen ? "▾ Hide contents" : "▸ Show contents"}
                </Button>
                {tocOpen && (
                  <nav aria-label="Contents (mobile)">
                    <Toc toc={toc} active={active} onNavigate={() => setTocOpen(false)} />
                  </nav>
                )}
              </div>
            )}
            {draft && (
              <Alert tone="info" title="The specification is being prepared">
                The full specification (docs/standards/MandatePay-v0.2.md) hasn't been published yet. See the{" "}
                <Link to="/integrations#mandatepay">Integrations page</Link> for a summary.
              </Alert>
            )}
            <MarkdownDoc html={doc.html} />
          </article>
        </div>
      )}
    </div>
  );
}
