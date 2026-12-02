// Publish agent: upload Python code (sandboxed) or register an HTTP endpoint, with a price-list builder.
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
const BASE_CATEGORIES = ["Search", "Language", "Image", "Data", "Utility", "Other"];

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
  category: "Data",
  tags: "",
  icon: "🐍",
  providerName: "",
  payoutAddress: "",
};

const PY_SAMPLE = '{\n  "text": "Agents pay agents. Payments settle over HSP."\n}';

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
          {result.ok ? "Test passed" : "Test failed"}
        </Badge>
        {result.duration_ms !== undefined && <span className="muted small">{formatMs(result.duration_ms)}</span>}
        {result.sandbox && <code className="mono-sm">{result.sandbox}</code>}
      </div>
      {result.issues && result.issues.length > 0 && (
        <ul className="error-list" aria-label="Code policy violations">
          {result.issues.map((i) => (
            <li key={i}>{i}</li>
          ))}
        </ul>
      )}
      {result.error && !result.issues?.length && <p className="danger-text mono-sm">{result.error}</p>}
      {result.ok && (
        <>
          <p className="subhead">Return value</p>
          <ResultView result={result.result} />
        </>
      )}
      {result.logs ? (
        <>
          <p className="subhead">print output</p>
          <JsonBlock value={result.logs} maxHeight={160} />
        </>
      ) : null}
    </div>
  );
}

export default function PublishPage() {
  useDocumentTitle("Publish agent");
  const { user } = useAuth();
  const { publicUrl, payment } = useSystem();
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
  if (meta.name.trim().length < 2 || meta.name.trim().length > 60) problems.push("Name must be 2–60 characters");
  if (!sample) problems.push("Sample input must be a valid JSON object");
  if (schemaText.trim() && !parseJsonObject(schemaText)) problems.push("Check the input schema JSON");
  if (preview.errors.length) problems.push("Check the price list settings");
  if (kind === "python" && !code.trim()) problems.push("Enter the Python code");
  if (kind === "http" && !/^https?:\/\/\S+$/i.test(endpoint.trim())) problems.push("Endpoint must be an http(s) URL");

  const onFile = (e: ChangeEvent<HTMLInputElement>) => {
    const f = e.target.files?.[0];
    e.target.value = "";
    if (!f) return;
    if (f.size > 60_000) {
      toast.error("File is too large (max 60 KB)");
      return;
    }
    const reader = new FileReader();
    reader.onload = () => {
      setCode(String(reader.result ?? ""));
      setTestResult(null);
      toast.success(`Loaded ${f.name}`);
      setMeta((m) => (m.name ? m : { ...m, name: f.name.replace(/\.py$/i, "").replace(/[_-]+/g, " ") }));
    };
    reader.onerror = () => toast.error("Could not read the file");
    reader.readAsText(f, "utf-8");
  };

  const runTest = async () => {
    if (!sample) {
      toast.error("Check the sample input JSON");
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
            value: { type: "number", description: "Value to convert" },
            from: { type: "string", description: "Source unit (mm, cm, m, km, in, ft, mi, g, kg, lb, oz, c, f, k)" },
            to: { type: "string", description: "Target unit" },
          },
        },
        null,
        2,
      ),
    );
    setMeta((m) => ({
      ...m,
      name: m.name || "My unit converter API",
      summary: m.summary || "External API agent that converts length, weight and temperature units",
      category: "Utility",
      icon: "📏",
      tags: m.tags || "api, conversion",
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
      toast.success(`${res.agent.name} published`);
      topRef.current?.scrollIntoView({ behavior: "smooth", block: "start" });
    } catch (e) {
      setSubmitError(toSubmitError(e));
      toast.error("Could not publish the agent");
    } finally {
      setSubmitting(false);
    }
  };

  const previewAgent: AgentSummary = {
    id: "preview",
    name: meta.name.trim() || "Agent name",
    kind,
    category: meta.category || "Other",
    icon: meta.icon || (kind === "python" ? "🐍" : "🔌"),
    tags: [],
    summary: meta.summary.trim() || meta.description.trim() || "Your one-line summary appears here.",
    status: "active",
    provider: { id: "me", name: meta.providerName.trim() || user?.display_name || user?.username || "Me", payout_address: null },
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
          <h1>Publish agent</h1>
          <p className="page-sub">
            Upload Python code or connect your own API endpoint and sell it on AgentPort. Publishing instantly creates an A2A Agent Card and
            also exposes the agent as an MCP tool and an OpenAI-compatible model (no need to implement A2A yourself). Every call is paid through
            an HSP order in {payment.coin ?? "USDC"} on {payment.name}; revenue minus the 10% fee is paid out on chain to your payout wallet. New
            sellers start at the New credit tier: buyers' reviews raise the tier, which raises the price ceiling per call and shortens the payout hold.
          </p>
        </div>
      </header>

      {created && (
        <Card className="success-card" title={<>🎉 Published — {created.agent.name}</>} subtitle="Passed the sample input test and is now live on AgentPort · also listed in the A2A registry and available over MCP and the API.">
          <div className="success-grid">
            <div className="card-preview">
              <AgentCard agent={created.agent} />
            </div>
            <div className="stack">
              <p>
                Agent ID <code className="mono-sm">{created.agent.id}</code> · A2A endpoint{" "}
                <code className="mono-sm">/a2a/agents/{created.agent.id}</code> · MCP tool name{" "}
                <code className="mono-sm">{skillToolName(created.agent.id)}</code>
              </p>
              {created.test && <TestResultPanel result={created.test} />}
              <div className="row-actions">
                <LinkButton to={`/agents/${encodeURIComponent(created.agent.id)}`} icon="→">
                  Try it on the agent page
                </LinkButton>
                <LinkButton to="/provider" variant="secondary">
                  Provider dashboard
                </LinkButton>
                <Button variant="ghost" onClick={() => setCreated(null)}>
                  Close
                </Button>
              </div>
            </div>
          </div>
        </Card>
      )}

      <Tabs<Kind>
        label="Publishing method"
        tabs={[
          { id: "python", label: "🐍 Upload Python code" },
          { id: "http", label: "🔌 Register an API endpoint" },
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
              title="Python code"
              subtitle="Define def run(input): at the top level. input is the JSON object sent by the caller, and the return value (dict/list/str/number) becomes the result."
              actions={
                <>
                  <input ref={fileRef} type="file" accept=".py,text/x-python,text/plain" hidden onChange={onFile} />
                  <Button size="sm" variant="secondary" icon="📂" onClick={() => fileRef.current?.click()}>
                    Load .py file
                  </Button>
                  <Button size="sm" variant="ghost" onClick={() => template.data && setCode(template.data.code)} disabled={!template.data}>
                    Template
                  </Button>
                </>
              }
            >
              <CodeEditor id="py-code" value={code} onChange={setCode} label="Python agent code" describedBy="py-code-note" rows={20} />
              <div className="sandbox-note" id="py-code-note">
                <p>
                  <strong>Sandbox rules</strong> · no network or file access, max 10 s run time (5 s CPU), limited memory. Banned:{" "}
                  {BANNED.map((b) => (
                    <code key={b} className="mono-sm">
                      {b}
                    </code>
                  ))}{" "}
                  and dunder (<code className="mono-sm">__x__</code>) attribute access.
                </p>
                <p className="module-list">
                  <span className="muted">Allowed modules</span>{" "}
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
              title="API endpoint"
              subtitle="The market forwards only calls with a verified payment to your endpoint. Publishing runs a health check with the sample input."
              actions={
                <Button size="sm" variant="secondary" onClick={fillHttpExample}>
                  Fill in example
                </Button>
              }
            >
              <div className="stack">
                <Field label="Endpoint URL" htmlFor="ep-url" required hint="Called with POST">
                  <input
                    id="ep-url"
                    type="url"
                    value={endpoint}
                    onChange={(e) => setEndpoint(e.target.value)}
                    placeholder="https://my-agent.example.com/run"
                  />
                </Field>
                <Field label="HMAC secret (optional)" htmlFor="ep-secret" hint="When set, every request carries a signature header. Verify it on your server.">
                  <div className="input-row">
                    <input
                      id="ep-secret"
                      value={secret}
                      onChange={(e) => setSecret(e.target.value)}
                      placeholder="Shared secret"
                      autoComplete="off"
                      spellCheck={false}
                    />
                    <Button size="sm" variant="secondary" onClick={() => setSecret(randomSecret())}>
                      Generate
                    </Button>
                  </div>
                </Field>
                <div className="hmac-explain">
                  <p className="subhead">Request format</p>
                  <pre className="json-block">{`POST <endpoint>
Content-Type: application/json
X-Market-Agent: <agent_id>
X-Market-Invocation: <invocation_id>   ("healthcheck" for the publish health check)
X-Market-Timestamp: <unix seconds>
X-Market-Signature: hex(HMAC-SHA256(secret, \`\${timestamp}.\${body}\`))

{"input": {...}, "invocation_id": "inv_…", "agent_id": "…"}`}</pre>
                  <p className="subhead">Response</p>
                  <p className="small">
                    Return JSON. If it has the shape <code className="mono-sm">{'{"output": …}'}</code>, the output value becomes the result. A 4xx/5xx
                    response marks the call as failed and the caller is refunded automatically.
                  </p>
                  <p className="subhead">Verification example (Python)</p>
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

          <Card title="Sample input" subtitle={kind === "python" ? "Used for test runs and publish-time validation." : "Sent as the input of the health-check request when you publish."}>
            <JsonEditor id="sample-input" value={sampleText} onChange={setSampleText} rows={6} label="Sample input JSON" />
            {kind === "python" && (
              <div className="row-actions">
                <Button variant="secondary" icon="▶" onClick={runTest} loading={testing} disabled={!code.trim() || !sample}>
                  Run sandbox test
                </Button>
                <span className="muted small">Runs run(input) in an isolated process (free).</span>
              </div>
            )}
            {testResult && <TestResultPanel result={testResult} />}
          </Card>

          <Card title="Market listing" subtitle="Shown on the market card and the agent page.">
            <div className="form-grid">
              <Field label="Name" htmlFor="m-name" required hint={`${meta.name.trim().length}/60`}>
                <input id="m-name" value={meta.name} maxLength={60} onChange={(e) => setM("name", e.target.value)} placeholder="e.g. Word stats" />
              </Field>
              <Field label="Category" htmlFor="m-cat">
                <input id="m-cat" list="cat-list" value={meta.category} onChange={(e) => setM("category", e.target.value)} />
                <datalist id="cat-list">
                  {categories.map((c) => (
                    <option key={c} value={c} />
                  ))}
                </datalist>
              </Field>
              <Field label="One-line summary" htmlFor="m-summary" className="span-2" hint={`${meta.summary.length}/140`}>
                <input
                  id="m-summary"
                  value={meta.summary}
                  maxLength={140}
                  onChange={(e) => setM("summary", e.target.value)}
                  placeholder="What your agent does, in one sentence"
                />
              </Field>
              <Field label="Description" htmlFor="m-desc" className="span-2">
                <textarea id="m-desc" rows={3} value={meta.description} onChange={(e) => setM("description", e.target.value)} />
              </Field>
              <Field label="Tags" htmlFor="m-tags" hint="Comma-separated">
                <input id="m-tags" value={meta.tags} onChange={(e) => setM("tags", e.target.value)} placeholder="text, stats" />
              </Field>
              <Field label="Icon" htmlFor="m-icon">
                <div className="icon-picker">
                  <input id="m-icon" className="icon-input" value={meta.icon} maxLength={4} onChange={(e) => setM("icon", e.target.value)} />
                  <div className="icon-presets" role="group" aria-label="Icon presets">
                    {ICONS.map((ic) => (
                      <button
                        key={ic}
                        type="button"
                        className={meta.icon === ic ? "icon-preset active" : "icon-preset"}
                        onClick={() => setM("icon", ic)}
                        aria-label={`Icon ${ic}`}
                      >
                        {ic}
                      </button>
                    ))}
                  </div>
                </div>
              </Field>
              <Field label="Provider name (optional)" htmlFor="m-prov" hint="Your provider profile is created when you first publish">
                <input id="m-prov" value={meta.providerName} onChange={(e) => setM("providerName", e.target.value)} placeholder={user?.display_name ?? ""} />
              </Field>
              <Field label="Payout wallet address (optional)" htmlFor="m-payout" hint={`An address on ${payment.name} that receives your payouts. Leave empty to settle to your account wallet (applies only on your first publish).`}>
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
              label="Input schema (JSON Schema, optional)"
              htmlFor="m-schema"
              hint="required/enum are validated before each call, and LLM agents use the schema to build inputs."
            >
              <JsonEditor id="m-schema" value={schemaText} onChange={setSchemaText} rows={6} label="Input schema JSON" optional />
            </Field>
            <Button size="sm" variant="ghost" onClick={() => sample && setSchemaText(schemaFromSample(sample))} disabled={!sample}>
              Generate schema from sample input
            </Button>
          </Card>

          <Card title="Price list" subtitle="Choose a flat price per call, a price per unit of input length, or tiered prices.">
            <PriceBuilder draft={pricing} onChange={setPricing} preview={preview} />
          </Card>
        </div>

        <aside className="publish-side" aria-label="Publish summary">
          <div className="sticky-stack">
            <Card title="Market card preview">
              <div className="card-preview" inert>
                <AgentCard agent={previewAgent} />
              </div>
            </Card>
            <Card title="Publish">
              {problems.length > 0 ? (
                <ul className="checklist">
                  {problems.map((p) => (
                    <li key={p}>{p}</li>
                  ))}
                </ul>
              ) : (
                <p className="success-text small">✓ Ready to publish</p>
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
                {kind === "python" ? "Test and publish" : "Health check and publish"}
              </Button>
              <p className="muted small">
                {kind === "python"
                  ? "Publishing runs the sample input in the sandbox once more to verify it."
                  : "Publishing calls your endpoint once with the sample input to check the response."}{" "}
                After publishing, you can change the listing status in <Link to="/provider">Providers & settlement</Link>.
              </p>
            </Card>
          </div>
        </aside>
      </div>
    </div>
  );
}
