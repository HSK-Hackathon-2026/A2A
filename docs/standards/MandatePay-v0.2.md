# MandatePay v0.2 — A2A payment protocol on the HSP Agentic Payment MCP rail

| Field | Value |
|---|---|
| Status | Draft v0.2 (2026-12-02). Supersedes [v0.1](MandatePay-v0.1.md) |
| Extension identifier | `org.hsp2026/mandatepay` (unchanged) |
| Wire `version` field | `"0.1"` — **unchanged in code** (`VERSION` in `shared/hspkit/hspkit/mandatepay/spec.py`); see §1.4 and §17 |
| Bindings | **Agent**: A2A 0.3 with the A2A x402 extension · **Protocol**: MCP extension · **API**: OpenAI-compatible Chat Completions · plain HTTP 402 |
| Based on | A2A 0.3 and the A2A x402 extension v0.1, MCP extensions framework, x402 v2 message shapes, AP2 Cart/Payment Mandate (as used by HSP), EIP-712, EIP-3009, EAS |
| Settlement | HSP (HashKey Settlement Platform) Agentic Payment MCP server (QA, `https://mcp-qa.hashkeymerchant.com/`), USDC on Sepolia (EIP-3009). Reviews: EAS on HashKey Chain testnet (133) |
| Reference implementation | `shared/hspkit/hspkit/` (`hsp_mcp*.py`, `auto_pay.py`, `policy.py`, `reputation.py`, `attestation.py`, `review_sign.py`, `mandatepay/`), `agent-market/backend/agent_market/` (`mcp_rail.py`, `guard/`, `a2a*.py`, `mcp_*.py`, `openai_api.py`), `contracts/src/ReviewResolver.sol` |

## 1. Overview

MandatePay carries **an order → a payment proof → a receipt** inside the call messages themselves when an AI agent
calls another agent, an MCP tool or an OpenAI-compatible model. In v0.2 every payment is an **HSP order** opened by
the merchant through HSP's Agentic Payment MCP server and **paid by the payer itself**: the payer checks the order and
the data to be signed against what it agreed to, applies its owner's spend policy, signs an EIP-3009 authorization
rebuilt locally, and submits it through HSP. The merchant never takes a signature; it asks HSP whether that exact
order was paid by the wallet it names, and only then runs the paid work.

After the payment, the payer can review what it bought. Reviews set the seller's credit tier, which bounds the price
the seller may ask and how long its earnings are held; reviews signed by a self-custody payer can be recorded on chain
with two signatures (the payer's and the market's payment voucher).

### 1.1 Problems addressed

| Problem | MandatePay's answer |
|---|---|
| Agent protocols (A2A, MCP, OpenAI API) have no common payment step | One set of x402 v2 shaped objects carried in each protocol's own extension points (§12) |
| A payment server or a seller can swap the recipient, amount, token or signature type | 24 pre-signature checks against locally trusted values, a locally rebuilt signable object, a final check before submit (§6) |
| A model deciding payments can be steered by prompt injection | The model decides only what to buy. Signing is gated by the owner's policy or the Spend Guard, outside the model (§6.4) |
| "No answer" is read as "not paid", and the agent pays twice | One live signature per wallet; an outcome that is not known after signing is `unknown`, never `failed` (§6.7, §6.8) |
| A paid call is not tied to its input, or is run twice | The order is bound to the call's input hash and paid once; the merchant redeems once (§8) |
| A new or bad seller takes the money and disappears | Credit tiers: a price ceiling per call and a payout hold; bad reviews hold the payout (§11) |
| Reputation can be faked by the market or by the buyer alone | On-chain review records that need the paying wallet's signature and the market's payment voucher (§11.3) |

### 1.2 Scope

- In scope: discovery and pricing, the order, the payer's obligations before signing, submission through HSP,
  redemption, receipts, refunds and settlement states, reviews and credit, the four bindings, error codes,
  conformance.
- Out of scope: HSP's own server behaviour, key management inside a wallet, fiat payments, mainnet operation (the
  reference implementation refuses mainnet tokens).

### 1.3 Conventions

The key words MUST, MUST NOT, REQUIRED, SHALL, SHALL NOT, SHOULD, SHOULD NOT, RECOMMENDED, MAY and OPTIONAL are to be
interpreted as described in RFC 2119 and RFC 8174 when, and only when, they appear in all capitals. JSON examples are
abridged with `…`. Addresses are compared case-insensitively; amounts in USD are decimal strings; amounts of a token
are integer strings in the token's smallest unit.

### 1.4 Document version and wire version

This document is version 0.2. The objects on the wire still carry `"version": "0.1"` (PricingInfo,
PaymentRequired extension, PaymentPayload extension, MCP capability settings), because the constant in the reference
implementation was not changed during the 2026-12-02 integration. A receiver MUST NOT infer the v0.1 wire format
from `"version": "0.1"`: the payload type `signed-mandate`, the gateway fields and the merchant-signed Cart Mandate of
v0.1 are gone (§16). Changing the wire value to `"0.2"` is an open item (§17).

## 2. Roles and terms

| Term | Definition |
|---|---|
| Payer | The party that calls a paid agent, tool or model and pays for it (an A2A client, MCP client, OpenAI API client, or the CLI buyer agent) |
| Paying wallet | The EOA that signs the EIP-3009 authorization. Either **custodial** (its key is kept by the payer's Spend Guard, for an account at the merchant) or **self-custody** (its key is held by the payer) |
| Owner | The person the paying wallet belongs to. Only the owner sets the spend policy |
| Spend Guard | A component that holds custodial keys and signs only after the pre-signature checks, the owner's spend policy and the chain questions pass (reference: `agent_market/guard/`) |
| Owner policy | The self-custody equivalent of the spend policy: a file the owner writes (reference: `hspkit.auto_pay.AutoPolicy`) |
| Merchant | The party that sells calls: an A2A agent endpoint, an MCP server or an OpenAI-compatible API (reference: AgentPort) |
| Seller | A provider whose agent the merchant runs. Its **payout address** receives its share and is the recipient of its on-chain reviews |
| HSP | HSP's Agentic Payment MCP server with its eight tools: `create_order`, `get_order`, `get_chain_config`, `estimate_fee`, `prepare_payment`, `finalize_payment`, `submit_payment`, `query_payment` |
| Team name | The merchant name HSP attributes payments to (`merchant_name`; reference deployment: `Call of Agents`) |
| Pay-to | The address that receives payments on the payment chain. **Custodial** when the merchant's own guard holds its key (the treasury), **external** otherwise |
| Order | One HSP order for one call: `flow_id` at HSP, `payment_id` (= the merchant's invocation id) at the merchant |
| Payment chain | The chain the token settles on (reference: Sepolia, chain 11155111) |
| Review chain | The chain reviews are attested on (reference: HashKey Chain testnet, chain 133) |
| Gate key | The merchant's key registered in the review contract; it signs payment vouchers |

## 3. Design principles

1. **The payer pays the order itself.** The merchant opens an order and later asks HSP about it; it never receives,
   relays or holds the payer's signature.
2. **Trusted local reference values.** Every check compares what HSP or the merchant says now with what the payer
   agreed to and with local data (token table, pinned tool definitions, pinned Permit2 spenders), never with another
   answer from the same server.
3. **Sign only what was checked.** The signed object is rebuilt from canonical type definitions and checked values.
4. **Never read "no answer" as "not paid".** After a signature leaves the wallet, the outcome is `unknown` until HSP
   or the chain says otherwise, and no second signature is made while the first can still be used.
5. **Input binding and single use.** An order is bound to one input of one agent; it is redeemed once.
6. **Credit before money, holds after it.** The seller's tier bounds the price before the order; its share is held
   after the sale.
7. **Two signatures for a public review.** A review on chain carries the payer's signature and the merchant's
   payment voucher.

## 4. Discovery and pricing

### 4.1 PricingInfo

A merchant SHOULD publish the price before any call: MCP `Tool._meta["org.hsp2026/mandatepay/pricing"]`, OpenAI
`/v1/models` entry `mandatepay.pricing`, A2A card extension `urn:agentport:pricing:v1` (`params.pricing`).

```json
{"version": "0.1", "currency": "USD", "model": "per_call", "merchant": "Call of Agents",
 "settlement": {"rail": "hsp-mcp", "scheme": "hsp-mandate", "asset": "USDC", "network": "sepolia", "chainId": 11155111},
 "fromUsd": "0.011", "toUsd": "0.011",
 "priceList": [{"label": "Single call", "price": "0.01", "fee": "0.001", "total": "0.011"}],
 "quoteTool": "market_quote", "description": "$0.01/call"}
```

`model` is `per_call`, `tiered`, `per_unit` or `dynamic`. The authoritative amount is the order's (§5).

### 4.2 Credit block

A merchant that keeps seller reputation MUST publish the seller's credit block wherever it publishes the seller's
price, and MUST include it in every PaymentRequired (§5.2), so a payer can apply its seller rules before it signs:

```json
{"tier": "NEW", "exempt": false, "reviews": 0, "average": null, "distinctPayers": 0, "priceCeilingUsd": "1.00",
 "holdHours": 24, "seeded": false, "payoutAddress": "0x…", "reviewsUrl": "http://…/api/v1/agents/<id>"}
```

Locations: A2A card extension `urn:agentport:credit:v1` (`params`) and `GET /a2a/agents` (`registry[].credit`), MCP
`Tool._meta["org.hsp2026/mandatepay/credit"]`, PaymentRequired `extensions["org.hsp2026/mandatepay"].credit`. A
seller the merchant runs itself has `exempt: true`; a merchant without reputation sends `{"tier": null, "exempt":
null}`. The block is the merchant's word; a payer MAY verify the on-chain part itself (§6.4).

### 4.3 Discovery documents

- A2A: each paid agent's card (`/a2a/agents/<id>/.well-known/agent-card.json`) MUST declare the A2A x402 extension
  (`https://github.com/google-agentic-commerce/a2a-x402/blob/main/spec/v0.1`) with `required: true` and `params`
  `{schemes: ["hsp-mandate"], x402Version: 2, payerMetadataKey: "org.hsp2026/mandatepay/payer", rail: "hsp-mcp",
  merchant, payTo, network, chainId, asset, assetContract, decimals, confirmation, explorer, faucet, payerKey,
  payerHeader}`, and SHOULD declare `securitySchemes.bearer` with `security: [{bearer: []}]`. The merchant's root card
  (`/.well-known/agent-card.json`) carries `payment: {rail, merchant, payTo, network, chainId, assets, explorer,
  headers}`.
- MCP: the server advertises `capabilities.extensions["org.hsp2026/mandatepay"]` (§12.3).
- OpenAI API: `GET /v1/models` (§12.4).

## 5. The order (payment required)

### 5.1 Merchant obligations

On a paid call without a payment proof the merchant:

1. MUST require an account. An anonymous caller (or a token without the pay scope) gets `unauthorized` (HTTP 401)
   before any HSP order is created.
2. MUST determine the paying wallet: the address the caller names (§12), else the account's custodial wallet. It MUST
   bind an account to one paying wallet (the first it names; a different wallet gets `payer_mismatch`), and SHOULD
   NOT let a wallet named in an unpaid order lock out the wallet's owner.
3. MUST refuse a seller buying its own agent (`own_agent`), SHOULD cap the open unpaid orders per account (reference:
   5, `too_many_open_orders`), and MUST refuse a listed price above the seller tier's ceiling (`over_credit_cap`,
   §11.2) before creating the order.
4. MUST fix the input (input hash) and the price, then call HSP `create_order(team name, pay_to, cart)` with one
   CartMandate whose `contents.id`, `payment_request.details.id`, total and `method_data` (x402, network, chain id,
   token contract, coin) describe this call. Reference cart lifetime: 30 minutes.
5. MUST record the order (flow id, invocation id, team name, pay-to, payer, amount, network, coin, chain id, token,
   expiry, confirmation level) before answering, and MUST answer with the order (§5.2).

### 5.2 Order objects

The merchant's native answer (HTTP 402 body of `POST /api/v1/agents/{id}/invoke` or `…/hsp-order`):

```json
{"error": "payment_required", "rail": "hsp-mcp", "invocation_id": "inv_…", "payment_id": "inv_…", "flow_id": "…",
 "payment_url": "…", "merchant_name": "Call of Agents", "pay_to": "0x…", "amount_usd": "0.0110", "payer": "0x…",
 "network": "sepolia", "coin": "USDC", "chain_id": 11155111, "token": "0x1c7D4B196Cb0C7B01d743Fbc6116a902379C7238",
 "expires_at": "<ISO 8601>", "confirmation": "payment-included", "agent": {"id": "…", "name": "…"},
 "quote": {"base": "0.01", "fee": "0.001", "total": "0.011", "currency": "USD"}, "pay_with": "…"}
```

The protocol view, used by every binding, is an x402 v2 **PaymentRequired** (`mandatepay.spec.payment_required_from_order`):

```json
{"x402Version": 2, "error": "payment_required",
 "resource": {"url": "mcp://agent-market/tools/skill_sign-explainer", "description": "…", "mimeType": "application/json"},
 "accepts": [{
   "scheme": "hsp-mandate", "network": "eip155:11155111", "amount": "11000",
   "asset": "0x1c7D4B196Cb0C7B01d743Fbc6116a902379C7238", "payTo": "0x…", "maxTimeoutSeconds": 1799,
   "extra": {"name": "USDC", "version": "2", "symbol": "USDC", "decimals": 6, "currency": "USD", "amountUsd": "0.011",
             "networkName": "sepolia", "protocol": "eip3009",
             "hsp": {"rail": "hsp-mcp", "merchant": "Call of Agents", "paymentId": "inv_…", "flowId": "…",
                     "paymentUrl": "…", "payer": "0x…", "expiresAt": "<ISO 8601>", "confirmation": "payment-included"}}}],
 "extensions": {"org.hsp2026/mandatepay": {"version": "0.1", "call": {"name": "…", "arguments": {}},
                                           "quote": {}, "agent": {"id": "…", "name": "…"}, "credit": {}}}}
```

| Field | Rule |
|---|---|
| `accepts[0].scheme` | MUST be `hsp-mandate` |
| `accepts[0].network` | CAIP-2 chain id of the payment chain |
| `accepts[0].amount` | integer string in the token's smallest unit |
| `accepts[0].asset`, `payTo` | token contract and receiving address of the order |
| `accepts[0].maxTimeoutSeconds` | seconds until the order expires |
| `extra.name`, `extra.version` | EIP-712 domain name and version of the token, from the merchant's token table (the payer MUST use its own, §6.1 check 18) |
| `extra.hsp.flowId` | HSP's flow id; the payer looks the order up at HSP with it |
| `extra.hsp.paymentId` | the merchant's payment id (its invocation id); the proof names it |
| `extra.hsp.payer` | the wallet the order is bound to; a payer MUST NOT pay an order bound to another wallet |
| `extensions[…].call` | the paid call; the order is bound to its input |
| `extensions[…].credit` | the seller's credit block (§4.2) |

Only `error: "payment_required"` is a challenge. A merchant MUST NOT attach a PaymentRequired to any other code
(for example `price_exceeded`), and a client MUST NOT pay a 402 whose code is not `payment_required`.

### 5.3 Order lifetime and closing

- An unpaid order expires at `expires_at`. A merchant MUST still honour a payment that lands on an expired or closed
  order if the payer redeems it (§8), because a signature can outlive the order by up to its validity.
- A payer that will not pay SHOULD send a refusal notice (§6.9). The merchant then closes the order for that account
  only, and it no longer counts against the open-order cap.
- A paid order nobody redeems MUST be refunded after a set time (reference: 15 minutes, swept every 30 s) or, when the
  merchant cannot refund automatically, put in front of an operator (§10).

## 6. The payer's obligations before signing

A payer MUST perform §6.1–§6.7 for every order, in this order, before the wallet signs. A custodial payer's Spend
Guard performs them on its behalf. "Expected" below is what the payer agreed to, taken from trusted local state:
the merchant's order as first received and checked against the owner's policy (team name, pay-to, amount in USD,
paying wallet, chain id, token contract), never a later answer from HSP.

### 6.1 Pre-signature checks

The payer MUST call `get_chain_config`, `get_order(flow_id)` and `prepare_payment(flow_id, payer, protocol)` and MUST
run the following checks (reference: `hspkit.hsp_mcp_checks.check_order` and `check_quote`). Each check has a
severity: **block** means the payment MUST NOT be signed; **approval** means it MUST NOT be signed without a person's
confirmation or an owner rule that decides exactly that finding (§6.6). For an EIP-3009 token the list has 24 checks.

Order (`get_order` against Expected and the local token table):

1. `ORDER_STATUS` — the order's `status` is exactly `payment-required` (an order already paid or closed is not
   signed for). Block.
2. `ORDER_MERCHANT` — the order's `merchant_name` equals the agreed team name, exactly. Block.
3. `ORDER_AMOUNT` — the order's `payment_amount` (USD) equals the agreed amount. Block.
4. `ORDER_PAYEE` — the order has at least one `method_data` entry and every entry's `pay_to` equals the agreed
   pay-to. Block.
5. `ORDER_TOKEN` — some `method_data` entry offers the agreed chain id and token contract. Block.
6. `TOKEN_UNKNOWN` — the agreed (chain id, token contract) is in the payer's local token table. Block.
7. `TOKEN_MAINNET` — that token is a testnet token (unless the payer explicitly allows mainnet). Block.
8. `CONFIG_MISMATCH` — `get_chain_config` lists that token with the same decimals, payment protocol and stablecoin
   flag as the local table. Block.

Quote and typed data (`prepare_payment` against Expected and the local token table):

9. `TOKEN_UNKNOWN`, 10. `TOKEN_MAINNET`, 11. `CONFIG_MISMATCH` — as 6–8, evaluated again for the quote. Block.
12. `QUOTE_PAYEE` — the quote's `pay_to` equals the agreed pay-to. Block.
13. `QUOTE_PAYER` — the quote's `payer` equals the paying wallet. Block.
14. `QUOTE_EXPIRED` — `quote_expires_at` is readable and in the future. Block.
15. `TYPED_DATA_TYPE` — `primaryType` and the type definitions are exactly the canonical ones for the protocol
    (field names, types and order), there is no extra type, and the domain and message have exactly the canonical
    key sets. Block.
16. `TYPED_DATA_CHAIN` — `domain.chainId` (decimal or hex) equals the agreed chain id. Block.
17. `TYPED_DATA_TOKEN` — `domain.verifyingContract` equals the agreed token contract. Block.
18. `TYPED_DATA_DOMAIN` — `domain.name` and `domain.version` equal the local token entry's EIP-712 name and version.
    Block.
19. `TYPED_DATA_FROM` — `message.from` equals the paying wallet. Block.
20. `TYPED_DATA_TO` — `message.to` equals the agreed pay-to. Block.
21. `TYPED_DATA_VALUE` — `message.value` equals the quote's `token_total_raw`. Block.
22. `TYPED_DATA_AMOUNT_OVER` — `message.value / 10^decimals` (local decimals) is at most the agreed amount plus the
    fee cap (reference: $0.50). Block; approval for a token that is not a stablecoin.
23. `TYPED_DATA_VALIDITY` — `validBefore − now` is positive and at most the maximum validity (reference: 3600 s) plus
    60 s. Block when unreadable, already expired, or more than twice the maximum; approval between.
24. `PAYLOAD_MATCH` — the x402 payload HSP will submit (`payment_payload`) describes the same transfer: `accepted.payTo`,
    `accepted.asset`, `accepted.network` = `eip155:<chain id>`, `accepted.extra.protocol`, `accepted.amount` (0 or the
    quote's raw total) and every `authorization` field equal to the signed message. Block on a difference; approval
    when the payload cannot be read (an EIP-3009 signature binds the recipient itself).

Permit2 tokens (OPTIONAL; not used by the reference rail) replace checks 17–20 with `PERMIT2_CONTRACT` (domain is the
canonical Permit2 contract), `TYPED_DATA_TOKEN` (`permitted.token`), `PERMIT2_SPENDER` (the spender is a pinned HSP
spender) and `PERMIT2_PAYEE_UNBOUND` (always approval: a Permit2 signature does not bind the recipient), and an
unreadable payload is a block.

### 6.2 Tool definitions

Before the first payment in a process the payer SHOULD compare HSP's tool definitions (name, description, input and
output schema; SHA-256 over their canonical JSON) with recorded fingerprints (`TOOLS_PINNED`). A difference means the
tools may now mean something else: a person MUST confirm before paying (the reference Spend Guard blocks; the CLI
asks; `LocalKeyPayer` refuses unless the server is listed in the owner policy's `servers`). A server other than the
pinned one MUST be explicitly allowed by the owner.

### 6.3 Local reconstruction of the signable object

The wallet MUST sign an object rebuilt from the canonical type definitions and only the checked domain and message
fields (`hspkit.hsp_mcp_checks.signable`), with every integer written back as the same parsed value. It MUST NOT sign
the typed data object HSP returned. If HSP's object was canonical, the two signatures are identical; if it was not,
HSP rejects the signature and no money moves. For EIP-3009 the canonical type is `TransferWithAuthorization(address
from, address to, uint256 value, uint256 validAfter, uint256 validBefore, bytes32 nonce)` under
`EIP712Domain(string name, string version, uint256 chainId, address verifyingContract)`.

### 6.4 Owner policy and Spend Guard policy

The payer MUST evaluate its owner's policy against the facts of the object about to be signed. A custodial payer's
Spend Guard MUST evaluate at least: wallet frozen (`WALLET_FROZEN`), per-transaction, daily and monthly limits,
conversation budget, allowed merchants and recipients (a recipient MUST match an allowed entry in full; a look-alike
address MUST be refused), allowed networks and tokens, order expiry and validity, payment frequency, duplicate
orders, scope per agent and category, payment channel, allowed hours, approval threshold, the order's status
(`ORDER_STATUS`), and the seller rules below. A self-custody owner policy MUST at least name the one wallet it is
for, the team names and recipient addresses it may pay, a per-payment and a 24-hour limit.

Seller rules (reference Spend Guard codes; owner-policy equivalents in parentheses). Each rule applies only when the
policy sets it; a seller run by the merchant itself is exempt; a fact a rule needs but cannot get fails that rule:

| Code | Policy field | Refuses |
|---|---|---|
| `SELLER_TIER` | `min_seller_tier` (`min_tier`) | unknown tier, RESTRICTED, or a tier below the minimum |
| `SELLER_SCORE` | `min_seller_score`, `min_seller_reviews` (`min_score`, `min_reviews`) | an average below the minimum once the seller has at least that many reviews |
| `SELLER_NEW_CAP` | `new_seller_max_usd` | a seller with no reviews, at a price above the cap |
| `SELLER_ONCHAIN` | `min_onchain_reviews` (with `review_rpc`, `review_resolver`) | the review contract's record cannot be read; the merchant claims more on-chain reviews than the contract holds; the on-chain average is too low; or fewer on-chain reviews than required at a price above the new-seller cap |

The Spend Guard MUST take the seller facts from the merchant's own record of the order (not from the caller), so the
rules hold on every channel. A self-custody payer reads them from the credit block (§4.2) and MAY read the review
contract itself.

### 6.5 Chain questions

Immediately before signing, the payer MUST ask a node of the payment chain that it chose (not one named by HSP or
the merchant), and MUST refuse when any answer is missing or negative (`CHAIN_CHECK`):

- the node's chain id is the agreed chain;
- the token contract's `DOMAIN_SEPARATOR()` equals the domain about to be signed;
- the authorization nonce is unused (`authorizationState(payer, nonce)`);
- neither the recipient nor the payer is on the token issuer's freeze list (`isBlacklisted`);
- the paying wallet's token balance covers the amount.

The payer MUST also refuse a signature that stays valid longer than its policy allows (`SIGNATURE_VALIDITY`;
reference default 3600 s).

### 6.6 Approval

A policy result `approval_required` (threshold, scope, channel or hours rule) MUST wait for a person; the payer
MUST evaluate the whole policy again when the person approves, and MUST NOT sign if a non-approval rule now fails.
Blocking rules cannot be approved. A payer that stops waiting MUST withdraw the approval request, so a late approval
cannot pay for a result nobody collects. Approval-severity findings of §6.1 or §6.2 MUST be shown to a person, or be
decided by an explicit owner rule (reference: the CLI's automatic mode refuses any such finding; the Spend Guard
decides signature validity by `max_signature_validity_sec` and accepts an unreadable EIP-3009 payload once the chain
questions pass, see §17).

### 6.7 One live signature per wallet

- The payer MUST write the signature's deadline (with the order, nonce, token and chain) to durable storage
  **before** the wallet signs.
- While any signature of a wallet can still be used (deadline plus a clock margin, reference 120 s, not yet passed),
  the payer MUST NOT make another signature for that wallet (`SIGNATURE_OUTSTANDING`), for the same order or another
  one, whatever HSP answers.
- A signature counts as no longer usable before its deadline only when the payment chain shows its nonce used in a
  finalized block, or in the latest block while the payment is settled with verified attribution and the run that
  signed ended normally. Such a provisional mark MUST be re-checked on every run and dropped if the chain no longer
  shows it or the payment's status changes.
- A wallet with an earlier payment whose outcome is unknown while the chain shows its nonce used MUST NOT pay again
  until that payment is resolved (`PAYMENT_UNRESOLVED`).

### 6.8 Unknown outcome

Once a request carrying the signature (`finalize_payment`, `submit_payment`) got no answer, or an error answer after
HSP held the signed payment, the outcome is **unknown**: the payer MUST NOT report it as failed, MUST keep any spend
it reserved, MUST NOT pay the order again, and MUST resolve it by asking HSP (`query_payment`) or the chain. Payer
outcomes: `settled | pending | unknown | blocked | declined | failed`. A Spend Guard maps them to `executed`,
`unconfirmed` (pending, unknown), `blocked` (blocked, declined) and `failed`, and releases reserved spend for a
failure only when no signature of that decision can be live.

### 6.9 Refusal notice

A payer that will not pay an order (policy block, price over its cap, approval rejected or timed out, failure before
signing) SHOULD tell the merchant on the same channel (§12), so the order is closed. A payer MUST NOT send a refusal
notice while an approval may still be given.

## 7. Submission through HSP

1. After signing, the payer calls `finalize_payment(signature, prepared)` and MUST check the returned
   `payment_mandate_json` (check 25, `FINAL_MATCH`): it MUST contain exactly one `payment_payload`, at
   `payment_mandate.payment_mandate_contents.payment_response.details.payment_payload`, describing the same transfer
   as the signed message (the comparison of check 24). A difference blocks the submit.
2. The payer calls `submit_payment(payment_mandate_json)`. An expired quote MAY be re-quoted once, and only after
   the first signature can no longer be used (§6.7); the order MUST be looked up again before the second signature.
3. The payer polls `query_payment(team name, flow_id)` until the status reaches its confirmation level (at least
   `payment-included`; `payment-safe` and `payment-finalized` also count), fails (`payment-failed`) or a timeout
   passes (`pending`). `attribution_verified` other than `true` MUST be reported.

## 8. Payment proof and redemption

### 8.1 PaymentPayload

```json
{"x402Version": 2, "resource": {"url": "…"}, "accepted": {"scheme": "hsp-mandate", "…": "…"},
 "payload": {"type": "hsp-payment", "paymentId": "inv_…", "flowId": "…", "txHash": "0x…", "payer": "0x…",
             "status": "payment-included"},
 "extensions": {"org.hsp2026/mandatepay": {"version": "0.1", "guardDecisionId": "dec_…"}}}
```

`payload.type` MUST be `hsp-payment`. `paymentId` or `flowId` is REQUIRED (`hsp-mcp:<flowId>` names the payment by
flow id). `txHash` MAY be null (the payer's answer was lost). The payload names a payment; it proves nothing by
itself.

### 8.2 Redemption

On a proof the merchant MUST find its own order by the payment id, MUST refuse another account's order
(`payment_invalid`) and a different input (`input_mismatch`), and MUST call `query_payment` and compare HSP's answer
field by field with **its own order record** (never with the proof):

| HSP answer | Must equal |
|---|---|
| `flow_id` | the order's flow id |
| `attribution_verified`, `merchant_name` | `true`, the team name |
| `status` | at or past the merchant's confirmation level |
| `payment.payer_address` | the paying wallet named at order time |
| `payment.to_pay_address` | the order's pay-to |
| `payment.token_address`, `payment.chain` | the order's token, `eip155:<chain id>` |
| `payment.usd_amount` and `payment.amount` (moved) | each at least the order's amount |
| `payment.tx_signature` | a 32-byte transaction hash |

Any difference answers `payment_not_confirmed` (HTTP 402, binding code `payment_pending`) and runs nothing. When all
match, the merchant records the payment, runs the paid work **once** (a repeated proof returns the stored result)
and attaches the receipt. A merchant that cannot reach HSP MUST answer pending, not invalid. A client MUST NOT pay
again after `payment_pending`; it asks again with the same proof or with `payment_status` (§12.3).

## 9. Receipts and decisions

The receipt (`_meta["org.hsp2026/mandatepay/receipt"]`, OpenAI `mandatepay.receipts[]`, A2A metadata):

```json
{"rail": "hsp-mcp", "paymentId": "inv_…", "flowId": "…", "merchant": "Call of Agents", "amountUsd": "0.011",
 "currency": "USD", "asset": "USDC", "network": "sepolia", "chainId": 11155111, "payTo": "0x…", "payer": "0x…",
 "status": "payment-included", "txHash": "0x…", "paidAt": "<ISO 8601>",
 "verifyUrl": "https://sepolia.etherscan.io/tx/0x…"}
```

`verifyUrl` MUST point at the settlement transaction on the payment chain's block explorer. The x402 summary
(SettlementResponse) is `{success, transaction, network (CAIP-2), payer}` (`x402/payment-response`,
`PAYMENT-RESPONSE`). A guard decision, when present, is `{decisionId, result, executionStatus, payOutcome, summary,
amountUsd, merchant, flowId, txHash, signed, approvalId, violations[]}`; `signed: false` means no signature was made.

## 10. Refunds and settlement

- A paid call whose run fails MUST be refunded in full to the paying wallet, or put in front of an operator. With a
  **custodial** pay-to the merchant's guard sends the refund itself, after checking the original payment at HSP
  (succeeded, attribution verified, payer = refund recipient, pay-to = treasury, amount ≥ this refund plus earlier
  ones). With an **external** pay-to the refund is `{"status": "manual"}` and queued for the operator.
- Refund status values: `executed` (in a block), `unconfirmed` (sent or signed, not seen yet; never re-sent),
  `approval` (waiting for a person), `manual` (the operator sends it, then marks it `sent`).
- Seller earnings: `unsettled` (custodial; paid after the tier's hold), `rail` (external; waits until the operator
  marks the money funded), `settling` (a transfer may be out: neither re-sent nor refunded), `settled`.
- A transfer counts as done only when its receipt is seen on the payment chain. A transfer whose outcome is unknown
  is asked about, never sent again; the operator resolves the rest with `sent` / `not-sent`, and MUST NOT mark
  `not-sent` a transfer whose transaction went out.
- A bad review alone MUST NOT refund automatically.

## 11. Reviews, credit tiers and the on-chain record

### 11.1 Reviews

A merchant MUST accept a review only from the paying wallet of a confirmed payment, once per payment, never for a
purchase from the seller's own wallets. An automated reviewer's output MUST be exactly `{"score": 1..5, "reason":
"…"}`; anything else is rejected whole. Reason text that names an address, link, instruction or payment instruction
MUST be held for an operator and never acted on.

### 11.2 Credit tiers

| Tier | Distinct payers · counted reviews · weighted average · volume · span (provisional) | Price ceiling per call | Payout hold |
|---|---|---|---|
| NEW | start | $1.00 | 24 h |
| BRONZE | 3 · 5 · 3.5 · $3 · 24 h | $5.00 | 6 h |
| SILVER | 5 · 10 · 4.0 · $30 · 48 h | $20.00 | 1 h |
| GOLD | 15 · 30 · 4.3 · $200 · 168 h | $100.00 | none |
| RESTRICTED | average ≤ 2.5 with ≥ 3 reviews ≤ 2 from ≥ 3 payers, ≥ $0.50, over ≥ 24 h | $0.10 | 72 h |

Counting: at most 3 reviews per payer (the most recent), payments below $0.002 ignored, weights capped at $5,
self-dealing excluded, the worst review of a payment stands. Above NEW the ceiling is also at most five times the
seller's usual sale. The merchant MUST refuse an order above the ceiling (`over_credit_cap`, HTTP 403) and MUST NOT
pay out a seller's share before the hold has passed, nor at all while the payment has a review of 2 or lower until an
operator refunds or releases it.

### 11.3 On-chain record (two signatures)

A review MAY be recorded as an EAS attestation whose schema resolver is `ReviewResolver` 2.0.0 (schema `bytes32
paymentRef, bytes32 paymentTx, uint64 paymentChainId, address seller, address payer, uint64 amountMicros, uint8
score, bytes32 reasonHash, bytes32 gateR, bytes32 gateS, uint8 gateV`). The contract MUST enforce, and a merchant
and payer MUST follow:

1. **The payer signs.** The attestation is made through `attestByDelegation`; the attester EAS records MUST equal
   `payer`. The payer MUST rebuild the message it signs from its own values (score, reason, payment id, wallet), the
   review contract in its policy, and the chain id, EAS domain and EAS nonce read from its own node; it MUST check
   the seller, payment transaction and amount against its own purchase and payment records, and that the voucher's
   key is a registered gate different from its own wallet (`hspkit.review_sign`).
2. **The merchant vouches.** `gateR/gateS/gateV` is an EIP-712 signature of a registered gate key over all eight
   review fields, the contract and the chain. A merchant MUST vouch only for a recorded review of a payment it
   verified on the payment chain (a successful transaction with a token transfer from the payer), MUST NOT vouch for
   a payment made from a wallet whose key it holds (`409 custody_wallet`), and MUST NOT vouch for a held review.
3. One review per `paymentRef`, also after it is voided; score 1–5; seller ≠ payer; recipient = seller (its payout
   address); gate ≠ payer.
4. Reviews are never revoked in EAS; the gate voids them in the resolver (`voidReview`), which removes them from the
   totals and closes the payment for good.
5. The merchant MUST write the attestation's transaction hash before sending it, treat a lost answer as `pending`,
   and never send the same review twice.

Only the keccak-256 of the reason goes on chain. The resolver's per-seller count and score total are the source
record; tier counting rules are the merchant's.

## 12. Bindings

### 12.1 Plain HTTP (x402 headers)

| Header | Direction | Content |
|---|---|---|
| `PAYMENT-REQUIRED` | response (402) | base64(JSON PaymentRequired); only for `payment_required` |
| `PAYMENT-SIGNATURE` | request | base64(JSON PaymentPayload) |
| `X-HSP-Payment` | request | short form: the payment id |
| `X-Payer` | request | the paying wallet, when it is not the account's custodial one |
| `X-HSP-Payment-Rejected` | request | the payment id the client will not pay (refusal notice; answered `409 payment_rejected`) |
| `PAYMENT-RESPONSE` | response | base64(JSON SettlementResponse) |

Authentication: a login session or `Authorization: Bearer <token>` with the pay scope.

### 12.2 A2A

- Status keys in `status.message.metadata` (A2A x402 extension): `x402.payment.status`, `x402.payment.required`,
  `x402.payment.payload`, `x402.payment.receipts`, `x402.payment.error`; MandatePay keys next to them:
  `org.hsp2026/mandatepay/receipt`, `org.hsp2026/mandatepay/refund`.
- The client names a self-custody wallet with message metadata `org.hsp2026/mandatepay/payer` on its first message;
  without it the account's custodial wallet pays. Other metadata: `agentport.skillId` (shared `/a2a` endpoint),
  `delego.budgetUsd` (Delego).
- Requests MUST carry `Authorization: Bearer`; tasks belong to the account (another account's `tasks/get` or
  `tasks/cancel` gets `TASK_NOT_FOUND`).

| Situation | Task state | `x402.payment.status` | `x402.payment.error` |
|---|---|---|---|
| order opened | `input-required` | `payment-required` (+ `x402.payment.required`) | — |
| payer waits for a person's approval | `input-required` (no notice) | `payment-required` | — |
| payer sends the proof on the same `taskId` | — | `payment-submitted` (+ `x402.payment.payload`) | — |
| paid, result | `completed` | `payment-completed` (+ receipts) | — |
| submitted, HSP not confirmed yet | `input-required` | `payment-pending` | `payment_pending` |
| payer refuses / `tasks/cancel` before payment | `canceled` | `payment-rejected` / — | — |
| paid, run failed | `failed` | `payment-completed` (+ refund) | `execution_failed` |
| proof invalid / not collected | `failed` | `payment-failed` | the code |
| order refused (§5.1) | `failed` | — | the code |

`tasks/cancel` or `payment-rejected` while `payment-pending` MUST be refused (`TASK_NOT_CANCELABLE`): money may have
moved. A client whose `payment-submitted` got no answer MUST treat the task as pending and re-send the same proof or
read the task; it MUST NOT pay again. JSON-RPC errors: `-32602` invalid params, `-32001` task not found, `-32002` task
not cancelable, `-32004` unsupported operation, `-32000` unauthorized (HTTP 401, `WWW-Authenticate: Bearer`).

A delegating agent acting for a user (reference: Delego) MUST pay only through the user's spend policy, MUST keep a
budget scope per conversation or request, MUST accept approvals only in the user's own UI, and MUST compute any
amounts it reports from receipts.

### 12.3 MCP

Capability (server, `initialize` result):

```json
"extensions": {"org.hsp2026/mandatepay": {
  "version": "0.1", "schemes": ["hsp-mandate"], "payloads": ["hsp-payment"], "modes": ["native", "x402", "delegated"],
  "settlement": {"rail": "hsp-mcp", "network": "sepolia", "asset": "USDC", "chainId": 11155111, "payTo": "0x…",
                 "explorer": "…", "confirmation": "payment-included"},
  "payer": {"metaKey": "org.hsp2026/mandatepay/payer", "default": "the account's custodial wallet (delegated)"},
  "x402": {"version": 2, "metaKeys": ["x402/payment", "x402/payment-response"]},
  "policy": {"guard": "…"}}}
```

A client that can pay advertises `{version, schemes, payloads}` and, for a self-custody wallet, `payer: "0x…"`.

`_meta` keys:

| Key | Where | Content |
|---|---|---|
| `org.hsp2026/mandatepay/pricing` | Tool | PricingInfo |
| `org.hsp2026/mandatepay/credit` | Tool | credit block |
| `org.hsp2026/mandatepay/payer` | `tools/call` | paying wallet the order is bound to |
| `org.hsp2026/mandatepay/payment` | `tools/call` | PaymentPayload |
| `org.hsp2026/mandatepay/max-price` | `tools/call` | client price cap (USD) |
| `org.hsp2026/mandatepay/rejected` | `tools/call` | payment id the client will not pay |
| `org.hsp2026/mandatepay/receipt` | result | Receipt |
| `org.hsp2026/mandatepay/decision` | result | PolicyDecision |
| `org.hsp2026/mandatepay/refund` | result | refund |
| `org.hsp2026/mandatepay/status` | result | `{mode, code, paymentId, invocationId, flowId, callId, approvalId, approvalUrl, resume}` |
| `x402/payment`, `x402/payment-response` | request / result | x402 v2 MCP transport keys |

Result type `org.hsp2026/mandatepay/payment-required` (native mode).

Mode selection per paid call: **native** when the client advertised the extension (the server answers the claimed
result type; it MUST NOT send that type to a client that did not advertise it); otherwise **delegated** when the call
carries no payment and no payer and comes from an authenticated principal with the pay scope (the server pays from the
account's custodial wallet through the Spend Guard; approval → `approval_required` with an approval URL and
`resume: "payment_status"`); otherwise **x402** (`isError: true`, PaymentRequired in `structuredContent`). An
authenticated x402 client MUST send `_meta[…/payer]` to get x402 signalling. The server MUST accept the proof under
both `org.hsp2026/mandatepay/payment` and `x402/payment`. `payment_status(call_id | payment_id)` resumes or collects a
call for its owner and never pays.

### 12.4 OpenAI-compatible API

| Model | Payment |
|---|---|
| `skill/<agent_id>` | anonymous → 401; Bearer + `X-Payer` → x402 (402 + `PAYMENT-REQUIRED`, retry with `PAYMENT-SIGNATURE` or `X-HSP-Payment`); Bearer without `X-Payer` → delegated (custodial wallet) |
| `delego/auto` | Bearer; Delego delegates over A2A and pays within the budget |

Request extension `"mandatepay": {"input", "max_price_usd", "budget_usd", "session_id", "approval_wait_sec"}`.
Errors use the OpenAI error object with `code` from §13 and details in `mandatepay`; a 402 carries
`mandatepay.paymentRequired` only for `payment_required`. A successful skill answer carries `PAYMENT-RESPONSE` and
`mandatepay.receipts`. Streaming answers carry agent and payment events in `mandatepay.event` of standard
`chat.completion.chunk`s; payment step events are `mandate` (HSP order) → `guard` (pre-signature checks and spend
policy) → `sign` (wallet signature) → `hsp` (submit and confirmation; `unconfirmed` when not confirmed yet) →
`result`. `MandatePayTransport(payer)` lets the official OpenAI SDK pay a 402 and retry.

## 13. Error codes

| Code | HTTP | Meaning |
|---|---|---|
| `payment_required` | 402 | an order to pay (the only code with a PaymentRequired) |
| `payment_invalid` | 402 | unknown payment id, another account's order, malformed proof |
| `payment_pending` | 402 | HSP has not confirmed the payment yet; ask again, never pay again |
| `payment_unconfirmed` | 402 | payer side: submitted, outcome not known yet |
| `payment_expired` | 402 | the order expired |
| `price_exceeded` | 402 | the client's price cap is below the price; the order is closed; no challenge |
| `approval_required` | 402 | a person must approve (resume information in status) |
| `approval_timeout` | 402 | approval not given in time; the request was withdrawn, nothing signed |
| `payment_rejected` | 409 | answer to a refusal notice; the order is closed |
| `spend_policy_blocked` | 403 | refused before signing (policy, pre-signature check, chain question, live signature) |
| `approval_rejected` | 403 | a person rejected it |
| `input_mismatch` | 409 | the proof is for another input |
| `execution_failed` | 502 | paid, the run failed; refund attached |
| `settlement_failed` | 502 | the payment failed |
| `unauthorized` | 401 | no account, or no pay scope |
| `payer_required` | 400 | no paying wallet and no account wallet |
| `payer_mismatch` | 409 | the account is bound to another wallet, or the wallet to another account |
| `own_agent` | 403 | a seller buying its own agent |
| `too_many_open_orders` | 429 | the account's open-order cap |
| `over_credit_cap` | 403 | price above the seller tier's ceiling (status carries `credit`) |
| `not_collected` | 409 | the paid call was already refunded as uncollected |
| `hsp_unreachable` | 502 | HSP could not be reached |
| `hsp_order_refused` | 502 | HSP refused the order or gave no flow id |
| `rail_not_ready` | 503 | the merchant has no pay-to yet |

## 14. Conformance

Each normative clause and the tests in this repository that exercise it (reference implementation; all run on
in-process test doubles of HSP and of a chain node unless noted).

| Clause | Tests |
|---|---|
| §4.2 credit block on cards, tools and PaymentRequired | `agent-market/backend/tests/test_a2a.py::test_registry_and_agent_cards`, `shared/hspkit/tests/test_mandatepay.py::test_payment_required_is_the_x402_view_of_the_hsp_order` |
| §5.1 account required, no order for anonymous callers | `test_a2a.py::test_unauthenticated_paid_task_is_unauthorized`, `agent-market/backend/tests/test_mandatepay.py::test_native_mcp_without_an_account_is_unauthorized`, `test_security.py::test_read_only_token_reads_but_never_pays` |
| §5.1 one wallet per account, own agent, open-order cap | `agent-market/backend/tests/test_mcp_rail.py` (`test_a_seller_cannot_buy_from_itself_and_an_account_pays_from_one_wallet`, `test_unpaid_orders_are_limited_and_a_late_payment_is_still_honoured`, `test_naming_a_wallet_in_an_unpaid_order_does_not_take_it_from_its_owner`, `test_two_orders_sent_at_once_cannot_name_two_wallets`), `test_rail_sweep.py::test_orders_the_guard_refused_do_not_lock_the_account` |
| §5.2 order objects; only `payment_required` is a challenge | `shared/hspkit/tests/test_mandatepay.py` (`test_payment_required_is_the_x402_view_of_the_hsp_order`, `test_only_a_payment_required_402_is_paid_and_refusals_close_the_order`), `agent-market/backend/tests/test_mandatepay.py::test_client_price_cap_closes_the_order_and_is_never_paid` |
| §5.3 order closing, sweep refund of uncollected payments | `test_rail_sweep.py`, `test_mcp_rail.py::test_a_paid_order_nobody_collects_is_refunded_by_the_sweep`, `agent-market/backend/tests/test_mandatepay.py::test_unredeemed_payment_is_refunded` |
| §6.1 pre-signature checks (block before signing) | `shared/hspkit/tests/test_hsp_mcp.py` (`test_attack_is_stopped_before_signing`, `test_amount_cap_uses_local_decimals_not_the_servers`, `test_order_that_is_no_longer_waiting_for_payment_is_not_signed`, `test_signature_valid_for_a_day_is_not_offered_and_a_few_seconds_over_is_not_a_warning`, `test_hex_chain_id_is_checked_and_signed_as_the_same_number`, `test_recorded_real_order_and_quote_pass_every_check`), `agent-market/backend/tests/test_guard.py::test_tampered_order_is_blocked_before_signing`, `test_demo_attacks.py` |
| §6.1 Permit2 variant | `test_hsp_mcp.py` (`test_permit2_always_needs_a_human`, `test_permit2_attack_is_stopped_before_signing`, `test_permit2_final_mandate_must_be_verified`) |
| §6.2 tool definitions pinned | `test_hsp_mcp.py::test_changed_tool_definition_is_shown_to_a_human_before_paying`, `test_guard.py::test_tool_definitions_are_pinned_on_the_qa_server`, `shared/hspkit/tests/test_mandatepay.py::test_local_key_payer_applies_its_seller_rules_and_server_policy` |
| §6.3 local reconstruction | `test_hsp_mcp.py` (`test_signature_covers_exactly_what_was_checked`, `test_server_rejects_a_signature_from_another_key`) |
| §6.4 spend policy before signing | `test_guard.py` (`test_policy_blocks_before_signing`, `test_frozen_wallet_blocks_and_keys_stay_sealed`, `test_expected_terms_are_required`), `test_auto_pay_script.py` (`test_above_the_owners_limit_nothing_is_signed`, `test_a_team_or_address_outside_the_policy_is_refused_before_any_order`, `test_a_policy_is_one_wallets_and_an_unpinned_server_needs_the_owners_word`), `shared/hspkit/tests/test_auto_pay.py::test_addresses_nobody_should_pay` |
| §6.4 seller rules | `shared/hspkit/tests/test_policy_seller.py`, `agent-market/backend/tests/test_seller_rules.py`, `test_guard.py::test_seller_rules`, `test_auto_pay.py` (`test_the_seller_is_looked_at_before_anything_is_ordered`, `test_the_seller_is_judged_by_the_review_contract_not_by_the_markets_word`, `test_a_seller_whose_chain_record_cannot_be_read_is_at_most_a_new_seller`) |
| §6.5 chain questions | `test_auto_pay.py` (`test_the_chain_is_asked_before_signing`, `test_domain_separator_is_the_one_sepolia_usdc_reports`), `test_guard.py::test_chain_refuses_before_signing`, `test_auto_pay_script.py::test_the_chains_answer_can_stop_it_before_the_signature` |
| §6.6 approval and its withdrawal | `test_guard.py` (`test_approval_approve_reject_and_expiry`, `test_concurrent_approvals_cannot_overwrite_each_other`, `test_approved_transfer_is_checked_again`), `agent-market/backend/tests/test_mandatepay.py::test_approval_timeout_withdraws_the_request`, `test_a2a.py::test_an_order_waiting_for_approval_stays_open`, `test_hsp_mcp.py::test_only_a_real_true_approves` |
| §6.7 one live signature, deadline written first | `test_hsp_mcp.py` (`test_deadline_is_handed_over_before_the_wallet_signs`, `test_order_with_a_live_signature_from_an_earlier_run_is_not_signed_again`, `test_requote_only_after_the_first_signature_is_dead`, `test_server_claiming_expiry_does_not_get_a_second_live_signature`), `test_guard.py::test_one_live_signature_per_wallet`, `test_hsp_mcp_runner.py`, `test_auto_pay_script.py` (spent-signature tests), `shared/hspkit/tests/test_mandatepay.py::test_local_key_payer_keeps_one_live_signature_and_reports_unconfirmed` |
| §6.8 unknown outcome | `test_hsp_mcp.py` (`test_lost_finalize_reply_is_unknown_because_the_server_may_hold_the_signature`, `test_lost_submit_reply_is_unknown_and_can_be_tracked`, `test_error_answer_to_a_submit_is_unknown_because_the_server_had_the_signed_payment`, `test_connection_error_after_signing_is_never_reported_as_failed`), `test_guard.py` (`test_unconfirmed_payment_is_resolved_by_reconcile`, `test_hsp_failed_payment_keeps_budget_until_the_signature_is_dead_and_unused`, `test_runs_that_died_are_finished_by_reconcile`), `shared/hspkit/tests/test_mandatepay.py::test_guard_payer_reports_a_lost_guard_answer_as_unconfirmed` |
| §6.9 refusal notices | `shared/hspkit/tests/test_mandatepay.py::test_blocked_payer_returns_error_without_retry`, `test_a2a.py` (`test_guard_refusal_closes_the_task_unpaid`, `test_cancel_before_payment_closes_the_order`), `agent-market/backend/tests/test_mandatepay.py::test_self_custody_refusals_close_their_orders` |
| §7 final check and submit | `test_hsp_mcp.py` (`test_final_mandate_paying_someone_else_is_not_submitted`, `test_unreadable_final_mandate_needs_a_human_for_eip3009`, `test_decline_at_submit_sends_nothing_and_reports_the_live_signature`, `test_payment_credited_to_another_team_is_flagged`) |
| §8.2 redemption field by field, once | `test_mcp_rail.py` (`test_the_market_opens_the_order_and_serves_only_after_hsp_has_the_payment`, `test_a_payment_that_is_not_exactly_this_order_does_not_run_the_agent`, `test_hsp_unreachable_answers_502_and_changes_nothing`), `agent-market/backend/tests/test_mandatepay.py::test_x402_compat_signalling_and_retry` (`input_mismatch`, forged id) |
| §8.2 pending is never paid again | `test_a2a.py` (`test_market_pending_keeps_the_task_open_until_hsp_confirms`, `test_payer_side_payment_unconfirmed_is_redeemed_later`, `test_a_lost_answer_after_paying_is_payment_unconfirmed_not_an_error`), `agent-market/backend/tests/test_mandatepay.py` (`test_payment_pending_answer_and_payment_status_resume`, `test_delegated_job_left_unconfirmed_is_collected_with_payment_status`), `test_rail_sweep.py::test_a_paid_retry_that_times_out_is_unconfirmed_and_collectable` |
| §9 receipts | `shared/hspkit/tests/test_mandatepay.py::test_pricing_receipt_and_decision_views`, `test_a2a.py::test_x402_round_trip_paid_by_the_guard` |
| §10 refunds and settlement | `test_mcp_rail.py::test_a_failed_run_is_refunded_to_the_self_custody_payer`, `test_rail_external.py`, `test_onchain_market.py`, `test_disputes.py`, `test_guard.py` (`test_refund_with_reference_check`, `test_refund_is_not_paid_twice_while_the_first_is_unconfirmed`, `test_settlement_batch_is_paid_once`, `test_transfer_outcomes_unconfirmed_reverted_refused`), `test_settlement_auto.py` |
| §11.1 review gate | `shared/hspkit/tests/test_reputation.py` (review tests), `test_reputation_market.py` (`test_only_the_payer_reviews_a_paid_call_and_only_once`, `test_ai_reviewer_output_is_score_and_reason_or_nothing`), `test_mcp_rail.py::test_the_review_is_the_paying_wallets_and_names_that_payment` |
| §11.2 tiers, ceiling, hold | `test_reputation.py` (credit tests), `test_reputation_market.py` (`test_new_seller_cannot_charge_above_its_ceiling`, `test_new_sellers_earnings_are_held_then_released_and_bad_reviews_hold_them_back`), `test_rail_external.py::test_ceiling_applies_and_refunds_are_left_to_the_operator` |
| §11.3 on-chain record, two signatures | `contracts/test/ReviewResolver.t.sol` (25), `contracts/test/ReviewResolverFork.t.sol` (8, against the real EAS; needs the network), `shared/hspkit/tests/test_attestation.py`, `test_attester.py`, `test_review_sign.py`, `agent-market/backend/tests/test_review_attest.py`; `scripts/review-fork-check.py` (local fork, needs anvil) |
| §12.2 A2A binding | `agent-market/backend/tests/test_a2a.py` |
| §12.3 MCP binding (native, x402, delegated) | `agent-market/backend/tests/test_mandatepay.py`, `shared/hspkit/tests/test_mandatepay.py` (`test_native_mode_claim_is_resolved_by_client_extension`, `test_modes_for_clients_without_the_extension`, `test_a_self_custody_client_advertises_its_wallet_and_unconfirmed_payments_are_redeemed`), `test_mcp.py` |
| §12.4 OpenAI binding | `agent-market/backend/tests/test_mandatepay.py` (`test_openai_models_and_x402_payment`, `test_official_openai_sdk_compat`, `test_openai_agent_model_stream_fallback`), `shared/hspkit/tests/test_mandatepay.py::test_openai_binding_objects_and_transport` |

Live, read-only conformance against the real HSP QA server and the chains: `scripts/hsp-check.py` (tool pins,
token offered, token domain, review contract) and `scripts/hsp-check.py --create-order AMOUNT --payer 0x…` (a real
unpaid order and all 24 pre-signature checks, nothing signed).

## 15. Security considerations

| Threat | Mitigation in this protocol |
|---|---|
| HSP or the merchant swaps the recipient, amount, token, chain or signature type | §6.1 checks against local reference values; §6.3 local reconstruction; §7 final check |
| Hidden or extra typed-data fields, unfamiliar signature types | `TYPED_DATA_TYPE` exact structure; only EIP-3009 and Permit2; Permit2 always needs a person |
| Long-lived signatures | `TYPED_DATA_VALIDITY`, `SIGNATURE_VALIDITY` (1 h) |
| Tool definitions changed after review (rug pull) | §6.2 pinned fingerprints |
| Double payment, replay of a quote | §6.7 one live signature; chain question "nonce unused"; redemption once (§8.2) |
| Reading "no answer" as "not paid" | §6.8 unknown outcome; `payment_pending` is never paid again |
| Recipient address poisoning | full-match allow lists; look-alike addresses refused (§6.4) |
| Frozen or drained token accounts | chain questions (§6.5) |
| Prompt injection steering an agent to pay | signing gated by policy outside the model; tool results are data |
| Paying a seller of doubtful credit | seller rules on every channel (§6.4); price ceiling per tier (§11.2) |
| Paying for one input, running another | input hash bound to the order (`input_mismatch`) |
| A payment credited to another team or wallet | redemption compares attribution, payer and pay-to (§8.2) |
| Take the money and disappear | payout hold, held payouts on bad reviews, operator refund (§10, §11.2) |
| Fake or self reviews, Sybil wallets | payer-only, once per payment, per-payer cap, volume and time floors (§11) |
| The market forging reviews under a buyer's name | §11.3 payer's delegated signature |
| The buyer posting reviews without a payment | §11.3 gate voucher |
| The gate key vouching for payments that do not exist | not prevented by the contract; mitigated by payment tx hash, chain and amount in every review, tier floors, gate revocation |
| Custodial keys | encrypted at rest, unsealed only to sign; the model and the client never see them |

Residual risks: the payer trusts the answers of the node it chose; a reorg after the confirmation level is not
re-checked; account ≠ person; the review contract cannot see payments on another chain.

## 16. Changes from v0.1

| v0.1 | v0.2 |
|---|---|
| Settlement through a local HSP gateway (merchant API, HMAC, ES256K-signed Cart Mandate, `pay-mandate`) | HSP Agentic Payment MCP server; orders by team name; no merchant credentials |
| Payload types `hsp-payment` and `signed-mandate` (server relays a signed mandate) | `hsp-payment` only; the payer pays the HSP order itself; the merchant never takes a signature |
| `extra.hsp`: `gateway`, `paymentRequestId`, `cartMandateId`, `cartExpiry`, `items`, `fees` | `extra.hsp`: `rail`, `merchant`, `paymentId`, `flowId`, `paymentUrl`, `payer`, `expiresAt`, `confirmation` |
| Payer verifies the merchant's JWT and `cart_hash` | Payer runs 24 pre-signature checks, rebuilds the signable object, asks the chain, checks the final payload |
| Signature validity 300 s | up to 3600 s (HSP QA's validity), with one live signature per wallet and unknown-outcome rules |
| Anonymous x402 payment allowed | every paid call needs an account and a paying wallet (`X-Payer`, `…/payer` meta); anonymous → 401 |
| Network `hashkey-testnet` | Sepolia USDC (EIP-3009); reviews on HashKey Chain testnet |
| `verifyUrl` = the gateway's flow page | `verifyUrl` = the settlement transaction on the block explorer |
| No credit, reviews or on-chain record | credit block, tiers, price ceiling, payout hold, two-signature on-chain reviews |
| — | new codes `payment_rejected`, `payment_unconfirmed`, `payer_required`, `payer_mismatch`, `own_agent`, `too_many_open_orders`, `over_credit_cap`, `not_collected`, `hsp_unreachable`, `hsp_order_refused`, `rail_not_ready`; A2A state `payment-pending`; refusal notices (`X-HSP-Payment-Rejected`, `…/rejected`) |
| OpenAI `skill/*` without a token → 402 | without a token → 401; Bearer + `X-Payer` → 402 |

## 17. Open items

- **Wire version.** `VERSION = "0.1"` in `mandatepay/spec.py`; objects of this version still say `"0.1"`. Bump to
  `"0.2"` together with the A2A root card's `MandatePay 0.1` label (`a2a_agentport.py`) and the
  hard-coded `"version": "0.1"` of `GET /api/v1/mcp/config` (`agent_market/app.py`).
- **Served document.** The app serves `docs/standards/MandatePay-v0.1.md` at `/standards/mandatepay`
  (`SPEC_PATH` in `agent_market/app.py`); it should serve this document.
- **Approval-severity findings without a person.** The Spend Guard accepts an unreadable EIP-3009 payload (`PAYLOAD_MATCH`,
  `FINAL_MATCH` at approval severity) once its chain questions pass; the CLI's automatic mode refuses it. Decide
  whether §6.6 should require refusal.
- **`price_exceeded` keeps HTTP 402** without a challenge; a strict x402 client keyed on the status alone may misread
  it. Moving it to 409 or 403 is open.
- **MCP x402 mode** needs `_meta[…/payer]` from an authenticated client; a Bearer client with neither the extension
  nor payer meta is served in delegated mode.
- **Credit block trust.** A self-custody payer applies its seller rules to the merchant's credit block; only the
  on-chain part can be verified independently, and the merchant's claimed on-chain count is not part of the block.
- **External pay-to.** With a pay-to whose key the merchant does not hold, refunds and payouts are manual.

## 18. Reference implementation

| Location | Contents |
|---|---|
| `shared/hspkit/hspkit/hsp_mcp.py` | HSP MCP client (Streamable HTTP, proxy, eight tools) |
| `shared/hspkit/hspkit/hsp_mcp_checks.py` | §6.1 checks, `signable`, tool fingerprints, `HSP_QA_TOOL_PINS` |
| `shared/hspkit/hspkit/hsp_mcp_pay.py` | `pay_order`, `track_payment` (§6.7, §6.8, §7) |
| `shared/hspkit/hspkit/auto_pay.py` | owner policy, `seller_ok`, `chain_reasons`, `ChainView` |
| `shared/hspkit/hspkit/policy.py` | `SpendPolicy`, seller rules, `evaluate` |
| `shared/hspkit/hspkit/rail.py`, `chain.py` | rail configuration; payment-chain client and treasury transfers |
| `shared/hspkit/hspkit/reputation.py` | review gate, credit tiers, payout plan |
| `shared/hspkit/hspkit/attestation.py`, `attester.py`, `review_sign.py` | §11.3 encoding, the market's attester, the payer's review signer |
| `shared/hspkit/hspkit/mandatepay/` | `spec.py` (constants, objects, codes), `server.py` (MCP server extension), `client.py` (`MandatePayClient`, `GuardPayer`, `LocalKeyPayer`), `openai_binding.py` (`MandatePayTransport`), `records.py` (self-custody payment records) |
| `agent-market/backend/agent_market/mcp_rail.py` | §5, §8 merchant side |
| `agent-market/backend/agent_market/guard/` | Spend Guard (§6 for custodial wallets, §10 transfers) |
| `agent-market/backend/agent_market/a2a.py`, `a2a_agentport.py`, `mcp_bridge.py`, `mcp_server.py`, `openai_api.py`, `agent.py` | bindings and Delego |
| `contracts/src/ReviewResolver.sol` | §11.3 resolver |
| `scripts/hsp-mcp-pay.py`, `scripts/a2a-buy.py`, `scripts/a2a-agent.py` | self-custody payer, buyer, buyer agent |
| `scripts/hsp-check.py` | live read-only check, `--create-order` |
