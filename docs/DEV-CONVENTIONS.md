# Development conventions (HSP2026 Projects)

This repository holds the AI-agent payment services built on HSP (HashKey Settlement Platform) — AgentPort, the agent gateway, and Delego, the A2A AI agent — plus an HSP Gateway sandbox. The Spend Guard is built into Delego.

| Folder | Role | Backend port | Vite dev server |
|---|---|---|---|
| `hsp-gateway-sandbox/` | HSP Gateway sandbox. Merchant API compatible with HashKey Merchant API v2.3.0, payer pay-mandate API, checkout, webhooks. The chain is simulated (default) or real transactions on HashKey Chain testnet (`CHAIN_MODE=hashkey-testnet`, `hsp_gateway/onchain.py`). With `HSP_UPSTREAM_URL` it is a live bridge in front of the real HashKey HSP (`hsp_gateway/upstream.py`, fixed-IP proxy `HSP_PROXY_URL`) | 4000 | – |
| `agent-market/` | AgentPort · Delego: pay-per-call agent market, MandatePay MCP server (`/mcp`) and OpenAI-compatible API (`/v1`), the gemma4 conversational agent, and the **built-in Spend Guard** (`backend/agent_market/guard/`: wallet key custody, policy evaluation, blocking at signing, approvals, refund and settlement signatures, decision log) | 4100 | 5100 |
| `shared/hspkit/` | Shared Python package | – | – |

## Shared Python package `hspkit`

| Module | What it does |
|---|---|
| `runtime.HspRuntime` | Sets up a service in one go. With the injected guard client (`guard=`; AgentPort passes the built-in guard's `EmbeddedGuard.client()`), it creates a treasury wallet per merchant, registers the HSP merchant (sandbox), and mounts the Paywall and the webhook router (`/webhooks/hsp/{key}`). It also provides `agent_wallet()`, `paying_client()` and `refund()`. |
| `x402.Paywall` | Provider-side 402 handling. `create()` creates the HSP order (Cart Mandate), `requirement()` builds the 402 body, `verify(payment_id)` confirms the payment, and `receipt()` issues the receipt. `create(methods=[...])` picks the payment methods. |
| `x402.PayingClient` | Consumer-side 402 handling. On a 402 it asks the guard to `authorize`, then retries with the `X-HSP-Payment` header. It emits `mandate → guard → sign → hsp → result` events along the way. `request(..., simulate="fail")` reproduces an on-chain failure in the sandbox (the guard passes it on as `X-Sandbox-Simulate`). |
| `guard_client.GuardClient` | Guard protocol client. Raises `PaymentBlocked` (403) on a policy violation and `ApprovalPending` (202) when approval is needed. `transport=` swaps the transport; AgentPort calls the built-in guard over an in-process ASGI transport. |
| Refund credit | Once a guard-verified refund (`purpose=refund`) completes, the original paying wallet's daily spend and budget scope are credited back by the refunded amount. |
| `policy` | `SpendPolicy` and the pure evaluation engine. Violation codes: PER_TX_LIMIT, DAILY_LIMIT, SCOPE_BUDGET, RECIPIENT_NOT_ALLOWED, CART_EXPIRED, CART_EXPIRING, CART_TTL_TOO_LONG, MERCHANT_SIGNATURE, VELOCITY, DUPLICATE_CART, WALLET_FROZEN, APPROVAL_THRESHOLD, etc. |
| `llm.LlmClient` | By default calls Ollama `gemma4:26b-a4b-it-q4_K_M` through the **OpenAI-compatible Chat Completions API** (`{LLM_BASE_URL}/v1/chat/completions`, standard `tools`/`tool_calls`). With Ollama it turns thinking off with `reasoning_effort: "none"` and refreshes keep-alive through the native API. `LLM_API=ollama` uses the native `/api/chat`. `to_openai_messages()` converts conversation history in the old format (tool calls without ids). Passing the tool call id to `tool_message(name, payload, call_id)` is recommended. `LLM_DISABLED=1` takes the deterministic fallback path that uses no LLM. |
| `mandatepay` | Reference implementation of the MandatePay standard ([standards/MandatePay-v0.1.md](standards/MandatePay-v0.1.md)). `spec` (objects and constants), `server.MandatePayServer` (MCP server extension), `client.MandatePayClient`, `GuardPayer` and `LocalKeyPayer` (MCP client extension and payers), `openai_binding` (OpenAI errors, chunks, `MandatePayTransport`), `settle` (relays signed mandates). |
| `db.Database` | SQLite helper (WAL, dict rows) |
| `web.mount_spa` | Serves the built React SPA. Call it last, after every API route is registered. |
| `testing.UvicornThread` | In-process server runner for tests |

## Payment flow

The gateway's `CHAIN_MODE` decides where on-chain execution happens.
- `simulated`: the SQLite chain
- `hashkey-testnet`: the relayer broadcasts USDC `transferWithAuthorization` to HashKey Chain testnet.
- The payer's signature format (EIP-3009 EIP-712) is the same in both modes.
- To integrate with the real HSP, run AgentPort with `HSP_MODE=live` and the gateway as an `HSP_UPSTREAM_URL` bridge. The bridge forwards the HSP API to HashKey through the fixed IP, and the bridge relayer runs refunds and settlements. At startup AgentPort checks the `upstream` field of the gateway's `/healthz` to see whether it is a bridge, and turns on the guard's treasury transfers only if it is.

```
Provider API ─(HTTP 402 + Cart Mandate)→ user agent (PayingClient / MandatePay GuardPayer)
   → built-in Spend Guard: Cart Mandate lookup · merchant JWT check · policy evaluation
       ├ violation → 403, no signature (blocked at signing)
       ├ needs approval → 202, runs after a person approves
       └ allowed → signs the Payment Mandate (EIP-712) with the custodied key → HSP Gateway /api/v1/payment/pay-mandate
   → Gateway verification → on-chain execution (included → safe → finalized) → webhook to the merchant
   → user agent retries with the X-HSP-Payment header → result + receipt (tx hash)
```

The UI shows the payment steps as `Cart Mandate (402) → Spend policy check → Wallet signature (EIP-712) → HSP Gateway on chain → Result received`. The tx links to `http://localhost:4000/flow/{flow_id}`.

MCP and the OpenAI-compatible API carry the same flow in MandatePay standard messages.
- Payment request: MCP extension-only result (or x402 `isError`) / HTTP 402 + `PAYMENT-REQUIRED`
- Payment proof: `tools/call` `_meta` / `PAYMENT-SIGNATURE`
- Receipt: result `_meta` / `PAYMENT-RESPONSE`

To add paid MCP tools to a new service, use the `MandatePayServer(backend)` extension and implement only `PaidToolBackend` (`is_paid`, `call`).

## Coding rules

- **Python version and package layout**
  - Python 3.14. The development virtualenv is `.venv` at the repository root.
  - Each backend is a `<project>/backend/pyproject.toml` plus a package (`agent_market`, `hsp_gateway`).
  - Install: `.venv/bin/pip install -e <project>/backend --no-deps`
- **FastAPI pitfalls**
  - In files that use `from __future__ import annotations`, always define pydantic request models at **module top level**. Defined inside a function, FastAPI mistakes the body for query parameters.
  - Write the app factory as `create_app(data_dir=None, public_url=None, gateway_url=None)` so tests can inject values. Guard data goes in `DATA_DIR/guard/`.
  - `__main__.py` reads the `PORT`, `DATA_DIR` and `HOST` (default 127.0.0.1) environment variables.
- **Auth and permissions (AgentPort · Delego `auth.py`)**
  - Give every new API the dependency for its level.
    - Reads: `Depends(current)` (`read`)
    - Payments and state changes: `Depends(actor)` (`pay`)
    - Person-only work such as policy, approvals, freezing and tokens: `Depends(human)`
    - Operator work: `Depends(admin)`
  - `human` rejects API tokens. For cookie sessions it checks that the `X-CSRF-Token` header equals the `am_csrf` cookie. The frontend's `request()` in `api.ts` adds this header automatically.
  - MCP tools get the user with `principal(ctx, "read")` or `principal(ctx)` (`pay`). Without `pay`, no delegated payment is made.
- **Static checks and tests** (all from the repository root)
  - Lint: `.venv/bin/ruff check <path>` (root `ruff.toml`)
  - Tests: `.venv/bin/python -m pytest -q <project>/backend/tests`
  - Tests start their own Gateway on a free port (the guard is built into the app) so they don't interfere with each other. Use `UvicornThread` and `tmp_path`. When test code needs the guard protocol, use `app.state.guard.client("agent-market")`.
  - Mark tests that call the real gemma4 with `@pytest.mark.llm`; they skip when Ollama is not available.
  - Mark tests that call the real HashKey Chain testnet with `@pytest.mark.network`.
    - Use only read-only calls such as `eth_call`.
    - Skip when the RPC is unreachable.
  - Verify on-chain mode flows with `hsp_gateway.testing.FakeHskChain` (`httpx.MockTransport`), starting the gateway with `create_app(..., chain_mode="hashkey-testnet", rpc_transport=...)`.
    - `FakeHskChain` mines blocks only when the gateway asks for the head (`eth_blockNumber`). `/sandbox/chain/transfer` responds right after broadcasting, so wait until `/sandbox/chain/txs/{hash}` is `included` before checking balances (`_wait_tx`). Without the wait, tests fail now and then.
  - Verify the live bridge by starting a second gateway that plays HSP and using `create_app(..., upstream_url=hsp.url, upstream_proxy=RecordingProxy().url, upstream_credentials=(app_key, app_secret))`. `RecordingProxy` (`hsp_gateway.testing`) stands in for the fixed-IP proxy; check the requests that went through with `seen(path)`.
  - Send only unauthenticated read requests to the real HSP (QA) (marked `network`), and never put credentials in test code.
- **Frontend**
  - Stack: React 19, React Router 7, TypeScript 5.9, Vite 7. `marked` and `dompurify` are available.
  - Everything is installed at once through the root npm workspaces; do not add new dependencies.
  - Build: `npm run build -w <project>/frontend`. The backend serves `frontend/dist`.
- **UI text and branding**
  - UI text is in English. Korean appears only as language data: the translator phrasebook and the keyword aliases in `agent-market/backend/agent_market/agents/`.
  - No company branding.
  - Do not copy the names or logos of real organizations.
- **Run scripts**: `scripts/run-*.sh`; the preview config is `.claude/launch.json`
