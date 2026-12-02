# AgentPort · Delego planning document

**AgentPort — The Gateway to Agent Economy · Delego — Think, Delegate, and Execute (the AI agent you hand work to over A2A)**

| Item | Details |
|---|---|
| Project | AgentPort · Delego (HSP2026 · autonomous AI-agent payments track) |
| Key idea | Search, translation and image generation agents each publish a price list, and the user agent picks and calls the ones it needs. Each call goes Mandate creation → signature → HSP Gateway payment → result. |
| Payment infrastructure | HSP (HashKey Merchant API v2.3.0): Cart Mandate, merchant_authorization (ES256K), HMAC, x402 v2 method_data, Payment Mandate (EIP-712) |
| Components | FastAPI backend · React TS frontend · A2A gateway (an Agent Card per agent) · MCP server (Claude integration) · OpenAI-compatible API · Delego on gemma4 26B-A4B MoE (with the built-in Spend Guard). AgentPort (`/`) and Delego (`/delego`) have separate screens on the same origin |
| Date | 2026-11-27 |

---

## 1. Summary

1. Agents on the market each publish a **price list**. There are three pricing models:
   - Flat price per call (`per_call`)
   - Per unit of usage (`per_unit`, e.g. per 1,000 characters)
   - Tiered (`tiered`, e.g. 512px / 1024px / poster)
2. One call maps to one HSP one-time Cart Mandate and runs as follows:
   1. Called without payment, the server returns **HTTP 402** and a Cart Mandate (with the merchant's ES256K signature).
   2. The user agent asks the **Spend Guard** for a signature.
   3. Only if the policy check passes does the guard sign the **Payment Mandate** with EIP-712 and submit it to HSP Gateway.
   4. The Gateway verifies the signature and executes on chain (included → safe → finalized).
   5. The user agent calls again with the `X-HSP-Payment` header and gets the result and a receipt (tx hash).
3. There are two ways to publish an agent:
   - **Python code upload**: runs in an isolated sandbox.
   - **HTTP API registration**: the market calls it with HMAC signature headers.
4. If the payment went through but the agent run fails, the guard verifies the original transaction and runs an **automatic on-chain refund**. The provider's share accrues in the ledger and is paid out by **on-chain settlement**.
5. With the **MCP server**, MCP clients such as Claude can find, install, pay for and use market skills directly.
6. **Delego** (gemma4 26B-A4B MoE) reads the user's request, finds the agents it needs in AgentPort's A2A registry and delegates to them, handles their payment requests itself, and combines the results. Delego is an A2A agent too, so other agents can hand it work.

## 2. Background and problem

| Problem | Today | Solution |
|---|---|---|
| Monetizing agents | Billing built for people: subscriptions, API keys, prepaid credit | Per-call micropayments through HTTP 402 and HSP |
| Agent-to-agent trade | Card payments assume a human authenticates, and fees weigh heavily on small amounts | Stablecoins and HSP Gateway (the merchant covers gas) |
| Tying payment to execution | Weak proof of what the money paid for | Fix the input before payment (request_hash), bind it to the Cart Mandate's cart_hash, and issue a receipt |
| Uncontrolled spending | An agent holding the wallet key cannot be controlled | The guard holds the key and blocks policy violations at signing |
| Provider settlement | Opaque fees and settlement records | Show the platform fee as a modifier on the checkout screen; per-provider ledger and on-chain settlement |

## 3. Users and roles

| User | Goal | Main screens and tools |
|---|---|---|
| User (person) | Try the agents they need once, pay only for what they use, and control what agents spend | AgentPort (market, call console, account wallet, history), Delego (chat, spend policy, wallet, history) |
| Delego (gemma4) | Find the agents it needs over A2A, delegate to them, pay on its own and combine the results | Delego chat, A2A (`/a2a/agents`, `/a2a/delego`) |
| External AI client (Claude) | Install, pay for and call market skills over MCP | MCP server |
| Provider | Publish their own agent (code or API) and earn per call | Agent publishing, provider dashboard |
| Operator (admin) | Monitor payments and blocks, run provider settlement | Spend Guard (decision log, stats), Providers & settlement (running settlement and the full ledger are operator-only), Gateway explorer |

## 4. Features

| ID | Feature | Description |
|---|---|---|
| F-01 | Catalog | Search, categories, sorting, price lists, call count, success rate, average response time |
| F-02 | Price list and quote | Quotes for the per_call / per_unit / tiered models with a 10% platform fee added |
| F-03 | x402 call | `POST /api/v1/agents/{id}/invoke` → 402 + Cart Mandate (with the `PAYMENT-REQUIRED` header) → retry with `X-HSP-Payment` |
| F-04 | Payment confirmation | Webhooks (HMAC `t=,v1=`) together with merchant API queries. A payment counts as confirmed at `payment-included` |
| F-05 | Execution and receipt | The input is fixed at payment time (request_hash) and runs idempotently. The receipt records the tx hash, flow_id and payer |
| F-06 | Automatic refund | If the run fails, the treasury refunds the payer. The guard verifies the original transaction |
| F-07 | Python upload | AST policy check, `python -I -S -B`, rlimit, macOS sandbox-exec (network and writes blocked), 10 s limit |
| F-08 | API registration | Registered after a health check. Each call carries an `X-Market-Signature` HMAC signature |
| F-09 | Ledger and settlement | Gross / fee / net per provider. On-chain settlement from the treasury to each provider's payout address (the guard checks the recipient allow list). Manual runs by the operator plus an **automatic settlement loop** (every `SETTLEMENT_INTERVAL_SEC` it pays unsettled balances of at least `SETTLEMENT_MIN_USD` or older than `SETTLEMENT_MAX_AGE_SEC`; settlement records carry `mode` auto/manual) |
| F-10 | Delego (A2A AI agent) | gemma4 thinks through the OpenAI-compatible API, delegates to AgentPort agents over A2A and pays with A2A x402 (MandatePay). It checks the guard state with `spend_guard_status` (read-only). Each conversation has a budget scope. External agents can also hand work to Delego at `/a2a/delego` |
| F-11 | MCP server | Skill search, quotes, calls, installs. Installed skills are registered dynamically as `skill_<id>` tools, with a tools/list_changed notification |
| F-12 | Spend Guard (built into Delego) | Key custody, policy check before signing (27 rules: per-transaction, daily and monthly limits, session budgets, allowed merchants, expiry, frequency, duplicates, approval threshold, skill scope, payment channels, hours, etc.), kill switch, decision log. Screens `/delego/policy`, `/delego/guard`, `/delego/wallet` and the Guard tab in the chat |
| F-13 | Human approval | Payments over the approval threshold wait, and are signed once approved on the delegation card, the Guard tab, Delego's Wallet or the Spend Guard console. If the agent stops waiting, the approval request is withdrawn |
| F-14 | Permission levels | API token scopes (`read`, `pay`), lifetime (30 days by default) and revocation. Policy changes, approvals, freezing and token issuance are reserved for a person's login session (CSRF check for cookies). Running settlement and the full ledger are operator-only |

### Built-in agents

Competing providers offer the same capability at different prices and quality (two translators, two image agents). The user agent compares price lists and picks what it needs.

| Agent | Provider | Price list (total incl. fee) | Engine |
|---|---|---|---|
| Web search agent | Market Labs | Basic $0.011 / Deep $0.033 | Wikipedia API (built-in knowledge base when offline) |
| Translation agent | LinguaBridge | $0.011 per 1,000 chars (min $0.0055) | gemma4 (phrasebook fallback without it) |
| Image generation agent | PixelForge | 512px $0.044 / 1024px $0.088 / poster $1.32 | gemma4 art director + vector renderer (SVG/PNG) |
| Document summarizer | Market Labs | $0.0055 per 2,000 chars | gemma4 (extractive summary without it) |
| Translator Lite (rival) | TransLite | $0.0044 per call (up to 1,000 chars) | Low-cost translation for short texts only |
| Sketch image (rival) | SketchBot | $0.0165 per call (512px) | Procedural sketch without an LLM |
| Word stats (Python upload) | Community Dev | $0.0055 | Python code upload example |
| Unit converter (API) | Community Dev | $0.0022 | HTTP API registration example |

## 5. Payment flow (HSP mapping)

```
User agent               AgentPort (merchant)            Spend Guard (built-in)           HSP Gateway                 Chain
  │ POST /invoke {input}   │                               │                                │                           │
  │───────────────────────▶│ ① fix input · quote           │                                │                           │
  │                        │ ② Cart Mandate + ES256K JWT ──────────────────────────────────▶│ POST /merchant/orders     │
  │◀── 402 + accepts[] ────│                               │                                │                           │
  │ authorize(flow_id) ───────────────────────────────────▶│ ③ flow · JWT check · policy    │                           │
  │                        │                               │ ④ EIP-712 sign only if allowed │                           │
  │                        │                               │───────── pay-mandate ─────────▶│ ⑤ verify sig·amount·payee │
  │                        │                               │                                │──────── transfer ────────▶│
  │                        │◀─────────── webhook ───────────── included/safe/finalized ─────│                           │
  │ POST /invoke           │                               │                                │                           │
  │ + X-HSP-Payment ──────▶│ ⑥ confirm payment → run agent │                                │                           │
  │◀── 200 result + receipt│                               │                                │                           │
```

| HSP field | Value |
|---|---|
| `contents.id` (ID1) | `AP-<invocation>` |
| `details.id` (ID2, = payment_mandate_id) | `AP-…-PR` |
| `display_items` | `<agent name> — 1 call (<pricing detail>)` |
| `modifiers.additional_display_items` | `Platform fee 10%` |
| `method_data` | x402Version 2, hashkey-testnet USDC (EIP-3009) / USDT (Permit2), `pay_to` = market treasury |
| `cart_expiry` | 30 minutes |
| Payment Mandate | `payment_mandate_contents` + EIP-712 signature. The nonce is `sha256(canonical(mandate_core))`, which ties cart_hash, amount, recipient and request together |

### 5.1 MandatePay — a payment standard for MCP and the OpenAI-compatible API

MandatePay (`org.hsp2026/mandatepay`) carries the HTTP flow above into MCP and the OpenAI-compatible API. The spec is [../../docs/standards/MandatePay-v0.1.md](../../docs/standards/MandatePay-v0.1.md).

| Step | MCP (`/mcp`) | OpenAI-compatible API (`/v1`) |
|---|---|---|
| Capabilities and prices | `capabilities.extensions` in `initialize`, price list in the `_meta` of `tools/list` | `mandatepay.pricing` in `GET /v1/models` |
| Payment request | Extension-only result `payment-required` (`isError` PaymentRequired for x402 clients) | HTTP 402 + `PAYMENT-REQUIRED` |
| Payment proof | Same `tools/call` retried + PaymentPayload in `_meta` | `PAYMENT-SIGNATURE` / `X-HSP-Payment` |
| Receipt | Receipt in the result `_meta` + `x402/payment-response` | `PAYMENT-RESPONSE` + `mandatepay.receipts` |

- The payer is one of three:
  - Guard payer (custodial wallet, `hsp-payment`)
  - Local-key payer (signs after a local policy check, `signed-mandate` → the server relays it to HSP Gateway)
  - Delegated payment (a host without payment support, such as Claude → the token user's wallet, checked by the guard)
- The demo AI chat's gemma4 agent uses exactly this structure.
  - The LLM is called through the OpenAI-compatible API.
  - Skills are bought through an MCP client (it advertises the MandatePay extension → native payment).
  - The screen calls the agent through the OpenAI streaming API.

## 6. Spend Guard (built into Delego)

- The guard runs inside the AgentPort · Delego process (`agent_market/guard/`). There is no separate service or port; payment code calls the same engine through an in-process transport. The detailed design is in [spend-guard.md](spend-guard.md).
- The guard holds user wallets and encrypts their keys with Fernet. Keys are never exposed to agents, the UI or MCP.
- The agent (gemma4) can only read the guard state. Only a person can change the policy, freeze the wallet or approve payments, in the app.
- User wallets start with this default policy:

  | Item | Default |
  |---|---|
  | Per-transaction limit | $1.00 |
  | Daily limit | $10.00 |
  | Human approval threshold | Over $0.08 |
  | Allowed merchant | `AgentPort` (registered pay_to only) |
  | Maximum cart validity | 1 hour |

- Each conversation session has a budget scope ($1.00 by default).
- Blocks you can see in the demo:
  - Poster image $1.32 → `PER_TX_LIMIT`
  - Session budget exceeded → `SCOPE_BUDGET`
  - HD image $0.088 → waits for human approval
  - Wallet frozen → `WALLET_FROZEN`
- The treasury wallet can be used only for `refund` and `settlement` (or `payout`).
  - Refunds go only to the payer of the original transaction, up to the amount paid.
  - Settlements go only to registered provider payout addresses.

## 7. System components

| Component | Technology | Location |
|---|---|---|
| API server | FastAPI, SQLite (WAL) | `backend/agent_market/` (:4100) |
| Web UI | React 19 + TS + Vite | `frontend/` (the backend serves the build) |
| MCP server | MCP Python SDK 2.x (stdio, streamable HTTP) | `agent_market/mcp_server.py` |
| LLM | Ollama `gemma4:26b-a4b-it-q4_K_M` (OpenAI-compatible Chat Completions, standard tool calling) | `hspkit.llm` |
| HSP integration | hspkit (merchant client, Paywall, PayingClient) | `shared/hspkit` |
| HSP Gateway | Sandbox (:4000). The chain is simulated, or real transactions on HashKey Chain testnet (`CHAIN_MODE=hashkey-testnet`, the relayer broadcasts USDC `transferWithAuthorization`). Live mode switches to HashKey QA/production | `hsp-gateway-sandbox/` |
| Spend Guard | Wallet custody, policy, approvals, refund and settlement signatures, decision log (built into Delego) | `backend/agent_market/guard/` |

## 8. API summary

| Method | Path | Description |
|---|---|---|
| GET | `/api/v1/agents`, `/api/v1/agents/{id}` | Catalog, details (price list, schema) |
| POST | `/api/v1/agents/{id}/quote` | Quote |
| POST | `/api/v1/agents/{id}/invoke` | x402 call (402 / 200 / 502 + refund) |
| POST | `/api/v1/agents` | Publish an agent (python / http) |
| POST | `/api/v1/agents/test-code` | Sandbox test run |
| POST | `/api/v1/me/calls` | Pay and call from my wallet (shared by the UI, chat and MCP) |
| GET | `/api/v1/me/wallet`, `/api/v1/me/approvals` | Wallet, approval requests |
| GET/PUT/POST | `/api/v1/me/guard`, `/api/v1/me/decisions`, `/api/v1/me/policy`, `/api/v1/me/guard/freeze`, `/api/v1/me/guard/policy/reset` | Spend Guard overview, decision log, policy, kill switch |
| POST | `/api/v1/chat/sessions/{id}/messages` | Run Delego (poll with `/api/v1/chat/runs/{id}`) |
| GET | `/a2a/agents`, `/a2a/agents/{id}/.well-known/agent-card.json` | A2A registry, agent cards |
| POST | `/a2a/agents/{id}`, `/a2a` | A2A JSON-RPC (message/send · tasks/get · tasks/cancel, x402 payment) |
| POST | `/a2a/delego` | Delego A2A JSON-RPC (Bearer token) · `GET /api/v1/delego/history` for the delegation history |
| GET/POST | `/api/v1/me/installs`, `/api/v1/me/tokens`, `/api/v1/mcp/config` | MCP integration (token issuance needs a person's session) |
| DELETE | `/api/v1/me/tokens/{id}` | Revoke a token (person's session only) |
| GET | `/api/v1/ledger` | Ledger (the operator sees everything; others only their own providers) |
| POST | `/api/v1/settlements/run` | On-chain settlement (operator only) |
| GET | `/.well-known/agent-card.json` | AgentPort gateway Agent Card (skills, price lists) |

## 9. Risks and mitigations

| Risk | Mitigation |
|---|---|
| Abuse through uploaded code | AST policy check, isolated interpreter, rlimit, sandbox-exec. Replace with containers or gVisor in production |
| LLM misbehavior or overspending | Policy checks run in the guard, outside the LLM. Session budgets, at most 4 paid calls per request, approval threshold |
| Run fails after payment | Automatic refund, after verifying the original transaction, of no more than the amount paid |
| Missed webhooks | Merchant API polling in parallel |
| Gas versus small amounts | HashKey Chain and merchant-paid gas (`gas_fee_advanced`) |
| Access to the real QA | The sandbox applies the same validation rules as the spec. Switch with `HSP_MODE=live`; credentials must be issued |

## 10. Success metrics (for the demo)

- One call goes 402 → signature → on-chain included → result within 2 seconds (1 s sandbox blocks).
- The gemma4 agent buys two skills on its own and answers within 30 seconds.
- 100% of policy-violating payments are blocked without a signature being created.
- Every payment matches across the Gateway records, receipts and the ledger.
