// /standards/mandatepay — the MandatePay specification rendered from GET /api/v1/standards/mandatepay,
// with a table of contents built from the `##` / `###` headings.
import { useEffect, useMemo, useState } from "react";
import { Link, useLocation } from "react-router-dom";
import { api } from "../api";
import { MarkdownDoc } from "../components/Markdown";
import { Alert, Badge, Button, CopyButton, LinkButton, PageLoader, cx } from "../components/ui";
import { useAsync, useDocumentTitle } from "../lib/hooks";
import { renderMarkdownDoc, type TocItem } from "../lib/markdown";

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
  useDocumentTitle("MandatePay 표준");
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
          <p className="eyebrow">결제 표준 · Payment extension</p>
          <h1>MandatePay</h1>
          <p className="page-sub">
            MCP(프로토콜)와 OpenAI 호환 API 에 공통으로 쓰는 호출 단위 결제 확장입니다. x402 v2 호환 PaymentRequired 와 HSP Cart / Payment Mandate
            를 그대로 싣고, 지갑 서명 전에 지출 정책 가드를 거치도록 규정합니다.
          </p>
          {spec.data && (
            <div className="spec-badges">
              <code className="mp-identifier">{spec.data.identifier}</code>
              <Badge tone="accent">v{spec.data.version}</Badge>
              {draft && <Badge tone="warning">초안 작성 중</Badge>}
            </div>
          )}
        </div>
        <div className="page-head-actions">
          {spec.data && <CopyButton text={spec.data.markdown} label="Markdown 복사" />}
          <LinkButton to="/integrations" variant="secondary" size="sm">
            MCP · API 연동
          </LinkButton>
        </div>
      </header>

      {spec.loading && !spec.data ? (
        <PageLoader label="명세를 불러오는 중…" />
      ) : spec.error || !doc ? (
        <Alert tone="danger" title="명세를 불러오지 못했습니다">
          {spec.error}
        </Alert>
      ) : (
        <div className={cx("spec-layout", toc.length === 0 && "no-toc")}>
          {toc.length > 0 && (
            <nav className="spec-toc" aria-label="목차">
              <p className="spec-toc-title">목차</p>
              <Toc toc={toc} active={active} />
            </nav>
          )}
          <article className="spec-body card">
            {toc.length > 0 && (
              <div className="spec-toc-mobile">
                <Button size="sm" variant="secondary" aria-expanded={tocOpen} onClick={() => setTocOpen((v) => !v)}>
                  {tocOpen ? "▾ 목차 닫기" : "▸ 목차 열기"}
                </Button>
                {tocOpen && (
                  <nav aria-label="목차 (모바일)">
                    <Toc toc={toc} active={active} onNavigate={() => setTocOpen(false)} />
                  </nav>
                )}
              </div>
            )}
            {draft && (
              <Alert tone="info" title="명세 문서를 준비하고 있습니다">
                전체 명세(docs/standards/MandatePay-v0.1.md)가 아직 게시되지 않았습니다. 요약은 <Link to="/integrations#mandatepay">연동 페이지</Link> 를
                참고하세요.
              </Alert>
            )}
            <MarkdownDoc html={doc.html} />
          </article>
        </div>
      )}
    </div>
  );
}
