# MandatePay v0.1 — Payment extension for A2A, MCP and the OpenAI-compatible API

> **Superseded by [MandatePay v0.2](MandatePay-v0.2.md) (2026-12-02).** This version describes the earlier local-gateway wire format (Cart Mandate JWT, `signed-mandate`, `extra.hsp.gateway`) and is kept for reference only.

| Field | Value |
|---|---|
| Status | Draft v0.1 |
| Extension identifier | `org.hsp2026/mandatepay` |
| Bindings | **Agent**: A2A x402 · **Protocol**: MCP (Model Context Protocol) extension · **API**: OpenAI-compatible Chat Completions |
| Based on | A2A 0.3 · A2A x402 extension, MCP extensions framework (SEP-2133), x402 v2 (message formats for payment requirements and proofs), AP2 Cart/Payment Mandate, HSP Merchant API v2.3.0 |
| Settlement | HSP (HashKey Settlement Platform) Gateway, stablecoins (USDC EIP-3009 / USDT Permit2) |
| Reference implementation | `shared/hspkit/hspkit/mandatepay`, AgentPort (`/a2a`, `/mcp`, `/v1`), Delego (`/delego`, `/a2a/delego`) |

## 1. Overview

MandatePay is a standard for carrying the **payment requirement → payment proof → settlement receipt** inside the call messages themselves when an AI agent calls another agent or a tool.

- It makes A2A agents, MCP server tools and models behind an OpenAI-compatible API **payable per call**.
- A payment is signed only after the user wallet's **spend-policy guard** (Spend Guard) has checked limits, allowed payees and expiry. Violations are blocked at the signing step.
- The **HSP Gateway** verifies and executes signed payments on-chain. The result carries a verifiable receipt (tx hash).
- The three bindings (A2A, MCP, OpenAI API) use the same data objects, so a single payment wallet and a single guard policy can govern every path.

### 1.1 Problems addressed

| Problem | MandatePay's answer |
|---|---|
| MCP itself has no concept of payment, so every paid tool is integrated in its own way | Negotiates the payment capability through MCP's official extension mechanism (`capabilities.extensions`) and delivers the payment requirement in a dedicated result format |
| If the LLM decides on payments, prompt injection or hallucination risks uncontrolled spending | The LLM decides only "what to buy". Signing authority rests solely with the policy guard (or a payer with a local policy) |
| Paying but never receiving the result, or reusing the same payment for a different job | Cart Mandate bound to the hash of the call arguments, single-use payment IDs, automatic refund when a paid result is never collected |
| Existing OpenAI SDKs and frameworks cannot handle payments | Adds x402 HTTP headers and a `mandatepay` extension field to the OpenAI-compatible API. A standard SDK can pay by plugging in only a transport layer |

### 1.2 Scope

- In scope: price disclosure, payment-requirement signaling, payment-proof delivery, settlement confirmation, receipts and refunds, human approval, error codes, and the three bindings.
- Out of scope: wallet key management (delegated to the guard implementation), merchant settlement cycles, and fiat payments.

## 2. Terminology

| Term | Definition |
|---|---|
| Payer | The party that calls a tool or agent and pays for it: an A2A client, an MCP client or an OpenAI API client (user agent) |
| Merchant | The party that provides paid agents, tools or models: an A2A agent (gateway), an MCP server or an OpenAI-compatible API server |
| Spend-policy guard (Spend Guard) | A service that holds the payer's wallet key and signs only payments that pass the policy |
| HSP Gateway | The settlement gateway responsible for issuing Cart Mandates (merchant API) and for verifying and executing Payment Mandates on-chain |
| Cart Mandate | An order signed by the merchant as an ES256K JWT. It contains the amount, the payee address and the expiry |
| Payment Mandate | A payment authorization signed by the payer with EIP-712. Its nonce is bound to the Cart Mandate hash |
| Receipt | Proof of a settled payment: payment ID, amount, payee, payer, HSP status and tx hash |

## 3. Design principles

1. **Reuse existing standards** — Payment requirements and proofs follow the x402 v2 message format (`x402Version`, `accepts[]`, `accepted`, `payload`). On the MCP side, the official extension mechanism is used.
2. **Block before signing** — A payment signature is created only after the policy checks pass (per-transaction and daily limits, budget, allowed merchants and payee addresses, Cart expiry and validity period, merchant signature, wallet freeze).
3. **Input binding** — A Cart Mandate is bound to the hash of `(tool, arguments)`. One payment cannot be used to run different arguments.
4. **Single use** — A payment ID is used for exactly one execution. Repeating the request with the same payment returns the same result (idempotent).
5. **Refund on failure** — If execution fails after payment, the payment is refunded automatically. If the payment went through but the result is never collected, it is refunded automatically after a set time (15 minutes in the reference implementation).
6. **Verifiable receipts** — Every successful result carries a tx hash and a verification URL.

## 4. Common data model

### 4.1 PricingInfo — Pre-call price disclosure

In MCP it is carried in `Tool._meta["org.hsp2026/mandatepay/pricing"]`; in the OpenAI API, in `mandatepay.pricing` of each `/v1/models` entry.

```json
{
  "version": "0.1", "currency": "USD", "model": "per_call", "merchant": "AgentPort",
  "settlement": {"rail": "HSP", "scheme": "hsp-mandate", "asset": "USDC", "network": "hashkey-testnet"},
  "fromUsd": "0.0044", "toUsd": "0.0044",
  "priceList": [{"label": "Single call", "price": "0.004", "fee": "0.0004", "total": "0.0044"}],
  "quoteTool": "market_quote", "description": "$0.004/call"
}
```

`model` is one of `per_call` (fixed), `tiered` (per option), `per_unit` (proportional to input size) or `dynamic` (quoted at call time). The authoritative amount is `accepts[].amount` in the payment requirement.

### 4.2 PaymentRequired — Payment requirement

It has the same shape as x402 v2 `PaymentRequired`. The `scheme` of each `accepts[]` entry is `hsp-mandate`, and `extra.hsp` carries the reference to the HSP Cart Mandate.

```json
{
  "x402Version": 2,
  "error": "payment_required",
  "resource": {"url": "mcp://agent-market/tools/skill_translator_lite", "description": "Translator Lite, single call",
               "mimeType": "application/json"},
  "accepts": [{
    "scheme": "hsp-mandate",
    "network": "eip155:133",
    "amount": "4400",
    "asset": "0x8FE3cB719Ee4410E236Cd6b72ab1fCDC06eF53c6",
    "payTo": "0xa29FA9d1B2cAC0949BF42faC556f3539635A2949",
    "maxTimeoutSeconds": 1799,
    "extra": {
      "name": "USD Coin", "version": "2", "symbol": "USDC", "decimals": 6, "currency": "USD",
      "amountUsd": "0.0044", "networkName": "hashkey-testnet", "protocol": "eip3009",
      "hsp": {
        "gateway": "http://localhost:4000", "merchant": "AgentPort",
        "paymentId": "ap_1a2214a01cc72e06d59b4", "flowId": "13b14703-027e-4c19-8bf7-805c1d78bccf",
        "paymentRequestId": "AP-1A2214A01CC72E06D59B4-PR", "cartMandateId": "AP-1A2214A01CC72E06D59B4",
        "cartExpiry": "2026-11-28T09:03:47Z", "confirmation": "payment-included",
        "paymentUrl": "http://localhost:4000/flow/13b14703-027e-4c19-8bf7-805c1d78bccf",
        "items": [{"label": "Translator Lite, single call", "amount": "0.004"}],
        "fees": [{"label": "Platform fee 10%", "amount": "0.0004"}]
      }
    }
  }],
  "extensions": {
    "org.hsp2026/mandatepay": {
      "version": "0.1",
      "call": {"name": "skill_translator_lite", "arguments": {"text": "Bonjour", "target_lang": "en"}},
      "quote": {"base": "0.004", "fee": "0.0004", "total": "0.0044", "currency": "USD"}
    }
  }
}
```

| Field | Rule |
|---|---|
| `amount` | Integer string in the token's smallest unit (USDC has 6 decimals → $0.0044 = `4400`) |
| `network` | CAIP-2 chain ID (`eip155:<chainId>`) |
| `extra.hsp.flowId` | HSP payment flow ID. The payer can fetch and verify this flow's Cart Mandate (including the merchant JWT) from the Gateway |
| `extra.hsp.paymentId` | Payment ID issued by the merchant. Used as the proof when the call is made again |
| `extensions[...].call` | The call being paid for (tool name and arguments). The Cart Mandate is bound to the hash of these arguments |

### 4.3 PaymentPayload — Payment proof

It has the shape of x402 v2 `PaymentPayload`. `payload.type` takes one of two values.

| type | Meaning | Settled by |
|---|---|---|
| `hsp-payment` | The payer side (guard) has already submitted the payment to the HSP Gateway and it is settled. The server only checks the status at the Gateway | Payer |
| `signed-mandate` | An AP2 Payment Mandate that the payer has only signed. The server submits it to the Gateway on the payer's behalf (in the same way as x402 `exact`) | Server (relay) |

```json
{
  "x402Version": 2,
  "resource": {"url": "mcp://agent-market/tools/skill_translator_lite", "...": "..."},
  "accepted": {"scheme": "hsp-mandate", "network": "eip155:133", "amount": "4400", "...": "..."},
  "payload": {
    "type": "hsp-payment",
    "paymentId": "ap_1a2214a01cc72e06d59b4",
    "flowId": "13b14703-027e-4c19-8bf7-805c1d78bccf",
    "txHash": "0x8c2ea66a68fd09366e705cdc737d8e12139525b45bf4875836f5818c7a5d9dcd",
    "payer": "0x9eeEa2161d2dD8413E0770F443901EE45447b7E3",
    "status": "payment-included"
  },
  "extensions": {"org.hsp2026/mandatepay": {"version": "0.1", "guardDecisionId": "dec_1a2214a01da069e79d14c"}}
}
```

For `signed-mandate`, the `payload` is `{"type": "signed-mandate", "paymentId", "flowId", "payer", "paymentMandate": {"payment_mandate_contents": {...}, "user_authorization": "0x<EIP-712 signature>"}}`.

### 4.4 SettlementResponse and Receipt — Receipts

A successful result carries both an x402-compatible summary (`SettlementResponse`) and the full HSP receipt (`Receipt`).

```json
{
  "x402/payment-response": {"success": true, "transaction": "0x8c2e…9dcd", "network": "eip155:133",
                            "payer": "0x9eeE…b7E3"},
  "org.hsp2026/mandatepay/receipt": {
    "paymentId": "ap_1a2214a01cc72e06d59b4", "flowId": "13b14703-…", "merchant": "AgentPort",
    "amountUsd": "0.0044", "currency": "USD", "asset": "USDC", "network": "hashkey-testnet",
    "payTo": "0xa29F…2949", "payer": "0x9eeE…b7E3", "cartMandateId": "AP-1A22…", "paymentRequestId": "AP-1A22…-PR",
    "status": "payment-included", "txHash": "0x8c2e…9dcd", "paidAt": "2026-11-28T08:33:48Z",
    "verifyUrl": "http://localhost:4000/flow/13b14703-…"
  }
}
```

### 4.5 PolicyDecision — Guard decision

Blocked and approval-pending results carry the guard's decision. `signed: false` means that no signature was created at all.

```json
{"decisionId": "dec_…", "result": "deny", "executionStatus": "blocked", "signed": false, "amountUsd": "1.32",
 "summary": "Blocked: per-transaction limit — $1.32 > $1.00",
 "violations": [{"code": "PER_TX_LIMIT", "name": "Per-transaction limit", "detail": "$1.32 > $1.00"}]}
```

### 4.6 Error codes

| Code | HTTP | Meaning |
|---|---|---|
| `payment_required` | 402 | Payment required (includes the payment requirement) |
| `payment_invalid` | 402 | Invalid payment proof (unknown payment, rejected by the Gateway, etc.) |
| `payment_pending` | 402 | Payment not yet confirmed |
| `payment_expired` | 402 | Cart Mandate expired |
| `price_exceeded` | 402 | Client price cap exceeded (no payment made) |
| `approval_required` | 402 | Human approval required by the spend policy (includes resume information) |
| `approval_timeout` | 402 | Timed out waiting for approval. The payer has canceled the pending approval request and has not signed |
| `spend_policy_blocked` | 403 | Blocked by the guard at the signing step |
| `approval_rejected` | 403 | A human rejected the approval |
| `input_mismatch` | 409 | Execution requested with arguments that differ from those bound to the payment |
| `execution_failed` | 502 | Execution failed after payment → automatic refund (includes the refund receipt) |
| `settlement_failed` | 502 | Settlement failed |
| `unauthorized` | 401 | Authentication required for delegated payments and agent models |

## 5. MCP binding (Protocol)

### 5.1 Capability negotiation

The server advertises the extension in `capabilities.extensions` of the `initialize` result.

```json
"extensions": {
  "org.hsp2026/mandatepay": {
    "version": "0.1", "schemes": ["hsp-mandate"], "payloads": ["hsp-payment", "signed-mandate"],
    "modes": ["native", "x402", "delegated"],
    "settlement": {"rail": "HSP", "gateway": "http://localhost:4000", "network": "hashkey-testnet", "assets": ["USDC", "USDT"]},
    "x402": {"version": 2, "metaKeys": ["x402/payment", "x402/payment-response"]},
    "merchant": "AgentPort"
  }
}
```

A client that can pay advertises the same identifier in `capabilities.extensions` of the `initialize` request.

```json
"extensions": {"org.hsp2026/mandatepay": {"version": "0.1", "schemes": ["hsp-mandate"],
                                          "payloads": ["hsp-payment", "signed-mandate"]}}
```

### 5.2 Price disclosure

In `tools/list`, each paid tool carries PricingInfo (4.1) in its `_meta`. It is also recommended to state a human-readable price in the tool description (so that the LLM can compare tools and choose).

### 5.3 Payment mode selection

For each paid tool call, the server selects the mode in the following order.

| Condition | Mode | Payment requirement representation |
|---|---|---|
| The client advertises the extension | **native** | Extension-specific result `resultType: "org.hsp2026/mandatepay/payment-required"` |
| Not advertised + no payment proof + authenticated user (Bearer) | **delegated** | None. The server pays from the user's custodial wallet through the guard |
| Otherwise | **x402** | x402 v2 MCP transport convention: an `isError: true` result with PaymentRequired in `structuredContent` and `content[0].text` |

The extension-specific result MUST be sent only to clients that advertised the extension. Clients that did not advertise it cannot interpret this format.

### 5.4 native flow

```
Client (payer)                         MCP server (merchant)                     HSP Gateway           Spend-policy guard
  │ tools/call skill_x {args}            │                                          │                      │
  │─────────────────────────────────────▶│ create Cart Mandate (bind args hash) ───▶│                      │
  │◀─ resultType=…/payment-required ─────│                                          │                      │
  │   {paymentRequired, call, quote}     │                                          │                      │
  │ request policy check + signature ─────────────────────────────────────────────────────────────────────▶│
  │                                      │                   submit Payment Mandate │◀─────────────────────│ (signs only if checks pass)
  │                                      │                                          │ verify, run on-chain │
  │ tools/call skill_x {args}            │                                          │                      │
  │   _meta["…/payment"]=PaymentPayload ▶│ check payment (single-use, args match) ─▶│                      │
  │◀─ result + _meta receipt ────────────│ execute tool                             │                      │
```

1. The client sends `tools/call` without payment information.
2. The server creates a Cart Mandate and returns the extension-specific result.

```json
{"resultType": "org.hsp2026/mandatepay/payment-required",
 "paymentRequired": {"x402Version": 2, "accepts": [{"scheme": "hsp-mandate", "...": "..."}], "...": "..."},
 "call": {"name": "skill_translator_lite", "arguments": {"text": "Bonjour", "target_lang": "en"}},
 "quote": {"total": "0.0044", "currency": "USD"}}
```

3. The client's payer pays. A guard-backed payer requests approval from the guard with the `flowId`. The guard signs with EIP-712 and submits to the Gateway only if the policy passes, then waits for on-chain inclusion.
4. The client calls again with **the same tool and the same arguments**, putting the PaymentPayload in `_meta["org.hsp2026/mandatepay/payment"]`.
5. The server checks the payment status, the argument match and single use, then runs the tool. It attaches the receipt to the result `_meta`.

When the payer did not pay — because of a block, a rejected approval or a timeout, for example — the client extension returns an `isError: true` result (including `_meta["…/decision"]`) to the host and does not call again.

### 5.5 x402-compatible flow

An x402 v2 MCP client that does not advertise the extension reads PaymentRequired from `structuredContent` of the `isError: true` result. It pays with a supported scheme (`hsp-mandate`) and calls again with the PaymentPayload in `_meta["x402/payment"]`. The server MUST accept both `_meta["x402/payment"]` and `_meta["org.hsp2026/mandatepay/payment"]`. The response `_meta` carries `x402/payment-response`.

### 5.6 delegated flow (hosts without the payment extension)

Hosts without payment capability, such as Claude Desktop and Claude Code, connect with a user token (`Authorization: Bearer …`). The server requests the payment from the token user's custodial wallet, and **the guard checks it against the same policy**.

- The tool list SHOULD be limited to the skills the user has installed (`market_install`) and the wallet tools.
- When human approval is required:
  - If the client supports URL-mode elicitation, the server sends the approval page URL as an elicitation and waits for approval.
  - Otherwise, the server immediately returns an `approval_required` error, with `{callId, approvalId, approvalUrl, resume: "payment_status"}` in `_meta["…/status"]`. After approval, the client fetches the result with `payment_status(call_id)`.
- A call that was paid for but whose result is never collected MUST be refunded automatically after a set time.
- When a payer that was waiting for approval stops waiting, it MUST cancel the outstanding approval request, so that a late approval cannot execute a payment whose result no one will collect.

### 5.7 Result `_meta` keys

| Key | Location | Content |
|---|---|---|
| `org.hsp2026/mandatepay/pricing` | Tool | PricingInfo |
| `org.hsp2026/mandatepay/payment` | tools/call request | PaymentPayload |
| `org.hsp2026/mandatepay/max-price` | tools/call request | Client price cap (USD string) |
| `org.hsp2026/mandatepay/receipt` | Result | Receipt |
| `org.hsp2026/mandatepay/decision` | Result | PolicyDecision |
| `org.hsp2026/mandatepay/refund` | Result | Refund receipt |
| `org.hsp2026/mandatepay/status` | Result | `{mode, code, callId, approvalId, approvalUrl, invocationId}` |
| `x402/payment`, `x402/payment-response` | Request / Result | x402 v2-compatible keys |

### 5.8 Failures and refunds

- Execution failure: `isError: true`, `structuredContent.error = "execution_failed"`, with the original payment receipt and the refund receipt in `_meta`. The guard executes the refund only after matching it against the payer and amount of the original transaction.
- Payment proof errors: `payment_invalid` / `payment_pending` / `payment_expired`.
- Argument mismatch: `input_mismatch`. The payment remains intact; calling again with the correct arguments executes it.

## 6. OpenAI-compatible API binding (API)

### 6.1 Endpoints and model IDs

| Endpoint | Description |
|---|---|
| `GET /v1/models` | Model list. Each entry carries the `mandatepay` extension (price, corresponding MCP tool) |
| `POST /v1/chat/completions` | OpenAI Chat Completions. Supports `stream: true` |

| Model ID | Meaning | Payment |
|---|---|---|
| `skill/<agent_id>` | A single skill call | No authentication → x402 HTTP / Bearer → delegated |
| `delego/auto` (alias `agent-market/auto`) | Delego. Autonomously delegates the required work to AgentPort agents over A2A + x402 | Bearer required. Pays within the budget (`budget_usd` or the conversation budget) |

### 6.2 Request extension

```json
{
  "model": "delego/auto",
  "messages": [{"role": "user", "content": "Translate 'Bonjour' into English"}],
  "stream": true,
  "mandatepay": {"budget_usd": "0.50", "max_price_usd": "0.10", "session_id": null, "approval_wait_sec": 180}
}
```

| Field | Applies to | Description |
|---|---|---|
| `input` | skill | Skill input JSON. If absent, the last user message is used (as-is if it is JSON; as the primary input field if it is text) |
| `max_price_usd` | all | Price cap per call |
| `budget_usd` | agent | Per-request budget (created as a guard budget scope) |
| `session_id` | agent | Uses the budget and history of the conversation session |
| `approval_wait_sec` | all | How long to wait for human approval |

### 6.3 x402 HTTP flow (`skill/*`, no authentication)

1. A request without payment proof receives `402`.
   - Header `PAYMENT-REQUIRED: base64(PaymentRequired)`
   - The body is an OpenAI error object: `{"error": {"code": "payment_required", "type": "payment_error", …}, "mandatepay": {"paymentRequired": {…}}}`
2. The payer pays.
3. The client resends the same request with `PAYMENT-SIGNATURE: base64(PaymentPayload)`. The short form `X-HSP-Payment: <paymentId>`, which carries only the payment ID, is also accepted.
4. The client receives `200` with a `chat.completion`, carrying the header `PAYMENT-RESPONSE: base64(SettlementResponse)` and `mandatepay.receipts[]` in the body.

```json
{"id": "chatcmpl-…", "object": "chat.completion", "model": "skill/translator-lite",
 "choices": [{"index": 0, "message": {"role": "assistant", "content": "Hello"}, "finish_reason": "stop"}],
 "mandatepay": {"mode": "x402", "receipts": [{"amountUsd": "0.0044", "txHash": "0x…", "verifyUrl": "…"}],
                "totalUsd": "0.0044", "settlement": {"success": true, "transaction": "0x…"}}}
```

### 6.4 Agent model streaming

With `stream: true`, the server sends standard `chat.completion.chunk` SSE.

- Answer text arrives in `choices[0].delta.content`.
- Agent activity arrives in the extension field `mandatepay.event` of the same chunks.
- The last chunk (`finish_reason: "stop"`) carries `mandatepay.summary` (receipts, total, budget).
- Standard OpenAI SDKs ignore extension fields, so they work unchanged.

| event.type | Content |
|---|---|
| `run` | Run ID, session ID, protocol (`MCP + MandatePay`), LLM API |
| `mcp` | MCP message summary (direction, method, payload) — for the protocol inspector |
| `llm` | LLM step (OpenAI Chat Completions call, tool-call decision) |
| `tool_call` | Skill purchase started (tool, arguments, price) |
| `payment` | Payment steps: `mandate` → `guard` → `sign` → `hsp` → `result` |
| `approval_required` | Human approval required (approval ID, amount) |
| `tool_result` | Skill result (status, result, receipt, guard decision, refund) |
| `spend`, `budget` | Total spent on this answer; session budget |

### 6.5 Errors

Errors follow the OpenAI error format `{"error": {"message", "type", "param", "code"}}`, where `code` is one of the codes in 4.6. Details are carried in `mandatepay` (guard decision, refund, resume information).

### 6.6 Using the OpenAI SDK

```python
import httpx
from openai import AsyncOpenAI
from hspkit.mandatepay.client import GuardPayer          # or LocalKeyPayer
from hspkit.mandatepay.openai_binding import MandatePayTransport

payer = GuardPayer(guard_client, wallet_id, approval_wait_sec=60)
http = httpx.AsyncClient(transport=MandatePayTransport(payer))      # the transport layer handles 402 → pay → retry
client = AsyncOpenAI(base_url="http://localhost:4100/v1", api_key="-", http_client=http)
r = await client.chat.completions.create(model="skill/translator-lite",
                                         messages=[{"role": "user", "content": '{"text": "Bonjour", "target_lang": "en"}'}])
print(r.choices[0].message.content, r.model_extra["mandatepay"]["receipts"][0]["txHash"])
```

## 7. A2A binding (Agent)

This binding adds payment to A2A (Agent2Agent) 0.3 JSON-RPC 2.0 agents. Payment status keys and the flow follow the A2A x402 extension (`https://github.com/google-agentic-commerce/a2a-x402/blob/main/spec/v0.1`), and the payment objects are this standard's x402 v2 `PaymentRequired` (4.2) and `PaymentPayload` (4.3), used unchanged (scheme `hsp-mandate`). A2A delegation is therefore governed by the same wallet and the same guard policy as the MCP and OpenAI bindings.

### 7.1 Agent Card and registry

- A paid agent declares the x402 extension with `required: true` in `capabilities.extensions` of its Agent Card (`…/.well-known/agent-card.json`) and lists `hsp-mandate` in `params.schemes`.
- Pre-call price disclosure: the `params` of the `urn:agentport:pricing:v1` extension carry `priceList`, `pricing` (4.1 PricingInfo), `inputSchema` and `sampleInput`.
- The registry `GET /a2a/agents` returns the cards of the registered agents. The client reads the cards and chooses the agent to delegate to.
- The client puts the x402 extension URI in the `X-A2A-Extensions` request header, and the server signals activation with the same header.

### 7.2 Flow

| Step | Message | Task state · `status.message.metadata` |
|---|---|---|
| 1 | Client `message/send` (DataPart input, no payment information) | — |
| 2 | Server responds with a Task | `input-required` · `x402.payment.status = payment-required` · `x402.payment.required` = PaymentRequired |
| 3 | Client pays | Policy check (guard or local policy) → EIP-712 signature of the Payment Mandate → HSP execution (`hsp-payment`) or forwarding of the signature (`signed-mandate`) |
| 4 | Client `message/send` (same `taskId`) | `x402.payment.status = payment-submitted` · `x402.payment.payload` = PaymentPayload |
| 5 | Server verifies the payment and executes | `completed` · result artifact (DataPart; FilePart for images) · `payment-completed` · `x402.payment.receipts` (SettlementResponse) · `org.hsp2026/mandatepay/receipt` (Receipt) |

- If the client decides not to pay, it sends `payment-rejected` on the same task, and the server closes the task as `canceled`. The order expires unpaid.
- A payment verification failure results in `failed` + `payment-failed` + `x402.payment.error` (an error code from 4.6). If execution fails after payment, the result is `failed` + `payment-completed`, with the receipt and the refund (`org.hsp2026/mandatepay/refund`) attached.
- The input is fixed to the task at step 2 (the Cart Mandate is bound to the input hash). Step 4 sends only the payment proof.
- `tasks/get` returns the latest state again; only tasks in the `input-required` state can be canceled with `tasks/cancel`.

### 7.3 Delegation agents acting on behalf of the user

An agent that delegates work on behalf of the user (reference implementation: Delego) observes the following.

- It MUST sign payments only within the spend policy set by the user, and MUST keep a budget scope for each conversation (or each received request).
- When an external agent calls this agent over A2A, it SHOULD treat the call as a separate payment path (`a2a`), so that the user can set allow, human approval or deny for it separately.
- For a payment that requires human approval, it MUST keep the task in `working` and MUST accept the approval only in the user's own UI.
- It MUST compute any payment amounts stated in its answers solely from the receipts it has received.

### 7.4 Errors (JSON-RPC)

| Code | Meaning |
|---|---|
| `-32602` | Invalid input (input schema violation or missing required field, missing payment proof) |
| `-32001` | Task not found |
| `-32002` | Task cannot be canceled |
| `-32004` | Unsupported operation (streaming or push, a message sent to a finished task) |
| `-32000` | Authentication required (Bearer token for the delegation agent) |

## 8. Security considerations

- **Key isolation**: The MCP server, the LLM and the MCP client never see wallet keys. Only the guard (custodial wallet) or a local payer signs.
- **Merchant authentication**: The payer verifies the Cart Mandate's ES256K JWT against the pinned merchant public key and checks that `cart_hash` matches the order contents. The payee address must match the address in the merchant directory.
- **Expiry and validity period**: Upper bounds apply to the Cart TTL and to the signature validity period (300 seconds by default).
- **Replay protection**: The Payment Mandate nonce is the mandate hash. Payment IDs are single-use and bound to the arguments hash.
- **LLM control**: The LLM cannot decide whether to pay. Payment amounts and image URLs in answers are built only from actual receipts and results.
- **Human approval**: Approval happens outside the chat window (approval page, URL elicitation).
- **Delegation tokens**: Delegated payments happen only within the policy and budget of the token user's wallet. Revoking the token stops them immediately.
- **Refund verification**: The guard signs refunds and settlement transfers, too, only after matching them against the original transaction (flow ID, payer, amount).

## 9. Conformance checklist

**Server (merchant)**

- [ ] Advertises `capabilities.extensions["org.hsp2026/mandatepay"]` (MUST)
- [ ] Includes PricingInfo in the `_meta` of paid tools (SHOULD)
- [ ] Sends extension-specific results only to clients that advertised the extension (MUST)
- [ ] Uses the x402 v2 `isError` format for all other clients (MUST)
- [ ] Accepts both `_meta["…/payment"]` and `_meta["x402/payment"]` (MUST)
- [ ] Executes only after checking the payment status, the arguments-hash match and single use of the payment (MUST)
- [ ] Attaches the Receipt and `x402/payment-response` to successful results (MUST)
- [ ] Refunds automatically on execution failure and attaches the refund receipt (MUST)
- [ ] Automatically refunds paid calls whose results are never collected (MUST)
- [ ] A2A: Declares the x402 extension as `required` in the Agent Card and follows the order `payment-required` → `payment-submitted` → `completed` (MUST)

**Client (payer)**

- [ ] Advertises the extension only when it can pay (MUST)
- [ ] Performs a policy check (guard or local policy) before signing a payment (MUST)
- [ ] Verifies the merchant signature and the payee address (MUST)
- [ ] After paying, calls again with the same tool and the same arguments (MUST)
- [ ] When blocked, does not retry and returns the reason to the host (SHOULD)
- [ ] Cancels the pending approval request when it gives up waiting for approval (MUST)
- [ ] A2A: Sends `payment-submitted` with the same `taskId` after paying, or `payment-rejected` when not paying (MUST)

## 10. Relationship to the x402 v2 MCP transport

| Aspect | x402 v2 MCP transport | MandatePay |
|---|---|---|
| Payment requirement | `isError` result + PaymentRequired | Same (x402 mode) + extension-specific result (native mode) |
| Payment proof | `_meta["x402/payment"]` | Same key + `_meta["org.hsp2026/mandatepay/payment"]` |
| Settlement response | `_meta["x402/payment-response"]` | Same + HSP Receipt |
| Capability negotiation | None | Official MCP extension (`capabilities.extensions`) |
| Pre-call price disclosure | Not defined | Tool `_meta` PricingInfo |
| Merchant-signed order | None | HSP Cart Mandate (ES256K JWT, bound to the arguments hash) |
| Policy and human approval | Not defined | Guard decision (`decision`), URL elicitation / resume via `payment_status` |
| Refunds | Not defined | Automatic refund on execution failure or uncollected result |
| OpenAI API | Not applicable | `/v1/models` pricing, 402 headers, `mandatepay` extension field, streaming payment events |
| A2A | Not applicable | The same PaymentRequired, PaymentPayload and SettlementResponse in the A2A x402 extension keys (`x402.payment.*`) |

## 11. Reference implementation

| Location | Contents |
|---|---|
| `hspkit/mandatepay/spec.py` | Constants, object construction and validation, error codes |
| `hspkit/mandatepay/server.py` | `MandatePayServer` — MCP server extension (intercepts tool calls, selects the mode, shapes results) |
| `hspkit/mandatepay/client.py` | `MandatePayClient` — MCP client extension (handles payment-required results) · `GuardPayer` · `LocalKeyPayer` |
| `hspkit/mandatepay/openai_binding.py` | OpenAI errors, completions, chunks and SSE; `MandatePayTransport` (for the OpenAI SDK) |
| `hspkit/mandatepay/settle.py` | `signed-mandate` relay |
| `agent_market/a2a.py` · `a2a_agentport.py` | A2A protocol and client (x402 payment round trip) · AgentPort A2A gateway (registry, per-agent cards and JSON-RPC) |
| `agent_market/delego.py` · `agent.py` | Delego — the user agent that delegates over A2A, and Delego's own A2A server (`/a2a/delego`) |
| AgentPort `/a2a/agents` | A2A registry. Per-agent `/a2a/agents/<id>` (JSON-RPC) and Agent Card |
| AgentPort `/mcp` | MandatePay MCP server (Streamable HTTP). stdio proxy for Claude Desktop: `python -m agent_market.mcp_server` |
| AgentPort `/v1` | OpenAI-compatible API (`skill/*`, `delego/auto`) |
| Delego `/delego` | Delegation AI service. Clients call Delego through the OpenAI streaming API, and Delego delegates to AgentPort agents over A2A + x402 |
| `agent-market/backend/tests/test_mandatepay.py` | Tests for native mode, local-signature relay, x402 compatibility, delegation, approval resume, OpenAI 402, streaming and refunds of uncollected results |
| `agent-market/backend/tests/test_a2a.py` | Tests for the A2A registry and cards, the x402 payment round trip, task termination on guard denial, and the Delego A2A server |
