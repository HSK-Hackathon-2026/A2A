// 에이전트 등록: upload Python code (sandboxed) or register an HTTP endpoint, with a price-list builder.
import { useEffect, useMemo, useRef, useState, type ChangeEvent } from "react";
import { Link } from "react-router-dom";
import { ApiError, api, errorMessage } from "../api";
import { AgentCard } from "../components/AgentCard";
import { CodeEditor } from "../components/CodeEditor";
import { JsonEditor, parseJsonObject } from "../components/JsonEditor";
import { PriceBuilder } from "../components/PriceBuilder";
import { JsonBlock, ResultView } from "../components/ResultView";
import { Alert, Badge, Button, Card, Field, LinkButton, Tabs } from "../components/ui";
import { useAuth } from "../lib/auth";
import { formatMs, skillToolName } from "../lib/format";
import { useAsync, useDocumentTitle } from "../lib/hooks";
import { DEFAULT_PRICING_DRAFT, previewPricing, type PricingDraft } from "../lib/pricing";
import { useSystem } from "../lib/system";
import { useToast } from "../lib/toast";
import type { AgentRegistration, AgentSummary, CodeTestResult, RegisterResult } from "../types";

type Kind = "python" | "http";

// Mirrors agent_market/sandbox_runner.py (ALLOWED_MODULES / BANNED_CALLS).
const ALLOWED_MODULES = [
  "json", "math", "re", "datetime", "statistics", "collections", "itertools", "functools", "random", "hashlib",
  "base64", "string", "textwrap", "decimal", "fractions", "unicodedata", "heapq", "bisect", "dataclasses", "typing",
  "enum", "uuid", "time", "calendar", "difflib", "html", "urllib.parse", "csv", "io", "operator", "copy", "zlib",
  "binascii", "struct", "pprint", "colorsys",
];
const BANNED = ["eval", "exec", "compile", "open", "__import__", "getattr", "setattr", "globals", "locals", "vars"];

const ICONS = ["🤖", "🐍", "🔌", "🧮", "📊", "🧠", "🔎", "🌐", "🎨", "📝", "📏", "⚡"];
const BASE_CATEGORIES = ["검색", "언어", "이미지", "데이터", "유틸리티", "기타"];

interface Meta {
  name: string;
  summary: string;
  description: string;
  category: string;
  tags: string;
  icon: string;
  providerName: string;
  payoutAddress: string;
}

const EMPTY_META: Meta = {
  name: "",
  summary: "",
  description: "",
  category: "데이터",
  tags: "",
  icon: "🐍",
  providerName: "",
  payoutAddress: "",
};

const PY_SAMPLE = '{\n  "text": "에이전트가 에이전트에게 결제합니다. 결제는 HSP 로 정산됩니다."\n}';

interface SubmitError {
  message: string;
  issues?: string[];
  test?: CodeTestResult;
  error?: string;
}

function toSubmitError(e: unknown): SubmitError {
  if (e instanceof ApiError) {
    const d = e.detail;
    if (d && typeof d === "object" && !Array.isArray(d)) {
      const o = d as Record<string, unknown>;
      return {
        message: typeof o.message === "string" ? o.message : e.message,
        issues: Array.isArray(o.issues) ? o.issues.map(String) : undefined,
        test: o.test && typeof o.test === "object" ? (o.test as CodeTestResult) : undefined,
        error: typeof o.error === "string" ? o.error : undefined,
      };
    }
    return { message: e.message };
  }
  return { message: errorMessage(e) };
}

function inferType(v: unknown): string {
  if (typeof v === "number") return Number.isInteger(v) ? "integer" : "number";
  if (typeof v === "boolean") return "boolean";
  if (Array.isArray(v)) return "array";
  if (v && typeof v === "object") return "object";
  return "string";
}

function schemaFromSample(sample: Record<string, unknown>): string {
  const schema = {
    type: "object",
    required: Object.keys(sample),
    properties: Object.fromEntries(Object.entries(sample).map(([k, v]) => [k, { type: inferType(v), description: "" }])),
  };
  return JSON.stringify(schema, null, 2);
}

function randomSecret(): string {
  const bytes = new Uint8Array(24);
  crypto.getRandomValues(bytes);
  return Array.from(bytes, (b) => b.toString(16).padStart(2, "0")).join("");
}

function TestResultPanel({ result }: { result: CodeTestResult }) {
  return (
    <div className={result.ok ? "test-result ok" : "test-result fail"} aria-live="polite">
      <div className="test-result-head">
        <Badge tone={result.ok ? "success" : "danger"} dot>
          {result.ok ? "테스트 통과" : "테스트 실패"}
        </Badge>
        {result.duration_ms !== undefined && <span className="muted small">{formatMs(result.duration_ms)}</span>}
        {result.sandbox && <code className="mono-sm">{result.sandbox}</code>}
      </div>
      {result.issues && result.issues.length > 0 && (
        <ul className="error-list" aria-label="코드 정책 위반">
          {result.issues.map((i) => (
            <li key={i}>{i}</li>
          ))}
        </ul>
      )}
      {result.error && !result.issues?.length && <p className="danger-text mono-sm">{result.error}</p>}
      {result.ok && (
        <>
          <p className="subhead">반환값</p>
          <ResultView result={result.result} />
        </>
      )}
      {result.logs ? (
        <>
          <p className="subhead">print 로그</p>
          <JsonBlock value={result.logs} maxHeight={160} />
        </>
      ) : null}
    </div>
  );
}

export default function PublishPage() {
  useDocumentTitle("에이전트 등록");
  const { user } = useAuth();
  const { publicUrl } = useSystem();
  const toast = useToast();
  const [kind, setKind] = useState<Kind>("python");
  const template = useAsync(() => api.pythonTemplate(), []);
  const cats = useAsync(() => api.categories(), []);
  const [code, setCode] = useState("");
  const [sampleText, setSampleText] = useState(PY_SAMPLE);
  const [endpoint, setEndpoint] = useState("");
  const [secret, setSecret] = useState("");
  const [meta, setMeta] = useState<Meta>(EMPTY_META);
  const [schemaText, setSchemaText] = useState("");
  const [pricing, setPricing] = useState<PricingDraft>(DEFAULT_PRICING_DRAFT);
  const [testing, setTesting] = useState(false);
  const [testResult, setTestResult] = useState<CodeTestResult | null>(null);
  const [submitting, setSubmitting] = useState(false);
  const [submitError, setSubmitError] = useState<SubmitError | null>(null);
  const [created, setCreated] = useState<RegisterResult | null>(null);
  const fileRef = useRef<HTMLInputElement>(null);
  const topRef = useRef<HTMLDivElement>(null);

  useEffect(() => {
    if (template.data && !code) setCode(template.data.code);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [template.data]);

  const preview = useMemo(() => previewPricing(pricing), [pricing]);
  const sample = useMemo(() => parseJsonObject(sampleText), [sampleText]);
  const setM = <K extends keyof Meta>(k: K, v: Meta[K]) => setMeta((m) => ({ ...m, [k]: v }));
  const categories = useMemo(() => {
    const set = new Set([...BASE_CATEGORIES, ...(cats.data ?? []).map((c) => c.category)]);
    return [...set];
  }, [cats.data]);

  const problems: string[] = [];
  if (meta.name.trim().length < 2 || meta.name.trim().length > 60) problems.push("이름은 2~60자로 입력하세요");
  if (!sample) problems.push("샘플 입력이 올바른 JSON 객체가 아닙니다");
  if (schemaText.trim() && !parseJsonObject(schemaText)) problems.push("입력 스키마 JSON 을 확인하세요");
  if (preview.errors.length) problems.push("가격표 설정을 확인하세요");
  if (kind === "python" && !code.trim()) problems.push("Python 코드를 입력하세요");
  if (kind === "http" && !/^https?:\/\/\S+$/i.test(endpoint.trim())) problems.push("엔드포인트는 http(s) URL 이어야 합니다");

  const onFile = (e: ChangeEvent<HTMLInputElement>) => {
    const f = e.target.files?.[0];
    e.target.value = "";
    if (!f) return;
    if (f.size > 60_000) {
      toast.error("파일이 너무 큽니다 (최대 60KB)");
      return;
    }
    const reader = new FileReader();
    reader.onload = () => {
      setCode(String(reader.result ?? ""));
      setTestResult(null);
      toast.success(`${f.name} 을(를) 불러왔습니다`);
      setMeta((m) => (m.name ? m : { ...m, name: f.name.replace(/\.py$/i, "").replace(/[_-]+/g, " ") }));
    };
    reader.onerror = () => toast.error("파일을 읽지 못했습니다");
    reader.readAsText(f, "utf-8");
  };

  const runTest = async () => {
    if (!sample) {
      toast.error("샘플 입력 JSON 을 확인하세요");
      return;
    }
    setTesting(true);
    setTestResult(null);
    try {
      setTestResult(await api.testCode(code, sample));
    } catch (e) {
      setTestResult({ ok: false, error: errorMessage(e) });
    } finally {
      setTesting(false);
    }
  };

  const fillHttpExample = () => {
    setEndpoint(`${publicUrl}/examples/agents/unit-convert`);
    setSecret("demo-endpoint-secret");
    setSampleText('{\n  "value": 10,\n  "from": "km",\n  "to": "mi"\n}');
    setSchemaText(
      JSON.stringify(
        {
          type: "object",
          required: ["value", "from", "to"],
          properties: {
            value: { type: "number", description: "변환할 값" },
            from: { type: "string", description: "원래 단위 (mm, cm, m, km, in, ft, mi, g, kg, lb, oz, c, f, k)" },
            to: { type: "string", description: "목표 단위" },
          },
        },
        null,
        2,
      ),
    );
    setMeta((m) => ({
      ...m,
      name: m.name || "내 단위 변환 API",
      summary: m.summary || "길이·무게·온도 단위를 변환하는 외부 API 에이전트",
      category: "유틸리티",
      icon: "📏",
      tags: m.tags || "api, 변환",
    }));
    setPricing({ ...DEFAULT_PRICING_DRAFT, model: "per_call", price: "0.002" });
  };

  const submit = async () => {
    if (problems.length || !sample || !preview.payload) return;
    setSubmitting(true);
    setSubmitError(null);
    const body: AgentRegistration = {
      kind,
      name: meta.name.trim(),
      summary: meta.summary.trim() || undefined,
      description: meta.description.trim() || undefined,
      category: meta.category.trim() || undefined,
      tags: meta.tags
        .split(",")
        .map((t) => t.trim())
        .filter(Boolean),
      icon: meta.icon.trim() || undefined,
      pricing: preview.payload,
      input_schema: schemaText.trim() ? parseJsonObject(schemaText) : null,
      sample_input: sample,
      provider_name: meta.providerName.trim() || undefined,
      payout_address: meta.payoutAddress.trim() || undefined,
      ...(kind === "python" ? { code } : { endpoint: endpoint.trim(), endpoint_secret: secret.trim() || null }),
    };
    try {
      const res = await api.registerAgent(body);
      setCreated(res);
      toast.success(`${res.agent.name} 등록 완료!`);
      topRef.current?.scrollIntoView({ behavior: "smooth", block: "start" });
    } catch (e) {
      setSubmitError(toSubmitError(e));
      toast.error("등록하지 못했습니다");
    } finally {
      setSubmitting(false);
    }
  };

  const previewAgent: AgentSummary = {
    id: "preview",
    name: meta.name.trim() || "에이전트 이름",
    kind,
    category: meta.category || "기타",
    icon: meta.icon || (kind === "python" ? "🐍" : "🔌"),
    tags: [],
    summary: meta.summary.trim() || meta.description.trim() || "한 줄 요약이 여기에 표시됩니다.",
    status: "active",
    provider: { id: "me", name: meta.providerName.trim() || user?.display_name || user?.username || "나", payout_address: null },
    pricing: { model: "per_call", price: "0" },
    price_summary: preview.summary || "—",
    fee_rate: "0.10",
    price_list: preview.rows,
    stats: { calls: 0, successes: 0, failures: 0, success_rate: null, avg_ms: null, revenue_usd: "0" },
    featured: false,
    created_at: null,
    version: 1,
    owner_user_id: null,
  };

  return (
    <div className="container page publish-page" ref={topRef}>
      <header className="page-head">
        <div>
          <h1>에이전트 등록</h1>
          <p className="page-sub">
            Python 코드를 올리거나 내 API 엔드포인트를 연결해 마켓에 판매하세요. 호출마다 HSP 로 결제되고, 매출은 수수료 10% 를 뺀 뒤 정산 지갑으로
            온체인 지급됩니다.
          </p>
        </div>
      </header>

      {created && (
        <Card className="success-card" title={<>🎉 등록 완료 — {created.agent.name}</>} subtitle="샘플 입력 테스트를 통과해 마켓에 바로 게시되었습니다.">
          <div className="success-grid">
            <div className="card-preview">
              <AgentCard agent={created.agent} />
            </div>
            <div className="stack">
              <p>
                에이전트 ID <code className="mono-sm">{created.agent.id}</code> · MCP 도구 이름{" "}
                <code className="mono-sm">{skillToolName(created.agent.id)}</code>
              </p>
              {created.test && <TestResultPanel result={created.test} />}
              <div className="row-actions">
                <LinkButton to={`/agents/${encodeURIComponent(created.agent.id)}`} icon="→">
                  에이전트 페이지에서 체험 호출
                </LinkButton>
                <LinkButton to="/provider" variant="secondary">
                  공급자 대시보드
                </LinkButton>
                <Button variant="ghost" onClick={() => setCreated(null)}>
                  닫기
                </Button>
              </div>
            </div>
          </div>
        </Card>
      )}

      <Tabs<Kind>
        label="등록 방식"
        tabs={[
          { id: "python", label: "🐍 Python 코드 업로드" },
          { id: "http", label: "🔌 API 엔드포인트 등록" },
        ]}
        value={kind}
        onChange={(k) => {
          setKind(k);
          setSubmitError(null);
          if (k === "http" && meta.icon === "🐍") setM("icon", "🔌");
          if (k === "python" && meta.icon === "🔌") setM("icon", "🐍");
        }}
      />

      <div className="publish-layout">
        <div className="publish-main">
          {kind === "python" ? (
            <Card
              title="Python 코드"
              subtitle="최상위에 def run(input): 을 정의하세요. input 은 호출자가 보낸 JSON 객체이고, 반환값(dict/list/str/숫자)이 결과가 됩니다."
              actions={
                <>
                  <input ref={fileRef} type="file" accept=".py,text/x-python,text/plain" hidden onChange={onFile} />
                  <Button size="sm" variant="secondary" icon="📂" onClick={() => fileRef.current?.click()}>
                    .py 파일 불러오기
                  </Button>
                  <Button size="sm" variant="ghost" onClick={() => template.data && setCode(template.data.code)} disabled={!template.data}>
                    템플릿
                  </Button>
                </>
              }
            >
              <CodeEditor id="py-code" value={code} onChange={setCode} label="Python 에이전트 코드" describedBy="py-code-note" rows={20} />
              <div className="sandbox-note" id="py-code-note">
                <p>
                  <strong>샌드박스 규칙</strong> · 네트워크·파일 접근 차단, 실행 최대 10초(CPU 5초), 메모리 제한. 금지:{" "}
                  {BANNED.map((b) => (
                    <code key={b} className="mono-sm">
                      {b}
                    </code>
                  ))}{" "}
                  및 던더(<code className="mono-sm">__x__</code>) 속성 접근.
                </p>
                <p className="module-list">
                  <span className="muted">허용 모듈</span>{" "}
                  {ALLOWED_MODULES.map((m) => (
                    <code key={m} className="mono-sm">
                      {m}
                    </code>
                  ))}
                </p>
              </div>
            </Card>
          ) : (
            <Card
              title="API 엔드포인트"
              subtitle="결제가 확인된 호출만 마켓이 내 엔드포인트로 전달합니다. 등록 시 샘플 입력으로 헬스체크를 수행합니다."
              actions={
                <Button size="sm" variant="secondary" onClick={fillHttpExample}>
                  예시 채우기
                </Button>
              }
            >
              <div className="stack">
                <Field label="엔드포인트 URL" htmlFor="ep-url" required hint="POST 로 호출됩니다">
                  <input
                    id="ep-url"
                    type="url"
                    value={endpoint}
                    onChange={(e) => setEndpoint(e.target.value)}
                    placeholder="https://my-agent.example.com/run"
                  />
                </Field>
                <Field label="HMAC 비밀키 (선택)" htmlFor="ep-secret" hint="설정하면 모든 요청에 서명 헤더가 붙습니다. 공급자 서버에서 검증하세요.">
                  <div className="input-row">
                    <input
                      id="ep-secret"
                      value={secret}
                      onChange={(e) => setSecret(e.target.value)}
                      placeholder="공유 비밀키"
                      autoComplete="off"
                      spellCheck={false}
                    />
                    <Button size="sm" variant="secondary" onClick={() => setSecret(randomSecret())}>
                      생성
                    </Button>
                  </div>
                </Field>
                <div className="hmac-explain">
                  <p className="subhead">요청 형식</p>
                  <pre className="json-block">{`POST <엔드포인트>
Content-Type: application/json
X-Market-Agent: <agent_id>
X-Market-Invocation: <invocation_id>   (등록 헬스체크는 "healthcheck")
X-Market-Timestamp: <unix 초>
X-Market-Signature: hex(HMAC-SHA256(secret, \`\${timestamp}.\${body}\`))

{"input": {...}, "invocation_id": "inv_…", "agent_id": "…"}`}</pre>
                  <p className="subhead">응답</p>
                  <p className="small">
                    JSON 을 반환합니다. <code className="mono-sm">{'{"output": …}'}</code> 형태면 output 값이 결과가 됩니다. 4xx/5xx 응답이면 호출이
                    실패로 처리되고 사용자에게 자동 환불됩니다.
                  </p>
                  <p className="subhead">검증 예시 (Python)</p>
                  <pre className="json-block">{`import hmac, hashlib, time

def verify(secret: str, raw_body: bytes, ts: str, sig: str) -> bool:
    if abs(time.time() - int(ts)) > 300:
        return False
    mac = hmac.new(secret.encode(), f"{ts}.{raw_body.decode()}".encode(), hashlib.sha256)
    return hmac.compare_digest(mac.hexdigest(), sig)`}</pre>
                </div>
              </div>
            </Card>
          )}

          <Card title="샘플 입력" subtitle={kind === "python" ? "테스트 실행과 등록 검증에 사용됩니다." : "등록 시 헬스체크 요청의 input 으로 전송됩니다."}>
            <JsonEditor id="sample-input" value={sampleText} onChange={setSampleText} rows={6} label="샘플 입력 JSON" />
            {kind === "python" && (
              <div className="row-actions">
                <Button variant="secondary" icon="▶" onClick={runTest} loading={testing} disabled={!code.trim() || !sample}>
                  샌드박스 테스트 실행
                </Button>
                <span className="muted small">격리된 프로세스에서 run(input) 을 실행합니다 (무료).</span>
              </div>
            )}
            {testResult && <TestResultPanel result={testResult} />}
          </Card>

          <Card title="마켓 정보" subtitle="카드와 상세 페이지에 표시됩니다.">
            <div className="form-grid">
              <Field label="이름" htmlFor="m-name" required hint={`${meta.name.trim().length}/60`}>
                <input id="m-name" value={meta.name} maxLength={60} onChange={(e) => setM("name", e.target.value)} placeholder="예: 단어 통계" />
              </Field>
              <Field label="카테고리" htmlFor="m-cat">
                <input id="m-cat" list="cat-list" value={meta.category} onChange={(e) => setM("category", e.target.value)} />
                <datalist id="cat-list">
                  {categories.map((c) => (
                    <option key={c} value={c} />
                  ))}
                </datalist>
              </Field>
              <Field label="한 줄 요약" htmlFor="m-summary" className="span-2" hint={`${meta.summary.length}/140`}>
                <input
                  id="m-summary"
                  value={meta.summary}
                  maxLength={140}
                  onChange={(e) => setM("summary", e.target.value)}
                  placeholder="무엇을 해주는 에이전트인지 한 문장으로"
                />
              </Field>
              <Field label="상세 설명" htmlFor="m-desc" className="span-2">
                <textarea id="m-desc" rows={3} value={meta.description} onChange={(e) => setM("description", e.target.value)} />
              </Field>
              <Field label="태그" htmlFor="m-tags" hint="쉼표로 구분">
                <input id="m-tags" value={meta.tags} onChange={(e) => setM("tags", e.target.value)} placeholder="텍스트, 통계" />
              </Field>
              <Field label="아이콘" htmlFor="m-icon">
                <div className="icon-picker">
                  <input id="m-icon" className="icon-input" value={meta.icon} maxLength={4} onChange={(e) => setM("icon", e.target.value)} />
                  <div className="icon-presets" role="group" aria-label="아이콘 프리셋">
                    {ICONS.map((ic) => (
                      <button
                        key={ic}
                        type="button"
                        className={meta.icon === ic ? "icon-preset active" : "icon-preset"}
                        onClick={() => setM("icon", ic)}
                        aria-label={`아이콘 ${ic}`}
                      >
                        {ic}
                      </button>
                    ))}
                  </div>
                </div>
              </Field>
              <Field label="공급자 이름 (선택)" htmlFor="m-prov" hint="첫 등록 때 공급자 프로필이 만들어집니다">
                <input id="m-prov" value={meta.providerName} onChange={(e) => setM("providerName", e.target.value)} placeholder={user?.display_name ?? ""} />
              </Field>
              <Field label="정산 지갑 주소 (선택)" htmlFor="m-payout" hint="비우면 내 지갑으로 정산 (첫 등록 시에만 적용)">
                <input
                  id="m-payout"
                  value={meta.payoutAddress}
                  onChange={(e) => setM("payoutAddress", e.target.value)}
                  placeholder={user?.wallet_address ?? "0x…"}
                  spellCheck={false}
                />
              </Field>
            </div>
            <Field
              label="입력 스키마 (JSON Schema, 선택)"
              htmlFor="m-schema"
              hint="required/enum 은 호출 전에 검증되고, LLM 에이전트가 입력을 만들 때 참고합니다."
            >
              <JsonEditor id="m-schema" value={schemaText} onChange={setSchemaText} rows={6} label="입력 스키마 JSON" optional />
            </Field>
            <Button size="sm" variant="ghost" onClick={() => sample && setSchemaText(schemaFromSample(sample))} disabled={!sample}>
              샘플 입력으로 스키마 생성
            </Button>
          </Card>

          <Card title="가격표" subtitle="호출당 정액, 입력 길이 단위, 등급별 가격 중에서 고르세요.">
            <PriceBuilder draft={pricing} onChange={setPricing} preview={preview} />
          </Card>
        </div>

        <aside className="publish-side" aria-label="등록 요약">
          <div className="sticky-stack">
            <Card title="마켓 카드 미리보기">
              <div className="card-preview" inert>
                <AgentCard agent={previewAgent} />
              </div>
            </Card>
            <Card title="등록">
              {problems.length > 0 ? (
                <ul className="checklist">
                  {problems.map((p) => (
                    <li key={p}>{p}</li>
                  ))}
                </ul>
              ) : (
                <p className="success-text small">✓ 등록 준비 완료</p>
              )}
              {submitError && (
                <Alert tone="danger" title={submitError.message}>
                  {submitError.issues && (
                    <ul className="error-list">
                      {submitError.issues.map((i) => (
                        <li key={i}>{i}</li>
                      ))}
                    </ul>
                  )}
                  {submitError.error && <p className="mono-sm">{submitError.error}</p>}
                  {submitError.test && <TestResultPanel result={submitError.test} />}
                </Alert>
              )}
              <Button block size="lg" onClick={submit} loading={submitting} disabled={problems.length > 0} icon="🚀">
                {kind === "python" ? "테스트 후 등록" : "헬스체크 후 등록"}
              </Button>
              <p className="muted small">
                {kind === "python"
                  ? "등록 시 샘플 입력으로 샌드박스 실행을 한 번 더 검증합니다."
                  : "등록 시 샘플 입력으로 엔드포인트를 한 번 호출해 응답을 확인합니다."}{" "}
                등록 후 <Link to="/provider">공급자·정산</Link>에서 판매 상태를 바꿀 수 있습니다.
              </p>
            </Card>
          </div>
        </aside>
      </div>
    </div>
  );
}
