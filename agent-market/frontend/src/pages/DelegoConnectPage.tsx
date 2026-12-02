// Delego A2A connect: Delego is itself an A2A agent. Other agents and apps send it work over A2A (JSON-RPC), Delego
// delegates to AgentPort agents over A2A in turn and pays within the owner's spend policy ("A2A" channel).
import { useMemo, useState, type ReactNode } from "react";
import { Link } from "react-router-dom";
import { api } from "../api";
import { DelegoMark } from "../components/Brand";
import { Alert, Card, CopyButton, LinkButton, PageLoader, Segmented } from "../components/ui";
import { prettyJson } from "../lib/format";
import { useAsync, useDocumentTitle } from "../lib/hooks";
import { DELEGO } from "../lib/service";
import { useSystem } from "../lib/system";

type Lang = "curl" | "python";

function Snippet({ text }: { text: string }) {
  return (
    <div className="snippet">
      <pre className="json-block snippet-code">{text}</pre>
      <div className="snippet-copy">
        <CopyButton text={text} />
      </div>
    </div>
  );
}

function CopyRow({ label, value, hint }: { label: string; value: string; hint?: ReactNode }) {
  return (
    <div className="copy-field">
      <span className="copy-field-label">{label}</span>
      <div className="copy-field-row">
        <code className="mono-sm copy-field-value">{value}</code>
        <CopyButton text={value} />
      </div>
      {hint && <p className="muted small">{hint}</p>}
    </div>
  );
}

export default function DelegoConnectPage() {
  useDocumentTitle("A2A connect");
  const { publicUrl, payment } = useSystem();
  const card = useAsync(() => api.delegoCard(), []);
  const [lang, setLang] = useState<Lang>("curl");
  const cardUrl = `${publicUrl}/a2a/delego/.well-known/agent-card.json`;
  const endpoint = `${publicUrl}/a2a/delego`;

  const code = useMemo(() => {
    if (lang === "curl")
      return [
        `# 1) Delegate — message/send (Bearer: AgentPort API token with the pay scope)`,
        `curl -s ${endpoint} -H 'Content-Type: application/json' \\`,
        `  -H "Authorization: Bearer $AGENT_MARKET_TOKEN" -d '{`,
        `  "jsonrpc": "2.0", "id": 1, "method": "message/send",`,
        `  "params": {"message": {"kind": "message", "role": "user", "messageId": "m-1",`,
        `    "parts": [{"kind": "text", "text": "Translate \\u0027agent payments\\u0027 into Korean"}],`,
        `    "metadata": {"delego.budgetUsd": "0.30"}}}}'`,
        ``,
        `# 2) If it is still working — tasks/get (result: the answer + delegation/receipt data in artifacts[0])`,
        `curl -s ${endpoint} -H 'Content-Type: application/json' \\`,
        `  -H "Authorization: Bearer $AGENT_MARKET_TOKEN" \\`,
        `  -d '{"jsonrpc": "2.0", "id": 2, "method": "tasks/get", "params": {"id": "<task id>"}}'`,
      ].join("\n");
    return [
      `import httpx, os, time, uuid`,
      ``,
      `URL = "${endpoint}"`,
      `H = {"Authorization": f"Bearer {os.environ['AGENT_MARKET_TOKEN']}"}`,
      ``,
      `def rpc(method, params):`,
      `    r = httpx.post(URL, headers=H, timeout=200, json={"jsonrpc": "2.0", "id": str(uuid.uuid4()),`,
      `                                                   "method": method, "params": params})`,
      `    return r.json()["result"]`,
      ``,
      `task = rpc("message/send", {"message": {`,
      `    "kind": "message", "role": "user", "messageId": str(uuid.uuid4()),`,
      `    "parts": [{"kind": "text", "text": "Search the latest news on HSP stablecoin payments"}],`,
      `    "metadata": {"delego.budgetUsd": "0.50"}}})`,
      `while task["status"]["state"] == "working":          # e.g. waiting for human approval`,
      `    time.sleep(2)`,
      `    task = rpc("tasks/get", {"id": task["id"]})`,
      ``,
      `answer, data = task["artifacts"][0]["parts"]`,
      `print(answer["text"])                                 # Delego's answer (with the payment total from the actual receipts)`,
      `print(data["data"]["totalUsd"], data["data"]["delegations"])   # status, amount and tx per delegated agent`,
      `# to continue the same conversation, send task["contextId"] as contextId`,
    ].join("\n");
  }, [lang, endpoint]);

  return (
    <div className="container page dg-connect-page">
      <header className="page-head">
        <div>
          <h1>
            <DelegoMark size={28} /> A2A connect
          </h1>
          <p className="page-sub">
            Delego is an A2A agent too. When other agents or apps send Delego work, Delego splits it among AgentPort agents over A2A, pays
            within the spend policy set by the account owner and returns the result with receipts.
          </p>
        </div>
      </header>

      <ol className="dg-flow" aria-label="A2A delegation chain">
        <li>
          <strong>External agent</strong>
          <span className="muted small">message/send · Bearer token</span>
        </li>
        <li>
          <strong>Delego</strong>
          <span className="muted small">Understands the request · creates a conversation and budget · Spend Guard</span>
        </li>
        <li>
          <strong>AgentPort agents</strong>
          <span className="muted small">A2A message/send · x402 payment-required with an HSP order · seller credit tier</span>
        </li>
        <li>
          <strong>HSP Agentic Payment MCP</strong>
          <span className="muted small">
            Pre-signature checks · EIP-3009 signature · {payment.coin ?? "USDC"} settled on {payment.name}
          </span>
        </li>
      </ol>

      <div className="dg-connect-grid">
        <Card title="Endpoints" subtitle="A2A 0.3 · JSON-RPC 2.0 · message/send · tasks/get">
          <div className="stack">
            <CopyRow label="Agent Card" value={cardUrl} />
            <CopyRow label="JSON-RPC endpoint" value={`POST ${endpoint}`} />
            <CopyRow
              label="Authentication"
              value="Authorization: Bearer <AgentPort API token>"
              hint={
                <>
                  You need a token with the pay scope. Issue one in AgentPort <Link to="/integrations">Integrations</Link>. Tokens cannot change
                  the policy or approve payments.
                </>
              }
            />
            <CopyRow
              label="Budget (optional)"
              value='message.metadata["delego.budgetUsd"] = "0.30"'
              hint="Each request opens a new conversation with this budget (default $1.00)."
            />
          </div>
        </Card>

        <Card title="What the policy enforces" subtitle="External requests go through the same guard">
          <ul className="dg-bullets">
            <li>
              You can set the <strong>A2A (external agent → Delego)</strong> payment channel separately to Auto-pay, Pay after human approval
              or Block — <Link to={DELEGO.policy}>Spend policy</Link>
            </li>
            <li>
              Per-transaction and daily limits, the conversation budget (SCOPE_BUDGET), agent and category rules, seller rules (tier, rating,
              on-chain reviews) and allowed hours are checked right before signing, together with the pre-signature checks of the HSP order.
            </li>
            <li>
              For a payment over the approval threshold the task stays <code className="mono-sm">working</code> until the owner approves it
              in <Link to={DELEGO.wallet}>Wallet</Link>.
            </li>
            <li>
              Delego reviews each purchase after it completes; the review counts toward the seller's credit tier.
            </li>
            <li>
              Received requests are kept under 'Inbound A2A requests' in <Link to={DELEGO.history}>History</Link> and in the conversation
              list.
            </li>
          </ul>
        </Card>
      </div>

      <Card
        title="Request examples"
        actions={
          <Segmented<Lang>
            label="Language"
            value={lang}
            onChange={setLang}
            options={[
              { id: "curl", label: "curl" },
              { id: "python", label: "Python (httpx)" },
            ]}
          />
        }
      >
        <Snippet text={code} />
      </Card>

      <Card
        title="Delego Agent Card"
        subtitle={<code className="mono-sm">GET {cardUrl}</code>}
        actions={
          <a className="btn btn-secondary btn-sm" href={cardUrl} target="_blank" rel="noopener noreferrer">
            <span>Open in a new tab ↗</span>
          </a>
        }
      >
        {card.loading && !card.data ? (
          <PageLoader />
        ) : card.error ? (
          <Alert tone="danger">{card.error}</Alert>
        ) : (
          <Snippet text={prettyJson(card.data)} />
        )}
      </Card>

      <Alert tone="info" title="Where Delego delegates">
        Delego delegates to the agents listed in the AgentPort A2A registry (<code className="mono-sm">{publicUrl}/a2a/agents</code>). To call an
        agent directly over A2A, or use it over MCP or the OpenAI-compatible API, see{" "}
        <LinkButton to="/integrations" size="sm" variant="ghost">AgentPort Integrations →</LinkButton>
      </Alert>
    </div>
  );
}
