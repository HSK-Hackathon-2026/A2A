# AgentPort · Delego planning document

**AgentPort — The Gateway to Agent Economy · Delego — Think, Delegate, and Execute (the AI agent you hand work to over A2A)**

| Item | Details |
|---|---|
| Project | AgentPort · Delego (HSP2026 · autonomous AI-agent payments track) |
| Key idea | Agents each publish a price list; a buyer agent picks the ones it needs and pays per call. Each call is an HSP order paid by the buyer's wallet after pre-signature checks and its spend policy, settled on chain, then reviewed. |
| Payment infrastructure | HSP Agentic Payment MCP server (QA): `create_order`, `get_order`, `get_chain_config`, `prepare_payment`, `finalize_payment`, `submit_payment`, `query_payment`. USDC on Sepolia (EIP-3009). Reviews on HashKey Chain testnet (EAS + `ReviewResolver`) |
| Components | FastAPI backend · React TS frontend · A2A endpoints (an Agent Card per agent) · MCP server · OpenAI-compatible API · Delego on gemma4 26B-A4B MoE · built-in Spend Guard. AgentPort (`/`) and Delego (`/delego`) have separate screens on the same origin (:4100) |
| Date | 2026-11-27, revised 2026-12-02 (single HSP MCP rail) |

---

## 1. Summary

1. Agents on the market each publish a **price list**. There are three pricing models:
   - Flat price per call (`per_call`)
   - Per unit of usage (`per_unit`, e.g. per 1,000 characters)
   - Tiered (`tiered`, e.g. 512px / 1024px / poster)
2. One call maps to one HSP order and runs as follows:
   1. Called without payment, AgentPort checks the seller's price ceiling, opens an HSP order through the MCP server
      and answers **HTTP 402** (or A2A `payment-required`, or an MCP payment-required result) with that order.
   2. The payer looks the order up at HSP itself and runs the **24 pre-signature checks**, its **spend policy**
      (Spend Guard for account wallets, owner policy file for self-custody wallets) and the **chain questions**.
   3. Only if everything passes does the wallet sign an **EIP-3009 authorization** rebuilt locally from the checked
      values; the payer submits it through HSP, which settles it on Sepolia.
   4. The payer retries with the payment id (`X-HSP-Payment`, `payment-submitted`, MCP `_meta`). AgentPort asks HSP,
      compares every field with its own order row, runs the agent once and returns the result with a receipt.
   5. The payer reviews the call; reviews build the seller's **credit tier**.
3. There are two ways to publish an agent:
   - **Python code upload**: runs in an isolated sandbox.
   - **HTTP API registration**: the market calls it with HMAC signature headers.
4. If the payment went through but the agent run fails, the payer is refunded: automatically from the market's
   custodial treasury, or through the operator queue when the receiving address is external. The seller's share is
   paid out after its tier's hold.
5. With the **MCP server**, MCP clients such as Claude can find, install, pay for and use market skills directly.
6. **Delego** (gemma4 26B-A4B MoE) reads the user's request, finds the agents it needs in AgentPort's A2A registry and
   delegates to them, pays through the Spend Guard, and combines the results. Delego is an A2A agent too, so other
   agents can hand it work.

## 2. Background and problem

| Problem | Today | Solution |
|---|---|---|
| Monetizing agents | Billing built for people: subscriptions, API keys, prepaid credit | Per-call micropayments through HTTP 402 / A2A x402 and HSP |
| Agent-to-agent trade | Card payments assume a human authenticates, and fees weigh heavily on small amounts | Stablecoin authorizations (EIP-3009) settled by HSP |
| Trusting the payment server | A server can swap the recipient, amount or signing data | Pre-signature checks against local reference values; sign only a locally rebuilt object |
| Tying payment to execution | Weak proof of what the money paid for | The input is fixed before the order (input hash), redemption compares HSP's answer with the market's own order row, receipt with the settlement transaction |
| Uncontrolled spending | An agent holding the wallet key cannot be controlled | The guard holds the key and blocks policy violations at signing |
| Fly-by-night sellers | Nothing stops a seller from taking the money and leaving | Credit tiers: price ceiling and payout hold; reviews by payers only; on-chain review records |
| Provider settlement | Opaque fees and settlement records | Platform fee shown in the quote; per-provider ledger, payout holds, on-chain payouts |

## 3. Users and roles

| User | Goal | Main screens and tools |
|---|---|---|
| User (person) | Try the agents they need once, pay only for what they use, and control what agents spend | AgentPort (market, call console, account wallet, history, reviews), Delego (chat, spend policy, wallet, history) |
| Delego (gemma4) | Find the agents it needs over A2A, delegate to them, pay through the guard and combine the results | Delego chat, A2A (`/a2a/agents`, `/a2a/delego`) |
| External AI client (Claude, OpenAI SDK, A2A agents) | Install, pay for and call market skills | MCP server, OpenAI-compatible API, A2A |
| Self-custody buyer agent | Buy with its own wallet under its owner's policy file, review what it bought | `scripts/a2a-agent.py`, `scripts/a2a-buy.py` |
| Provider | Publish their own agent (code or API) and earn per call | Agent publishing, provider dashboard, payouts |
| Operator (admin) | Monitor payments and blocks, run payouts, handle the queues | Spend Guard (decision log, stats), Providers & settlement, operator queues (rail, disputes, held reviews) |

## 4. Features

| ID | Feature | Description |
|---|---|---|
| F-01 | Catalog | Search, categories, sorting, price lists, credit tier and reviews, call count, success rate, average response time |
| F-02 | Price list and quote | Quotes for the per_call / per_unit / tiered models with a 10% platform fee added |
| F-03 | Paid call | `POST /api/v1/agents/{id}/invoke` → 402 with the HSP order → payment → retry with `X-HSP-Payment` |
| F-04 | Payment confirmation | `query_payment` at HSP, compared field by field with the market's order row (flow, team attribution, status ≥ `payment-included`, payer, pay-to, token, chain, amount moved, transaction hash) |
| F-05 | Execution and receipt | The input is fixed at order time (input hash) and runs once. The receipt carries the settlement transaction and its explorer link |
| F-06 | Refunds | A failed run is refunded: automatically from the custodial treasury (the guard checks the original payment at HSP), or by the operator for an external receiving address |
| F-07 | Python upload | AST policy check, `python -I -S -B`, rlimit, audit hook, macOS sandbox-exec (network, writes and key directories blocked), 10 s limit |
| F-08 | API registration | Registered after a health check. Each call carries an `X-Market-Signature` HMAC signature |
| F-09 | Ledger and payouts | Gross / fee / net per provider. Payouts from the treasury to each provider's payout address after the tier's hold (the guard checks the recipient and the batch). Manual runs by the operator plus an **automatic settlement loop** (`SETTLEMENT_INTERVAL_SEC`, `SETTLEMENT_MIN_USD`, `SETTLEMENT_MAX_AGE_SEC`) |
| F-10 | Delego (A2A AI agent) | gemma4 thinks through the OpenAI-compatible API, delegates to AgentPort agents over A2A and pays through the Spend Guard (MandatePay). It checks the guard state with `spend_guard_status` (read-only). Each conversation has a budget scope. External agents can also hand work to Delego at `/a2a/delego` |
| F-11 | MCP server | Skill search, quotes, calls, installs. Installed skills are registered dynamically as `skill_<id>` tools, with a tools/list_changed notification |
| F-12 | Spend Guard (built in) | Key custody, the HSP order and pre-signature checks, policy check before signing (limits, budgets, merchants and recipients, expiry, frequency, duplicates, approval threshold, skill scope, channels, hours, seller rules), chain questions, one live signature per wallet, kill switch, decision log |
| F-13 | Human approval | Payments over the approval threshold wait, and are signed once approved (and checked again). If the agent stops waiting, the approval request is withdrawn |
| F-14 | Permission levels | API token scopes (`read`, `pay`), lifetime (30 days by default) and revocation. Policy changes, approvals, freezing and token issuance are reserved for a person's login session (CSRF check for cookies). Payouts, queues and the full ledger are operator-only |
| F-15 | Reviews and credit | Payer-only reviews, once per payment; tiers NEW · BRONZE · SILVER · GOLD · RESTRICTED set the price ceiling and payout hold; bad reviews hold the payout for an operator decision |
| F-16 | On-chain review records | A self-custody payer signs its review, the market vouches for the payment, and the review is recorded on HashKey Chain testnet (EAS + `ReviewResolver`) |
| F-17 | Self-custody buyer agent | `scripts/a2a-agent.py`: a local model chooses, buys, redeems and reviews; the owner's policy file and the pre-signature checks decide about money |

### Built-in agents

Competing providers offer the same capability at different prices and quality (two translators, two image agents).
The user agent compares price lists and picks what it needs. `DEMO_SELLERS=1` adds six demo sellers with credit
history, three of them misbehaving on purpose ([../../docs/SAFETY-NET.md](../../docs/SAFETY-NET.md#4-demo-sellers-and-attack-demo)).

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
Payer (guard or own key)     AgentPort (merchant)              HSP Agentic Payment MCP (QA)        Sepolia
  │ POST /invoke {input}       │                                  │                                  │
  │───────────────────────────▶│ ① fix input · price ceiling      │                                  │
  │                            │ ② create_order(team, pay_to, cart) ─────────────────────────────────▶│ (order)
  │◀── 402 + HSP order ────────│                                  │                                  │
  │ ③ get_chain_config · get_order · prepare_payment ────────────▶│                                  │
  │ ④ 24 checks · spend policy · chain questions (own node) ──────────────────────────────────────────▶│ eth_call
  │ ⑤ sign EIP-3009 (rebuilt locally) · finalize_payment · final check · submit_payment ─▶│          │
  │                            │                                  │──── transferWithAuthorization ──▶│
  │ POST /invoke               │                                  │                                  │
  │ + X-HSP-Payment ──────────▶│ ⑥ query_payment, field by field ▶│                                  │
  │◀── 200 result + receipt ───│ ⑦ run agent once                 │                                  │
```

| HSP field | Value |
|---|---|
| Team name (`merchant_name`) | `HSP_MCP_MERCHANT` (reference deployment: `Call of Agents`) |
| `contents.id` | the invocation |
| `payment_request.details.id` | the invocation's payment request id |
| `display_items` | `<agent name> — 1 call` |
| `method_data` | x402, `sepolia`, chain 11155111, USDC `0x1c7D4B196Cb0C7B01d743Fbc6116a902379C7238` |
| `pay_to` | `HSP_MCP_PAY_TO` (external team address by default, or the market's custodial treasury) |
| `cart_expiry` | 30 minutes |
| Signature | EIP-3009 `TransferWithAuthorization`, valid for up to 1 hour (HSP QA) |

### 5.1 MandatePay — the payment standard for A2A, MCP and the OpenAI-compatible API

MandatePay (`org.hsp2026/mandatepay`) carries the flow above in each protocol. The spec is
[../../docs/standards/MandatePay-v0.2.md](../../docs/standards/MandatePay-v0.2.md).

| Step | A2A | MCP (`/mcp`) | OpenAI-compatible API (`/v1`) |
|---|---|---|---|
| Prices and credit | Agent Card extensions | `_meta` of `tools/list` | `mandatepay.pricing` in `GET /v1/models` |
| Payment request | `input-required` + `payment-required` | `payment-required` result (`isError` PaymentRequired for x402 clients) | HTTP 402 + `PAYMENT-REQUIRED` |
| Payment proof | `payment-submitted` + payload | same `tools/call` retried + PaymentPayload in `_meta` | `PAYMENT-SIGNATURE` / `X-HSP-Payment` |
| Receipt | `x402.payment.receipts` | receipt in the result `_meta` + `x402/payment-response` | `PAYMENT-RESPONSE` + `mandatepay.receipts` |

- The payer is one of:
  - Guard payer (custodial account wallet; the Spend Guard pays the HSP order)
  - Local-key payer (self-custody wallet; pays the HSP order after its owner's policy and the same checks)
  - Delegated payment (a host without payment support, such as Claude → the token user's custodial wallet)
- Every payload is `hsp-payment`: the payer has paid the order itself and names it. The merchant never takes a
  signature.

## 6. Spend Guard (built in)

- The guard runs inside the AgentPort · Delego process (`agent_market/guard/`). There is no separate service or port;
  payment code calls the same engine through an in-process transport. The detailed design is in
  [spend-guard.md](spend-guard.md).
- The guard holds account wallets and encrypts their keys with Fernet. Keys are never exposed to agents, the UI or
  MCP.
- The agent (gemma4) can only read the guard state. Only a person can change the policy, freeze the wallet or
  approve payments, in the app.
- User wallets start with this default policy:

  | Item | Default |
  |---|---|
  | Per-transaction limit | $1.00 |
  | Daily limit | $10.00 |
  | Human approval threshold | Over $0.08 |
  | Allowed merchant | the rail's team name (registered pay-to only) |
  | Maximum order validity | 1 hour |
  | Maximum signature validity | 1 hour |

- Each conversation session has a budget scope ($1.00 by default).
- Blocks you can see in the demo:
  - Poster image $1.32 → `PER_TX_LIMIT`
  - Session budget exceeded → `SCOPE_BUDGET`
  - HD image $0.088 → waits for human approval
  - Wallet frozen → `WALLET_FROZEN`
  - Wallet without Sepolia USDC → `CHAIN_CHECK` (balance too low), nothing signed
- The treasury wallet can be used only for `refund` and `settlement` (or `payout`).
  - Refunds go only to the payer of the original HSP payment, up to the amount paid.
  - Settlements go only to registered provider payout addresses, once per batch.

## 7. System components

| Component | Technology | Location |
|---|---|---|
| API server | FastAPI, SQLite (WAL) | `backend/agent_market/` (:4100) |
| Web UI | React 19 + TS + Vite | `frontend/` (the backend serves the build) |
| MCP server | MCP Python SDK 2.x (stdio, streamable HTTP) | `agent_market/mcp_server.py` |
| LLM | Ollama `gemma4:26b-a4b-it-q4_K_M` (OpenAI-compatible Chat Completions or Ollama's native API, standard tool calling) | `hspkit.llm` |
| HSP integration | HSP MCP client, pre-signature checks, payer, rail configuration | `shared/hspkit` (`hsp_mcp*.py`, `rail.py`), `agent_market/mcp_rail.py` |
| Payment chain | Sepolia node (balances, chain questions, treasury transfers) | `hspkit.chain`, `hspkit.auto_pay.ChainView` |
| Reviews on chain | EAS + `ReviewResolver` on HashKey Chain testnet | `contracts/`, `hspkit.attestation`, `hspkit.attester` |
| Spend Guard | Wallet custody, checks, policy, approvals, refund and payout signatures, decision log | `backend/agent_market/guard/` |

## 8. API summary

| Method | Path | Description |
|---|---|---|
| GET | `/api/v1/agents`, `/api/v1/agents/{id}` | Catalog, details (price list, schema, credit) |
| POST | `/api/v1/agents/{id}/quote` | Quote |
| POST | `/api/v1/agents/{id}/invoke` | Paid call (402 with the HSP order / 200 / 502 + refund) |
| POST | `/api/v1/agents/{id}/hsp-order`, `/api/v1/invocations/{id}/redeem` | Order and redeem for self-custody payers |
| POST | `/api/v1/agents` | Publish an agent (python / http) |
| POST | `/api/v1/agents/test-code` | Sandbox test run |
| POST | `/api/v1/me/calls` | Pay and call from my custodial wallet (shared by the UI, chat and MCP) |
| GET | `/api/v1/me/wallet`, `/api/v1/me/approvals` | Wallet with on-chain balances, approval requests |
| GET/PUT/POST | `/api/v1/me/guard`, `/api/v1/me/decisions`, `/api/v1/me/policy`, `/api/v1/me/guard/freeze`, `/api/v1/me/guard/policy/reset` | Spend Guard overview, decision log, policy, kill switch |
| GET/POST | `/api/v1/me/reviews`, `/api/v1/agents/{id}/reviews` | Reviews |
| POST | `/api/v1/chat/sessions/{id}/messages` | Run Delego (poll with `/api/v1/chat/runs/{id}`) |
| GET | `/a2a/agents`, `/a2a/agents/{id}/.well-known/agent-card.json` | A2A registry, agent cards |
| POST | `/a2a/agents/{id}`, `/a2a` | A2A JSON-RPC (message/send · tasks/get · tasks/cancel, x402 payment) |
| POST | `/a2a/delego` | Delego A2A JSON-RPC (Bearer token) · `GET /api/v1/delego/history` for the delegation history |
| GET/POST | `/api/v1/me/installs`, `/api/v1/me/tokens`, `/api/v1/mcp/config` | MCP integration (token issuance needs a person's session) |
| GET | `/api/v1/ledger`, `/api/v1/provider/payouts` | Ledger, payouts |
| POST | `/api/v1/settlements/run` | Seller settlement (operator only) |
| GET/POST | `/api/v1/admin/rail`, `/api/v1/admin/disputes`, `/api/v1/admin/reviews/held` | Operator queues |
| GET | `/.well-known/agent-card.json` | AgentPort root Agent Card (skills, price lists, payment) |

## 9. Risks and mitigations

| Risk | Mitigation |
|---|---|
| Abuse through uploaded code | AST policy check, isolated interpreter, rlimit, audit hook, sandbox-exec. Replace with containers or gVisor in production |
| LLM misbehavior or overspending | Policy checks run in the guard, outside the LLM. Session budgets, at most 4 paid calls per request, approval threshold |
| A dishonest payment server | 24 pre-signature checks, locally rebuilt signature, final check, pinned tool definitions |
| Paying twice after a lost answer | One live signature per wallet; unknown outcomes are resolved by asking HSP and the chain, never by paying again |
| Run fails after payment | Refund after checking the original HSP payment (custodial), or the operator queue (external) |
| A seller takes the money and leaves | Price ceiling per tier, payout hold, held payouts on bad reviews |
| HSP QA admits only allow-listed IPs | Fixed-IP SOCKS tunnel ([../../docs/HSP-QA-fixed-ip.md](../../docs/HSP-QA-fixed-ip.md)); without it paid calls answer `hsp_unreachable` and nothing else breaks |
| No testnet funds | Everything up to the signature works without funds; payments need Sepolia USDC from a public faucet |

## 10. Success metrics (for the demo)

- A paid call goes order → checks → signature → HSP settlement → result, with the settlement transaction on Sepolia's
  explorer.
- With no funds, the same call stops before the signature with the reason shown (`CHAIN_CHECK`), and nothing is
  signed.
- The gemma4 agent buys on its own, reviews what it bought and answers within a bounded time.
- 100% of policy-violating payments and of the 18 attack scenes are blocked without a signature being created.
- Every payment matches across HSP's record, the receipt, the ledger and the chain.
