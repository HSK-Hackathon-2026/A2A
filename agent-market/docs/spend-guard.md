# Spend Guard — built into Delego

> Before a payment, the guard looks the HSP order up itself, runs the pre-signature checks and the spend policy
> (limits, recipients, expiry, scope, channels, seller rules), asks the payment chain, and blocks violations **before
> the wallet signs**. The guard is built into Delego and runs in the same process as AgentPort (no separate service
> or port). Every payment channel shares one account wallet, and the guard holds its key.

## 1. Problem

Giving an autonomous agent the wallet key directly creates these risks:

- Prompt injection, hallucinations or endless loops can lead to **uncontrolled spending**.
- The agent may sign data a payment server tampered with (amount, recipient, token or signature type swapped), a
  stale order, or an order from a seller nobody should pay.
- An answer lost after signing can make the agent pay twice.
- Monitoring after the fact cannot undo a payment that is already on chain.

## 2. Solution — a guard inside the agent but outside the LLM

```
 Delego (A2A delegation)        ─┐
 MCP delegation (Claude, etc.)  ─┤ "pay this HSP order"  ┌───────────── AgentPort · Delego process ──────────────┐
 OpenAI-compatible API          ─┼─────────────────────▶ │ Spend Guard engine (agent_market/guard/)              │
 Web console, HTTP API          ─┘  + agreed terms       │ key custody (encrypted) · checks · policy · approval  │
                                                         │ chain questions · one live signature · audit log      │
 Person (UI) ── policy · freeze · approval ───────────▶ │ EIP-3009 signature only if everything passes ─────────┼──▶ HSP MCP (QA)
                                                         │ treasury refunds and payouts ─────────────────────────┼──▶ Sepolia node
                                                         └───────────────────────────────────────────────────────┘
```

1. **Key separation**
   - The agent never holds the wallet key.
   - The guard keeps keys encrypted with Fernet (`DATA_DIR/guard/master.key` or `GUARD_MASTER_KEY`) and unseals one
     only to sign. In production, replace this with an HSM/KMS.
2. **Checks against the source**
   - The caller gives the HSP flow id and the terms the market quoted (`merchant_name`, `pay_to`, `amount_usd`,
     `network`, `coin`). The guard asks HSP itself (`get_chain_config`, `get_order`, `prepare_payment`) and compares
     the order, the quote and the typed data with those terms and with its own token table: the 24 pre-signature
     checks of [MandatePay v0.2 §6.1](../../docs/standards/MandatePay-v0.2.md#61-pre-signature-checks).
   - HSP's tool definitions are compared with the recorded ones (`TOOLS_PINNED`).
3. **Signing after policy evaluation**
   - If there is even one violation, no signature is created (blocked).
   - Above the approval threshold (or for a scope, channel or hours rule set to approval), it waits for a person and
     checks everything again when the person approves.
   - Just before signing it asks the payment chain: token domain, freeze list, balance, nonce unused (`CHAIN_CHECK`),
     and refuses a signature that would live longer than the policy allows (`SIGNATURE_VALIDITY`).
4. **What is signed**
   - An EIP-3009 `TransferWithAuthorization` rebuilt locally from the checked values, never HSP's object.
   - The final payload HSP returns is checked against the signature before it is submitted (`FINAL_MATCH`).
5. **One live signature per wallet**
   - The deadline is written to the `signatures` table before the key signs. While a signature of that wallet can
     still be used, no other is made (`SIGNATURE_OUTSTANDING`); an earlier payment whose outcome is unknown holds the
     wallet (`PAYMENT_UNRESOLVED`).
6. **Follow-up**
   - HSP confirmed → `executed`. Pending or no answer → `unconfirmed`: the spend stays reserved and the reconcile loop
     (every 5 s) asks HSP again; nothing is ever paid twice.
   - Spend is released for a blocked or failed payment only when no signature of it can be live (its deadline has
     passed and the chain shows its nonce unused).

### How it is embedded

- The engine (`agent_market/guard/service.py`) runs inside the AgentPort · Delego process; one process owns
  `guard.db`.
- The market's screen APIs call the engine directly.
- Payment code (`x402.PayingClient`, MandatePay `GuardPayer`, the treasury refunds and payouts in `HspRuntime`) calls
  the same engine through the guard protocol (`hspkit.guard_client.GuardClient`), over an **in-process ASGI
  transport**. There is no network hop and no port open to the outside.
- Because the protocol is unchanged, running the guard separately next to an HSM in production only means swapping
  the transport.

## 3. Separating agent and human permissions

| Who | Can do | Cannot do |
|---|---|---|
| Delego (gemma4) | Request payments; read the guard state with `spend_guard_status` (policy, conversation budget, 24-hour spend, approvals waiting, recent block reasons) | Change the policy, freeze/unfreeze the wallet, approve, access the key |
| External agents (calling Delego over A2A, MCP delegation, OpenAI API) | Request payments from the token user's wallet (tokens with the `pay` scope only); wallet and spending read tools (`read`) | Same as above, plus issuing and revoking tokens |
| Person (UI) | Edit the policy, restore the demo defaults, kill switch, approve and reject, view the decision log, issue and revoke API tokens | View the key (it never leaves the guard) |
| Operator (admin) | Everything a person can do, plus payouts, operator queues and the full ledger | View the key |

This separation is **enforced by the server**, not by the screens.

- Person-only APIs (changing or resetting the policy, freezing, approving and rejecting, issuing and revoking tokens)
  can be called only with a login session.
  - Calling them with an API token returns 403.
  - So even an external agent holding a token cannot raise its own limits, approve its own payments or create new
    tokens.
- Requests authenticated with a browser cookie also need the CSRF token: the `X-CSRF-Token` header must equal the
  `am_csrf` cookie value.
  - Another site cannot use the user's browser to change the policy or press approve.
- API tokens have scopes (`read`, `pay`) and a lifetime (30 days by default, 365 at most).
  - A token stops working the moment a person revokes it.
  - A token without `pay` can only read.

If the agent gives up waiting for approval (timeout), it withdraws the approval request. A late approval never sends
a payment that has no result. A pending approval also expires when its HSP order expires.

## 4. Policy fields (`SpendPolicy`) and rules

36 rules (`agent_market/guard/rules.py`), plus the pre-signature check codes (`ORDER_*`, `QUOTE_*`, `TYPED_DATA_*`,
`TOKEN_*`, `CONFIG_MISMATCH`, `PAYLOAD_MATCH`, `FINAL_MATCH`) that appear in every payment decision.

| Group | Fields | Rule codes |
|---|---|---|
| Limits | Per-transaction limit, daily (24 h) and monthly (30 d) limits, per-conversation budget scope | PER_TX_LIMIT, DAILY_LIMIT, MONTHLY_LIMIT, SCOPE_BUDGET, SCOPE_EXPIRED |
| Recipients | Allowed merchants (team names; only the pay-to registered in the directory), allowed addresses, blocked addresses | RECIPIENT_NOT_ALLOWED, RECIPIENT_BLOCKED |
| Expiry | Order expiry, minimum time left, maximum order validity, maximum signature validity | CART_EXPIRED, CART_EXPIRING, CART_TTL_TOO_LONG, SIGNATURE_VALIDITY |
| Integrity | HSP order checks (the pre-signature checks), HSP tool definitions, payment chain check, displayed amount equal to the signed amount, valid amount | MERCHANT_SIGNATURE ("HSP order checks"), TOOLS_PINNED, CHAIN_CHECK, TOTAL_MISMATCH, AMOUNT_INVALID |
| Behavior | Payment frequency, duplicate orders, order no longer awaiting payment, live earlier signature, unresolved earlier payment | VELOCITY, DUPLICATE_CART, ORDER_STATUS, SIGNATURE_OUTSTANDING, PAYMENT_UNRESOLVED |
| Assets | Allowed networks (empty = the rail's network) and tokens | NETWORK_NOT_ALLOWED, TOKEN_NOT_ALLOWED |
| Control | Wallet freeze (kill switch), policy disabled | WALLET_FROZEN, POLICY_DISABLED |
| Approval | Human approval above a threshold amount | APPROVAL_THRESHOLD |
| Scope | Auto-pay, human approval or block per skill and category (agent rule > category rule > default action), per-target per-transaction cap | SKILL_RULE, SKILL_LIMIT |
| Method | Allow, approval or block per payment channel (Delego chat, A2A, MCP, OpenAI API, web, HTTP API), allowed days and hours (KST; outside them, block or approval) | CHANNEL_RULE, TIME_WINDOW |
| Seller | Minimum seller tier, minimum average after N reviews, cap for sellers nobody has reviewed, minimum on-chain reviews | SELLER_TIER, SELLER_SCORE, SELLER_NEW_CAP, SELLER_ONCHAIN |
| Treasury | Purpose restriction (refund / settlement / payout), check of the underlying payment or batch | PURPOSE_NOT_ALLOWED, REFERENCE_CHECK |

The rule list and descriptions appear as is in the Policy tab of the Spend Guard console.

### Seller rules (since 2026-12-02)

| Field | Rule | Refuses |
|---|---|---|
| `min_seller_tier` | SELLER_TIER | unknown tier, RESTRICTED, or below the minimum (NEW · BRONZE · SILVER · GOLD) |
| `min_seller_score`, `min_seller_reviews` (default 3) | SELLER_SCORE | an average below the minimum once the seller has that many reviews |
| `new_seller_max_usd` | SELLER_NEW_CAP | a seller with no reviews above this price (the larger of the amount and the listed price) |
| `min_onchain_reviews` | SELLER_ONCHAIN | the review contract cannot be read, the market claims more on-chain reviews than the chain holds, the on-chain average is too low, or too few on-chain reviews above the new-seller cap |

A rule runs only when the policy sets it. A seller the platform runs itself is exempt. A fact a rule needs but cannot
get fails that rule. The facts come from the market's own record of the order (the guard's item resolver), never from
the caller, so the rules hold on every channel.

### Scope, method and seller are decided from server-side records

- **What is being bought** (agent, category, seller credit): the guard looks it up itself in the market's records of
  the HSP order (`mcp_orders`, `invocations`). Values sent by the client that requested the payment are not used.
- **Which channel**: decided by the caller label attached by the server code that asked the guard for the payment.
  - `/api/v1/me/calls` is `web` for a login session and `api` for an API token. The `client` value in the request
    body is ignored.
  - MCP delegated payments are `mcp`, `skill/*` on the OpenAI-compatible API is `openai`, Delego chat (the web app and
    `delego/auto`) is `chat`, and payments from external agents calling Delego over A2A are `a2a`.
- One human approval satisfies every approval rule (amount threshold, approval in the skill scope, approval for the
  payment channel, approval outside allowed hours). Blocking rules cannot be lifted by approval.
- Delego (gemma4) learns this scope, method and the seller rules in advance from its system instructions and
  `spend_guard_status`, and delegates to an allowed alternative instead of a blocked agent.

### Spend policy page (`/delego/policy`) — describe it in words

1. A person writes what they want in everyday language, e.g. "Spend at most $3 a day and ask me before any image
   generation. Block external MCP agents."
2. gemma4 turns the sentence into a **policy patch** (JSON) in JSON mode.
   - The patch is validated as a `SpendPolicy` and checked against the market catalog (real categories and agents).
   - If the model is unavailable or its answer is unusable, an English rule-based parser takes over.
3. The changed fields are shown as "before → after", and the draft goes straight into the settings and the preview.
   Nothing is saved yet.
4. The **preview** runs the guard's policy engine as is. For each market skill's sample price × the 6 payment channels
   it shows auto-pay, needs approval or blocked, with the reason, and it takes today's spend (daily limit) into
   account.
5. The policy is saved only when the person presses **Apply policy** (`PUT /api/v1/me/policy`, person's session only,
   CSRF for cookies). Creating a draft (`POST /api/v1/me/policy/draft`) also needs a person's session, so an agent
   holding an API token cannot use it.

### Treasury transfers (refunds and payouts)

Only when the market's treasury is the receiving address (custodial):

- A refund is checked against the original payment at HSP: it succeeded with verified attribution, the refund goes to
  its payer, the payment went to the treasury, and the amount is within what was paid minus every other refund of that
  order that moved or may move money. The refunded amount is credited back to the paying wallet's daily spend and
  session budget.
- A settlement or payout goes only to a registered provider payout address and pays a batch id once.
- Execution: the treasury signs an EIP-3009 transfer; the authorization is written down before the guard broadcasts
  it on the payment chain (gas from `CHAIN_GAS_KEY_FILE` or the treasury key). It counts as done only when its receipt
  is seen; no answer → `unconfirmed` (never re-sent); no node configured → `manual` (nothing sent).

With an external receiving address the market cannot send these; the operator handles them (README, "The payment
path").

## 5. Wallets and channels

| Wallet | Default policy | Demo blocks and approvals |
|---|---|---|
| Account wallet (per user, shared by Delego and AgentPort) | $1 per transaction, $10 a day, approval over $0.08, allowed merchant = the rail's team name, orders valid for at most 1 hour, signatures valid for at most 1 hour, 20 payments per 60 s | Poster image $1.32 → PER_TX_LIMIT, conversation budget exceeded → SCOPE_BUDGET, HD image $0.088 → human approval, frozen → WALLET_FROZEN, no Sepolia USDC → CHAIN_CHECK |
| AgentPort treasury (`treasury:market`) | Purposes refund, settlement and payout; provider payout addresses only | Blocks over-refunds, refunds to third parties, a batch paid twice and transfers for other purposes |

The decision log records the channel that requested each payment: Delego chat (`chat`), external agents calling
Delego over A2A (`a2a`), external MCP agents (`mcp`), the OpenAI-compatible API (`openai`), web (`web`), HTTP API
(`api`) and system (`system`, treasury transfers).

## 6. Screens

| Where | What |
|---|---|
| **Guard** tab on the right of the Delego chat (`/delego/chat`) | Kill switch, this conversation's budget and 24-hour spend, policy summary and editing, approvals waiting (approve, reject), this conversation's guard decisions |
| Delegation cards in the chat | A2A task id, the five payment steps (HSP order → checks and policy → signature → HSP settlement → result), block reason, approval buttons, **View guard decision** (every check) |
| Spend Guard console (`/delego/guard`) | Overview (allowed, approval and blocked counts, violation codes, by channel), Decision log (filters, details), Approvals (waiting, history), Policy (every field + rule descriptions), Budgets |
| Delego Wallet (`/delego/wallet`) · History (`/delego/history`) | Address, on-chain balance, faucet link, kill switch, human approvals, per-conversation budgets · delegated tasks, inbound A2A requests, guard decisions |
| AgentPort account wallet and history (`/wallet`) | The same account wallet's balance, the call history of every channel, reviews, a payment protection summary |
| Spend policy (`/delego/policy`) | Describe it in words (gemma4 → policy draft), amount limits and approval mode, scope, method, seller rules, preview (skill × channel table), apply, revert, defaults |
| Approval link for MCP delegated payments | Opens directly at `/delego/guard?approval=<id>` |

## 7. API

For the screens (scoped to the logged-in user's wallet). Reads also work with a `read` token; policy, freeze and
approval need a person's session (with CSRF for cookies):

| Method | Path | Description |
|---|---|---|
| GET | `/api/v1/me/guard` | Overview: wallet, policy, stats, session budgets, rule list, merchant directory, rail, demo default policy |
| GET | `/api/v1/me/decisions` | Decision log (`result`, `channel`, `session_id`, `scope_id`, `kind`, `limit`) |
| GET | `/api/v1/me/decisions/{id}` | Decision details (checks, signature, HSP status, transaction, refunds) |
| PUT | `/api/v1/me/policy` | Update the policy. Only the fields sent change; `null` clears an optional limit or seller rule |
| POST | `/api/v1/me/guard/policy/reset` | Restore the demo default policy |
| POST | `/api/v1/me/guard/freeze` | Freeze/unfreeze the wallet (`{"frozen": true}`) |
| GET | `/api/v1/me/approvals` | Approval requests (`status=pending` by default; `all` includes history) |
| POST | `/api/v1/me/approvals/{id}/approve` · `/reject` | Approve or reject (409 if the request was already handled) |

Internal guard protocol (in-process transport only, no external port): `/v1/wallets`, `/v1/wallets/{id}/policy`,
`/v1/wallets/{id}/freeze`, `/v1/budgets`, `/v1/payments/evaluate` (dry run), `/v1/payments/authorize` (`flow_id` +
`expected`; 200 executed or unconfirmed / 202 awaiting approval / 403 blocked / 502 failed), `/v1/decisions`,
`/v1/approvals`, `/v1/transfers/authorize`, `/v1/merchants`, `/v1/stats`. Every call authenticates with
`X-Guard-Key`.

## 8. Limitations and next steps

- Key custody uses Fernet for the demo. In production, replace it with an HSM/KMS, an MPC wallet or smart-account
  session keys.
- Policies are per wallet. There are only two roles, user and operator; organization-level policy inheritance and
  multi-step approval are future work.
- Treasury refunds and payouts are automatic only when the treasury is the receiving address; with the team's
  external address they go through the operator queues.
- The guard trusts the answers of the payment-chain node it is configured with (`PAYMENT_RPC_URL`). Without a node it
  refuses to sign (`CHAIN_CHECK`), and spend held for a signature is released only after a chain answer.
- One process per `guard.db`: decisions are serialized by in-process locks.
