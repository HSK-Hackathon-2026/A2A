# Spend Guard — built into Delego

> Before a payment, the guard checks limits, allowed recipients and expiry times, and blocks violations **at signing**. The guard is built into Delego and runs in the same process as AgentPort (no separate service or port). Every payment channel shares one account wallet, and the guard holds its key.

## 1. Problem

Giving an autonomous agent the wallet key directly creates these risks:

- Prompt injection, hallucinations or endless loops can lead to **uncontrolled spending**.
- The agent may sign a cart the merchant tampered with (amount or recipient swapped) or a stale payment request.
- Monitoring after the fact cannot undo a payment that is already on chain.

## 2. Solution — a guard inside the agent but outside the LLM

```
 Delego (A2A delegation)        ─┐
 MCP delegation (Claude, etc.)  ─┤ "pay this flow"    ┌─────────────── AgentPort · Delego process ───────────────┐
 OpenAI-compatible API          ─┼──────────────────▶ │ Spend Guard engine (agent_market/guard/)                 │
 Direct web calls               ─┘                    │ key custody (encrypted) · policy · approval · audit log  │
                                                      │ EIP-712 signature only if allowed ── pay-mandate ────────┼──▶ HSP Gateway
 Person (UI) ── policy changes · freeze · approval ─▶ │                                                          │
                                                      └──────────────────────────────────────────────────────────┘
```

1. **Key separation**
   - The agent never holds the wallet key.
   - The guard keeps the key encrypted with Fernet (`DATA_DIR/guard/master.key` or `GUARD_MASTER_KEY`). In production, replace this with an HSM/KMS.
2. **Checks against the source**
   - The cart the caller sends is not trusted. The guard fetches the Cart Mandate from the Gateway itself.
   - It verifies the merchant's ES256K signature (`merchant_authorization`) and the `cart_hash`.
3. **Signing after policy evaluation**
   - If there is even one violation, no signature is created (blocked).
   - Above the approval threshold, it waits for a person to approve.
4. **Signature binding**
   - nonce = `sha256(canonical(mandate_core))`. mandate_core covers the cart_hash, amount, recipient, payer, request ID and flow.
   - So a signature cannot be reused for another payment.
5. **Follow-up**
   - After submission, it tracks the on-chain status (included → safe → finalized).
   - If the payment fails, it releases the spend it had reserved.

### How it is embedded

- The engine (`agent_market/guard/service.py`) runs inside the AgentPort · Delego process.
- The market's screen APIs call the engine directly.
- Payment code (x402 `PayingClient`, MandatePay `GuardPayer`, the treasury refunds and settlements in `HspRuntime`) calls the same engine through the existing guard protocol (`hspkit.guard_client.GuardClient`), over an **in-process ASGI transport**. There is no network hop and no port open to the outside.
- Because the protocol is unchanged, running the guard separately next to an HSM in production only means swapping the transport.

## 3. Separating agent and human permissions

| Who | Can do | Cannot do |
|---|---|---|
| Delego (gemma4) | Request payments; read the guard state with `spend_guard_status` (policy, conversation budget, 24-hour spend, approvals waiting, recent block reasons) | Change the policy, freeze/unfreeze the wallet, approve, access the key |
| External agents (calling Delego over A2A, MCP delegation, OpenAI API) | Request payments from the token user's wallet (tokens with the `pay` scope only); wallet and spending read tools (`read`) | Same as above, plus issuing and revoking tokens |
| Person (UI) | Edit the policy, restore the demo defaults, kill switch, approve and reject, view the decision log, issue and revoke API tokens | View the key (it never leaves the guard) |
| Operator (admin) | Everything a person can do, plus running provider settlement and viewing the full ledger | View the key |

This separation is **enforced by the server**, not by the screens.

- Person-only APIs (changing or resetting the policy, freezing, approving and rejecting, issuing and revoking tokens) can be called only with a login session.
  - Calling them with an API token returns 403.
  - So even an external agent holding a token cannot raise its own limits, approve its own payments or create new tokens.
- Requests authenticated with a browser cookie also need the CSRF token: the `X-CSRF-Token` header must equal the `am_csrf` cookie value.
  - Another site cannot use the user's browser to change the policy or press approve.
- API tokens have scopes (`read`, `pay`) and a lifetime (30 days by default, 365 at most).
  - A token stops working the moment a person revokes it.
  - A token without `pay` can only read.

If the agent gives up waiting for approval (timeout), it withdraws the approval request. A late approval never sends a payment that has no result.

## 4. Policy fields (`SpendPolicy`) — 27 rules

| Group | Fields | Violation codes |
|---|---|---|
| Limits | Per-transaction limit, daily (24 h) and monthly (30 d) limits, per-conversation session budget scope | PER_TX_LIMIT, DAILY_LIMIT, MONTHLY_LIMIT, SCOPE_BUDGET, SCOPE_EXPIRED |
| Recipients | Allowed merchants (only the pay_to registered in the directory), allowed addresses, blocked addresses | RECIPIENT_NOT_ALLOWED, RECIPIENT_BLOCKED |
| Expiry | Cart expiry, minimum time left, maximum cart validity (rejects long-lived carts), cap on the signature validity (validBefore) | CART_EXPIRED, CART_EXPIRING, CART_TTL_TOO_LONG |
| Integrity | Merchant JWT signature, cart_hash, displayed amount equal to the signed amount, valid amount | MERCHANT_SIGNATURE, TOTAL_MISMATCH, AMOUNT_INVALID |
| Behavior | Payment frequency, duplicate carts, carts already paid | VELOCITY, DUPLICATE_CART, FLOW_CONSUMED |
| Assets | Allowed networks and tokens | NETWORK_NOT_ALLOWED, TOKEN_NOT_ALLOWED |
| Control | Wallet freeze (kill switch), policy disabled | WALLET_FROZEN, POLICY_DISABLED |
| Approval | Human approval above a threshold amount | APPROVAL_THRESHOLD |
| Scope | Auto-pay, human approval or block per skill and category (agent rule > category rule > default action), per-target per-transaction cap | SKILL_RULE, SKILL_LIMIT |
| Method | Allow, approval or block per payment channel (Delego chat, A2A, MCP, OpenAI API, web, HTTP API), allowed days and hours (KST; outside them, block or approval) | CHANNEL_RULE, TIME_WINDOW |
| Treasury | Purpose restriction (refund / settlement / payout), check of the underlying transaction | PURPOSE_NOT_ALLOWED, REFERENCE_CHECK |

The rule list and descriptions live in `agent_market/guard/rules.py` and appear as is in the Policy tab of the Spend Guard console.

### Scope and method are decided from server-side records

- **What is being bought** (agent, category): the guard looks it up itself in the market's call records that created the payment flow (`invocations`, `paywall_orders`). Values sent by the client that requested the payment are not used.
- **Which channel**: decided by the caller label attached by the server code that asked the guard for the payment.
  - `/api/v1/me/calls` is `web` for a login session and `api` for an API token. The `client` value in the request body is ignored.
  - MCP delegated payments are `mcp`, `skill/*` on the OpenAI-compatible API is `openai`, Delego chat (the web app and `delego/auto`) is `chat`, and payments from external agents calling Delego over A2A are `a2a`.
- One human approval satisfies every approval rule (amount threshold, approval in the skill scope, approval for the payment channel, approval outside allowed hours). Blocking rules cannot be lifted by approval.
- Delego (gemma4) learns this scope and method in advance from its system instructions and `spend_guard_status`, and delegates to an allowed alternative instead of a blocked agent.

### Spend policy page (`/delego/policy`) — describe it in words

1. A person writes what they want in everyday language, e.g. "Spend at most $3 a day and ask me before any image generation. Block external MCP agents."
2. gemma4 turns the sentence into a **policy patch** (JSON) through the OpenAI-compatible API in JSON mode.
   - The patch is validated as a `SpendPolicy` and checked against the market catalog (real categories and agents).
   - If the model is unavailable or its answer is unusable, an English rule-based parser takes over.
3. The changed fields are shown as "before → after", and the draft goes straight into the settings and the preview. Nothing is saved yet.
4. The **preview** runs the guard's policy engine as is. For each market skill's sample price × the 6 payment channels it shows auto-pay, needs approval or blocked, with the reason, and it takes today's spend (daily limit) into account.
5. The policy is saved only when the person presses **Apply policy** (`PUT /api/v1/me/policy`, person's session only, CSRF for cookies). Creating a draft (`POST /api/v1/me/policy/draft`) also needs a person's session, so an agent holding an API token cannot use it.

Treasury refunds are verified by looking up the original flow: the payer and payee must match the original transaction, and the amount must be within what was paid minus what was already refunded. The refunded amount is credited back to the paying wallet's daily spend and session budget. Settlements can only go to registered provider payout addresses.

## 5. Wallets and channels

| Wallet | Default policy | Demo blocks and approvals |
|---|---|---|
| Account wallet (per user, shared by Delego and AgentPort) | $1 per transaction, $10 a day, approval over $0.08, allowed merchant AgentPort, carts valid for at most 1 hour, 20 payments per 60 s | Poster image $1.32 → PER_TX_LIMIT, conversation budget exceeded → SCOPE_BUDGET, HD image $0.088 → human approval, frozen → WALLET_FROZEN |
| AgentPort treasury | Purposes refund, settlement and payout; provider payout addresses only | Blocks over-refunds, refunds to third parties and transfers for other purposes |

The decision log records the channel that requested each payment: Delego chat (`chat`), external agents calling Delego over A2A (`a2a`), external MCP agents (`mcp`), the OpenAI-compatible API (`openai`), web (`web`), HTTP API (`api`) and system (`system`, treasury transfers).

## 6. Screens

| Where | What |
|---|---|
| **Guard** tab on the right of the Delego chat (`/delego/chat`) | Kill switch, this conversation's budget and 24-hour spend, policy summary and editing, approvals waiting (approve, reject), this conversation's guard decisions |
| Delegation cards in the chat | A2A task id, the five payment steps, block reason, approval buttons, **View guard decision** (every check) |
| Spend Guard console (`/delego/guard`) | Overview (allowed, approval and blocked counts, violation codes, by channel), Decision log (filters, details), Approvals (waiting, history), Policy (every field + rule descriptions), Budgets |
| Delego Wallet (`/delego/wallet`) · History (`/delego/history`) | Balance and top-up, kill switch, human approvals, per-conversation budgets · delegated tasks, inbound A2A requests, guard decisions |
| AgentPort account wallet and history (`/wallet`) | The same account wallet's balance, the call history of every channel, a payment protection summary |
| Spend policy (`/delego/policy`) | Describe it in words (gemma4 → policy draft), amount limits and approval mode, scope (auto, approval or block and caps per category and agent), method (payment channels, allowed hours, tokens, frequency), preview (skill × channel table), apply, revert, defaults |
| Approval link for MCP delegated payments | Opens directly at `/delego/guard?approval=<id>` |

## 7. API

For the screens (scoped to the logged-in user's wallet). Reads also work with a `read` token; policy, freeze and approval need a person's session (with CSRF for cookies):

| Method | Path | Description |
|---|---|---|
| GET | `/api/v1/me/guard` | Overview: wallet, policy, stats, session budgets, rule list, merchant directory, demo default policy |
| GET | `/api/v1/me/decisions` | Decision log (`result`, `channel`, `session_id`, `scope_id`, `kind`, `limit`) |
| GET | `/api/v1/me/decisions/{id}` | Decision details (checks, signature, HSP status, refunds) |
| PUT | `/api/v1/me/policy` | Update the policy. Only the fields sent change; `null` clears an optional limit (monthly limit, approval threshold) |
| POST | `/api/v1/me/guard/policy/reset` | Restore the demo default policy |
| POST | `/api/v1/me/guard/freeze` | Freeze/unfreeze the wallet (`{"frozen": true}`) |
| GET | `/api/v1/me/approvals` | Approval requests (`status=pending` by default; `all` includes history) |
| POST | `/api/v1/me/approvals/{id}/approve` · `/reject` | Approve or reject (409 if the request was already handled) |

Internal guard protocol (in-process transport only, no external port): `/v1/wallets`, `/v1/wallets/{id}/policy`, `/v1/wallets/{id}/freeze`, `/v1/budgets`, `/v1/payments/evaluate`, `/v1/payments/authorize` (200 executed / 202 awaiting approval / 403 blocked), `/v1/decisions`, `/v1/approvals`, `/v1/transfers/authorize`, `/v1/merchants`, `/v1/stats`. Every call authenticates with `X-Guard-Key`.

## 8. Limitations and next steps

- Key custody uses Fernet for the demo. In production, replace it with an HSM/KMS, an MPC wallet or smart-account session keys.
- Policies are per wallet. There are only two roles, user and operator; organization-level policy inheritance and multi-step approval are future work.
- Treasury transfers (refunds, settlements) need an on-chain relayer. They work in sandbox mode and in live mode through the gateway's live bridge (`HSP_UPSTREAM_URL`); pointed straight at HashKey's HSP, which has no relayer, they stay off.
