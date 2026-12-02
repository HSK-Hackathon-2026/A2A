# Development conventions (HSP2026 Projects)

This repository holds the AI-agent payment services built on HSP (HashKey Settlement Platform) — AgentPort, the agent gateway, and Delego, the A2A AI agent. The Spend Guard is built into Delego. Payments go to HSP's Agentic Payment MCP server (QA) and settle on Sepolia; reviews are attested on HashKey Chain testnet. Product code talks only to these public testnets; in-process test doubles exist for tests and offline demos only.

| Folder | Role | Backend port | Vite dev server |
|---|---|---|---|
| `agent-market/` | AgentPort · Delego: pay-per-call agent market, MandatePay MCP server (`/mcp`) and OpenAI-compatible API (`/v1`), the gemma4 conversational agent, and the **built-in Spend Guard** (`backend/agent_market/guard/`: wallet key custody, policy evaluation, blocking at signing, approvals, refund and settlement signatures, decision log) | 4100 | 5100 |
| `shared/hspkit/` | Shared Python package | – | – |
| `contracts/` | `ReviewResolver` (Foundry) for on-chain review records | – | – |

## Shared Python package `hspkit`

| Module | What it does |
|---|---|
| `rail.RailConfig` | The payment rail: HSP MCP URL, proxy, team name, pay-to, token (testnets only), confirmation level, payment-chain node, gas key. `RailConfig.from_env()` reads the `HSP_MCP_*`, `HSP_PROXY_URL`, `PAYMENT_RPC_URL` and `CHAIN_GAS_KEY_FILE` variables; tests pass `client_factory=` and `chain_transport=` to use the fakes. |
| `hsp_mcp`, `hsp_mcp_checks`, `hsp_mcp_pay` | HSP MCP client; the pre-signature checks and `signable`; `pay_order` / `track_payment` (one order, with the checks in between). |
| `chain`, `auto_pay` | Async payment-chain client (reads, EIP-3009 relays for treasury transfers); owner policy, `ChainView` and `chain_reasons` for self-custody payers. |
| `runtime.HspRuntime` | Sets up a service in one go. With the injected guard client (`guard=`; AgentPort passes the built-in guard's `EmbeddedGuard.client()`), it creates the market's treasury wallet (`treasury:market`), finds the guard wallet that is pay-to (if any) and provides `agent_wallet()`, `paying_client()` and `refund()`. |
| `x402.PayingClient` | Consumer-side 402 handling. On a 402 it reads the HSP order, asks the guard to `authorize(flow_id, expected=…)`, then retries with the `X-HSP-Payment` header (polling while HSP has not confirmed). It emits `mandate → guard → sign → hsp → result` events along the way. |
| `hsp_mcp_fake`, `chain_fake` | In-process test doubles of the HSP MCP server (`FakeHspMcp`, can swap values) and of a chain node (`FakeChainNode`). For tests and offline demos only. |
| `guard_client.GuardClient` | Guard protocol client. Raises `PaymentBlocked` (403) on a policy violation and `ApprovalPending` (202) when approval is needed. `transport=` swaps the transport; AgentPort calls the built-in guard over an in-process ASGI transport. |
| Refund credit | Once a guard-verified refund (`purpose=refund`) completes, the original paying wallet's daily spend and budget scope are credited back by the refunded amount. |
| `policy` | `SpendPolicy` and the pure evaluation engine. Violation codes: PER_TX_LIMIT, DAILY_LIMIT, SCOPE_BUDGET, RECIPIENT_NOT_ALLOWED, CART_EXPIRED, CART_EXPIRING, CART_TTL_TOO_LONG, MERCHANT_SIGNATURE ("HSP order checks"), VELOCITY, DUPLICATE_CART, WALLET_FROZEN, APPROVAL_THRESHOLD, the seller rules SELLER_TIER, SELLER_SCORE, SELLER_NEW_CAP, SELLER_ONCHAIN, etc. |
| `llm.LlmClient` | By default calls Ollama `gemma4:26b-a4b-it-q4_K_M` through the **OpenAI-compatible Chat Completions API** (`{LLM_BASE_URL}/v1/chat/completions`, standard `tools`/`tool_calls`). With Ollama it turns thinking off with `reasoning_effort: "none"` and refreshes keep-alive through the native API. `LLM_API=ollama` uses the native `/api/chat`. `to_openai_messages()` converts conversation history in the old format (tool calls without ids). Passing the tool call id to `tool_message(name, payload, call_id)` is recommended. `LLM_DISABLED=1` takes the deterministic fallback path that uses no LLM. |
| `mandatepay` | Reference implementation of the MandatePay standard ([standards/MandatePay-v0.2.md](standards/MandatePay-v0.2.md)). `spec` (objects and constants), `server.MandatePayServer` (MCP server extension), `client.MandatePayClient`, `GuardPayer` and `LocalKeyPayer` (MCP client extension and payers), `openai_binding` (OpenAI errors, chunks, `MandatePayTransport`), `records` (self-custody payment records). |
| `db.Database` | SQLite helper (WAL, dict rows) |
| `web.mount_spa` | Serves the built React SPA. Call it last, after every API route is registered. |
| `testing.UvicornThread` | In-process server runner for tests |

## Payment flow

Every paid call is an HSP order on the one rail (`agent_market/mcp_rail.py`); there is no other payment path.

```
Provider API ─(HTTP 402 + HSP order: flow id, pay-to, amount, token, expiry)→ user agent (PayingClient / MandatePay GuardPayer)
   → built-in Spend Guard: get_chain_config · get_order · 24 pre-signature checks · policy evaluation (incl. seller rules)
       ├ violation → 403, no signature (blocked at signing)
       ├ needs approval → 202, runs after a person approves
       └ allowed → chain questions → signs the locally rebuilt EIP-3009 authorization with the custodied key
                 → finalize_payment · final check · submit_payment (HSP settles on Sepolia)
   → user agent retries with the X-HSP-Payment header → AgentPort query_payment, field-by-field check
   → result + receipt (tx hash, explorer link)
```

The UI shows the payment steps as `HSP order → Pre-signature checks and spend policy → Wallet signature (EIP-3009) → HSP settlement → Result received`. The tx links to the payment chain's explorer (`https://sepolia.etherscan.io/tx/<hash>`).

MCP and the OpenAI-compatible API carry the same flow in MandatePay standard messages.
- Payment request: MCP extension-only result (or x402 `isError`) / HTTP 402 + `PAYMENT-REQUIRED`
- Payment proof: `tools/call` `_meta` / `PAYMENT-SIGNATURE` / `X-HSP-Payment`
- Receipt: result `_meta` / `PAYMENT-RESPONSE`

To add paid MCP tools to a new service, use the `MandatePayServer(backend)` extension and implement only `PaidToolBackend` (`is_paid`, `call`).

## Coding rules

- **Python version and package layout**
  - Python 3.14. The development virtualenv is `.venv` at the repository root.
  - The backend is `agent-market/backend/pyproject.toml` plus the package `agent_market`; the shared package is `shared/hspkit`.
  - Install: `.venv/bin/pip install -e <project>/backend --no-deps`
- **FastAPI pitfalls**
  - In files that use `from __future__ import annotations`, always define pydantic request models at **module top level**. Defined inside a function, FastAPI mistakes the body for query parameters.
  - Write the app factory as `create_app(data_dir=None, public_url=None, rail=None)` so tests can inject values (`rail`: a `RailConfig`, default `RailConfig.from_env()`). Guard data goes in `DATA_DIR/guard/`.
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
  - Tests never call the real HSP server or a public chain. `agent-market/backend/tests/conftest.py` builds the app on `fake_rail()`: a `RailConfig` whose client is `hspkit.hsp_mcp_fake.FakeHspMcp` and whose chain transport is `hspkit.chain_fake.FakeChainNode`, wired so that a payment the fake HSP accepts moves USDC and spends the authorization nonce on the fake node. The module-scoped `stack` fixture yields `{"market", "app", "hsp", "chain", "rail"}`; a module that sets `PAY_TO = "external"` gets a non-custodial receiving address. Use `UvicornThread` and `tmp_path`. When test code needs the guard protocol, use `app.state.guard.client("agent-market")`.
  - Knobs: `stack["hsp"].forbidden = True` (HSP unreachable); `stack["chain"].pending`, `.revert_next`, `.down`, `.mine()`.
  - Mark tests that call the real gemma4 with `@pytest.mark.llm`; they skip when Ollama is not available.
  - Live checks against HSP QA and the public chains are scripts, not tests (`scripts/hsp-check.py`, `scripts/review-fork-check.py`). Never put keys or credentials in test code.
- **Frontend**
  - Stack: React 19, React Router 7, TypeScript 5.9, Vite 7. `marked` and `dompurify` are available.
  - Everything is installed at once through the root npm workspaces; do not add new dependencies.
  - Build: `npm run build -w <project>/frontend`. The backend serves `frontend/dist`.
- **UI text and branding**
  - UI text is in English. Korean appears only as language data: the translator phrasebook and the keyword aliases in `agent-market/backend/agent_market/agents/`.
  - No company branding.
  - Do not copy the names or logos of real organizations.
- **Run scripts**: `scripts/run-agent-market.sh` (one service on :4100), `scripts/dev-all.sh`, `scripts/test-all.sh`; the preview config is `.claude/launch.json`. Key files live in `.secrets/` (git-ignored).
