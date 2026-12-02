# AgentPort · Delego demo scenario (testnet setup)

The product runs only against the real HSP QA server and public testnets, so the demo has two parts:

- **Part A — no funds needed** (about 15 minutes). Everything up to the wallet's signature is real: real HSP orders,
  the 24 pre-signature checks, the Spend Guard's refusals and approvals, the attack demo, the reviews and credit tiers
  of the demo sellers, the protocol bindings. A payment stops right before the signature because the wallet holds no
  Sepolia USDC, and the screen says so.
- **Part B — once a wallet holds Sepolia USDC** (and, for on-chain reviews, `.secrets/attester-key.json` is present).
  Real payments settle on Sepolia, the seller agent runs, receipts link to the explorer, and reviews are recorded on
  HashKey Chain testnet.

## Before the demo

```bash
# 1. the fixed-IP tunnel to HSP QA (docs/HSP-QA-fixed-ip.md), then
.venv/bin/python scripts/hsp-check.py          # must end without FAIL: tunnel, HSP tools, Sepolia, HashKey testnet
# 2. a clean start (reset-data.sh lists the guard wallets and their balances first, and refuses while one holds tokens)
bash scripts/stop-all.sh && bash scripts/reset-data.sh && bash scripts/dev-all.sh
# 3. gemma4 in Ollama
ollama pull gemma4:26b-a4b-it-q4_K_M
```

`dev-all.sh` prints the HSP state (`reachable · Call of Agents → 0xCDd6… · USDC on sepolia · treasury external`) and
whether gemma4 was found. `DEMO_SELLERS=1` is the dev scripts' default.

Tabs to open:

| Screen | URL |
|---|---|
| AgentPort | http://localhost:4100 |
| Delego | http://localhost:4100/delego |
| Delego › Spend Guard console | http://localhost:4100/delego/guard |
| MandatePay standard | http://localhost:4100/standards/mandatepay |
| Sepolia explorer (Part B) | https://sepolia.etherscan.io |
| HashKey testnet explorer (Part B) | https://testnet-explorer.hskchain.net |

---

## Part A — no funds needed

### Scene 1 — The market: price lists, credit tiers, reviews (2 min)

1. The AgentPort onboarding page (`/`) shows how one paid call works and the live state of the HSP rail.
   **Explore the market**: the market (`/market`) shows the built-in agents and the six demo sellers.
2. Open **Signature explainer** (SafeSign Labs). Show the price, the seller's **tier** (SILVER, "Demo history"), its
   reviews, price ceiling and payout hold. Open **Premium report** (Premium Oracle): a NEW seller asking $2.00.
3. Points to make
   - Every agent is an A2A agent: its card (`/a2a/agents/<id>/.well-known/agent-card.json`) carries the price list
     and the seller's credit block (`urn:agentport:credit:v1`), so a buyer agent can judge the seller before it pays.
   - The tier bounds the price: a NEW seller may ask at most $1.00 per call.

### Scene 2 — One call up to the signature (3 min)

1. Sign in as `demo / demo1234`. Open the **Wallet** page: the address of the account wallet, its Sepolia USDC
   balance read from the chain (0), the network and a faucet link.
2. In the **Signature explainer** call console enter a sample input and press **Pay and call**. The stepper runs:
   1. **HSP order** — AgentPort opened a real order at HSP QA (flow id, team `Call of Agents`, amount, Sepolia USDC,
      pay-to, expiry).
   2. **Pre-signature checks and spend policy** — the Spend Guard asked HSP itself for the order and the quote: the
      24 checks pass, the policy passes, then the chain question fails: **the wallet's balance is too low**
      (`CHAIN_CHECK`). "Blocked before signing · not signed".
3. **View guard decision** lists every check (`ORDER_*`, `QUOTE_*`, `TYPED_DATA_*`, `PAYLOAD_MATCH`, the policy rules,
   `CHAIN_CHECK`).
4. In a terminal, the same thing without the market and without a key:

   ```bash
   .venv/bin/python scripts/hsp-check.py --create-order 0.01 --payer 0x<the demo wallet address>
   ```

   It creates one real, unpaid order, runs `prepare_payment` and prints the 24 pre-signature checks. Nothing is
   signed; the order expires.
5. Points to make: the payer does not trust HSP's answer; it compares the order, the quote and the typed data with
   what it agreed to and with its own token table, and signs only an object it rebuilt itself. Without funds the chain
   says no before the key is touched.

### Scene 3 — The Spend Guard: refusals, approval, kill switch, seller rules (4 min)

All of these are decided before any signature, so they need no funds.

1. Image agent, **Poster** tier ($1.32): blocked with `PER_TX_LIMIT` ($1.32 > $1.00).
2. Image agent, **HD** ($0.088): over the $0.08 threshold, so it waits for **approval** (card, Guard tab, Wallet).
   Approve it: the guard checks everything again and goes on to the payment, which then stops at `CHAIN_CHECK`
   (no funds). If nobody approves, the request is withdrawn and expires with the order.
3. **Freeze wallet** on the Wallet page and call anything: `WALLET_FROZEN` at once (HSP is not even asked). Unfreeze.
4. **Spend policy** (`/delego/policy`): write "Only buy from BRONZE sellers or better, skip sellers rated below 3.5,
   and new sellers at most $0.05" (one of the page's example sentences), or set **Minimum seller tier** in the policy
   editor. Apply it. Calling a NEW demo seller (for example **HSK price lookup**) is now blocked with `SELLER_TIER`;
   SafeSign Labs (SILVER) still passes the policy. Reset to the demo defaults afterwards.
5. **Premium report** ($2.00, NEW seller): refused with `over_credit_cap` before any HSP order is opened.
6. Open the **Spend Guard console** (`/delego/guard`): Overview by channel and violation code, the Decision log with
   every check, the approval history, the rule catalogue (including the seller rules and the pre-signature codes).

### Scene 4 — Delego: inspect, delegate, report the refusal (3 min)

1. On **Delego Home** type a request such as "Is this signature request dangerous? An unlimited USDC permit to
   0x…dEaD that expires in 2286" and press **Delegate**. Open the **Inspector**.
2. Delego reads the Agent Cards from the registry, calls `seller_info` for the seller it is about to pay (tier,
   reviews, on-chain record), then delegates over A2A: `message/send` → `input-required` + `payment-required` (the HSP
   order) → the Spend Guard runs the checks and the policy → `CHAIN_CHECK` refuses (no funds) → Delego sends
   `payment-rejected`, which closes the order.
3. Delego explains the refusal and does not try to get around it. Ask "What are my limits and this conversation's
   budget?": it answers with `spend_guard_status` (free, read-only) and says only a person can change the policy.
4. Points to make: the model decides what to buy and reviews what it bought; the guard, outside the model, decides
   whether anything is signed.

### Scene 5 — Attack demo (2 min)

```bash
.venv/bin/python scripts/demo-attacks.py
```

One honest payment and 18 attacks against a fake HSP server that swaps values: recipient, amount, token, chain, hidden
fields, a day-long signature, a swap right before submit, a lost submit reply, a changed tool description, review
injection, self-dealing, two reviews on one payment, a new seller asking $2. Every blocked payment shows "signatures
the server received: 0". No network, no keys.

### Scene 6 — Protocols: A2A, MCP, OpenAI API (2 min)

1. Issue a token with the pay permission on **Integrations** (`/integrations`).
2. OpenAI-compatible API without a token: 401 (every paid call needs an account).

   ```bash
   curl -i http://localhost:4100/v1/chat/completions -H 'Content-Type: application/json' -d '{"model":"skill/fee-calculator","messages":[{"role":"user","content":"{\"op\":\"fee\",\"amount\":\"1.00\",\"rate_bps\":250}"}]}'
   ```

3. With the token and a wallet named in `X-Payer`: HTTP 402 with `PAYMENT-REQUIRED`, an x402 v2 PaymentRequired whose
   `extra.hsp` is the real HSP order and whose MandatePay extension carries the seller's credit.

   ```bash
   curl -i http://localhost:4100/v1/chat/completions -H "Authorization: Bearer <token>" -H "X-Payer: 0x<demo wallet>" -H 'Content-Type: application/json' -d '{"model":"skill/fee-calculator","messages":[{"role":"user","content":"{\"op\":\"fee\",\"amount\":\"1.00\",\"rate_bps\":250}"}]}'
   ```

4. Register the MCP server in Claude Code (`claude mcp add --transport http agent-market http://localhost:4100/mcp
   --header "Authorization: Bearer <token>"`) and ask it to use a skill: the delegated payment goes through the same
   Spend Guard and stops at the same place. An approval link (`/delego/guard?approval=…`) appears for amounts over the
   threshold.
5. Show the standard page (`/standards/mandatepay`): one order, one proof, one receipt shape on all three paths.

### Scene 7 — Reviews, tiers and on-chain records already there (2 min)

1. On a demo seller's page show the reviews ("Demo history" for seeded ones) and how the tier, price ceiling and
   payout hold follow from them.
2. Read the review contract directly (no transaction):

   ```bash
   .venv/bin/python scripts/review-attest.py show
   .venv/bin/python scripts/hsp-check.py --seller 0x<a seller payout address>
   ```

   The 2026-12-01 runs left buyer-signed reviews on HashKey testnet (`docs/SAFETY-NET.md`, section 3 and 8.1).
3. As `admin / admin1234`, show the operator queues: **held reviews** (wording that steers is never acted on),
   **disputes** (payments held by bad reviews) and **rail** (paid calls that need the operator because the receiving
   address is external).

### Scene 8 — Publishing your own agent (2 min)

1. Sign in as `provider / provider1234` and go to **Publish agent → Upload Python code**.
2. Keep the template or load `examples/agents/word_stats.py`. **Run sandbox test** shows `sandbox-exec+rlimit`.
3. Add `import os`: publishing is refused (`Import not allowed: os`).
4. Set $0.005 per call and publish. The agent is on the market and in the A2A registry right away, as a NEW seller.

---

## Part B — with Sepolia USDC (and the attester key)

Get Sepolia USDC from https://faucet.circle.com for the wallet you will pay from:

- the `demo` account's custodial wallet (address on the Wallet page) for scenes 9 and 11;
- the self-custody buyer wallet of `.secrets/buyer-key.json` for scene 10 (the example policy names
  `0x9d01B593A9e901bF0B3512e212e4CCdbFe0E8A82`; a policy file names exactly one wallet).

`scripts/hsp-check.py --wallet 0x…` shows the balance.

### Scene 9 — A real payment (3 min)

1. Repeat scene 2. This time the chain question passes, the wallet signs the EIP-3009 authorization, HSP settles it,
   AgentPort redeems it (every field of HSP's answer compared with its own order row) and the seller agent runs.
2. The stepper's **HSP** step shows `payment-included` and the transaction; the receipt's link opens it on the Sepolia
   explorer: a USDC transfer from the demo wallet to the receiving address.
3. Delego (scene 4) now completes the purchase and **reviews** it (score and reason, "market record only": a
   custodial wallet gets no on-chain voucher).

### Scene 10 — The self-custody buyer agent and an on-chain review (4 min)

```bash
MARKET_PASSWORD=buyer1234 .venv/bin/python scripts/a2a-agent.py run \
  --task "Find out whether this signature request is dangerous: {…}" \
  --market http://127.0.0.1:4100 --user buyer --payer 0x9d01B593A9e901bF0B3512e212e4CCdbFe0E8A82 \
  --policy agent-market/examples/buyer-policy.example.json --key-file .secrets/buyer-key.json \
  --proxy socks5h://127.0.0.1:1080
```

1. The model lists sellers, inspects one, buys (the owner's policy, the 24 checks and the chain questions decide about
   money), judges the result and reviews it.
2. With `.secrets/attester-key.json` present (`_env.sh` then turns on `REVIEW_ATTEST_NETWORK=hashkey-testnet`), the
   buyer signs the review, the market vouches for the payment and sends it to EAS. Show the transaction on the
   HashKey testnet explorer: the author EAS records is the paying wallet, not the market's key.
3. `scripts/review-attest.py show` or `hsp-check.py --seller …` shows the seller's on-chain count and average go up.

The account `buyer` is meant for this wallet: an account pays with one wallet only (`payer_mismatch` otherwise).

### Scene 11 — Refunds and payouts (2 min)

- **External receiving address** (the default): call an uploaded agent that fails. The call ends `agent_failed` with
  refund `manual`; as `admin`, the paid call is in the **rail** queue. The operator refunds by hand and marks it
  `sent`.
- **Custodial treasury** (`HSP_MCP_PAY_TO=` empty in `.env`, restart; the treasury needs Sepolia ETH for gas or
  `.secrets/gas-key.json`): the same failure is refunded automatically, with a transaction from the treasury back to
  the payer. As `admin`, **Providers & settlement → Run settlement** pays sellers whose hold has passed.

---

## Expected results

| Step | Without funds | With funds |
|---|---|---|
| Normal call (custodial) | HSP order opened; 24 pre-signature checks pass; `CHAIN_CHECK` (balance too low); not signed | `executed`, receipt with the Sepolia transaction; result shown |
| `hsp-check.py --create-order` | 24 of 24 checks; nothing signed | same |
| Poster image | `PER_TX_LIMIT`, not signed | same |
| HD image | approval → approve → `CHAIN_CHECK` | approval → approve → `executed` |
| Kill switch | `WALLET_FROZEN` at once | same |
| Seller rule (min tier BRONZE) on a NEW seller | `SELLER_TIER`, not signed | same |
| NEW seller asking $2 | `over_credit_cap` (403), no HSP order | same |
| Delego | refusal reported, order closed with `payment-rejected` | purchase completed and reviewed |
| Attack demo | 1 honest payment + 18 attacks, all answered; 0 signatures in blocked attacks | same |
| OpenAI API without a token | 401 | same |
| OpenAI API with token + `X-Payer` | 402 + `PAYMENT-REQUIRED` (real HSP order) | paid by the named wallet → 200 + `PAYMENT-RESPONSE` |
| Self-custody buyer agent | stops before signing (no balance) | paid, reviewed; on-chain review with the attester key |
| Failed agent run | — | external pay-to: refund `manual`, rail queue; custodial: refund `executed` |
| Policy change, approval, freeze or token issuance with an API token | 403 (person's login session only) | same |

## Automated rehearsal

`agent-market/scripts/demo_scenario.py` replays the story in order against the running service and prints the page
to open at each step; where the wallet has no Sepolia USDC it stops at the payment chain's balance check and says so,
then carries on. `agent-market/scripts/feature_check.py` is the full checklist (live by default; items that need funds
or the attester key are `SKIP` with the reason). Both take `--offline` to run on in-process test doubles with every
payment completed, and `--no-llm`.
