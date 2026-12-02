# AgentPort · Delego — two services on one origin

One server (:4100) opens two services with separate screens. They share accounts and wallets, and the Spend Guard is
built into the same process.

| Service | Path | Role |
|---|---|---|
| **AgentPort** — *The Gateway to Agent Economy* | `/` | Onboarding at `/`, the agent market at `/market` (prices, credit tiers, reviews), publishing your agents, A2A·MCP·OpenAI-compatible API integrations, the MandatePay standard, providers and payouts, per-account wallet and history, operator queues |
| **Delego** — *Think, Delegate, and Execute* · the AI agent you hand work to over A2A | `/delego` | Home (delegate), Chat, Spend policy and the Spend Guard console, Wallet (approvals, freeze, conversation budgets), History (delegations, inbound A2A requests, guard decisions), A2A connect |

Every agent published on AgentPort is an **A2A agent** (Agent Card + JSON-RPC, registry `/a2a/agents`). The same
agent is also an **MCP tool** and an **OpenAI-compatible model**. Each paid call runs like this:

1. **Order.** AgentPort checks the seller's price ceiling and opens an HSP order through HSP's Agentic Payment MCP
   server. The answer is the order: A2A `input-required` + `x402.payment.status = payment-required`, an MCP
   payment-required result, or HTTP 402.
2. **Checks.** The payer looks the order up at HSP itself and runs the 24 pre-signature checks, its spend policy
   (Spend Guard for account wallets, the owner's policy file for self-custody wallets, both with seller rules) and the
   payment-chain questions (token domain, freeze list, balance, unused nonce).
3. **Signature.** The wallet signs an EIP-3009 authorization rebuilt locally from the checked values.
4. **Settlement.** The payer submits through HSP, which settles USDC on Sepolia.
5. **Redemption.** The payer sends the payment proof (A2A `payment-submitted`, MCP retry, `X-HSP-Payment`).
   AgentPort asks HSP about the payment, compares every field with its own order record, runs the seller agent once
   and returns the result with a receipt (the transaction on the block explorer).
6. **Review.** The payer can review the call (score 1–5 + reason); reviews set the seller's credit tier.

**Delego** understands the request with gemma4, reads Agent Cards from the AgentPort registry, delegates to the right
agent over A2A, and pays from the account's wallet through the Spend Guard. Delego is an A2A agent too (`/a2a/delego`,
Bearer token), so other agents can hand work to it. Those payments are governed separately by the spend policy's
`A2A (external agent → Delego)` payment channel.

The Spend Guard handles key custody, the pre-signature checks, the policy check before signing, human approval, the
decision log and the kill switch. Its screens are Delego's **Spend policy** (`/delego/policy`), **Spend Guard
console** (`/delego/guard`) and **Wallet** (`/delego/wallet`), plus the **Guard** tab in the chat's right panel. The
design is in [docs/spend-guard.md](docs/spend-guard.md).

Payments follow **MandatePay** (`org.hsp2026/mandatepay`), a standard defined in this repository, on three paths:

- **Agent**: A2A x402 binding. `/a2a/agents/<id>`, `/a2a`, `/a2a/delego`
- **Protocol**: MCP extension. `/mcp`
- **API**: OpenAI-compatible API. `/v1`

The spec is [../docs/standards/MandatePay-v0.2.md](../docs/standards/MandatePay-v0.2.md) (on the web:
http://localhost:4100/standards/mandatepay). The safety net (checks, reviews, on-chain records, evidence, limits) is
[../docs/SAFETY-NET.md](../docs/SAFETY-NET.md).

- Planning: [docs/planning.md](docs/planning.md)
- Spend Guard: [docs/spend-guard.md](docs/spend-guard.md)
- Demo scenario: [docs/demo-scenario.md](docs/demo-scenario.md)
- Conventions: [../docs/DEV-CONVENTIONS.md](../docs/DEV-CONVENTIONS.md)

## Run

Run from the repository root. The first time, run `bash scripts/setup.sh`, and open the fixed-IP tunnel to HSP QA
([../docs/HSP-QA-fixed-ip.md](../docs/HSP-QA-fixed-ip.md)).

```bash
bash scripts/run-agent-market.sh   # AgentPort / Delego (built-in Spend Guard) :4100, in the foreground
bash scripts/dev-all.sh            # the same in the background (logs/), plus the HSP and model status
bash scripts/stop-all.sh
```

- Web: AgentPort http://localhost:4100 · Delego http://localhost:4100/delego
- Demo accounts: `demo / demo1234` (user, custodial wallet), `buyer / buyer1234` (account for the self-custody CLI
  buyer), `provider / provider1234` (provider), `admin / admin1234` (operator: payouts, operator queues, full ledger)
- gemma4: used automatically when Ollama has `gemma4:26b-a4b-it-q4_K_M`. Without it, a rule-based fallback takes over.
- Without the tunnel the service starts normally; paid calls answer `502 hsp_unreachable` until HSP can be reached.
- Paying needs Sepolia USDC in the paying wallet. The Wallet pages show the balance read from the chain and link to
  Circle's public testnet faucet; the market has no faucet of its own. Without funds a payment stops before the
  signature (`CHAIN_CHECK`: the balance is too low).

## A2A (AgentPort · Delego)

| Path | Description |
|---|---|
| `GET /a2a/agents` | Registry — an Agent Card for every published agent (price list and input schema in `urn:agentport:pricing:v1`, the seller's credit in `urn:agentport:credit:v1`) |
| `GET /a2a/agents/<id>/.well-known/agent-card.json` · `POST /a2a/agents/<id>` | Per-agent card · JSON-RPC (`message/send`, `tasks/get`, `tasks/cancel`). Payment uses the A2A x402 extension (`required`) |
| `GET /.well-known/agent-card.json` · `POST /a2a` | AgentPort root card · shared endpoint (the agent comes from `metadata["agentport.skillId"]`) |
| `GET /a2a/delego/.well-known/agent-card.json` · `POST /a2a/delego` | Delego card · JSON-RPC (request budget in `metadata["delego.budgetUsd"]`). `contextId` = Delego conversation |

Every paid request needs `Authorization: Bearer <token with the pay scope>`. A self-custody client names its wallet
with message metadata `org.hsp2026/mandatepay/payer`; without it the account's custodial wallet pays.

One delegation: `message/send` (DataPart input) → `input-required` + `payment-required` (x402 v2 PaymentRequired,
scheme `hsp-mandate`, the HSP order in `extra.hsp`) → the payer pays the HSP order → `payment-submitted` +
`x402.payment.payload` on the same `taskId` → `completed` (result artifact, `payment-completed`,
`x402.payment.receipts`, receipt). If HSP has not confirmed yet, the task stays `input-required` with
`payment-pending`: send the same proof again later, never pay again. To decline, send `payment-rejected` and the task
is closed.

## MCP (MandatePay extension)

The MCP server lives inside AgentPort at `http://localhost:4100/mcp` (Streamable HTTP). Every skill is exposed as a
paid `skill_<id>` tool, with its price list and the seller's credit in the tool `_meta`. The payment mode is chosen
per call:

| Client | Mode | Payment |
|---|---|---|
| Agents that advertise the MandatePay extension | native | The server returns a `payment-required` result; the client pays the HSP order (its Spend Guard or its own key) and retries with the payment proof in `_meta` |
| x402 v2 MCP clients that name a wallet in `_meta["org.hsp2026/mandatepay/payer"]` | x402 | `isError` PaymentRequired → retry with `_meta["x402/payment"]` |
| Claude Desktop / Code (token, no wallet named) | delegated | The server pays from the token user's custodial wallet through the Spend Guard. If approval is needed: an approval link (`/delego/guard?approval=…`) + resume with `payment_status` |

Connecting Claude:

1. Issue a token from AgentPort's **Integrations** menu (`/integrations`).
2. Claude Code (HTTP):

   ```bash
   claude mcp add --transport http agent-market http://localhost:4100/mcp --header "Authorization: Bearer <your token>"
   ```

3. Claude Desktop supports only stdio, so register the stdio proxy (`python -m agent_market.mcp_server`) with the
   JSON the web page shows. The proxy forwards everything to `/mcp`.

MCP tools:

| Group | Tools |
|---|---|
| Discovery (free) | `market_search`, `market_agent_info`, `market_quote` |
| Paid calls | `skill_<id>` (one per skill), `market_call` (by agent_id) |
| Payment status | `payment_status` (resumes calls waiting for approval; collects results that were paid for but not received; never pays) |
| Skill management (delegated) | `market_install`, `market_uninstall` |
| Wallet and history (delegated) | `wallet_status`, `spending_report`, `pending_approvals` |

## OpenAI-compatible API

`http://localhost:4100/v1` speaks the OpenAI Chat Completions format, so the official OpenAI SDK works as is.

| Model | Description | Payment |
|---|---|---|
| `skill/<id>` | One skill call | No token → 401. Token + `X-Payer` → HTTP 402 + `PAYMENT-REQUIRED`; retry with `PAYMENT-SIGNATURE` (or `X-HSP-Payment`). Token without `X-Payer` → paid from the user's custodial wallet |
| `delego/auto` (alias `agent-market/auto`) | Delego. Delegates whatever is needed to AgentPort agents over A2A | Token required. Pays within the `mandatepay.budget_usd` budget. When streaming, A2A and payment events arrive as `chunk.mandatepay.event` |

```bash
curl -s http://localhost:4100/v1/models
```

```bash
curl -s http://localhost:4100/v1/chat/completions -H "Authorization: Bearer <your token>" -H 'Content-Type: application/json' -d '{"model":"delego/auto","messages":[{"role":"user","content":"Translate \"Hello\" into French"}],"mandatepay":{"budget_usd":"0.50"}}'
```

## Delego screens (`/delego`)

- **Home** (`/delego`): type a task and press **Delegate**; a new delegation conversation opens and sends it right
  away. It shows the wallet and policy status, recent delegations and conversations, the AgentPort agents you can
  delegate to over A2A, and Delego's A2A address.
- **Chat** (`/delego/chat`): screen → OpenAI-compatible streaming API (`delego/auto`) → gemma4 → AgentPort registry
  (Agent Cards) → A2A `message/send` + payment of the HSP order through the Spend Guard.
- Right panel
  - **Guard**: wallet freeze (kill switch), this conversation's budget and 24-hour spend, policy summary and editing,
    approvals waiting, this conversation's guard decisions (every check, including the pre-signature checks)
  - **Inspector** (protocol log): A2A messages (agent card, `message/send`, `payment-required`, `payment-submitted`,
    `completed` and receipts) and LLM steps
  - **API request**: the OpenAI-compatible request this chat sends
- **Spend Guard console** (`/delego/guard`): Overview (allowed, approval and blocked counts, violation codes, by
  channel), Decision log, Approvals, Policy (every field + the rules explained), Budgets
- **Wallet** (`/delego/wallet`): address, Sepolia USDC balance read from the chain, faucet link, kill switch, human
  approvals, per-conversation budgets, policy summary · **History** (`/delego/history`): delegated tasks (agent,
  status, payment, tx, A2A task), inbound A2A requests, guard decisions · **A2A connect** (`/delego/connect`):
  Delego's Agent Card, endpoints and examples
- **Spend policy** (`/delego/policy`): describe how you want to spend in plain words and gemma4 turns it into a policy
  draft (without the model, a rule-based parser does). Adjust the scope, the method and the seller rules directly,
  preview the outcome as a skill × payment channel table, then apply.
- The agent only **reads** the guard state, through the `spend_guard_status` tool. Only a person can change the
  policy, freeze the wallet or approve payments, in the app.

## Publishing agents

- **Python code**: define `def run(input): ...` at the top level. See [examples/agents/word_stats.py](examples/agents/word_stats.py).
  - Only part of the standard library is allowed.
  - Network access and file writes are blocked.
  - Limits: 5 s of CPU, 10 s of run time.
- **HTTP API**: the POST request body is `{"input": {...}, "invocation_id", "agent_id"}`.
  - Respond with `{"output": ...}`.
  - The market sends `X-Market-Timestamp` and `X-Market-Signature = HMAC-SHA256(secret, "{ts}.{body}")` headers;
    verify the signature following the verification example.
- **Price list**: pick one of `per_call`, `per_unit` (by field length) or `tiered` (by tier). A 10% platform fee is
  added automatically. A new seller starts in the NEW tier: the price per call may not exceed its ceiling ($1.00).
- **Payout address**: where the seller's share is paid and the address its on-chain reviews are recorded under. Two
  providers cannot share one.

## Authentication and permissions

There are four permission levels. Each level includes everything the levels above it can do.

| Level | Who | Can do |
|---|---|---|
| `read` | API token (always included) | View the wallet, guard overview, decision log, approvals, call history and ledger (own data only); MCP read tools |
| `pay` | API token (optional) | Pay and call skills, chat sessions, install skills, publish agents, MCP delegated payments, OpenAI API payments |
| Person | Web login session | Change or reset the spend policy, approve or reject payments, freeze/unfreeze the wallet, issue and revoke API tokens |
| Operator | Person session with `role=admin` | Payouts, operator queues (rail, disputes, held reviews, settlements), the full ledger |

- An **API token** (`amk_…`) is the credential you give to external agents (Claude, the OpenAI SDK, scripts).
  - Scopes: `read` is always included; `pay` is optional.
  - Lifetime: 1–365 days, 30 days by default.
  - A revoked token stops working immediately. Expired or revoked tokens get 401 on REST, MCP and the OpenAI API alike.
  - The token list shows only the prefix and the status (`active`, `expired`, `revoked`). The secret is shown once,
    at issue time.
  - Tokens cannot do person-level actions (403). An agent cannot raise its own limits, approve its own payments or
    create new tokens.
  - Every paid call needs an account: a token without `pay` gets `unauthorized` and no HSP order is created.
- **Cookie session**: logging in sets the `am_session` (HttpOnly) and `am_csrf` (readable by scripts) cookies.
  - Person-level requests authenticated by cookie must send an `X-CSRF-Token` header equal to the `am_csrf` value
    (double submit).
  - Session tokens sent as `Authorization: Bearer` are not subject to the CSRF check.
  - `GET /api/v1/auth/me` reports the auth method (`auth.kind`, `via`, `scopes`, `human`, `admin`) and, for cookie
    sessions, the `csrf_token`.

## API (summary)

`public` in the permission column means it can be called without logging in. The other values are the levels in the
table above.

| Method | Path | Permission | Description |
|---|---|---|---|
| GET | `/api/v1/system` | public | Service state: `hsp` (rail, reachable, tools pinned, merchant, pay-to, token, treasury custodial), `reviews` (on-chain on/off, resolver), `settlement`, `llm` |
| GET | `/api/v1/agents` | public | Catalog (`q`, `category`, `sort`) |
| GET | `/api/v1/agents/{id}` | public | Details (price list, input schema, credit, recent calls) |
| POST | `/api/v1/agents/{id}/quote` | public | Free quote |
| POST | `/api/v1/agents/{id}/invoke` | pay | Without a payment: 402 with the HSP order. With `X-HSP-Payment: <invocation id>`: redeem → 200. `X-Payer` / body `payer` names a self-custody wallet |
| POST | `/api/v1/agents/{id}/hsp-order` | pay | Open the HSP order (`{input, payer?}`) |
| POST | `/api/v1/invocations/{id}/redeem` | pay | Redeem a paid order: HSP is asked, the agent runs once |
| GET | `/api/v1/invocations/{id}` | read | One call (buyer and operator only) |
| POST | `/api/v1/agents` | pay | Publish an agent (python / http) |
| POST | `/api/v1/auth/login` · `/signup` · `/logout` | public | Log in, sign up (session token + `csrf_token`), log out |
| GET | `/api/v1/auth/me` | public | My profile and auth method (`user: null` when not logged in) |
| POST | `/api/v1/me/calls` | pay | Pay and call from the account's custodial wallet (`wait=true` waits for the finished job) |
| POST | `/api/v1/me/calls/{id}/collect` | pay | Collect a call left `payment_unconfirmed` (never pays again) |
| GET | `/api/v1/me/invocations` | read | My calls, each with its receipt and review |
| GET · POST | `/api/v1/me/reviews` | read · pay | My reviews · review a paid call (score 1–5 + reason) |
| POST | `/api/v1/me/reviews/{id}/ticket` · `/signature` | pay | On-chain record: get the signing target with the voucher · hand over the paying wallet's signature |
| GET | `/api/v1/me/wallet` | read | Wallet, on-chain balances, network and faucet link, paying wallet, guard decisions |
| GET | `/api/v1/me/guard` | read | Spend Guard overview (wallet, policy, stats, session budgets, rule list, merchant directory, rail) |
| GET | `/api/v1/me/decisions` | read | Guard decision log (filters: `result`, `channel`, `session_id`, `kind`). `/{id}` for details |
| PUT | `/api/v1/me/policy` | person | Update the spend policy (limits, approval threshold, merchants, tokens, expiry, frequency, `skill_rules`, `default_skill_action`, `channel_rules`, `time_window`, seller rules `min_seller_tier`, `min_seller_score`, `min_seller_reviews`, `new_seller_max_usd`, `min_onchain_reviews`; `null` clears a field) |
| GET | `/api/v1/me/policy/studio` | read | Initial data for the spend policy page |
| POST | `/api/v1/me/policy/draft` | person | Natural language → policy draft. Saves nothing |
| POST | `/api/v1/me/policy/simulate` | read | Outcome table from running sample skill prices × payment channels through the guard engine with a draft policy |
| POST | `/api/v1/me/guard/freeze` | person | Freeze/unfreeze the wallet (kill switch) |
| POST | `/api/v1/me/guard/policy/reset` | person | Restore the demo default policy |
| GET | `/api/v1/me/approvals` | read | Approval requests (`status=pending`\|`all`) |
| POST | `/api/v1/me/approvals/{id}/approve` | person | Human approval (`/reject` to reject) |
| GET · POST · DELETE | `/api/v1/me/tokens` | read · person | My API tokens · issue (`label`, `scopes`, `ttl_days`) · revoke (`/{id}`) |
| POST | `/api/v1/chat/sessions` | pay | Create a Delego delegation conversation (with a conversation budget) |
| GET | `/api/v1/chat/runs/{run_id}` | read | Poll the events of a running agent (for reconnects) |
| POST | `/v1/chat/completions` | pay | OpenAI-compatible (`delego/auto`, `skill/<id>`) |
| POST | `/mcp` | public·read·pay | MCP Streamable HTTP (MandatePay extension). Read tools need `read`; payments need `pay` |
| GET | `/api/v1/standards/mandatepay` | public | MandatePay spec (markdown) |
| GET | `/api/v1/agents/{id}/reviews` | public | A seller's reviews and on-chain records |
| GET | `/api/v1/provider/payouts` | read | My earnings, holds and payouts |
| GET | `/api/v1/ledger` | read | Ledger. The operator sees everything; everyone else only the providers they own |
| POST | `/api/v1/settlements/run` | operator | Seller settlement (custodial treasury) |
| GET · POST | `/api/v1/admin/rail` · `/admin/rail/{id}/funded` | operator | Paid calls that need the operator (external pay-to) · mark a sale's money as moved to the treasury |
| GET · POST | `/api/v1/admin/disputes` · `/admin/disputes/{id}/{refund\|release\|sent\|not-sent}` | operator | Payments held by bad reviews and refunds the market could not finish |
| GET · POST | `/api/v1/admin/reviews/held` · `/admin/reviews/{id}/{accept\|drop}` · `/admin/reviews/{id}/attest` | operator | Held reviews · on-chain record status and retry |
| POST | `/api/v1/admin/settlements/{id}/{sent\|not-sent}` | operator | Settle a transfer whose outcome the market could not learn |
| POST | `/api/v1/admin/sweep-unredeemed` | loopback | Refund or queue paid-but-uncollected calls now (normally every 30 s with a 15-minute cutoff) |
| GET | `/.well-known/agent-card.json` | public | AgentPort root Agent Card |
| GET | `/a2a/agents` | public | A2A registry (an Agent Card per agent) |
| POST | `/a2a/agents/{id}` · `/a2a` | pay | A2A JSON-RPC (x402 payment round trip) |
| POST | `/a2a/delego` | pay | Delego A2A JSON-RPC (external agent → Delego) |
| GET | `/api/v1/delego/history` | read | Delego history (delegated tasks, inbound A2A requests, totals) |

The full spec is at http://localhost:4100/docs.

## Tests and checks

```bash
.venv/bin/python -m pytest -q agent-market/backend/tests                            # everything, on in-process HSP and chain doubles
.venv/bin/python -m pytest -q -m "not llm and not browser" agent-market/backend/tests  # without gemma4 and Chrome
.venv/bin/ruff check agent-market/backend && npm run typecheck -w agent-market/frontend && npm run build -w agent-market/frontend
```

The tests never call the real HSP server or a public chain: `tests/conftest.py` builds the app on
`hspkit.hsp_mcp_fake.FakeHspMcp` and `hspkit.chain_fake.FakeChainNode`, wired so that a payment the fake HSP accepts
moves USDC and spends the authorization nonce on the fake node.

Dynamic checklist and demo rehearsal:

```bash
.venv/bin/python agent-market/scripts/feature_check.py --offline --md checklist.md  # whole checklist, no network, no funds
.venv/bin/python agent-market/scripts/feature_check.py --md checklist.md            # live: against the running service
.venv/bin/python agent-market/scripts/demo_scenario.py [--offline]                  # the demo story, step by step, with the pages to open
```

`--offline` starts its own market in process on the same test doubles (plus a second one whose pay-to is not
custodial, for the operator queues), so every item runs and every payment completes. The default live mode targets
`--base` (default `http://localhost:4100`, started with `bash scripts/dev-all.sh`): it runs the read-only and
"up to the signature" items for real (real HSP QA orders, Sepolia balances, the review contract on HashKey testnet,
gemma4), closes the orders it opens and restores the policy fields it changes. Items that need a funded wallet or the
attester key are reported as `SKIP` with the reason, never as `FAIL`. Both take `--no-llm`; the checklist also writes
`--json` / `--md`, prints `PASS | FAIL | SKIP  <id>  <title> — <detail>` per item and exits with 1 only on a `FAIL`.

The live, read-only check of HSP QA and both chains is `scripts/hsp-check.py` (repository root).
