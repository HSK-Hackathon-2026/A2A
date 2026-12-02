# HSP Gateway Sandbox

A gateway that reproduces the HashKey Merchant API v2.3.0 (HSP) locally. You can demo and test the whole payment flow without live credentials (app_key, IP allow list). Give it `HSP_UPSTREAM_URL` and it becomes a **live bridge** in front of the real HashKey HSP: it forwards the HSP API to HashKey through a single fixed IP, and sends refunds and settlements to HashKey Chain with its own relayer ([below](#live-bridge--real-hsp-integration-hsp_upstream_url)).

The chain has two modes.

| `CHAIN_MODE` | Balances and transfers | Use |
|---|---|---|
| `simulated` (default) | SQLite simulated chain (1 s blocks, fake tx hashes, faucet mints) | Offline demos, automated tests |
| `hashkey-testnet` | Payments, refunds and settlements run on **the real USDC contract on HashKey Chain testnet (chain id 133)** | Real-transaction verification |

## What matches the spec

- **Merchant API**
  - `POST /api/v1/merchant/orders`, `POST /api/v1/merchant/orders/reusable`
  - `GET /api/v1/merchant/payments`: takes exactly one of `cart_mandate_id`, `payment_request_id` or `flow_id` as the query.
  - `GET /api/v1/merchant/payments/reusable`
- **HMAC authentication**
  - Headers: `X-App-Key`, `X-Signature`, `X-Timestamp`, `X-Nonce`
  - Signed message: `METHOD\nPATH\nQUERY\nbodyHash\nts\nnonce`
  - Clock skew of ±300 s allowed; nonces cannot be reused
- **Cart Mandate validation**
  - x402 v2 `method_data`: checks network, token, contract and chain_id. `pay_to` must be an address registered to the merchant.
  - Amounts: the display items must add up to the total, and `modifiers` (additional_display_items and total, matched by method_data_indexes) are checked too.
  - `cart_expiry` must be RFC 3339.
  - Merchant signature: verifies the signature, aud, cart_hash and required claims of the ES256K `merchant_authorization` JWT.
- **Error codes**: 10001 / 10002 / 10003 / 10004 / 40001 / 40002 / 50001 / 50002 (HTTP statuses match the spec too)
- **Payment records**: `PaymentItemResponse` fields (amount, USD, gas, chain, status, tx, etc.)
- **State machine**: payment-required → submitted → verified → processing → included → safe → finalized, or failed
- **Webhooks**
  - Header `X-Signature: t=<ts>,v1=hex(HMAC(app_secret, "{t}.{raw}"))`
  - Sent on: included, safe, finalized, failed
  - Failed deliveries are retried up to 6 times with exponential backoff

## Payer API with no published payload — this sandbox's definition

The official docs list only the paths of the payer-side API (`/api/v1/payment/pay-mandate`, `flow/:id`), not the payloads. This sandbox defines them as follows, in line with the AP2 and x402 standards.

| Path | Description |
|---|---|
| `GET /api/v1/payment/flow/{flow_id}` | Cart Mandate, payment options (amount per option), facilitator address, payment history |
| `GET /api/v1/payment/flow/{flow_id}/typed-data?payer=&method_index=` | EIP-712 typed data for a browser wallet (MetaMask) to sign |
| `POST /api/v1/payment/pay-mandate` | Body `{flow_id, payment_mandate: {payment_mandate_contents, user_authorization}}` |

Signature scheme per token:

- USDC: EIP-3009 `TransferWithAuthorization`
- USDT: Permit2 `PermitWitnessTransferFrom` (witness = recipient + mandateHash)

On `pay-mandate`, the gateway verifies these in order:

1. mandate_core recomputation: recomputes cart_hash, amount, recipient, payer, request_id and flow, and checks they match.
2. The EIP-712 signer is the payer.
3. validBefore has not passed.
4. The nonce has not been used.
5. The balance is sufficient.

If everything passes, it transfers on the simulated chain. With `CHAIN_MODE=hashkey-testnet` it executes on the real chain as described below.

## HashKey Chain testnet mode (`CHAIN_MODE=hashkey-testnet`)

The EIP-712 signature on the payer's Payment Mandate is itself an **EIP-3009 `TransferWithAuthorization`** that the USDC contract accepts.
- Domain: `USD Coin` v2, chain id 133, contract `0x8FE3cB719Ee4410E236Cd6b72ab1fCDC06eF53c6`
- It equals the real contract's `DOMAIN_SEPARATOR()`.

The gateway executes a payment like this:

1. Only payments that pass the checks above (mandate_core, signature, expiry, nonce, balance) go ahead.
   - The balance comes from the contract's `balanceOf`.
2. It rebuilds the authorization from the verified mandate_core and encodes `transferWithAuthorization(from,to,value,validAfter,validBefore,nonce,v,r,s)` calldata.
3. It dry-runs it with `eth_call` first. If there is a revert reason, it does not broadcast and ends with `payment-failed`.
4. The gateway's facilitator (= relayer) key signs an EIP-1559 transaction and broadcasts it. The relayer pays the gas (HSK).
   - The payer's wallet only needs USDC.
5. It follows the receipt and advances the status.
   - A receipt means `payment-included`.
   - Once the node's `safe` and `finalized` blocks pass that block: `payment-safe` and `payment-finalized`.
   - A receipt with status 0 means `payment-failed`.
6. `tx_signature` in webhooks and queries is the real tx hash. Explorer links (`tx_explorer_url`, `explorer_url`) come with it.

Treasury refunds and provider settlements (`POST /sandbox/chain/transfer`) also run on the real chain the same way.
- Signature: the treasury wallet's EIP-3009 signature
- Gas: paid by the relayer

| Item | Simulated | `hashkey-testnet` |
|---|---|---|
| Payment (pay-mandate) | Included in a fake block | USDC `transferWithAuthorization` really executed |
| Refunds and settlements (`/sandbox/chain/transfer`) | Included in a fake block | Really executed |
| Balance (`/sandbox/balances/{addr}`) | SQLite | Contract `balanceOf` |
| Faucet (`/sandbox/faucet`) | Mint | `transfer` from the relayer's USDC, capped at `CHAIN_FAUCET_AMOUNT` (default 1) per call. If funds run short it returns `skipped` with the reason and does not fail the caller |
| USDT (Permit2) | Supported | Payments are refused (400, telling you to use the USDC option), because Permit2 needs a prior approval transaction |
| `X-Sandbox-Simulate: fail` | Simulated failure | Recorded as failed without broadcasting |
| DB file | `data/gateway.db` | `data/gateway-hashkey-testnet.db` (kept apart so real transactions do not mix in) |

Environment variables:

| Variable | Default | Description |
|---|---|---|
| `CHAIN_MODE` | `simulated` | `hashkey-testnet` for the real chain |
| `HSK_RPC_URL` | `https://testnet.hsk.xyz` | JSON-RPC |
| `HSK_EXPLORER_URL` | `https://testnet-explorer.hskchain.net` | tx and address links |
| `HSK_RELAYER_KEY_FILE` | `hsp-gateway-sandbox/.secrets/hsk-relayer.json` | Relayer key file (mode 0600, created on first run). It lives outside `data/`, so `reset-data.sh` does not delete it |
| `HSK_RELAYER_KEY` | – | Key to use instead of the key file (for a testnet key that already has funds) |
| `CHAIN_FAUCET_AMOUNT` | `1` | Cap per on-chain faucet call (in token units). `0` turns it off |
| `CHAIN_CONFIRMATIONS` | `tags` | `tags`: the node's safe/finalized blocks; `depth`: `SANDBOX_SAFE_DEPTH`/`SANDBOX_FINAL_DEPTH` confirmations |
| `CHAIN_POLL_INTERVAL` | `1.5` | Receipt polling interval (seconds) |

Setup:

1. Run the check script. It shows the relayer address and uses `eth_call` to confirm our signatures pass on the real USDC contract. It is read-only and spends no funds.

   ```bash
   .venv/bin/python scripts/hsk-chain-check.py
   ```

2. Get testnet HSK (gas) for the relayer address: https://faucet.hsk.xyz
   - One transfer costs about 0.0001 HSK (at 1 gwei).
3. There is no public faucet for the test USDC used for payments. Get it from HSP/HashKey and send it to one of:
   - a user wallet
   - the relayer: it hands `CHAIN_FAUCET_AMOUNT` to each new wallet.
   - The contract restricts minting (`FiatToken: caller is not a minter`).
4. Start with `CHAIN_MODE=hashkey-testnet`, either in the `.env` at the repository root or as an environment variable.

   ```bash
   CHAIN_MODE=hashkey-testnet bash scripts/dev-all.sh
   ```

5. Check the following at the top of the explorer (`/`) and in `chain` of `GET /sandbox/info`:
   - the mode
   - the relayer address and balance
   - the safe and finalized blocks

Notes:

- Testnet only. Mainnet (chain id 177) is deliberately not supported.
- In production HSP, HashKey's gateway plays this relayer (facilitator) role. The payer's signature format does not change.
- The keys of AgentPort · Delego's custodial wallets (users, treasury) are in `agent-market/data`. Once you run `reset-data.sh`, any test USDC left in those wallets cannot be recovered. Keep only small amounts in them.

## Live bridge — real HSP integration (`HSP_UPSTREAM_URL`)

HashKey's HSP (QA, staging, production) sits behind Cloudflare and accepts **only allow-listed source IPs**. Requests from other IPs are stopped by a Cloudflare 403 block page before they reach the HSP app. So all of the market's HSP calls go through this gateway and leave through **a single fixed IP**.

```
AgentPort (HSP_MODE=live)    ─ HMAC · Payment Mandate ─▶ bridge ─(HSP_PROXY_URL)─▶ HSP  /api/v1/merchant/*
                                                                                        /api/v1/payment/*
guard refunds · settlements (EIP-3009 signature) ──────▶ bridge /sandbox/chain/transfer ─▶ HashKey Chain (relayer)
```

The bridge works like this (`hsp_gateway/upstream.py`):

- **Pass-through**: requests to `/api/v1/merchant/*` and `/api/v1/payment/*` go to HSP with their path, raw query, body and HMAC headers (`X-App-Key`, `X-Signature`, `X-Timestamp`, `X-Nonce`) unchanged, so the merchant's HMAC signature stays valid. The sandbox-only header (`X-Sandbox-Simulate`) is not forwarded.
- **Payer-facing flow document**: the response format of HSP's `flow/:id` is not in the official docs, so the bridge does not rely on it.
  - Cart Mandate: taken from the HSP response if present, otherwise from the order request the bridge forwarded and kept.
  - Payment options: computed directly from the Cart Mandate.
  - Payment history: read from the official payment query API (`GET /api/v1/merchant/payments?flow_id=`), signed with `HSP_APP_KEY`/`HSP_APP_SECRET`.
  - The result has the same format as the sandbox, so the guard code works unchanged.
- **Refunds and settlements**: HSP has no refund or payout API. This gateway's relayer sends the treasury's EIP-3009-signed transfers to HashKey Chain directly, which is why the bridge runs with `CHAIN_MODE=hashkey-testnet`.
- **Block guidance**: a Cloudflare block page (HTML) is turned into a JSON error (`code 10006`, HTTP 403). The message tells you to register the egress IP or set `HSP_PROXY_URL`.
- `GET /sandbox/upstream/check`: checks the following from the bridge server's egress:
  - the egress IP HSP will see
  - the result of an unauthenticated request (Cloudflare block / HSP app layer reached)
  - whether HMAC authentication passes, if credentials are set

| Variable | Default | Description |
|---|---|---|
| `HSP_UPSTREAM_URL` | – | `qa` (https://merchant-qa.hashkeymerchant.com, testnet tokens), `stg`, `prod` or a URL. Setting it turns on bridge mode |
| `HSP_PROXY_URL` | – | Proxy that exits through the fixed IP: an HTTP proxy (`http://user:password@IP:port`) or an SSH SOCKS5 tunnel (`socks5h://127.0.0.1:1080`). Only HSP calls use it. Passwords are masked as `***` on screen and in logs. Without it, the standard `HTTPS_PROXY` applies, or requests go out directly |
| `HSP_APP_KEY`, `HSP_APP_SECRET` | – | Merchant credentials for the payment history query (the same values as AgentPort, in the same `.env`) |
| `HSP_UPSTREAM_TIMEOUT` | `20` | HSP request timeout (seconds) |

There are three ways to get a fixed IP:
1. Run this gateway on a server with a fixed public IP (a cloud VM, for example). AgentPort, wherever it runs, points `HSP_GATEWAY_URL` at that bridge.
2. Put an HTTP proxy (tinyproxy, squid, etc.) on a fixed-IP server and connect this gateway to it with `HSP_PROXY_URL`.
3. Open an SSH SOCKS5 tunnel to a fixed-IP server (`ssh -D 127.0.0.1:1080`) and set `HSP_PROXY_URL=socks5h://127.0.0.1:1080`. The current QA setup and procedure are in [docs/HSP-QA-fixed-ip.md](../docs/HSP-QA-fixed-ip.md).

Either way, ask HashKey to allow that IP. Check access with `.venv/bin/python scripts/hsp-live-check.py`.

Limitations:
- The request format of the HSP payer API (`POST /api/v1/payment/pay-mandate`) is not in the official docs, so the bridge sends this sandbox's definition as is. Confirm it with `hsp-live-check.py --create-order` and a first payment once the IP is allowed and credentials are issued.
- USDT (Permit2) needs HSP's spender (facilitator) address. If the HSP flow document does not provide it, USDT cannot be paid through the bridge. USDC (EIP-3009) does not need it.
- Webhooks arrive only at a public HTTPS address registered in the HashKey console. Without one, AgentPort polls the payment query API to keep statuses in sync.

## Sandbox only

| Path | Use |
|---|---|
| `POST /sandbox/merchants` | Merchant onboarding (ES256K public key → app_key / app_secret) |
| `POST /sandbox/faucet` | Mint test USDC/USDT (on-chain mode: transfers up to the cap from the relayer's funds) |
| `GET /sandbox/balances/{address}` | Balance (on-chain mode: `balanceOf`) |
| `POST /sandbox/chain/transfer` | EIP-3009-signed transfer; the relayer for refunds and settlements (on-chain mode: a real `transferWithAuthorization`) |
| `GET /sandbox/info` | Gateway info. `chain` has the mode, RPC, relayer address and balance; in bridge mode `upstream` has the HSP address, proxy (masked), forwarded-request count and last result |
| `GET /sandbox/upstream/check` | Bridge mode only. Checks the egress IP and HSP access (blocked, reached, authenticated) |
| `GET /sandbox/flows`, `/sandbox/payments`, `/sandbox/chain/txs`, `/sandbox/chain/blocks`, `/sandbox/webhooks`, `/sandbox/stats` | Queries for the explorer |
| `POST /sandbox/dev-wallet/pay` | Test-wallet payment from the checkout page |
| Header `X-Sandbox-Simulate: fail` | Simulates an on-chain failure (revert) |

- Checkout page: `/flow/{flow_id}` (MetaMask EIP-712 signature or the test wallet)
- Explorer: `/`
- Blocks: one per second. 3 confirmations make a payment safe, 6 make it finalized. Adjust with `SANDBOX_BLOCK_TIME`, `SANDBOX_SAFE_DEPTH` and `SANDBOX_FINAL_DEPTH`.

## Run · test

```bash
bash scripts/run-gateway.sh
```

```bash
.venv/bin/python -m pytest -q hsp-gateway-sandbox/backend/tests
```

- `test_onchain.py` verifies on-chain mode on an in-memory HashKey Chain (`hsp_gateway.testing.FakeHskChain`).
  - The fake chain decodes calldata like FiatToken does and verifies the EIP-712 signature itself.
- The two tests marked `network` send only `eth_call` to the USDC contract on the real HashKey Chain testnet.
  - They check that our signature gets as far as the balance check, and that a tampered signature is rejected with `invalid signature`.
  - They are skipped when offline.
- `test_upstream.py` verifies the live bridge.
  - One on-chain-mode gateway plays HashKey HSP, and `RecordingProxy` plays the fixed-IP proxy. Both relayers share the same in-memory chain.
  - It checks: HMAC requests forwarded through the proxy, the payer's Payment Mandate executed, a flow document built from the official query API alone, refunds run by the bridge relayer, Cloudflare block guidance, and proxy password masking.
  - The single `network` test sends one unauthenticated query to the real HSP QA and checks that the response (currently a Cloudflare block from this IP) is classified correctly.
