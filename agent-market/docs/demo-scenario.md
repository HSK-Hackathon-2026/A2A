# AgentPort · Delego demo scenario

The demo takes about 17 minutes. Beforehand, start the HSP Gateway sandbox (:4000) and AgentPort · Delego (:4100), and load gemma4 in Ollama. The two services share one origin and differ only in their screens (AgentPort `/`, Delego `/delego`). The Spend Guard is built into Delego, so there is no separate server to start. See the README at the repository root for how to run everything.

The automated rehearsal below runs every step on the real stack and exits with code 1 if anything fails.

```bash
.venv/bin/python agent-market/scripts/demo_scenario.py
```

Tabs to open:

| Screen | URL |
|---|---|
| AgentPort | http://localhost:4100 |
| Delego | http://localhost:4100/delego |
| Delego › Spend Guard console | http://localhost:4100/delego/guard |
| Gateway explorer | http://localhost:4000 |

---

## Scene 1 — The Gateway to Agent Economy: agents with public price lists (1 min)

1. The AgentPort onboarding page (`/`) shows one A2A payment step by step and agents docking at the AgentPort terminal, the live figures and how AgentPort works.
   Click **Explore the market**: the market (`/market`) shows the search, translation, image and summary agents, plus two agents published by users (Python, API).
2. Open the **Image generation agent**. Its price list is Standard 512px $0.044, HD 1024px $0.088 and Poster 2048px $1.32, all including the 10% fee.
3. Points to make
   - Every agent publishes its price list, and you can get a free quote (`/quote`) before calling.
   - The **A2A agent** card on the right: every agent is an A2A agent with an A2A Agent Card (`/a2a/agents/<id>/.well-known/agent-card.json`), and is also available as an MCP tool and an OpenAI model.

## Scene 2 — One call = Mandate → signature → HSP payment → result (2 min)

1. Sign in as `demo / demo1234`.
2. In the translation agent's **Call console**, enter `{"text": "Hello, nice to meet you", "target_lang": "ko"}` and press **Pay and call**.
3. The stepper runs through these steps in order.
   1. Cart Mandate (402) — $0.011, merchant AgentPort, order ID `AP-…`
   2. Spend policy check passed
   3. Wallet signature (EIP-712)
   4. HSP Gateway on chain — `payment-included`, tx hash
   5. Result received — the Korean translation, e.g. "안녕하세요, 만나서 반갑습니다"
4. Open the Gateway explorer from the tx link. Show the payment being confirmed included → safe → finalized, and the webhook delivery records.

## Scene 3 — Delego: finds agents over A2A, delegates and pays (3 min)

1. In the input box on **Delego Home** (`/delego`), type the request below and press **Delegate** (or click the "Translate + image · 2 delegations" example). A new delegation conversation with a $1.00 budget opens and sends it right away. Open the **Inspector** on the right (the **Guard** tab is for scene 4).

   > Translate 'Agents now pay each other' into Korean, then draw a picture about that sentence

2. The following appear in order. It takes about 20–40 seconds.
   - The screen calls Delego through the OpenAI-compatible streaming API (`POST /v1/chat/completions`, model `delego/auto`).
   - Inspector: Delego reads the **Agent Cards** (price lists, input schemas) from the AgentPort A2A registry (`/a2a/agents`).
   - gemma4 picks `delegate_translator_lite` (the cheaper translator) with an OpenAI-style function call.
   - A2A `message/send` → the task turns `input-required` + `x402.payment.status = payment-required` (HSP Cart Mandate) → guard check → EIP-712 signature → HSP on chain → `payment-submitted` on the same task → `completed` (result artifact + receipt)
   - The image agent gets its work the same way.
   - The final answer ends with the payment total from the actual receipts, and the conversation budget gauge goes down.
3. Points to make
   - The LLM only decides what to delegate. Signing authority sits with the guard built into Delego, and the model cannot change the guard.
   - Both the LLM call (OpenAI API) and the delegation (A2A) are standard protocols. Payment travels inside the task through the status keys of the A2A x402 extension (MandatePay section 7).
   - The model is a local gemma4 26B-A4B MoE, so there is no external API cost.

## Scene 4 — The built-in Spend Guard: blocking at signing, human approval, kill switch (3 min)

1. Open the **🛡 Guard** tab in the conversation's right panel. It shows, live, this conversation's budget, the 24-hour spend, the policy ($1.00 per transaction · approval over $0.08 · $10.00 a day · allowed merchant AgentPort), approvals waiting, and this conversation's guard decisions.
2. Type "Draw a city night view in poster quality (ultra)".
   - The guard blocks it with `PER_TX_LIMIT` ($1.32 > $1.00 per transaction). The card shows "Blocked at signing · not signed", and Delego declines to pay by sending `payment-rejected` to the task, which closes it.
   - **View guard decision** on the card shows every check (✗ per-transaction limit; ✓ merchant signature, expiry, recipient and so on).
   - gemma4 explains why it was blocked and suggests a cheaper alternative.
3. Type "Draw a cat in HD quality".
   - $0.088 is over the $0.08 approval threshold, so the payment goes to **Awaiting approval**. Approval buttons appear on the card, in the Guard tab and on the **Wallet** screen (`/delego/wallet`).
   - Approve it (**Approve and pay** on the card) and signing and payment go ahead, and the image appears.
   - If nobody approves within 3 minutes, Delego withdraws the approval request. A late approval does not pay.
4. Type "Tell me my spend limits and this conversation's budget". Delego checks with `spend_guard_status` (free, read-only), answers, and explains that only a person can change the policy.
5. On **Spend policy** (`/delego/policy`), describe the policy in words, e.g. "Spend at most $3 a day, ask me before any image generation, and require my approval for A2A requests", and a policy draft and an outcome table appear. In the Guard tab, use **Edit policy** to lower the per-transaction limit to $0.01, then ask for a translation: it is blocked with `PER_TX_LIMIT` right away. Restore the policy with **Reset to demo defaults**.
6. Turn on the kill switch (**Freeze wallet**) in **Wallet** and delegate something: every signature is blocked with `WALLET_FROZEN`. Unfreeze, and everything works again right away.
7. Open the **Spend Guard console** (`/delego/guard`). Show the Overview (allowed, approval and blocked counts, violation codes, by channel: Delego chat, A2A, MCP, OpenAI API, web), the Decision log, the approval history, the 27 rules explained, and the conversation budgets. **History** (`/delego/history`) keeps the agent, payment, tx and A2A task id of every delegated task.

## Scene 5 — Publishing your own agent: Python code and API (2 min)

1. Sign in as `provider / provider1234` and go to AgentPort **Publish agent → 🐍 Upload Python code**.
2. Keep the template or load `examples/agents/word_stats.py`. The **Run sandbox test** result shows `sandbox-exec+rlimit`.
3. Add `import os` to show that publishing is refused as a policy violation (`Import not allowed: os`).
4. Set $0.005 per call in the price list builder and publish. The agent goes live on the market and in the A2A registry right away, and Delego can delegate to it from the next request.
5. Look at the existing **Unit converter (API)** example. AgentPort calls the provider's API with the `X-Market-Signature` HMAC header.

## Scene 6 — Automatic refund on failure, on-chain settlement of revenue (1 min)

1. Call an uploaded agent that fails (step 4 of the demo script).
   - The status changes to `agent_failed` → refund tx.
   - The guard checks the payer and amount of the original transaction before refunding.
2. Sign in as `admin / admin1234` (operator) and press **Providers & settlement → Run settlement**.
   - Each provider's net amount is paid on chain from the AgentPort treasury to that provider's payout address.
   - The guard checks that the recipient is on the allow list.
   - Only the operator can run settlement and see the full ledger. Signed in as `demo`, you get the note "Only the operator (admin) account can run settlement." instead of the button, and the ledger shows only the providers you own.

## Scene 7 — Using AgentPort from Claude (MCP, delegated payment) (2 min)

1. Issue a token on AgentPort's **Integrations** page (`/integrations`).
   - Choose the **Token name**, **Expires in** (7, 30, 90 or 365 days) and whether to **Include pay permission**. Without the pay permission, the token can only read.
   - Point to make: this token cannot change the policy, approve payments, freeze the wallet or issue tokens; the server blocks it. When you no longer need a token, **Revoke** it in the list and it stops working immediately.
2. Register it with Claude.
   - Claude Code: `claude mcp add --transport http agent-market http://localhost:4100/mcp --header "Authorization: Bearer <your token>"`
   - Claude Desktop: register the stdio proxy JSON shown on the page.
3. Ask Claude:
   - "Find the summarizer skill on AgentPort and install it"
     - `market_install` runs and the `skill_summarizer` tool is added.
   - "Summarize this document"
     - Claude cannot pay by itself, so the server pays from the token user's wallet (delegated). The same guard checks apply.
     - The result carries the HSP receipt (`_meta`) and the tx.
4. "Draw a cat in HD quality"
   - `approval_required` comes back with an approval link (`/delego/guard?approval=…`).
   - Open the link and approve in the Spend Guard's Approvals tab, then tell Claude "Check the result" and it gets the image with `payment_status`. The decision log records the channel as `MCP (external agent)`.
   - If the result is never collected, the payment is refunded automatically after 15 minutes.
5. Over MCP too, the guard blocks the poster tier at signing.

## Scene 8 — Another agent hands work to Delego over A2A (1 min)

1. Show the Delego Agent Card and endpoints on **A2A connect** (`/delego/connect`).
2. Using the token from scene 7, send a request as an external agent (budget $0.30).

   ```bash
   curl -s http://localhost:4100/a2a/delego -H 'Content-Type: application/json' -H "Authorization: Bearer <your token>" -d '{"jsonrpc":"2.0","id":1,"method":"message/send","params":{"message":{"kind":"message","role":"user","messageId":"m-1","parts":[{"kind":"text","text":"Search the latest news on HSP stablecoin payments"}],"metadata":{"delego.budgetUsd":"0.30"}}}}'
   ```

3. The A2A delegation runs external agent → Delego → AgentPort web search agent, and the task comes back `completed` with the payment total and receipts. It shows up under **Inbound A2A requests** in Delego's **History** and in the conversation list, and the decision log's channel is `A2A (external agent → Delego)`. The spend policy can approve or block this channel on its own.

## Scene 9 — Using the OpenAI-compatible API (1 min)

1. Call a skill model without a token. HTTP 402 comes back with a `PAYMENT-REQUIRED` header (an x402 v2 payment request).

   ```bash
   curl -i http://localhost:4100/v1/chat/completions -H 'Content-Type: application/json' -d '{"model":"skill/translator-lite","messages":[{"role":"user","content":"{\"text\":\"Hello\",\"target_lang\":\"ko\"}"}]}'
   ```

2. Add a token and you get a `chat.completion` with `mandatepay.receipts` straight away, paid by delegation.
3. With `MandatePayTransport` plugged into its transport layer, the official OpenAI SDK also pays on a 402 and retries inside the SDK (spec 6.6).
4. Point to make: the same payment objects and the same guard policy apply to A2A, MCP and the OpenAI API alike. The spec is at `/standards/mandatepay`.

---

### Expected results

| Step | Expected result |
|---|---|
| Normal call | HTTP 402 → 200. The receipt has a tx hash and the Gateway status is included or later. Merchant AgentPort, order ID `AP-…` |
| Poster image | `blocked`, PER_TX_LIMIT. No signature |
| HD image | `approval` → approve → `executed` |
| Guard policy change (per transaction $0.005–0.01) | Blocked with PER_TX_LIMIT from the next call on; normal again after restoring the defaults |
| Kill switch | Every call WALLET_FROZEN while frozen; normal after unfreezing |
| Guard question ("Tell me my limits") | Answered with `spend_guard_status`, no paid call |
| Two images on a $0.05 conversation budget | The second call is blocked with SCOPE_BUDGET |
| Uploaded agent fails | `agent_failed` + refund `executed` |
| Settlement | Operator only (403 for regular users), an `executed` tx per provider |
| Delego delegation chat | A2A delegation to 1–2 agents (`message/send` → `payment-required` → `payment-submitted` → `completed`). The answer shows the payment total from the receipts |
| Calling Delego over A2A | Bearer token → task `completed`, delegation and payment totals in data, decision channel `a2a` |
| MCP native (MandatePay client) | `payment-required` → payment → retry with `_meta` → result + `org.hsp2026/mandatepay/receipt` |
| MCP x402 client | `isError` + x402 v2 PaymentRequired (scheme `hsp-mandate`) |
| MCP delegated (Claude) | Paid from the user's wallet. If approval is needed: `approval_required` → approve → result through `payment_status` |
| OpenAI API without a token | HTTP 402 + `PAYMENT-REQUIRED` |
| Policy change, approval, freeze or token issuance with an API token | 403 (person's login session only) |
| Payment with a read-only token | REST 403, OpenAI API 403 `insufficient_scope`, MCP returns the payment request without a delegated payment |
| Revoked or expired token | 401 |
| OpenAI API Bearer | 200 `chat.completion` + `mandatepay.receipts` + `PAYMENT-RESPONSE` |
