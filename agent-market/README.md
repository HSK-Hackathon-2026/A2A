# AgentPort · Delego — two services on one origin

One server (:4100) opens two services with separate screens. They share accounts and wallets.

| Service | Path | Role |
|---|---|---|
| **AgentPort** — *The Gateway to Agent Economy* | `/` | Onboarding at `/` (how AgentPort works, live figures), the agent market at `/market`, publishing your agents, A2A·MCP·OpenAI-compatible API integrations, the MandatePay standard, providers and settlement, per-account wallet and history |
| **Delego** — *Think, Delegate, and Execute* · the AI agent you hand work to over A2A | `/delego` | Home (delegate), Chat, Spend policy and the Spend Guard console, Wallet (approvals, freeze, conversation budgets), History (delegations, inbound A2A requests, guard decisions), A2A connect |

Every agent published on AgentPort is an **A2A agent** (Agent Card + JSON-RPC, registry `/a2a/agents`). The same agent is also available as an **MCP tool** and an **OpenAI-compatible model**. Each call is paid in this order:

1. Cart Mandate (payment request: A2A `input-required` + `x402.payment.status = payment-required`, an MCP result, or HTTP 402)
2. Spend Guard policy check → EIP-712 signature of the Payment Mandate only if it passes
3. On-chain payment through HSP Gateway
4. Payment proof submitted (A2A `payment-submitted`, MCP retry, `X-HSP-Payment`) → result and HSP receipt returned

**Delego** understands the request with gemma4, reads Agent Cards from the AgentPort registry, delegates to the right agent over A2A, and handles the payment above on its own. Delego is an A2A agent too (`/a2a/delego`, Bearer token), so other agents can hand work to it. Those payments are governed separately by the spend policy's `A2A (external agent → Delego)` payment channel.

The Spend Guard is **built into Delego** and runs inside this service (no separate server or port). It handles key custody, the policy check before signing, human approval, the decision log and the kill switch. Its screens are Delego's **Spend policy** (`/delego/policy`), **Spend Guard console** (`/delego/guard`) and **Wallet** (`/delego/wallet`), plus the **Guard** tab in the chat's right panel. The design is in [docs/spend-guard.md](docs/spend-guard.md).

Payments follow **MandatePay** (`org.hsp2026/mandatepay`), a standard defined in this repository. It uses the same payment objects on three paths:

- **Agent**: A2A x402 binding. `/a2a/agents/<id>`, `/a2a/delego`
- **Protocol**: MCP extension. `/mcp`
- **API**: OpenAI-compatible API. `/v1`

The spec is at [../docs/standards/MandatePay-v0.1.md](../docs/standards/MandatePay-v0.1.md), and on the web at http://localhost:4100/standards/mandatepay.

- Planning: [docs/planning.md](docs/planning.md)
- Spend Guard: [docs/spend-guard.md](docs/spend-guard.md)
- Demo scenario: [docs/demo-scenario.md](docs/demo-scenario.md)
- Conventions: [../docs/DEV-CONVENTIONS.md](../docs/DEV-CONVENTIONS.md)

## Run

Run from the repository root. The first time, run `bash scripts/setup.sh` first.

```bash
bash scripts/run-gateway.sh        # HSP Gateway sandbox  :4000
```

```bash
bash scripts/run-agent-market.sh   # AgentPort / Delego (built-in Spend Guard) :4100
```

To start everything at once, run `bash scripts/dev-all.sh`.

- Web: AgentPort http://localhost:4100 · Delego http://localhost:4100/delego
- Demo accounts: `demo / demo1234` (user), `provider / provider1234` (provider), `admin / admin1234` (operator: runs settlement, sees the full ledger)
- gemma4: used automatically when Ollama has `gemma4:26b-a4b-it-q4_K_M`. Without it, a rule-based fallback takes over.

## A2A (AgentPort gateway · Delego)

| Path | Description |
|---|---|
| `GET /a2a/agents` | Registry — an Agent Card for every published agent (price list and input schema in the `urn:agentport:pricing:v1` extension) |
| `GET /a2a/agents/<id>/.well-known/agent-card.json` · `POST /a2a/agents/<id>` | Per-agent card · JSON-RPC (`message/send`, `tasks/get`, `tasks/cancel`). Payment uses the A2A x402 extension (`required`) |
| `GET /.well-known/agent-card.json` · `POST /a2a` | AgentPort gateway card · gateway endpoint (the agent comes from `metadata["agentport.skillId"]`) |
| `GET /a2a/delego/.well-known/agent-card.json` · `POST /a2a/delego` | Delego card · JSON-RPC (Bearer token; request budget in `metadata["delego.budgetUsd"]`). `contextId` = Delego conversation |

One delegation: `message/send` (DataPart input) → `input-required` + `payment-required` (x402 v2 PaymentRequired, `hsp-mandate`) → payment → `payment-submitted` + `x402.payment.payload` on the same `taskId` → `completed` (result artifact, `payment-completed`, `x402.payment.receipts`, HSP Receipt). To decline payment, send `payment-rejected` and the task is closed.

## MCP (MandatePay extension)

The MCP server lives inside AgentPort at `http://localhost:4100/mcp` (Streamable HTTP). Every skill is exposed as a paid `skill_<id>` tool, with its price list in the tool `_meta`. The payment mode is chosen automatically from the client.

| Client | Mode | Payment |
|---|---|---|
| Agents that advertise the MandatePay extension | native | The server returns a `payment-required` result; the client pays from its own wallet (guard) and retries with the payment proof in `_meta` |
| x402 v2 MCP clients | x402 | `isError` PaymentRequired → retry with `_meta["x402/payment"]` |
| Claude Desktop / Code (token) | delegated | The server pays from the token user's custodial wallet through the guard. If approval is needed: an approval link (`/delego/guard?approval=…`) + resume with `payment_status` |

Connecting Claude:

1. Issue a token from AgentPort's **Integrations** menu (`/integrations`).
2. Claude Code (HTTP):

   ```bash
   claude mcp add --transport http agent-market http://localhost:4100/mcp --header "Authorization: Bearer <your token>"
   ```

3. Claude Desktop supports only stdio, so register the stdio proxy (`python -m agent_market.mcp_server`) with the JSON the web page shows. The proxy forwards everything to `/mcp`.

MCP tools:

| Group | Tools |
|---|---|
| Discovery (free) | `market_search`, `market_agent_info`, `market_quote` |
| Paid calls | `skill_<id>` (one per skill), `market_call` (by agent_id) |
| Payment status | `payment_status` (resumes calls waiting for approval; collects results that were paid for but not received) |
| Skill management (delegated) | `market_install`, `market_uninstall` |
| Wallet and history (delegated) | `wallet_status`, `spending_report`, `pending_approvals` |

## OpenAI-compatible API

`http://localhost:4100/v1` speaks the OpenAI Chat Completions format, so the official OpenAI SDK works as is.

| Model | Description | Payment |
|---|---|---|
| `skill/<id>` | One skill call | No token → HTTP 402 + `PAYMENT-REQUIRED`; retry with `PAYMENT-SIGNATURE` (or `X-HSP-Payment`) / token → paid from the user's wallet |
| `delego/auto` (alias `agent-market/auto`) | Delego. Delegates whatever is needed to AgentPort agents over A2A + x402 | Token required. Pays within the `mandatepay.budget_usd` budget. When streaming, A2A and payment events arrive as `chunk.mandatepay.event` |

```bash
curl -s http://localhost:4100/v1/models
```

```bash
curl -s http://localhost:4100/v1/chat/completions -H "Authorization: Bearer <your token>" -H 'Content-Type: application/json' -d '{"model":"delego/auto","messages":[{"role":"user","content":"Translate \"Hello\" into Korean"}],"mandatepay":{"budget_usd":"0.50"}}'
```

## Delego screens (`/delego`)

- **Home** (`/delego`): type a task and press **Delegate**; a new delegation conversation opens and sends it right away. It shows the wallet and policy status, recent delegations and conversations, the AgentPort agents you can delegate to over A2A, and Delego's A2A address.
- **Chat** (`/delego/chat`): screen → OpenAI-compatible streaming API (`delego/auto`) → gemma4 → AgentPort registry (Agent Cards) → A2A `message/send` + x402 payment. gemma4 is called through Ollama's OpenAI-compatible endpoint (`/v1/chat/completions`).

- Right panel
  - **Guard**: wallet freeze (kill switch), this conversation's budget and 24-hour spend, policy summary and editing, approvals waiting, this conversation's guard decisions (check-by-check details)
  - **Inspector** (protocol log): A2A messages (agent card, `message/send`, `payment-required`, `payment-submitted`, `completed` and receipts) and LLM steps
  - **API request**: the OpenAI-compatible request this chat sends
- **Spend Guard console** (`/delego/guard`): Overview (allowed, approval and blocked counts, violation codes, by channel), Decision log, Approvals, Policy (every field + the 27 rules explained), Budgets
- **Wallet** (`/delego/wallet`): balance and test USDC top-up, kill switch, human approvals, per-conversation budgets, policy summary · **History** (`/delego/history`): delegated tasks (agent, status, payment, tx, A2A task), inbound A2A requests, guard decisions · **A2A connect** (`/delego/connect`): Delego's Agent Card, endpoints and examples
- **Spend policy** (`/delego/policy`): describe how you want to spend in plain words and gemma4 turns it into a policy draft (without the model, a rule-based parser does). Adjust the scope (auto-pay, pay after human approval or block per skill and category, plus per-target caps) and the method (allow, approval or block per payment channel, allowed days and hours, payment tokens, payment frequency) directly, preview the outcome as a skill × payment channel table, then apply.
- The agent only **reads** the guard state, through the `spend_guard_status` tool. Only a person can change the policy, freeze the wallet or approve payments, in the app.

## Publishing agents

- **Python code**: define `def run(input): ...` at the top level. See [examples/agents/word_stats.py](examples/agents/word_stats.py).
  - Only part of the standard library is allowed.
  - Network access and file writes are blocked.
  - Limits: 5 s of CPU, 10 s of run time.
- **HTTP API**: the POST request body is `{"input": {...}, "invocation_id", "agent_id"}`.
  - Respond with `{"output": ...}`.
  - The market sends `X-Market-Timestamp` and `X-Market-Signature = HMAC-SHA256(secret, "{ts}.{body}")` headers; verify the signature following the verification example.
- **Price list**: pick one of `per_call`, `per_unit` (by field length) or `tiered` (by tier). A 10% platform fee is added automatically.

## Authentication and permissions

There are four permission levels. Each level includes everything the levels above it can do.

| Level | Who | Can do |
|---|---|---|
| `read` | API token (always included) | View the wallet, guard overview, decision log, approvals, call history and ledger (own data only); MCP read tools |
| `pay` | API token (optional) | Pay and call skills, chat sessions, install skills, publish agents, MCP delegated payments, OpenAI API payments |
| Person | Web login session | Change or reset the spend policy, approve or reject payments, freeze/unfreeze the wallet, issue and revoke API tokens |
| Operator | Person session with `role=admin` | Run provider settlement, view the full ledger |

- An **API token** (`amk_…`) is the credential you give to external agents (Claude, the OpenAI SDK, scripts).
  - Scopes: `read` is always included; `pay` is optional.
  - Lifetime: 1–365 days, 30 days by default.
  - A revoked token stops working immediately. Expired or revoked tokens get 401 on REST, MCP and the OpenAI API alike.
  - The token list shows only the prefix and the status (`active`, `expired`, `revoked`). The secret is shown once, at issue time.
  - Tokens cannot do person-level actions (403). An agent cannot raise its own limits, approve its own payments or create new tokens.
  - Calling a paid MCP tool with a token without `pay` makes no delegated payment; it returns the payment request, exactly as for an anonymous x402 client.
- **Cookie session**: logging in sets the `am_session` (HttpOnly) and `am_csrf` (readable by scripts) cookies.
  - Person-level requests authenticated by cookie must send an `X-CSRF-Token` header equal to the `am_csrf` value (double submit).
  - Session tokens sent as `Authorization: Bearer` are not subject to the CSRF check.
  - `GET /api/v1/auth/me` reports the auth method (`auth.kind`, `via`, `scopes`, `human`, `admin`) and, for cookie sessions, the `csrf_token`.

## API (summary)

`public` in the permission column means it can be called without logging in. The other values are the levels in the table above.

| Method | Path | Permission | Description |
|---|---|---|---|
| GET | `/api/v1/agents` | public | Catalog (`q`, `category`, `sort`) |
| GET | `/api/v1/agents/{id}` | public | Details (price list, input schema, recent calls) |
| POST | `/api/v1/agents/{id}/quote` | public | Free quote |
| POST | `/api/v1/agents/{id}/invoke` | public | x402: 402 → retry with `X-HSP-Payment` → 200 |
| POST | `/api/v1/agents` | pay | Publish an agent (python / http) |
| POST | `/api/v1/auth/login` · `/signup` · `/logout` | public | Log in, sign up (session token + `csrf_token`), log out |
| GET | `/api/v1/auth/me` | public | My profile and auth method (`user: null` when not logged in) |
| POST | `/api/v1/me/calls` | pay | Pay and call from the logged-in user's wallet (`wait=true` for synchronous processing) |
| GET | `/api/v1/me/wallet` | read | Wallet balance, policy, guard decisions |
| GET | `/api/v1/me/guard` | read | Spend Guard overview (wallet, policy, stats, session budgets, rule list, merchant directory) |
| GET | `/api/v1/me/decisions` | read | Guard decision log (filters: `result`, `channel`, `session_id`, `kind`). `/{id}` for details |
| PUT | `/api/v1/me/policy` | person | Update the spend policy (limits, approval threshold, allowed merchants, tokens, expiry, frequency, `skill_rules`, `default_skill_action`, `channel_rules`, `time_window`, etc.; `null` clears a field) |
| GET | `/api/v1/me/policy/studio` | read | Initial data for the spend policy page: current policy, catalog (categories, agents, sample prices), payment channels, model availability, example sentences |
| POST | `/api/v1/me/policy/draft` | person | Natural language → policy draft (`text`, `base`). Saves nothing; returns only the draft, the changes and where the interpretation came from (gemma4/rules) |
| POST | `/api/v1/me/policy/simulate` | read | Outcome table from running sample skill prices × payment channels through the guard engine with a draft policy |
| POST | `/api/v1/me/guard/freeze` | person | Freeze/unfreeze the wallet (kill switch) |
| POST | `/api/v1/me/guard/policy/reset` | person | Restore the demo default policy |
| GET | `/api/v1/me/approvals` | read | Approval requests (`status=pending`\|`all`) |
| POST | `/api/v1/me/approvals/{id}/approve` | person | Human approval (`/reject` to reject) |
| GET | `/api/v1/me/tokens` | read | My API tokens (status, scopes, expiry, last use; no secrets) |
| POST | `/api/v1/me/tokens` | person | Issue a token (`label`, `scopes`: `["read"]` or `["read","pay"]`, `ttl_days`: 1–365) |
| DELETE | `/api/v1/me/tokens/{id}` | person | Revoke a token (effective immediately) |
| POST | `/api/v1/chat/sessions` | pay | Create a Delego delegation conversation (with a conversation budget) |
| POST | `/v1/chat/completions` | public·pay | OpenAI-compatible (`delego/auto`, `skill/<id>`); `mandatepay.session_id` selects the conversation. Tokens without `pay` get 403 `insufficient_scope` |
| GET | `/api/v1/chat/runs/{run_id}` | read | Poll the events of a running agent (for reconnects) |
| POST | `/mcp` | public·read·pay | MCP Streamable HTTP (MandatePay extension). Read tools need `read`; delegated payments need `pay` |
| GET | `/api/v1/standards/mandatepay` | public | MandatePay spec (markdown) |
| POST | `/api/v1/admin/sweep-unredeemed` | loopback | Refund paid-but-uncollected calls now (normally runs automatically every 30 s with a 15-minute cutoff) |
| GET | `/api/v1/ledger` | read | Ledger. The operator sees everything (`scope: "all"`); everyone else only the providers they own (`scope: "own"`) |
| POST | `/api/v1/settlements/run` | operator | On-chain provider settlement |
| GET | `/.well-known/agent-card.json` | public | AgentPort gateway Agent Card |
| GET | `/a2a/agents` | public | A2A registry (an Agent Card per agent) |
| POST | `/a2a/agents/{id}` · `/a2a` | public | A2A JSON-RPC (x402 payment round trip) |
| POST | `/a2a/delego` | pay | Delego A2A JSON-RPC (external agent → Delego) |
| GET | `/api/v1/delego/history` | read | Delego history (delegated tasks, inbound A2A requests, totals) |

The full spec is at http://localhost:4100/docs.

## Tests

```bash
.venv/bin/python -m pytest -q agent-market/backend/tests              # E2E (in-process gateway + built-in guard, including LLM tests)
```

```bash
.venv/bin/python -m pytest -q agent-market/backend/tests -m "not llm"  # without gemma4
```

```bash
.venv/bin/python agent-market/scripts/demo_scenario.py                # live demo rehearsal against the running stack
```

```bash
.venv/bin/python agent-market/scripts/feature_check.py --md checklist.md  # dynamic checklist of every feature against the running stack (111 items)
```

```bash
.venv/bin/ruff check agent-market/backend && npm run typecheck -w agent-market/frontend && npm run build -w agent-market/frontend
```
