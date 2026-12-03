# Hand-over: Spend Guard safety batch (branch `fix/guard-safety-batch`, 2026-12-03)

For whoever works on `main` next, person or coding agent. Read this before merging the branch or changing
`agent_market/guard/`, the refund code in `market.py` / `mcp_rail.py`, or `hspkit/chain.py`.

**Status: merged into `main` on 2026-12-03.** Summary: three safety commits on top of the integrated `main`
(`9901d11`). The payment flow and the screens are unchanged; the changes close paths where money could go out
twice or stay locked for ever. Default behaviour is the same (the new policy values default to the earlier
constants). The checks to run are `SKIP_LLM=1 bash scripts/test-all.sh` and `feature_check.py --offline --no-llm`.
The reasoning is in `docs/SAFETY-NET.md`, section 7, under the entries for the night of 2026-12-02 and for 2026-12-03.

## 1. What is on the branch

| Commit | Subject | In one line |
|---|---|---|
| `44bc12f` | Payments HSP no longer answers about, by-hand refunds, demo-seller seeding | The guard closes its own unconfirmed payments on what the chain shows; a refund on its way cannot be marked "sent by hand"; demo data is not attached to accounts the seeding did not make; a signed transfer authorization is not returned |
| `aa7baed` | A refund asked for after the order's time is checked on the payment chain | When HSP answers `10003 payment timeout`, the guard verifies the refund against the payment transaction instead of refusing it |
| (third commit) | The quote fee cap is the owner's setting, and five smaller fixes | `max_quote_fee_usd` in the policy; refund credit dated like the payment; tool definitions compared again; migration once; "expired unused" only from a block past the deadline |

Base: `main` at `9901d11`. No dependency was added or changed. No database table was dropped or renamed.

## 2. How to check it

```bash
SKIP_LLM=1 bash scripts/test-all.sh
```

```bash
.venv/bin/python agent-market/scripts/feature_check.py --offline --no-llm
```

Expected on this branch: ruff and typecheck clean, the front end builds, hspkit 333 passed, agent-market 367 passed
(7 LLM tests deselected), attack demo 18 of 18, contracts 25 passed, feature check 122 PASS · 0 FAIL · 6 SKIP.
On macOS with Homebrew libraries add `DYLD_FALLBACK_LIBRARY_PATH=/opt/homebrew/lib`.

The LLM tests (`FORK`/gemma4) were not run on the machine this was written on (no Ollama there). Run them where
the model is installed.

## 3. Behaviour that changed (what other code may notice)

Payments (`guard/service.py`)

- `_reconcile_payments`: an `HspMcpError` of kind `tool` about one order is an answer, not "HSP unreachable". The
  decision is then closed by `_close_unanswered_payment`: signature used in a finalized block → `executed`,
  `pay_outcome = "settled"`, `payment.confirmed_by = "chain"`; past its deadline and unused → `failed`, budget
  released; otherwise left `unconfirmed`. The decision detail page shows a different title for `confirmed_by: chain`.
- `_expected_for` takes the quote fee cap from the wallet's policy (`max_quote_fee_usd`, default `"0.50"`, the old
  constant). `wallet_view` fills the default for a policy stored before the field existed.
- `_tool_checks`: a passing comparison is repeated at a payment more than `TOOL_PINS_RECHECK_SEC` (600) later. A
  failed comparison is never overwritten by a later passing one.

Treasury transfers (`guard/service.py`)

- `decision_view` returns `"signature": "held by the guard"` for transfers. Do not put the real value back: an
  unsent authorization is usable by anyone for 15 minutes.
- Refund reference check (`_check_reference`, purpose `refund`):
  - HSP still answers → as before, plus the guard writes `context.reference.payment_tx` (the payment's transaction).
    A caller's `payment_tx` is dropped before the check.
  - HSP answers `PAYMENT_TIMEOUT` (10003) → `_check_refund_on_chain`: needs `reference.tx_hash`; the receipt must be
    successful, in a finalized block, and show the rail token moving from the refund's recipient to the wallet the
    refund is sent from; the amount is capped by what that transaction moved minus refunds already counted by flow
    id or by `payment_tx`; refused when an earlier refund to the same address has no `payment_tx`.
- `_credit_refund` writes the credit row with the original payment's `created_at`.
- `_transfer_outcome` / `_reconcile_transfers` use `_used_and_dead`: "expired"/"reverted" (unused) is concluded
  only at a block whose timestamp is past `validBefore`, and "used" is read at that block number. A record without
  `validBefore` is never called dead (before: `_reconcile_transfers` called it expired at once).
- `_migrate_policies`: the 300 → 3600 signature-validity migration runs once per `guard.db`
  (`PRAGMA user_version = 1`). The network migration runs at every start, as before.

Market (`market.py`, `mcp_rail.py`, `demo_sellers.py`)

- An invocation's `refund.status` has two more values: `"sending"` (written in the same update as
  `status = "failed"`) and `"unknown"` (the guard gave no answer about the refund). Clients that switch on the
  status should treat both as "do not refund by hand yet".
- `mark_refund_sent` (admin "refunded by hand"): accepts `manual` at once; accepts `sending` / `unknown` / missing
  only when the call ended more than `REFUND_BY_HAND_AFTER_SEC` (20 minutes) ago; otherwise 409
  `not_a_manual_refund`.
- `refund_call` passes the order's `tx_hash` to the guard (`runtime.refund` → `reference.tx_hash`).
- Demo sellers: table `demo_seed` remembers the accounts the seeding made. A demo seller's name or a demo agent's
  id that somebody else registered first gets no demo agent, no endpoint secret, no seed review. For a long-lived
  deployment set `DEMO_ENDPOINT_SECRET`.

Policy (`hspkit/policy.py`, `guard_routes.py`, front end)

- `SpendPolicy.max_quote_fee_usd: str = "0.50"`; editable through `PUT /api/v1/me/policy`; field "Quote fee cap" in
  the Spend Guard console's policy editor (`components/guard/PolicyEditor.tsx`). `0` refuses every real HSP payment
  (HSP quotes 0.02% to 0.04% above the price). The Delego "Spend policy" studio page does not show this field.

hspkit (`chain.py`, `chain_fake.py`, `runtime.py`)

- New: `chain.transferred(receipt, token, sender, recipient)`, `ChainClient.finalized_block()`,
  `ChainClient.latest_block()` (number, timestamp).
- `FakeChainNode`: `record_transfer(tx_hash, sender, recipient, units, ok=True)`, `final_lag`, `behind_sec`, and a
  `timestamp` in `eth_getBlockByNumber`.

## 4. Rules these changes rely on (please keep them)

1. A reverted or lost transfer is not "nothing moved" until its authorization is dead **and** unused, judged at a
   block past the deadline. Until then the decision stays `unconfirmed` and its budget stays reserved.
2. "No answer" is never read as "not paid" or "not sent". After a signature has gone out the state is unknown until
   HSP or the chain says otherwise.
3. Money is refunded only to the address it came from, at most what came in, and each refund is counted against
   the payment (by flow id and by payment transaction). Where the guard cannot count, it refuses and a person
   decides.
4. Verification notes (`payment_tx`, `confirmed_by`) are written by the guard only, never taken from the request.
5. A signed authorization that was not sent is a secret until it expires.
6. Seed or demo data is attached only to rows the seeding created.
7. Tests with the fake HSP must also cover what real HSP does differently: it quotes slightly above the price on
   every payment, and it stops answering about an order after its time.

## 5. Configuration notes

- `HSP_MCP_PAY_TO` set to an address whose key the market does not hold (the demo setup: the team's receiving
  address): payments never reach the custodial treasury, refunds are the operator's (`manual`) as before, and the
  chain check of late refunds is never used.
- `HSP_MCP_PAY_TO` empty (custodial treasury): payments go from the payer straight to the treasury (seen on two
  real Sepolia settlements: one `Transfer` log, payer → receiving address, for the quoted amount), and late
  refunds are checked on the chain.
- The chain check needs `PAYMENT_RPC_URL` to answer `eth_getBlockByNumber("finalized")`. A node without that tag
  makes late refunds fail closed (refused with the reason in `REFERENCE_CHECK`).

## 6. Not done, and known limits

- The "block past the deadline" rule is applied to treasury transfers, not to payments (`_unused_on_chain`): a
  lagging node can release the budget of a payment that did settle. Nothing is sent twice by that.
- A reorganisation that replaces the block used for "expired unused" is not covered.
- The CLI (`scripts/hsp-mcp-pay.py --payer <guard wallet>`) and the guard keep separate records of live
  signatures. Pay from a guard wallet through the guard.
- Delego's review after a purchase is written by the model that read the seller's answer; it counts toward the
  market's tier (it is not put on chain).
- A refund the operator sent by hand outside the guard is not on the guard's record.
- The late-refund path was tested against the fake chain and against the shape of real receipts (read-only). It
  was not run end to end on testnet: that needs a custodial treasury that received a real payment and an order
  older than HSP's answer window.
- Mainnet: nothing here was run on mainnet. `find_token` still accepts testnets only.

## 7. If something fails after the merge

- A late refund answers 403 `REFERENCE_CHECK` with "names no payment transaction": the caller did not pass
  `reference.tx_hash` (the market does; a custom caller must).
- … "kept without its payment transaction": an earlier refund to that address was recorded before `aa7baed`. Send
  this one by hand and record it with the admin "refunded by hand" action.
- … "not in a finalized block yet": ask again in a few minutes.
- Every payment blocked with `TYPED_DATA_AMOUNT_OVER`: the wallet's `max_quote_fee_usd` is below what HSP adds
  (set it back to `0.50`, or to a few cents).
- Every payment blocked by the tool-definition check after it had been passing: HSP changed a tool definition.
  Compare with `hspkit.hsp_mcp_checks.HSP_QA_TOOL_PINS`, review, update the pins, restart.
