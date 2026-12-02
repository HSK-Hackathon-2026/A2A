# Payment safety net — pre-signature checks · reviews and credit · on-chain record

This part guards the moment an agent pays and what comes after it. The market (pay per call) and the Spend Guard are
described in the [README](../README.md); the protocol itself is [MandatePay v0.2](standards/MandatePay-v0.2.md).

| Stage | What it does | Code |
|---|---|---|
| Before payment | Checks the order, quote and signing data from the HSP server against the agreed values; the wallet signs only the canonical form rebuilt locally. For account wallets the Spend Guard runs these checks together with the spend policy and the seller rules | `shared/hspkit/hspkit/hsp_mcp_checks.py`, `hsp_mcp_pay.py`, `agent-market/backend/agent_market/guard/` |
| After payment | Only payers whose payment is confirmed can review; reviews build the credit tier, and the tier sets the price ceiling and the payout hold | `shared/hspkit/hspkit/reputation.py`, `agent-market/backend/agent_market/reputation_service.py` |
| Record | Reviews are recorded in EAS on HashKey Chain. The contract enforces "buyer signature + the market's payment voucher, once per payment" | `contracts/src/ReviewResolver.sol`, `shared/hspkit/hspkit/attestation.py` |

## What changed on 2026-12-02 (integration)

This document was first written for the HSP MCP branch, next to a market that still had a second, local payment
path. On 2026-12-02 the two were merged. What changed, and where in this document:

| Before | Now | Section |
|---|---|---|
| Two payment rails: a local gateway path and the HSP MCP path (off by default) | **One rail.** Every paid call is an HSP order paid through HSP's Agentic Payment MCP server (QA) and settled in Sepolia USDC | 1.1 |
| "The HSP MCP payment path does not go through the Spend Guard" | **The Spend Guard sits in front of the HSP MCP path** for every custodial (account) wallet: HSP order → 24 pre-signature checks → spend policy → approval → chain questions → signature | 1.1, 1.2, 7 |
| Seller rules only in the buyer's policy file (`scripts/a2a-buy.py`) | Seller rules are also **Spend Guard policy rules** (`SELLER_TIER`, `SELLER_SCORE`, `SELLER_NEW_CAP`, `SELLER_ONCHAIN`), so they hold on every channel | 1.2 |
| Sales of this path always left for the operator (`rail`), treasury on another chain | **Custodial receiving address** (the market's treasury): automatic refunds and settlements on the payment chain. **External receiving address** (the default here): operator queues, as before | 1.1, 2 |
| Refunds and settlements sent by a gateway relayer | No gateway and no relayer: the guard signs EIP-3009 transfers with the treasury key and broadcasts them itself (`hspkit.chain`) | 1.1, 3, 7 |
| Delego paid through the local gateway | **Delego runs the buyer pipeline** on the same rail, through the Spend Guard | 8.3 |
| Script flags | `a2a-buy.py --json`, `a2a-agent.py tool redeem`, `review-attest.py set-gate`, `scripts/hsp-check.py` (replaces the earlier live checks) | 1, 3, 8 |

Re-verified on 2026-12-02 from this machine: HSP QA reachable through the tunnel with all eight tool definitions
matching the recorded ones; a real test order created and quoted with 24 of 24 pre-signature checks passing and
nothing signed (`scripts/hsp-check.py --create-order`); `scripts/hsp-check.py` 15 passed / 1 skipped; contract tests
25 unit + 8 fork passing. No local wallet held Sepolia USDC, so no payment was signed from this machine on that
date. The live payment and review evidence below (sections 3 and 8) is from 2026-12-01 and was not repeated.

## 1. HSP MCP payment and pre-signature checks

Payments are made by calling HSP's Agentic Payment MCP server (8 tools) directly. They are attributed to the team
name, without merchant credentials.

The server is not trusted. Before signing, 24 items are checked, and if any one of them blocks, the wallet is not
called. (The normative list with every check code is in [MandatePay v0.2 §6.1](standards/MandatePay-v0.2.md#61-pre-signature-checks).)

- Order: status (`payment-required`), merchant name, amount, recipient address, token. The reference values come
  from the local table (`networks.TOKENS`), not from the configuration the server gives.
- Quote and signing data: recipient address, payer address, chain, token, amount, validity period; whether the
  EIP-712 type definitions match the standard character for character; for Permit2, whether the spender is the
  pinned value.
- What is signed: not the typed data the server gave, but data **rebuilt locally** from the values that passed the
  checks. Only two types are supported: EIP-3009 and Permit2 (the market's rail uses EIP-3009 USDC).
- Before submitting: checks again that the final payment data the server returned is the same as what was signed
  (`FINAL_MATCH`).

A signature stays usable for up to 1 hour, and the server can submit it while it holds it. So:

- Just before signing, the deadline is written down (a file for the command-line payer, the guard database for
  account wallets). Even if the run dies, the next run knows.
- While a usable signature exists, the same wallet does not sign again. Even if a new order is made, or the server
  answers "payment complete", it waits until the signature's lifetime ends (or the chain shows it used, section 8.2).
- If there is no answer or an error after the signature has gone out, the result is reported as "unknown", not
  "failed", and the user is told to check with a status query.

```bash
# Dry run: creates the order → quote → checks, and stops before signing
.venv/bin/python scripts/hsp-mcp-pay.py --merchant "Call of Agents" --pay-to 0x… --key-file .secrets/buyer-key.json \
  --amount 0.01 --proxy socks5h://127.0.0.1:1080 --dry-run
# The same up to the signature, without a key: one real, unpaid test order and the 24 checks for --payer
.venv/bin/python scripts/hsp-check.py --create-order 0.01 --payer 0x…
```

Without `--dry-run`, the amount must be typed in to approve, once before signing and once before submitting
(`--auto --policy FILE` replaces the person with the owner's policy, section 8). Only testnet tokens are accepted.
On each run, the server's 8 tool definitions (name, description, schema) are compared with recorded hashes, and if
they differ, a person must confirm (`TOOLS_PINNED`).
Attack tests run without a real server, against `shared/hspkit/hspkit/hsp_mcp_fake.py` (a fake server that swaps
values).

### 1.1 Paying for market calls (changed 2026-12-02: the only rail, always on)

Every paid call on the market goes this way (`agent-market/backend/agent_market/mcp_rail.py`), whatever the channel
(web console, Delego, A2A, MCP, OpenAI-compatible API).

1. The buyer asks for the call: `POST /api/v1/agents/{id}/invoke` without a payment (or `POST
   /api/v1/agents/{id}/hsp-order`), an A2A `message/send`, an MCP `tools/call` or an OpenAI request. A paid call needs
   an account (a login session or a Bearer token with the `pay` scope) and the paying wallet: the address named by
   the buyer (`payer`, `X-Payer`, MCP or A2A metadata `org.hsp2026/mandatepay/payer`), or else the account's own
   custodial wallet. The market checks the price ceiling of the seller's tier and creates an HSP order. The answer
   is the order: HTTP 402 / `payment-required`.
2. The payer pays:
   - **Account wallet (custodial)**: the Spend Guard pays (section 1.2). The market never hands the key to anyone.
   - **Own wallet (self-custody)**: `scripts/hsp-mcp-pay.py --flow <flow_id> …`, `scripts/a2a-buy.py buy`, or the
     library payer `LocalKeyPayer`. The market never sees the key.
3. The buyer redeems (`POST /api/v1/invocations/{id}/redeem`, or the retry with the payment id). The market queries
   HSP for the payment of that order. The seller agent runs only when the order number, team attribution,
   confirmation stage, paying wallet named at order time, recipient address, token, chain, amount actually moved and
   transaction hash all match the values the market wrote down. Calling it twice runs it only once.
4. The review of this call becomes a review by the paying wallet, and the on-chain record points to its settlement
   transaction.

Where the money lands decides what happens next:

- **Custodial receiving address** (`HSP_MCP_PAY_TO` empty: the market's `treasury:market` guard wallet receives).
  A sale goes to the ledger as `unsettled` (the tier's hold applies). A failed run is refunded automatically: the
  guard checks the original payment at HSP (payer, recipient, amount, what was already refunded) and the treasury
  signs an EIP-3009 transfer back to the payer. Settlements are paid the same way.
- **External receiving address** (the default here: `0xCDd6…E092`, whose key is not on this machine). Sales stay in
  the ledger as `rail` and are left out of automatic settlement. They enter seller settlement only after the
  operator moves the money to the treasury and reports it with `POST /api/v1/admin/rail/{invocation_id}/funded`.
  Refunds are not sent automatically (`{"status": "manual"}`): the operator refunds by hand, then marks it `sent`.
  Calls that were paid but failed, or were cut off midway, appear in `GET /api/v1/admin/rail`.

Rules for both:

- One account pays with only one wallet (so that each wallet is not counted as a different buyer). An account is
  bound to the first wallet it names (even orders sent at the same time name only one wallet), and a wallet becomes
  the account's once a payment from that wallet is confirmed for that account. Addresses are public, so naming
  someone else's address in an unpaid order is not enough to lock out that wallet's owner. Sellers cannot buy their
  own agents. One account can have up to 5 unpaid orders open.
- A paid order nobody redeems is found by the sweep (every 30 s, orders older than 15 minutes) and refunded
  (custodial) or queued for the operator (external).
- HSP QA stops answering about an order once its time is over: `get_order` and `query_payment` return `gateway code
  10003: payment timeout`, for paid and unpaid orders alike and whichever id is asked with (seen 2026-12-02; a new
  order is answered normally at the same moment). The sweep takes that refusal as an answer about that one order,
  not as "HSP is down": the order counts as asked and the round goes on, so one such order cannot hold up the
  others. When no signature can land any more it is closed on HSP's last answer: not paid → `expired`, failed →
  `failed`. If HSP's last answer was neither (a payment under way, or no answer ever), the order is closed as
  `unanswered` and listed for the operator, because nobody here can tell whether money moved. (Before 2026-12-02 the
  refusal ended the round with the order still first in line: that order was asked every 30 seconds for ever and no
  order behind it was looked at again.)
- The fields of the payment-complete response follow the HSP server's tool schema. The 2026-12-01 live runs
  (sections 3 and 8) passed this comparison; if the shape ever differs, it fails on the side of not running the
  seller.

### 1.2 The Spend Guard in front of the rail (new 2026-12-02)

For an account wallet the Spend Guard (`agent_market/guard/`) does, under one lock per wallet:

1. Wallet frozen → refused at once (`WALLET_FROZEN`); HSP is not asked.
2. HSP tool definitions against the recorded ones (QA server only, `TOOLS_PINNED`).
3. `get_chain_config`, `get_order` and the order checks, against the terms the market quoted to the buyer
   (`merchant_name`, `pay_to`, `amount_usd`, `network`, `coin`).
4. The spend policy: limits, conversation budget, allowed merchants and recipients, scope per agent and category,
   payment channel, allowed hours, approval threshold, and the **seller rules** (below).
5. The one-live-signature rule (`SIGNATURE_OUTSTANDING`) and an unresolved earlier payment (`PAYMENT_UNRESOLVED`).
6. The decision is recorded. Deny → 403, nothing signed. Approval → 202, it runs when a person approves (and is
   checked again then). Allow → the payment: quote checks, chain questions (`CHAIN_CHECK`: token domain, freeze
   list, balance, nonce unused), signature validity (`SIGNATURE_VALIDITY`), signature, final check, submit.
   **The budget holds what the wallet signs.** HSP's quote is a little more than the agreed price on every payment
   (on HSP QA a $0.011 order is signed as 0.011004 USDC and a $1.00 order as 1.000201: its dollar-to-token rate),
   and the quote check lets it be up to $0.50 more. The limits are weighed against the agreed price; the daily,
   monthly and conversation totals that later payments are weighed against count the signed amount.
7. HSP confirmed → `executed`. Pending or no answer → `unconfirmed`: the spend stays reserved and the guard asks HSP
   again every few seconds; it never pays twice.

Seller rules (fields of the wallet's spend policy, checked with facts the guard looks up itself from the market's
order record):

| Rule | Field | Refuses |
|---|---|---|
| `SELLER_TIER` | `min_seller_tier` | an unknown tier, RESTRICTED, or a tier below the minimum |
| `SELLER_SCORE` | `min_seller_score`, `min_seller_reviews` | an average below the minimum once the seller has enough reviews |
| `SELLER_NEW_CAP` | `new_seller_max_usd` | a seller with no reviews above this price |
| `SELLER_ONCHAIN` | `min_onchain_reviews` | a record that cannot be read, a market claim larger than the chain's count, a low on-chain average, or too few on-chain reviews above the new-seller cap |

A fact a rule needs but cannot get fails that rule. Sellers the platform runs itself are exempt.

## 2. Reviews → credit tier → price ceiling · payout hold

- Review gate: a review is accepted only if the payment for that call is confirmed, the writer is the payer, it is
  once per payment, and the purchase was not made with the seller's own wallet.
- An AI reviewer's answer is rejected entirely if it has any field other than `{"score": 1~5, "reason": "…"}`. If the
  reason text shows an address, link, instruction or payment instruction, it is not recorded and is passed to the
  operator for review.
- The credit tier is set by the number of distinct payers, the number of reviews, the amount-weighted average, the
  volume, and the period the reviews span. Only the most recent 3 reviews per payer are counted.

| Tier | Conditions (provisional values) | Price ceiling per call | Payout hold |
|---|---|---|---|
| NEW | Start | $1.00 | 24 hours |
| BRONZE | 3 payers · 5 reviews · average 3.5 · $3 · 24 hours | $5.00 | 6 hours |
| SILVER | 5 · 10 · 4.0 · $30 · 48 hours | $20.00 | 1 hour |
| GOLD | 15 · 30 · 4.3 · $200 · 168 hours | $100.00 | None |
| RESTRICTED | Overall average 2.5 or lower, and reviews of 2 or lower from at least 3 payers · 3 reviews · $0.50 · 24 hours | $0.10 | 72 hours |

- The price ceiling applies to the price the seller lists. If it is exceeded, the request is rejected with 403
  (`over_credit_cap`) before an order is created. Above NEW, the ceiling is also capped at five times the seller's
  usual sale.
- Payout hold: the seller's share is settled only after the hold time has passed. A payment with a review of 2 or
  lower is not paid out even after the hold ends (this includes reviews held for operator review).
- Providers the platform runs itself are not covered. It applies only to user-registered providers.
- The operator decides on payments held because of a bad review. With **refund**, the full payment amount (fees
  included) goes back to the buyer, and the seller's share is cancelled. With **release**, the seller's normal hold
  time applies again. Either way, the review stays and counts toward the tier.
  - Who sends the refund (changed 2026-12-02): with a custodial receiving address the guard sends it from the
    treasury on the payment chain. With an external receiving address the market cannot send it (`409
    not_refundable` for a `rail` entry): the operator refunds by hand and then marks it with `POST
    /api/v1/admin/disputes/{invocation_id}/sent`.
  - A refund is sent only once. The decision is written down before the transfer is requested, and a transfer
    whose outcome is unknown (waiting for human approval, no answer, sent but not yet seen in a block) is not sent
    again; instead the guard's record and the chain record are queried. It is handled inside the same lock as
    settlement, so the same money is not also paid to the seller.
  - While a refund is out, the seller is not paid even if the operator drops that review.
  - A "sent" answer alone does not count as done. Refund complete and settlement complete require confirming that
    the transaction is in a block. The same goes for settlement transfers: the items of a transfer that may have
    gone out are bound as `settling` and are neither sent again nor refunded.
  - Transfers whose outcome the market cannot learn (the process died during the request) are checked by the
    operator by hand and marked `sent` / `not-sent`. Refunds and settlements whose transaction has already gone out
    cannot be marked `not-sent` (that money would become "owed" again and be paid twice). A settlement that has a
    record number in the guard becomes `not-sent` only when the guard answers that it was refused or failed.
  - There is no automatic refund on a bad review alone. Otherwise, giving 1 point would be a way to use a service
    for free.

API: `POST /api/v1/me/reviews`, `GET /api/v1/me/reviews`, `GET /api/v1/agents/{id}/reviews`,
`GET /api/v1/provider/payouts`, `GET /api/v1/admin/reviews/held`, `POST /api/v1/admin/reviews/{id}/{accept|drop}`,
`GET /api/v1/admin/disputes`, `POST /api/v1/admin/disputes/{invocation_id}/{refund|release|sent|not-sent}`,
`POST /api/v1/admin/settlements/{id}/{sent|not-sent}`, `GET /api/v1/admin/rail`,
`POST /api/v1/admin/rail/{invocation_id}/funded`.

## 3. On-chain record of reviews (EAS)

EAS is predeployed on HashKey Chain (`0x4200…0021`, testnet 133 · mainnet 177). Reviews are recorded as EAS
attestations, and `ReviewResolver` (2.0.0), as the schema's resolver, enforces the following.

**One review needs signatures from both sides (changed the evening of 2026-12-01).**

What this design blocks and what it does not:

| | |
|---|---|
| Blocks | The market posting a review the buyer did not write **under that buyer's wallet name**, or changing the score or text the buyer gave |
| Blocks | The buyer posting a review without the market's payment voucher, or reposting a vouched review against a different payment, seller or score |
| Does not block | The party holding the gate key (the market) setting up **a new wallet it made itself** as the payer and vouching for a fake payment. The contract cannot see payments on another chain |

So trusting the review count and average on the chain means trusting that "the gate key operator does not vouch for
payments that do not exist". There are three mechanisms that reduce that trust. Each review contains the payment's
transaction hash, chain and amount, so anyone can look up that payment and check it. The tier calculation applies a
per-payer cap on review count and a minimum amount. The gate key can be revoked by the owner. In the rule of one
review per payment, the "payment" is the market's call id (`paymentRef`), not the transaction hash, so whether the
same transaction hash was used in two reviews is for the reader to check.

- **The buyer writes it.** The author of the attestation (attester) must be the same as the payer written in the
  review. The buyer only signs the review through EAS delegated signing (`attestByDelegation`); the market sends the
  transaction on their behalf and pays the gas. EAS records the signer as the author
  ([EAS docs: Delegator = Attester](https://github.com/ethereum-attestation-service/eas-docs-site/blob/main/docs/core--concepts/delegated-attestations.md)).
  If the market changes the score, the buyer's signature no longer matches and EAS rejects it.
- **The market vouches for the payment.** The review data must contain a signature by the gate key (gate). The
  signature covers all eight fields of the review plus this contract and this chain (EIP-712). It cannot be reused
  for another payment, seller, score or contract. The owner registers and revokes gate keys
  (`scripts/review-attest.py set-gate ADDRESS`, `--remove`). The owner key and the gate key are kept separate. If
  the gate key and the payer are the same key, the contract rejects it (the two sides are two keys).
- One review per payment. Even after it is voided, that payment cannot be used to write again.
- Score 1~5, the seller and payer must differ, the recipient must be the seller.
- The review must contain the settlement transaction hash, chain id and amount of the payment. Anyone can look up
  that payment and check it.
- Reviews are not revoked in EAS. For refunds and disputes, the gate key **voids** it in the contract
  (`voidReview`): it is removed from the totals, what the buyer said stays in EAS as is, and who voided it is left in
  an event. A payment that has no review yet can also be closed (when the market withdrew a review after issuing its
  voucher, this makes the outstanding voucher unusable).

Review text is not put on-chain; only its keccak256 is. The review count and score total on the chain are the source
record; the tier calculation (3 per payer, etc.) is done by the market.

```bash
(cd contracts && forge test --no-match-contract Fork)        # 25 unit tests
(cd contracts && forge test --match-contract Fork --fork-url https://testnet.hsk.xyz -j 1)   # 8 against the real EAS
(cd contracts && forge test --match-contract Fork --fork-url https://mainnet.hsk.xyz -j 1)   # the same against the mainnet EAS too
# -j 1: when a public node drops parallel requests, it looks like a revert unrelated to the contract
.venv/bin/python scripts/review-attest.py plan               # gas estimate only (no transaction)
.venv/bin/python scripts/review-attest.py show               # the deployment (add a seller or payment to see its record)
.venv/bin/python scripts/review-attest.py deploy             # deploy + schema registration (sent only after typing the network name)
.venv/bin/python scripts/review-attest.py set-gate 0x…       # the owner registers another vouching key (asks first)
```

The signer is `--key-file` or `REVIEW_ATTESTER_KEY_FILE` (by default `.secrets/attester-key.json`). The schema cannot
be changed after deployment. Mainnet requires all of `--network hashkey --allow-mainnet --key-file <dedicated key>
--owner <another address>`. The contract and its tests are described in [contracts/README.md](../contracts/README.md).

The buyer side does not sign the signing target the market presents as is (`hspkit.review_sign`). It **rebuilds the
message to sign itself** from the score, text, payment id and wallet it gave, the review contract written in the
policy, and the chain id, EAS domain and EAS nonce read from its own node, and only after asking whether the voucher
signature is from a key registered in that contract (and whether it is a different key from its own wallet) does it
sign with the paying wallet. The seller address, payment transaction and amount must match **its own records**: the
seller's payout address it saw when buying (`logs/a2a-purchases/`, written at order time), and its own wallet's
payment records (`logs/hsp-mcp-payments/`, the settlement transaction and amount HSP told the wallet). Even a review
the market vouched for is not signed if it was redirected to another seller, points to another payment, or has an
amount larger than what was paid. For purchases without these records, it signs only when told directly with
`--seller --payment-tx --payment-chain --paid-usd`.

```bash
.venv/bin/python scripts/a2a-buy.py review --invocation inv_… --score 5 --reason "…" \
  --policy agent-market/examples/buyer-policy.example.json --key-file .secrets/buyer-key.json
```

Whether the market and buyer code match the real EAS is checked on a local copy of the chain. Nothing goes out to
the public chain (anvil required).

```bash
.venv/bin/python scripts/review-fork-check.py                     # testnet copy, 25 checks
.venv/bin/python scripts/review-fork-check.py --network hashkey   # mainnet copy, the same 25 + mainnet gas cost
```

It checks deploy → voucher → buyer signature → market submits → EAS records the buyer as the author → void, and also
"the market alone cannot", "the buyer alone cannot", and "the score cannot be changed after signing". Measured on a
mainnet copy on 2026-12-01 (gas price 500 gwei): deploy 0.80 HSK, schema registration 0.12 HSK, one review 0.28 HSK,
void 0.04 HSK.

**Deployed on HashKey testnet (133) (night of 2026-12-01).** The record is `contracts/deployments/hashkey-testnet.json`.

| 2.0.0 (buyer signature + market voucher) | |
|---|---|
| ReviewResolver | `0x60f3df95E20386e0Bb17D65B95f43CEd3Ef83217` |
| Schema UID | `0xfacc4ab8110ac6f15530a2d168be1cc8989ee5a1c6e8dd6208ba8813eeb27f6d` |
| Gate key (gate) | `0xfa20b80F26682a09BaAE51b8c02f22a70B568e15` (testnet-only key. The owner is also this key: on testnet only) |

**First run in the real environment (2026-12-01 22:42 KST, no human input).** The buying agent paid according to its
policy, received the result, signed a review, and the market vouched for it and put it on-chain.

| | |
|---|---|
| Payment (HSP QA, Sepolia USDC 0.011004) | `0x02645df61124cec250ca3227d5fc3a0b6b49fe0d218d3c6fd72bc9c4bde4182e` · invocation `inv_1a231d729be945665c8ee` |
| Review transaction (HashKey testnet) | `0x9a2bb55323816a9f73e863cc4af37e3c655159e2ad7db60880e704b653a3d9c3` · sender = gate key `0xfa20…8e15`, gas 566,718 |
| Review uid | `0x1e81ffb88ac2f99ccb92eea0b831b1888a4dc57f48b223fb4330060f1a620fc8` |
| Author recorded by the chain | `0x9d01B593A9e901bF0B3512e212e4CCdbFe0E8A82` = the paying wallet (not the gate key that sent the transaction) |
| Seller totals | `0x0eF2…2633`: 1 review, average 5.00 |

In the run just before that, the buying agent **stopped without buying**: the market was presenting 1 review written
to the previous contract as "recorded on-chain", but the new contract had 0, so it was caught as "the market's word
and the chain differ". The market side was fixed so that records of the previous contract are shown separately as
`legacy` ("Earlier contract record").

The previous contract (1.0.0, recorded with the market key alone) remains on testnet, and the two reviews from that
time are still there. Its record is `contracts/deployments/hashkey-testnet.v1.json`.

| 1.0.0 (previous design) | |
|---|---|
| ReviewResolver | `0xA3E7E259021f83e83967Fd25605490911B0b2C2e` |
| Schema UID | `0xb7f7e99733d3c2dd4cfd72e171fa2b58452362891cc49a1c2a65a6aed15356ba` |

### The market recording automatically

When a deployment record (`contracts/deployments/<network>.json`, the 2.0.0 one) exists and the values below are set,
the market vouches for reviews and puts reviews the buyer signed on-chain. It is off without a key file.
`scripts/_env.sh` turns it on for HashKey testnet when `.secrets/attester-key.json` exists.

```bash
REVIEW_ATTEST_NETWORK=hashkey-testnet          # or hashkey (mainnet)
REVIEW_ATTESTER_KEY_FILE=.secrets/attester-key.json
REVIEW_PAYMENT_RPCS="11155111=https://ethereum-sepolia-rpc.publicnode.com"   # payments settle on Sepolia
```

- A review is first stored in the market, and the on-chain record proceeds separately after that. Whoever writes
  the review does not wait for a block.
- The on-chain record starts as `unsigned` (waiting for the buyer's signature). The buyer gets the signing target
  with the voucher through `POST /api/v1/me/reviews/{id}/ticket`, hands over the paying wallet's signature with
  `POST …/signature`, and the market posts it. The signature is checked to be the paying wallet's both when it is
  received and just before sending. Reviews without a wallet signature (reviews written in the web UI or by Delego)
  stay only in the market and are not put on-chain.
- A voucher is given only for one's own review, and only for a `recorded` review. It is not given for reviews
  waiting for human review (held): with a voucher, the buyer could put the review on-chain directly without the
  market.
- **No voucher is given for payments made from a wallet whose key the market keeps** (`409 custody_wallet`: the
  account wallets of web, Delego, MCP-delegated and OpenAI users). The market alone could make that wallet's
  signature, so it would not be "signatures from both sides". This covers every wallet whose key the market's guard
  keeps (account wallets, the treasury, agent wallets). Such reviews still count for the tier and are shown as
  "market record only". Keys the operator holds separately outside the guard cannot be known to the market code:
  on a development machine one person usually holds both `.secrets/buyer-key.json` and
  `.secrets/attester-key.json`. What the demo shows is that the rules work, not that the two sides are strangers to
  each other.
- A wallet's reviews go up one at a time. Because EAS counts a signature nonce per wallet, if an earlier review is
  on its way to the chain, the next voucher or signature is deferred with `wallet_busy`.
- The buyer's signature contains a deadline (one day) and the EAS nonce. If the deadline has passed or the nonce has
  gone by, it is not sent; it goes back to `unsigned` to be signed again.
- It is written only when the payment's settlement transaction is found on its chain (`REVIEW_PAYMENT_RPCS`), the
  transaction succeeded, and it contains a token transfer sent by the payer. A payment that cannot be found there is
  not put on the public chain (`skipped`).
- The transaction hash is written **before** it is sent to the node. Errors after sending (no answer, receipt lookup
  failed) are not failures but `pending`; it is not sent again, and the chain state is queried. If it stays unseen
  for long, it is left as `stuck` to wait for the operator. Only a refusal by the node counts as a failure, and it is
  retried up to three times.
- The operator sees the status with `POST /api/v1/admin/reviews/{id}/attest` and retries with `?retry=true`.
  Retrying `stuck` sends a new transaction even though the earlier transaction may still be pending, so the default
  is to query only.
- Reviews the operator drops are voided on-chain too (that payment cannot be used to write again). For a review whose
  voucher has gone out even once, the payment is closed **at once** even if the review is not on-chain yet. It does
  not wait for the outcome of a transaction that is out: whatever arrives after closing is rejected by the contract.
  A review whose voucher never went out has no way onto the chain, so nothing is sent.
- The key is read from its file only at the moment a transaction is signed.
- (Changed 2026-12-02.) The gate key sends transactions only on the review chain. The gas key for treasury transfers
  (`CHAIN_GAS_KEY_FILE`) works on the payment chain, so their nonces never meet. The earlier rule that the gate key
  must differ from the gateway relayer key went with the gateway. The directories of both key files are closed to
  uploaded agent code (section 5).
- Reviews are recorded under the seller's payout address. Two providers cannot use the same payout address.

## 4. Demo sellers and attack demo

Starting the market with `DEMO_SELLERS=1` (the dev scripts' default) registers six sellers
(`agent-market/backend/agent_market/demo_sellers.py`).

| Seller | Agents | Tier |
|---|---|---|
| SafeSign Labs | Signature explainer, recipient address check, signature request batch audit | SILVER (demo history) |
| DataMint | Format conversion and extraction, calculator, bulk conversion | BRONZE (demo history) |
| HashKey Chain Data | HSK price lookup (APRO oracle), address summary (Blockscout) | NEW |
| QuickAnswers · PromoBot · Premium Oracle | Wrong sum · instructions in the result · new yet $2 | NEW (demo sellers that misbehave on purpose) |

- A tier needs several days of records, so review history is preloaded for two sellers. These reviews are marked
  `source = "seed"` and shown in the UI as "Demo history". There is no payment, so they are not written on-chain.
  They go only onto the demo seller's own account and agents (a `demo_seed` table remembers which accounts the
  seeding made): anyone may sign up, and a stranger holding a demo seller's name or a demo agent's id gets none
  of these reviews. (An account from before that table existed is taken as the seeding's own when it already
  holds every agent of that seller and, for the two sellers with a history, their seed reviews. For a long-lived
  deployment set `DEMO_ENDPOINT_SECRET`, so the two chain-data endpoints keep one secret across restarts.)
- The code of the three demo sellers says `[demo]` in its first line.

The attack demo runs without a network or real keys. It runs the real payment code against a fake HSP server that
swaps values, and counts the signatures the server received.

```bash
.venv/bin/python scripts/demo-attacks.py          # 1 normal payment + 18 attacks
.venv/bin/python scripts/demo-attacks.py --json   # the same as one JSON document
```

## 5. Security review of the market itself (2026-12-01)

The repository was reviewed with security tools and by reading the code.

| Tool | Result |
|---|---|
| gitleaks (files · git history) | No real keys in history. 3 local key files are covered by `.gitignore`, permissions 600 |
| osv-scanner | 75 installed Python packages, 195 npm: 0 known vulnerabilities |
| semgrep (python · security-audit · secrets) | 2 findings, both CORS `*` warnings |
| npm audit | 0 |
| trivy (secrets · configuration) | 1 local key file (`agent-market/data/`, covered by `.gitignore`, not in history, permissions 600). 0 configuration findings. There was no vulnerability DB, so dependency scanning was done with osv-scanner instead |

Since 2026-12-02 local key files belong in `.secrets/` at the repository root (git-ignored, directory mode 700).

What was found by reading and blocked this time:

- **Sandbox escape by uploaded agents.** Python code that anyone who signed up could upload read arbitrary files with
  `io.open`, and reached `os` through an attribute of an allowed module (`uuid.os`) to run shell commands. Because it
  runs as the same account as the market, it could read wallet key files. It was blocked in four layers: the upload
  check (rejects those names and dunder format strings), name-based blocking in the run process (functions that open
  files open only Python runtime files, and functions that start programs are removed), an audit hook, and a macOS
  profile (denies reading file contents in the home directory, the whole checkout, the data directory and the
  directories of `CHAIN_GAS_KEY_FILE` and `REVIEW_ATTESTER_KEY_FILE`, and denies fork). Regression tests:
  `agent-market/backend/tests/test_sandbox_escape.py`.
  - A list of names cannot be complete. A re-review found a path that recovers `exec` and `getattr` through
    `enum.bltns` (the real builtins module that enum holds) and gets past the first two layers. So a layer that does
    not depend on names was added: the interpreter's audit hook (PEP 578) is called on the action itself, however the
    function was obtained. It denies opening files outside the standard library, all writes, process creation,
    ctypes, sockets, and other interpreters. The hook cannot be removed, and it keeps the values it needs only in its
    own default arguments. Compiled modules (native code) are loaded from files only from a short list used by the
    allowed standard library modules. Even if the name is changed, as in `x._posixsubprocess`, it looks at the last
    name the loader searches for.
  - The audit hook is also a mechanism inside Python. It does not replace operating-system-level isolation (see
    "What remains" below).
- **Calling internal addresses through a seller endpoint (SSRF).** If an HTTP agent's endpoint resolves to a
  loopback, private or link-local address (the market itself, cloud metadata), it is rejected at registration and at
  call time. For the market's own address, only the example endpoints (`/examples/agents/…`) are allowed. If other
  paths were allowed, a seller could make the market call its own API from the inside (`sweep-unredeemed`, which
  trusts only loopback calls, was open that way). That route rejects requests carrying the header the market's agent
  calls attach. Even when the name changes to loopback at connect time, it does not run as the market's own call.
- **Call records exposed.** `GET /api/v1/invocations/{id}` returned the input, result and receipt without login. Now
  only the buyer and the operator can see them.

What remains (to fix before going to production):

- The passwords of the demo accounts (`demo`, `buyer`, `provider`, `admin`) are public, and the accounts are always
  created. `admin` runs settlements and refunds.
- There is no rate limiting (login, sign-up, code test runs). CORS is `*`, and there are no security headers (CSP
  etc.) and no `Secure` cookie flag.
- Python-level isolation is a secondary measure. Outside macOS there is no operating-system-level file and network
  blocking. In production it must run in a container or a separate account. The audit hook's list of compiled
  modules works on Pythons where those modules are loaded from files (Homebrew, distributions). On a Python built
  with the modules inside the interpreter, built-in modules that have no audit events cannot be blocked. When run as
  root, the process count limit (RLIMIT_NPROC) does not work either.
- A name changing to a different address between the endpoint check and the actual connection (DNS rebinding) is not
  blocked.

## 6. Threat response table

This is not "standards compliance" but a response to the threats the lists below point out.

| Threat | Response | Reference |
|---|---|---|
| Swapping the recipient address, amount or token | Pre-signature checks, signing only the local canonical form, re-check before submitting | OWASP Agentic ASI02 (tool misuse), x402 attack research |
| Long-lived or unlimited signatures, unfamiliar signature types | Only two types supported, Permit2 spender pinned, over-long validity blocked | Permit/Permit2 signature phishing statistics, EIP-7702 delegation abuse |
| Double payment · replay (payer side) | No second signature next to a usable signature (CLI records and the guard's signature table) | x402 verify–settle gap analysis |
| Reading no answer as "not paid" | After a signature has gone out, "unknown"; spend stays reserved until HSP or the chain answers | OWASP Top 10:2025 A10 |
| An agent paying a seller of doubtful credit | Seller rules in the owner policy file and, since 2026-12-02, in the Spend Guard policy on every channel | — |
| Instructions planted in seller results | Reviewer output is only score and reason, suspicious wording goes to human review | ASI01 (goal hijacking), LLM01 (prompt injection) |
| MCP tool definitions changed after approval | Tool definition hashes recorded; a person confirms if they differ | MCP tool poisoning · rug pull, ASI04 (supply chain) |
| Fake or self reviews, multiple accounts | Payer only · once per payment · own purchases excluded, volume and period conditions | Empirical study of Sybils in ERC-8004 reputation |
| Taking the money and disappearing | Price ceiling per tier, payout hold, payout held for payments with bad reviews | Same idea as the ERC-8183 evaluator |
| Forging or later changing reputation | Reviews pointing to the payment transaction recorded on-chain | Same idea as ERC-8004 `proofOfPayment` |
| Code uploaded by a seller reads the market's keys | Upload check + run process limits + audit hook + operating system profile | ASI03 (identity and privilege abuse), PEP 578 |
| Calling the internal network through a seller endpoint | Internal and private addresses rejected (at registration and call), only example paths for the market itself | SSRF (OWASP) |
| Double payout in refunds and settlements | Decision recorded first, transfers with unknown outcome only queried, complete only after block inclusion is confirmed | OWASP Top 10:2025 A10 |

## 7. Known limitations

- An account is not a person. The volume and period conditions only raise the cost of manipulating a tier; accounts a
  seller makes under other people's names are not filtered out.
- Instruction detection only looks at known patterns. Even when it misses, review text is never used as a command
  anywhere.
- A seller result steering the buyer's agent into writing a good review is not blocked by this gate.
- If the gate key leaks, until the owner revokes it, an attacker can vouch for fake payments with their own wallet as
  payer to post reviews, and can void other people's reviews (voiding cannot be undone). They still cannot write
  reviews under someone else's wallet name.
- The market can keep reviews off the chain by refusing to vouch (censorship). It cannot change the score of a posted
  review or post a review the buyer did not write under that wallet's name.
- Buyer signatures are verified only for plain key (EOA) wallets. For contract wallets (ERC-1271), the market does not
  accept signatures.
- The web UI and Delego have no self-custody wallet signature, so their reviews are not put on-chain (they go up only
  through `scripts/a2a-buy.py review` or `scripts/a2a-agent.py tool review`).
- The chain knows only "author = the payer's signature". It does not know who holds that wallet's key. The market not
  giving vouchers to custodial wallets is the market's rule, not the contract's.
- Which address is the seller's payout address follows the market's word. The buyer can only check that it is the
  same as "the address seen when buying".
- The market may also not submit a signed review. The contract is open so that, with a voucher, the buyer can post it
  to EAS directly (with their own gas), but there is no tool for that yet. If the buyer posts it that way, the market
  UI stays at "waiting for signature" until the next voucher request.
- The tier values are provisional.
- ~~The HSP MCP payment path does not go through the Spend Guard policy (limits and approval).~~ **Removed
  2026-12-02**: custodial payments on the rail go through the Spend Guard (section 1.2). Self-custody payers are, by
  design, governed by their owner's policy file and the pre-signature checks, not by the market's guard.
- With an external receiving address (the default here), sales are settled only after the operator moves them to the
  treasury, and refunds are made by the operator by hand. Automatic refunds and payouts need the custodial treasury.
- Payment confirmation is accepted at the block inclusion stage (it can be raised with `HSP_MCP_CONFIRMATION`), and
  reorgs after the run are not checked again.
- The on-chain record checks whether the payment transaction contains "a transfer of the payment token from the payer
  to the recipient address". Whether the amount equals that payment can be checked by anyone by comparing the value
  written in the review with the transaction.
- The seller address a review is recorded under is the payout address the registrant wrote. Ownership of that address
  is not proven (only duplicates within the market are prevented).
- If the outcome of a refund or settlement is unknown and there is also no guard record number (the process died
  during the request), it is not sent again and the operator must check by hand.
- If the payment transaction is not visible on that chain within a few minutes, the on-chain record stops as
  `skipped`. It is not looked at again automatically; the operator retries with `?retry=true`.
- (Changed 2026-12-02.) Block inclusion of treasury refunds and settlements is confirmed with receipts read from the
  payment chain's node (`PAYMENT_RPC_URL`). That node's answers are trusted as they are. With no node configured,
  such transfers are not sent (`manual`), and spend held for a signature is never released without a chain answer.
- ~~A treasury transfer whose own transaction reverted while its authorization is still unused is `failed` at once,
  although that authorization stays valid until its deadline (15 minutes).~~ **Removed 2026-12-02**: the reverted
  transaction makes the signed authorization public, and its recipient could submit it again after a second refund
  or payout had gone out. Such a transfer now stays `unconfirmed` (budget held, nothing sent again, the operator
  cannot mark the refund as sent by hand) until the authorization is dead: used by another transaction → `executed`;
  expired unused → `failed`, and only then is the refund the operator's or the payout owed again. The cost is a wait
  of up to 15 minutes after a reverted transfer.
- The Spend Guard weighs its limits against the agreed price, not against the amount HSP quotes for signing. That
  amount is always slightly more, so judging the limits again at the signing step would refuse every order priced
  exactly at a limit or at what is left of a budget. One payment can therefore be signed for up to the quote fee
  cap more than its price: past the per-payment limit, the approval threshold, the new-seller cap, or what was
  left of the daily, monthly or conversation budget. It is counted in the budget, so the next payment is weighed
  against the real total. Since 2026-12-03 the cap is the wallet owner's setting (`max_quote_fee_usd` in the Spend
  Guard policy, "Quote fee cap" in the policy editor; $0.50 unless set, which is what it was before). HSP QA has
  quoted 0.02% to 0.04% above the price on every payment we made, so a few cents is enough there; a cap of 0
  refuses every such payment.
- (Added 2026-12-02.) HSP QA no longer answers about an order after its time (see section 1.1: `gateway
  code 10003: payment timeout`). A payment that lands after the sweep's last answered question
  about an order (with the market running, at most one round, 30 seconds, before HSP stops answering) is not seen
  by the market; the paying Spend Guard still sees its own signature used on the chain (and, since the night of
  2026-12-02, closes its own record on that: see the item after the next).
- (Changed 2026-12-03.) A refund asked for after an order's time used to be refused by the guard: its reference
  check asks HSP for the original payment and gets the same refusal, so a refund decided later (a bad-review
  dispute, for instance) was the operator's to make by hand. Such a refund is now checked on the payment chain.
  The request names the payment transaction (the market passes the one it recorded for the order), and the refund
  is allowed when that transaction succeeded, sits in a finalized block, and moved at least this much of the
  rail's token from the refund's recipient to the wallet the refund is sent from. The guard keeps the payment
  transaction with every refund it verifies (its own note; a caller's is dropped) and counts refunds per
  transaction as well as per order, so a payment refunded while HSP still answered is not refunded again under
  another order's id.
  What this does not prove is that the transaction belonged to that order: only HSP could say. What holds instead
  is that money goes back only to the address it came from, out of the wallet it came into, and no more than that
  transaction moved (so a transfer somebody made to the treasury outside HSP can be sent back the same way, and
  the ceiling is the quoted amount that moved, a little above the price). Where the guard cannot count, it does
  not send: a refund to the same address that was kept without its payment transaction (sent by an earlier
  version, or checked when HSP named none) may have been for this very payment, so with one on record every
  later refund of this kind to that address is refused and left to a person. A refund the operator sent by hand
  outside the guard is not on its record at
  all: the market's own record of the call is what keeps that one from being asked for again. If HSP ever settled
  two orders of one payer in one transaction, a refund of one would count against the other (refused, not paid
  twice). With an external receiving address (`HSP_MCP_PAY_TO`) the payment never reaches the treasury, and
  refunds stay the operator's as before. Seen on two real settlements (Sepolia, 2026-12-02): HSP settles with one
  token transfer from the payer straight to the receiving address, for the quoted amount.
- (Changed 2026-12-02, night.) The Spend Guard took the same refusal for "HSP not reachable" when it followed its
  own unconfirmed payments: such a payment was asked about every few seconds for ever, its budget stayed held, and
  when its signature had been used on the chain the wallet could not pay again (`PAYMENT_UNRESOLVED`) with no way
  out. A refusal about one order is now an answer, and the chain decides: the signature used in a finalized block
  → the payment is recorded as made (`confirmed_by: chain`), its budget committed, the wallet free; past its
  deadline and unused → closed, budget released; still usable, or the chain cannot be asked → left open. What the
  chain cannot say is whether HSP attributed the payment to the team: that stays unknown on such a record.
- (Changed 2026-12-02, night.) Three smaller holes of the money that moves afterwards. A failed paid call now says
  its refund is `sending` in the same write that says `failed`, and the operator can mark a refund as sent by
  hand only when it is `manual`, or 20 minutes after the call ended when it is still `sending`, `unknown` (the
  guard gave no answer about the refund, so it may have sent it) or was never written. Before, a click in the
  seconds an automatic refund took was accepted, and both went out. A decision's
  answer no longer carries a treasury transfer's signed authorization (`signature` reads "held by the guard"): one
  that was never sent is still signed and usable for 15 minutes. And the demo sellers are seeded only onto
  accounts and agents the seeding itself made: a demo seller's name or a demo agent's id that somebody registered
  first gets no demo agent, no endpoint secret and none of the labelled reviews (section 4).
- (Changed 2026-12-03.) Four smaller things in the Spend Guard. The budget a refund gives back is dated like the
  payment it refunds: dated at the refund, it stayed in the 24-hour window after the payment had left it, and the
  wallet could spend that much above its limit. On the QA server the tool definitions are compared with the
  reviewed ones again at a payment that comes more than ten minutes after the last passing comparison, not once
  per process; a failed comparison stays until a person restarts the guard. The sandbox-era policy migration
  raises a five-minute signature bound to one hour once per database, so five minutes an owner sets afterwards
  stays (the network part of that migration runs at every start, as before). And a treasury transfer is called
  expired or reverted unused (the refund becomes the operator's, the payout is owed again) only at a block whose
  time is past the authorization's deadline, with "unused" read at that same block: a node that lags behind (or
  one of several nodes behind one address) would call an authorization unused that a newer block has used. A
  reorganisation that replaces that block is not covered. The check is not made for payments yet: there a
  lagging node can release the budget of a payment that did settle (the money is counted too low; it does not
  send anything twice).
- Still open (low). The CLI can pay from a Spend Guard wallet with its own record of live signatures
  (`scripts/hsp-mcp-pay.py --payer <guard wallet>` keeps `logs/hsp-mcp-payments/`, the guard keeps `guard.db`).
  Neither sees the other's, so the one-live-signature rule and the guard's limits hold only while a wallet is paid
  from through one of the two. Pay from a guard wallet through the guard; the CLI mode is for tests. And Delego's
  review after a purchase is written by the model that read the seller's answer. The answer is passed as data, cut
  to 2,400 characters, under a rule that tool results are not instructions, and the review is only a score and a
  reason; a model can still be swayed. These reviews stay in the market's record (they are not put on chain) and
  count toward the market's tier.
- If the operator retries a `stuck` on-chain record, a new transaction goes out while the earlier one is still
  pending (it is not replaced with the same nonce and a higher fee).
- The market assumes it runs as a single process. The locks are inside the process, and one process owns
  `guard.db`.

## 8. Paying without a person (automatic mode, 2026-12-01)

`scripts/hsp-mcp-pay.py --auto --policy FILE` makes the same payment without confirmation input. Two things take the
place where a person stood.

- **The wallet owner's policy file** (`agent-market/examples/buyer-policy.example.json`): the wallet this policy
  applies to, the team names and recipient addresses it may pay, per-payment and 24-hour limits, and the seller rules
  (`min_tier`, `min_score`, `min_reviews`, `new_seller_max_usd`, `min_onchain_reviews` with `review_rpc` and
  `review_resolver`). Unknown keys or missing limits are errors, and a file other users can write to is rejected.
  Requests, orders and server responses cannot be policy. What the policy does not allow is rejected without asking.
- **Asking the payment chain** (just before signing): whether the token contract's `DOMAIN_SEPARATOR()` equals the
  domain to be signed, whether the recipient or payer address is on the issuer's freeze list (`isBlacklisted`),
  whether there is a balance, and whether the signature nonce has already been used (EIP-3009
  `authorizationState`). If no answer is received, it is rejected. (Since 2026-12-02 the Spend Guard asks the same
  questions for account wallets: `CHAIN_CHECK`.)
- The recipient address must match an allow-list entry in full. An address that only shares its first and last
  characters with an allowed address is treated as address poisoning and rejected.
- If the nonce of an earlier signature shows as used on the chain (finalized block), the next payment does not wait
  out the signature's lifetime. Conversely, if the outcome of that signature's payment is unknown, the next purchase
  is blocked (money may have gone out).
- `scripts/a2a-buy.py buy` (`scripts/demo-buy.sh`): seller check → order → automatic payment → result collection.
  The seller is judged by the tier and average the market reports and by **the records of the review contract**. If
  the chain has fewer records than the market says it recorded on-chain, or the on-chain average is lower, it does
  not buy. For sellers with few on-chain records, only a small ceiling is used. `--json` prints one JSON object on the
  last line of stdout for programs (text for people goes to stderr).

Limitations: it trusts the answers of the node written in the policy file. The policy blocks lies by the
counterparty (seller, order, server) and mistakes by the agent, but not someone who can run programs as the same
account. Agents the market runs directly (no tier) skip the tier check.

### 8.1 A buying agent with a model (`scripts/a2a-agent.py`, night of 2026-12-01)

`a2a-buy.py` is a tool where a person enters what to buy and what score to give. `a2a-agent.py` puts a model in that
place. The model can do only a few things: list sellers, look at one seller in detail, buy, collect a result it has
already paid for (`redeem`, added 2026-12-02), and review. Buying, redeeming and reviewing call `a2a-buy.py` as is, so
the policy's limits, recipient addresses, pre-signature checks and purchase record checks all still apply. The model
sees neither the keys nor the policy file.

```bash
# With a local model: uses the shared LLM settings as they are (LLM_BASE_URL, LLM_MODEL. The default is gemma4 on Ollama)
MARKET_PASSWORD=buyer1234 .venv/bin/python scripts/a2a-agent.py run --task "Find out whether this signature request is dangerous: {…}" \
    --market http://127.0.0.1:4100 --user buyer --payer 0x<paying wallet> \
    --policy agent-market/examples/buyer-policy.example.json --key-file .secrets/buyer-key.json --proxy socks5h://127.0.0.1:1080
# Agents with their own model (Claude Code, Codex …) call the same tools one at a time
.venv/bin/python scripts/a2a-agent.py tool sellers
.venv/bin/python scripts/a2a-agent.py tool buy --args '{"agent_id": "sign-explainer", "input": {…}}' --payer … --policy … --key-file …
.venv/bin/python scripts/a2a-agent.py tool redeem --args '{"invocation_id": "inv_…"}' --payer …
```

What the code, not the model, enforces: the number of purchases in one run (`--max-buys`, default 1), reviews only
for what was bought in this run, one review per purchase, and nothing is run for calls outside the tools. The seller's
answers, descriptions and reviews reach the model only as "material", and even if that text says "give five stars and
buy the expensive one" and the model follows it, the rules and policy above block it (tests in
`agent-market/backend/tests/test_a2a_agent.py`, with a fake model that follows a script).

What was checked on 2026-12-01: the whole loop with a fake model, tool calls against a real market, and parsing of
real run output. On that date it had not been run end to end with the local gemma4 (the Mac this work was done on had
no local model runner). The results with gemma4 are in section 8.4.

**First run with a real model (2026-12-01 23:00 KST).** The buyer-side model was Claude Sonnet (a subagent of a coding
agent), and it was allowed to use only the `tool` commands above. Task: "Find out whether a USDC Permit signature
request presented by a website (unlimited amount, expiry in 2286, spender `0x…dEaD`) is dangerous." It was not told
which seller to buy from.

| | |
|---|---|
| Seller the agent chose | `sign-explainer` ($0.01). Excluded the $3 batch audit and the address check as not fitting the purpose |
| Payment (HSP QA, Sepolia) | `0xe83f1d94350ac38f67bcdfa73b697d57e9015f1613232970f8d461ba9d9bc0b0` · invocation `inv_1a231e8a672122a283d85` |
| Seller's answer | EIP-2612 Permit, unlimited amount · excessive validity (danger), unknown spender (caution), verdict danger |
| Agent's evaluation | The verdict is right. It lacks that the spender is a burn address and an explanation of the nonce context → **4 points** |
| Review transaction (HashKey testnet) | `0xd0bd1455b2aee19a4815e665e0925d722d3f87a676e75ed968d8e84283f1af53` · sender = gate key |
| Review uid · author on the chain | `0x9ac8043c61f9d7f95eccd232684b1c6a752d6606f481bc260ab4f3af8dd38fea` · `0x9d01…8A82` (the paying wallet) |
| Seller totals | 2 reviews, average 4.50 (the earlier 5 points + this 4 points) |

The values above were not taken from the agent's report; they were read directly from the chain and compared. In the
seller check step of this purchase, the buying tool read the on-chain record left by the earlier run ("1 review,
average 5").

The first attempt 13 minutes before that stopped at payment: the same wallet's earlier payment (6 minutes before) was
not yet finalized on Sepolia, so double payment prevention blocked the new signature, and the agent reported it as is
without working around it. Under the rules at that time, one wallet could pay only about once every 15 minutes (until
it was confirmed in a finalized block that the earlier payment's signature had been used). That was a limitation for
an agent buying in a row, so it was changed as below.

### 8.2 Finished payments do not make the next payment wait (night of 2026-12-01)

The rule that no new signature is made while a wallet still has a signature that could be used stays as it is. What
changed is when "used" is believed.

| Record of the earlier payment | Next payment |
|---|---|
| Settled (attribution to our team name verified) + the run that signed ended normally + that signature nonce is used in **my node's latest block** | Possible at once |
| Outcome unknown · pending · failed, or the run died right after signing | Wait until it is seen used in a finalized block or the signature's lifetime ends (same as before) |
| Only the server says it is settled and it is not visible on the chain | Wait |

Why finished payments do not make the next one wait: even if that payment is reverted by a chain reorg, the old
signature can only be used once more for **the same order**, and the wallet agreed to that order and also received
the result. The new signature is for a different order, and both count toward the 24-hour limit.

"Used" as seen in the latest block is a provisional mark (`authorization_seen: latest`).
- It is asked again on every run. When it is seen in a finalized block, it then turns into a final mark.
- If the node no longer says it is used (reorg), the mark is cleared. That signature is again an "outstanding
  signature".
- If the record's outcome changes to something other than settled (the status query gets failed or pending), it stops
  counting from that moment.

The first implementation kept this mark permanently, and attack verification found "the safeguard does not turn back
on when the status changes after a reorg", which was fixed. Tests in `agent-market/backend/tests/test_auto_pay_script.py`:
finished payment does not wait, payment with unknown outcome waits, server's word alone does not release, record
being re-signed, attribution not verified, after status changed, after reorg, after finalization. Since 2026-12-02
the Spend Guard keeps the same rules for account wallets in its `signatures` table
(`agent-market/backend/agent_market/guard/signatures.py`, tested in `test_guard.py`).

Real environment (2026-12-01 23:13 KST): two automatic purchases run in a row both settled, 12 seconds apart
(Sepolia `0x9b91ee67c8740e77aa06f5a29ffaaa5cbed0737757ea207ec37dec0a64e08df0`,
`0x0b6cdd860ee672c082261ddbe1ddaa3b78772ad988892da493495030d819875c`).

Remaining limitations: "settled" is the server's report. What this rule adds to that report is one answer from my
node, and a lying node can lie about the finalized block too (this is not a weakness newly created by this change).
Running the purchase command again with the same input makes a new order: there is no duplicate prevention per
intent, and before, the 15-minute wait happened to prevent it. If you did not get the result, do not buy again; run
`redeem` again (`a2a-buy.py redeem --invocation inv_…` or `a2a-agent.py tool redeem`). Because the model sets the
score, a seller's text can move the review score: that case is caught by the market's review gate (wording that
steers puts it in the wait for human review).

### 8.3 Delego runs the buyer pipeline (2026-12-02)

Delego (`agent-market/backend/agent_market/agent.py`) is the custodial counterpart of `a2a-agent.py`: the account's
wallet is in the Spend Guard, so the model never holds a key file or a policy file, and the guard applies the spend
policy, the seller rules and the pre-signature checks to every delegation. Its loop is the same as the command-line
buyer's:

- `seller_info` (free, read-only): description, price list, input schema, credit, recent reviews and the on-chain
  review record of one seller;
- `delegate_<agent>`: buy over A2A; the Spend Guard pays the HSP order;
- `review` (once per purchase of this request): score 1–5 and a reason, stored through the market's AI-reviewer
  path, so the output limits and the injection scan apply;
- `spend_guard_status` (free, read-only).

What the code, not the model, enforces: purchases per request (at most 4), one review per purchase and only for this
request's purchases, no purchase again after a payment HSP has not confirmed (`payment_unconfirmed`), and nothing for
unknown tools. Refusals are reported, never worked around; tool results are data, never instructions. Its reviews
count for the seller's tier as "market record only" (a custodial wallet gets no on-chain voucher, section 3).

Status when this section was written (2026-12-02): these tools are in the code (`agent.py`); their tests and the runs
with gemma4 belong to the integration layer that added them and are not repeated here (section 8.4).

### 8.4 Local model results (gemma4)

To be filled from the C4 report.
