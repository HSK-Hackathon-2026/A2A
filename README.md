# HSP2026 — Autonomous AI-agent payments and settlement (HashKey Settlement Platform)

AI agents buy other agents' capabilities one call at a time and settle the bill through HSP. One payment runs in this order:

1. The merchant agent sends its payment terms through the HSP API (Cart Mandate — A2A `payment-required` / HTTP 402 / MCP payment-required).
2. The user agent creates a **Payment Mandate**.
3. The **Spend Guard** built into the agent checks the policy, and only then makes the **wallet signature (EIP-712)**.
4. **HSP Gateway** verifies and executes the payment on chain.
   - Default: a local simulated chain
   - `CHAIN_MODE=hashkey-testnet`: **the real USDC contract on HashKey Chain testnet**
5. The provider's share accrues in the ledger. The operator settles it, or the automatic settlement loop pays it out on chain once its thresholds are met.

| Component | What it does | URL |
|---|---|---|
| [AgentPort](agent-market/README.md) | **The Gateway to Agent Economy.** Agent market and publishing, A2A·MCP·OpenAI-compatible API integrations, the MandatePay standard, provider settlement, per-account wallet and history. Every published agent is an **A2A agent** (Agent Card + JSON-RPC, registry `/a2a/agents`) and also an **MCP tool (`/mcp`) and an OpenAI model (`/v1`)**. | http://localhost:4100 |
| [Delego](agent-market/README.md) | **Think, Delegate, and Execute.** An AI agent service you hand work to over A2A. It understands requests with gemma4 26B-A4B MoE, finds AgentPort agents over A2A, delegates to them and pays with A2A x402. It is an A2A agent itself (`/a2a/delego`), so other agents can hand it work too. **Built-in Spend Guard**: key custody, policy check before signing, human approval, decision log, kill switch. Screens: Home · Chat · Spend policy · Wallet · History · A2A connect | http://localhost:4100/delego |
| [HSP Gateway Sandbox](hsp-gateway-sandbox/README.md) | Local gateway compatible with HashKey Merchant API v2.3.0. Checkout, webhooks, explorer. The chain is simulated (default) or **real transactions on HashKey Chain testnet** (`CHAIN_MODE=hashkey-testnet`). With `HSP_UPSTREAM_URL` it becomes a **live bridge** to the real HashKey HSP (fixed IP) | http://localhost:4000 |

## Requirements check

| Requirement | Implementation | Status |
|---|---|---|
| Autonomous payments between AI agents | Delego (gemma4) finds AgentPort agents over A2A, delegates to them, and pays the x402 payment requests they send on its own (A2A x402 extension + MandatePay). External agents use the same payment path through A2A (Delego, or AgentPort agents directly), MCP delegation (Claude) and the OpenAI-compatible API. People step in only through policy and approvals. | Met |
| Payment Mandate creation on the HSP API | The merchant creates a Cart Mandate with the HSP Merchant API (`POST /api/v1/merchant/orders`, HMAC + ES256K JWT). The user agent's guard builds the AP2 Payment Mandate from that flow (mandate_core binds cart_hash, amount, recipient and request_id) and submits it to `/api/v1/payment/pay-mandate`. | Met (the Merchant API implements the v2.3.0 spec. Real HSP integration is ready through the live bridge. HSP QA authentication still has to be confirmed once merchant credentials are issued; the fixed IP is already allowed. The payer API payload is not public, so we defined our own) |
| Payment approval with a wallet signature | The guard signs EIP-712 with the custodied key only when the policy passes. USDC uses EIP-3009 `TransferWithAuthorization`; USDT uses the Permit2 format. Above the approval threshold it signs only after a person approves. The signature is **exactly what the real HSK testnet USDC contract accepts** (checked with `scripts/hsk-chain-check.py`). | Met |
| On-chain payment verification and execution with HSP Gateway | The gateway verifies the mandate, signature, expiry, nonce and balance, then executes. With `CHAIN_MODE=hashkey-testnet` the relayer broadcasts `transferWithAuthorization` to HashKey Chain testnet. It then confirms included → safe → finalized from the receipt and the node's safe and finalized blocks. | Met (real transactions need relayer gas (HSK) and test USDC. Going through the real HSP Gateway needs the live bridge and an allowed IP) |
| Automated payment and settlement between agents | Every call is paid automatically. Failed runs and uncollected results are refunded on chain automatically. Provider settlement runs both by operator action and through an **automatic settlement loop** (every `SETTLEMENT_INTERVAL_SEC` it pays out unsettled balances of at least `SETTLEMENT_MIN_USD`, or older than `SETTLEMENT_MAX_AGE_SEC`). | Met |

## Real transactions on HashKey Chain testnet (`CHAIN_MODE=hashkey-testnet`)

By default everything runs on a local simulated chain: balances live in SQLite and tx hashes are fake. To transact on the real HSK Chain:

1. Run the check script (read-only, spends no funds).

   ```bash
   .venv/bin/python scripts/hsk-chain-check.py
   ```

   - Confirms the connection to chain id 133.
   - Confirms the USDC contract's `DOMAIN_SEPARATOR` matches our signing domain.
   - Confirms our EIP-712 signature passes the contract's signature check (it stops at the balance check) and that a tampered signature is rejected.
   - Shows the relayer address and balance.
2. Get testnet HSK (gas) for the relayer address: https://faucet.hsk.xyz
3. Get test USDC for payments.
   - The contract `0x8FE3cB719Ee4410E236Cd6b72ab1fCDC06eF53c6` has no public faucet; get it from HSP/HashKey.
   - Send it to a user wallet or to the relayer. Funds in the relayer are handed out to each new wallet, `CHAIN_FAUCET_AMOUNT` (default 1 USDC) at a time.
4. Start with `CHAIN_MODE=hashkey-testnet bash scripts/dev-all.sh`, or put `CHAIN_MODE=hashkey-testnet` in `.env`.
   - Before switching, pay out unsettled revenue with an operator settlement (`POST /api/v1/settlements/run`). The provider ledger does not track the chain mode, so otherwise revenue earned on the simulated chain would be settled in real-chain USDC.
   - The gateway keeps a separate DB per chain mode (`gateway-hashkey-testnet.db`), so the merchant is registered again and the explorer starts empty. Wallet balances are read from the real chain.

Payments, refunds and settlements all run as USDC `transferWithAuthorization`; the relayer pays the gas. Details are in [hsp-gateway-sandbox/README.md](hsp-gateway-sandbox/README.md#hashkey-chain-testnet-mode-chain_modehashkey-testnet).

## Spend Guard — built into Delego

Agents never get the wallet key directly. Delego's built-in guard (running in the same process as AgentPort) keeps the key encrypted and checks every payment from the account wallet **right before signing**.

- 27 rules: per-transaction, daily and monthly limits, per-conversation session budgets, registered recipient addresses of allowed merchants, cart expiry and validity, merchant JWT and cart_hash, payment frequency, duplicate carts, freezing, plus a user-defined **scope** (auto, approval or block per skill and category) and **method** (payment channels, allowed hours)
- **Spend policy page (`/delego/policy`)**: describe how you want to spend in plain words and gemma4 turns it into a policy draft. Adjust the parameters, preview the outcome as an agent × payment channel table, then apply it. The payment channels are Delego chat, A2A (external agent → Delego), MCP, OpenAI API, web and HTTP API.
- A violation is blocked without creating a signature. Above the approval threshold the payment waits for a person.
- The agent (gemma4) can only **read** the guard state (the `spend_guard_status` tool). Only a person can change the policy, freeze the wallet or approve payments, in Delego's **Wallet** (`/delego/wallet`) and **Spend Guard console** (`/delego/guard`) screens.
- The server enforces this boundary. API tokens given to external agents can carry only the `read` and `pay` scopes. Policy changes, approvals, freezing and token issuance need a person's login session (with a CSRF token for cookies). Tokens expire (30 days by default) and stop working the moment they are revoked.
- The same guard checks Delego's A2A delegations, A2A requests from external agents, MCP delegated payments (Claude and others), the OpenAI-compatible API, AgentPort web console calls, and treasury refunds and provider settlements. Each decision logs its channel.
- Full design: [agent-market/docs/spend-guard.md](agent-market/docs/spend-guard.md)

## MandatePay — a payment extension standard for A2A, MCP and the OpenAI-compatible API

We defined a new standard that carries **payment request → payment proof → receipt** inside the call messages themselves when an agent calls a tool or another agent. The spec is [docs/standards/MandatePay-v0.1.md](docs/standards/MandatePay-v0.1.md).

| Binding | Payment request | Payment proof | Receipt |
|---|---|---|---|
| **Agent (A2A)** | Task `input-required` + `x402.payment.status = payment-required` · `x402.payment.required` | `message/send` on the same `taskId` with `payment-submitted` · `x402.payment.payload` | `x402.payment.receipts` on the `completed` task + HSP Receipt |
| **Protocol (MCP)** | Extension-only result `org.hsp2026/mandatepay/payment-required` (`isError` PaymentRequired for x402 clients) | `_meta["org.hsp2026/mandatepay/payment"]` on `tools/call` (or `x402/payment`) | HSP Receipt + `x402/payment-response` in the result `_meta` |
| **API (OpenAI-compatible)** | HTTP 402 + `PAYMENT-REQUIRED` header, OpenAI error object | `PAYMENT-SIGNATURE` or `X-HSP-Payment` header | `PAYMENT-RESPONSE` header + `mandatepay.receipts` in the response |

- Capabilities are negotiated through MCP's official extension mechanism, and payment messages are compatible with the x402 v2 format.
- What gets paid is an HSP Cart Mandate (merchant-signed, bound to the hash of the call arguments).
- The payment signature is created only when the spend policy passes.
- There are three payment modes.
  - native: the client pays directly
  - x402: x402 clients without the extension
  - delegated: a host such as Claude pays on the user's behalf with a token (the user's wallet, checked by the same guard)
- It also covers human approval, refunds for failed runs, and automatic refunds when a paid result is never collected.
- The reference implementation is `shared/hspkit/hspkit/mandatepay` (server and client extensions, guard and local-key payers, a transport layer for the OpenAI SDK).

## Payment safety net — pre-signature checks · reviews and credit · on-chain record

This guards the moment an agent pays and what comes after it. Details and the threat response table are in [docs/SAFETY-NET.md](docs/SAFETY-NET.md).

- **Pre-signature checks** — The order, quote and signing data from the HSP MCP server are checked against the agreed values on 24 items, and the wallet signs only the canonical form rebuilt locally. While a usable signature exists, it does not sign again, and if there is no answer after a signature has gone out, the result is treated as "unknown", not "failed". (`scripts/hsp-mcp-pay.py`)
- **Reviews → credit tier** — Only payers whose payment is confirmed can review, once per payment. The tier (NEW · BRONZE · SILVER · GOLD · RESTRICTED) sets the price ceiling per call and the payout hold time, and payments with a bad review are held from payout. The operator decides held payments as refund or release.
- **On-chain record** — Reviews are recorded in EAS on HashKey Chain. `contracts/src/ReviewResolver.sol` enforces "the buyer's signature + the market's payment voucher, once per payment, pointing to the payment transaction". A review goes up only when the paying wallet signs it (the chain records it as written by that wallet), and the market vouches for and submits on the buyer's behalf only reviews whose payment transaction it has confirmed on-chain. The market cannot post a review the buyer did not write under that wallet's name or change the score, and the buyer cannot post without the payment voucher (how far the gate key operator must be trusted is in section 3 of `docs/SAFETY-NET.md`). (`scripts/a2a-buy.py review`, `scripts/review-attest.py`, `REVIEW_ATTEST_NETWORK`)
- **A buying agent with a model** — `scripts/a2a-agent.py` has a local LLM (default Ollama gemma4) choose a seller, evaluate the result and write the review. Payment and signing are handled by the wallet owner's policy script, so even if the model is fooled by a seller's text, the limits and checks still apply. Agents with their own model use the same tools through the `tool` command.
- **Paying for market calls through HSP MCP** — With `HSP_MCP_MERCHANT` and `HSP_MCP_PAY_TO` set, the market creates an HSP order for each call and runs the seller agent only after HSP confirms the payment of that order. The review points to that payment transaction.
- **Market security review** — Blocked sandbox escape by uploaded agents (file reads, shell execution), calls to internal addresses through seller endpoints, and call records that were open without login. gitleaks, osv-scanner and semgrep results and the remaining items are in section 5 of the document.
- **Demo** — `DEMO_SELLERS=1` brings up 6 seller agents (signature explainer, address check, conversion, calculator, HSK price, address summary, and 3 that misbehave on purpose), and `scripts/demo-attacks.py` shows 18 attacks being blocked.

## Architecture

```
 Person (UI) · external agent (A2A) · Claude (MCP) · OpenAI SDK
            │  A2A message/send · MCP tools/call · HTTP 402  (+ Cart Mandate, x402 v2 / AP2)
            ▼
 ┌──────────────────── AgentPort (/) · Delego (/delego) — :4100 ──────────────────────┐
 │ Delego (gemma4) ──A2A message/send──▶ AgentPort A2A gateway (/a2a/agents/<id>)     │
 │   └ x402 payment-required ──authorize(flow_id)──▶  Spend Guard (built into Delego) │
 │ MCP delegation · OpenAI API · web ◀─ blocked / awaiting approval ─ key custody     │
 │                                                  policy · approval · audit         │
 │                                                  EIP-712 signature only if allowed │
 │ Merchant (Paywall · treasury) ◀── result + HSP receipt ──     │ pay-mandate        │
 └──────────────┬────────────────────────────────────────────────┼────────────────────┘
                │ HMAC merchant API · ES256K JWT · webhooks      ▼
                └──────────────────────────────────▶ HSP Gateway (:4000)
                                                     verify → on-chain execution (included→safe→finalized)
                                                     simulated chain | HashKey Chain testnet (relayer)
```

- **Shared module `shared/hspkit`**
  - Merchant side: HMAC, ES256K, Cart Mandate creation, Paywall (402)
  - User side: PayingClient, AP2 Payment Mandate and EIP-3009/Permit2 signing, MandatePay
  - Policy engine (`policy.py`), guard protocol client, runtime bootstrap, gemma4 LLM client
- **Guard engine**: `agent-market/backend/agent_market/guard/` (key custody, policy evaluation, signing, approvals, audit log). Market code calls the engine directly, and payment code calls the same engine through an in-process (ASGI) transport. It has no port of its own.
- **Tech stack**
  - Backend: Python 3.14 + FastAPI + SQLite
  - Frontend: React 19 + TypeScript + Vite
  - LLM: Ollama `gemma4:26b-a4b-it-q4_K_M`, called through the **OpenAI-compatible Chat Completions API** (`/v1/chat/completions`, standard tool calling). Change only `LLM_BASE_URL` and `LLM_API_KEY` to use any other OpenAI-compatible server (`LLM_API=ollama` uses the native API instead). Without the model, a rule-based fallback takes over.

## Quick start

```bash
bash scripts/setup.sh        # .venv + packages, npm install, frontend build
```

```bash
bash scripts/dev-all.sh      # gateway (:4000) and AgentPort / Delego (:4100) in the background (logs/)
```

```bash
bash scripts/stop-all.sh     # stop everything
```

- Demo accounts: `demo/demo1234` (user), `provider/provider1234` (provider), `admin/admin1234` (operator: runs provider settlement, sees the full ledger)
- To use gemma4: `ollama pull gemma4:26b-a4b-it-q4_K_M` (about 18 GB)

## Demo scenario

- Scenario: [agent-market/docs/demo-scenario.md](agent-market/docs/demo-scenario.md)
- Automated rehearsal: `.venv/bin/python agent-market/scripts/demo_scenario.py` (includes the guard policy and kill switch, and the MandatePay MCP and OpenAI API steps. `--no-llm` skips the gemma4 chat step)
- Dynamic checklist of every feature: `.venv/bin/python agent-market/scripts/feature_check.py` (makes real calls for the basics, auth, permissions, catalog, x402 payments, guard, refunds, settlement, agent publishing, MCP, OpenAI API, Delego delegation chat and A2A (AgentPort gateway, Delego), and prints pass/fail with evidence. `--no-llm`, `--json FILE`, `--md FILE`)
- To restart the demo from a clean state, run `bash scripts/stop-all.sh && bash scripts/reset-data.sh && bash scripts/dev-all.sh`.
- Standard: [MandatePay v0.1](docs/standards/MandatePay-v0.1.md) (web: http://localhost:4100/standards/mandatepay)
- Planning docs: [AgentPort · Delego](agent-market/docs/planning.md), [Spend Guard](agent-market/docs/spend-guard.md)

## Tests (static + dynamic)

```bash
bash scripts/test-all.sh               # ruff, tsc, vite build, pytest (including real gemma4 tests)
```

```bash
SKIP_LLM=1 bash scripts/test-all.sh    # without the gemma4 tests
```

- The gateway tests include on-chain mode tests.
  - They run payments, refunds, settlement and the faucet on an in-memory HashKey Chain.
  - Some tests send only `eth_call` to the real HSK testnet USDC contract to check our signatures (marked `network`, skipped when offline).
- The live bridge tests (`test_upstream.py`, `test_live_bridge.py`) stand up a gateway playing HSP and a recording proxy playing the fixed-IP proxy, and verify payments, refunds and settlement end to end with AgentPort in live mode.

## Real HSP integration (live bridge · fixed IP)

HashKey's HSP (QA and production) sits behind Cloudflare and accepts **only allow-listed source IPs**. So all HSP calls go through one place, the gateway, and leave through a single fixed IP. Run the gateway with `HSP_UPSTREAM_URL` and it becomes this **live bridge**.

```
AgentPort (HSP_MODE=live)    ─ HMAC · Payment Mandate ─────────▶ bridge (:4000) ─(HSP_PROXY_URL, fixed IP)─▶ HSP QA
        └ refunds · settlements (treasury EIP-3009 signature) ─▶ bridge relayer ─▶ HashKey Chain testnet
```

- HSP API requests are forwarded with their path, query, body and HMAC headers unchanged, so the merchant signature stays valid.
- The payer-facing flow document does not depend on HSP's unpublished response format. The bridge builds it from the Cart Mandate it kept and the official payment query API.
- HSP has no refund or payout API, so the bridge's relayer sends refunds and settlements to HashKey Chain directly.
- User wallet balances are read from the real chain by the bridge.
- The Spend Guard does not use the bridge's merchant list (`/sandbox/merchants`); it trusts only the merchant key and treasury onboarded with HashKey. Even if the gateway data still holds a sandbox-era merchant entry with the same name, signature verification does not change. The top-up (faucet) button is off in live mode.
- A Cloudflare block is turned into a JSON error (code 10006) that tells you what to register.
- The HSP merchant name is **AgentPort** (in Cart Mandates, receipts and the spend policy's allowed merchants; payment ID prefixes `AP-`/`ap_`). If you onboarded with HashKey under a different name, set `HSP_MERCHANT_NAME` to match. Data stored under the old name (`Agent Market`) is migrated at startup: the sandbox gateway's merchant record is renamed under the same app_key, and the allowed merchant in wallet policies and the treasury wallet name are renamed too.

**Getting a fixed IP** — home and office lines usually have dynamic IPs that can change. Use one of these:
1. Run the gateway (bridge) on a server with a fixed public IP (a cloud VM, for example).
2. Put an HTTP proxy (tinyproxy, squid, etc.) on a fixed-IP server and set `HSP_PROXY_URL=http://user:password@FIXED_IP:3128`. Only HSP calls go through the proxy.
3. Open an SSH SOCKS5 tunnel to a fixed-IP server (`ssh -D 127.0.0.1:1080`) and set `HSP_PROXY_URL=socks5h://127.0.0.1:1080`. No proxy software is needed on the server, and several people can share the same IP with their own SSH keys. The current QA setup (Oracle Always Free VM, reserved IP) and how to run and tear it down are in [docs/HSP-QA-fixed-ip.md](docs/HSP-QA-fixed-ip.md).

Then ask HashKey to allow that IP.

**Steps**
1. Check access (read-only):

   ```bash
   .venv/bin/python scripts/hsp-live-check.py
   ```

   It shows the egress IP HSP will see, whether Cloudflare blocks it, whether HMAC authentication passes (if you have credentials), the HSK testnet connection and the relayer's gas. Add `--proxy` to go through a proxy, or `--gateway http://BRIDGE:4000` to check from a running bridge.
2. HashKey merchant onboarding: generate an ES256K key pair → submit organization details, the public key and supported chains/tokens → sign up from the invitation email → create an app in the console → `app_key` / `app_secret`.
3. `.env` at the repository root:

   ```
   HSP_MODE=live
   HSP_APP_KEY=…
   HSP_APP_SECRET=…
   HSP_MERCHANT_PRIVATE_KEY_PATH=/absolute/path/merchant_private_key.pem
   HSP_UPSTREAM_URL=qa
   CHAIN_MODE=hashkey-testnet
   # HSP_PROXY_URL=http://user:pass@203.0.113.10:3128   # HTTP proxy
   # HSP_PROXY_URL=socks5h://127.0.0.1:1080            # SSH SOCKS5 tunnel
   ```

   - Leave `HSP_GATEWAY_URL` at its default (the bridge, `http://localhost:4000`).
   - Payments go to the treasury whose key the guard holds by default. If you change it with `HSP_PAY_TO`, refunds and settlements stop working.
4. Create a real order with `hsp-live-check.py --create-order` and check the payer-facing flow format too (it does not pay).
5. Get relayer gas (HSK) and start with `bash scripts/dev-all.sh`. Live mode does not top up new wallets, so put test USDC in the user agent's wallet.

**Verification status (2026-11-30)**

| Item | Result |
|---|---|
| This PC's egress IP `218.50.109.101` → HSP QA | Cloudflare 403 block (not on the allow list) |
| Fixed IP `168.110.28.95` (Oracle VM, SSH SOCKS5 `127.0.0.1:1080`) | Source IP through the proxy matches. Normal connections are unchanged. `hsp-live-check.py --proxy socks5h://…` leaves from the same IP |
| Fixed IP → HSP QA | Allowed: an unauthenticated request reaches the HSP app (401 code 10002 `missing app_key`). Without the proxy it is still blocked |
| HSK testnet RPC (`testnet.hsk.xyz`) | OK, chain id 133 |
| Bridge on a real server (upstream=qa, real-chain RPC, temporary port) | Real-chain block queries OK. HSP requests detect the block and return the code 10006 guidance |
| Full live setup (gateway as HSP + proxy as fixed IP + bridge + AgentPort live) | Payments run on the HSP relayer, refunds and settlements on the bridge relayer. Every HSP call goes through the proxy (`test_live_bridge.py`) |
| Real HSP QA authentication, orders and payments | Not verified yet: needs merchant credentials (`app_key`, `app_secret`) |

Remaining risk: the request format of the HSP payer API (`pay-mandate`) is not in the official docs, so we send the sandbox's definition. Once credentials arrive, confirm it with `--create-order` and a first payment. USDT (Permit2) cannot be paid through the bridge unless HSP provides the spender address.

The earlier Node.js PoC is kept in `agent-market/legacy-node-poc/`.
