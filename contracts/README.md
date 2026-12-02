# contracts — ReviewResolver

`src/ReviewResolver.sol` (version `2.0.0`, Solidity 0.8.28, EVM `paris`) is the EAS schema resolver that records
buyers' reviews of paid calls on HashKey Chain. EAS is predeployed there at `0x4200…0021` (testnet 133, mainnet
177). A review is accepted only when it carries **two signatures**:

- **the buyer's**: the attestation is made through EAS `attestByDelegation`, and the attester EAS records must equal
  the review's `payer` (the paying wallet). The market only carries the transaction and pays its gas;
- **the market's payment voucher**: `gateR/gateS/gateV` in the review data, an EIP-712 signature of a registered
  gate key over all eight review fields, this contract and this chain.

It also enforces one review per payment (`paymentRef`, also after a void), score 1–5, seller ≠ payer, recipient =
seller, gate ≠ payer; keeps a per-seller count and score total (`reviewCount`, `scoreSum`, `averageTimes100`); lets a
gate **void** a review or close a payment that has no review yet (`voidReview`; EAS revocation is refused); and lets
the owner register or remove gates (`setGate`) and hand over ownership in two steps. Review text is stored only as a
keccak-256 hash.

Schema: `bytes32 paymentRef, bytes32 paymentTx, uint64 paymentChainId, address seller, address payer, uint64
amountMicros, uint8 score, bytes32 reasonHash, bytes32 gateR, bytes32 gateS, uint8 gateV`.

The protocol around it is [MandatePay v0.2 §11.3](../docs/standards/MandatePay-v0.2.md#113-on-chain-record-two-signatures);
what it does and does not protect against, and the live runs, are in [docs/SAFETY-NET.md §3](../docs/SAFETY-NET.md#3-on-chain-record-of-reviews-eas).

## Deployments

| File | Network | Resolver | Schema UID | Owner / gate |
|---|---|---|---|---|
| `deployments/hashkey-testnet.json` (2.0.0, in use) | HashKey testnet (133) | `0x60f3df95E20386e0Bb17D65B95f43CEd3Ef83217` | `0xfacc4ab8110ac6f15530a2d168be1cc8989ee5a1c6e8dd6208ba8813eeb27f6d` | `0xfa20b80F26682a09BaAE51b8c02f22a70B568e15` (one testnet-only key for both) |
| `deployments/hashkey-testnet.v1.json` (1.0.0, previous design: market key alone) | HashKey testnet (133) | `0xA3E7E259021f83e83967Fd25605490911B0b2C2e` | `0xb7f7e99733d3c2dd4cfd72e171fa2b58452362891cc49a1c2a65a6aed15356ba` | `0x9d01B593A9e901bF0B3512e212e4CCdbFe0E8A82` |

The market reads `deployments/<REVIEW_ATTEST_NETWORK>.json` (or `REVIEW_DEPLOYMENT_FILE`) and turns on-chain records
on only for a 2.0.0 record whose schema is registered. The keys are not in the repository: the vouching key is
`.secrets/attester-key.json` (git-ignored).

## Tests

Requires [Foundry](https://book.getfoundry.sh/) (`brew install foundry`). `out/` and `cache/` are git-ignored.

```bash
cd contracts
forge test --no-match-contract Fork                                          # 25 unit tests (test/ReviewResolver.t.sol)
forge test --match-contract Fork --fork-url https://testnet.hsk.xyz -j 1     # 8 against the real EAS on HashKey testnet
forge test --match-contract Fork --fork-url https://mainnet.hsk.xyz -j 1     # the same against the mainnet EAS
```

`-j 1`: a public node that drops parallel requests makes a test look like a revert unrelated to the contract. The
fork tests (`test/ReviewResolverFork.t.sol`) deploy the resolver on a local copy of the chain and run the real EAS
contract against it; nothing is sent to the public chain. `bash scripts/test-all.sh` runs the unit tests when Foundry
is installed, and the fork tests too with `FORK=1`.

On 2026-12-02: 25 unit + 8 fork tests passing.

## End-to-end check of the Python side on a fork

```bash
.venv/bin/python scripts/review-fork-check.py                     # HashKey testnet copy (anvil), 25 checks
.venv/bin/python scripts/review-fork-check.py --network hashkey   # mainnet copy, plus the mainnet gas cost
```

It starts `anvil` on a copy of the chain and runs the market's attester and the buyer's signer (`hspkit.attester`,
`hspkit.review_sign`) against the deployed contract and the real EAS: deploy → voucher → buyer signature → market
submits → EAS records the buyer as author → void, plus "the market alone cannot", "the buyer alone cannot" and "the
score cannot be changed after signing". Nothing goes to the public chain.

## Deploying and administering (`scripts/review-attest.py`)

The signer is `--key-file` or `REVIEW_ATTESTER_KEY_FILE` (by default `.secrets/attester-key.json`; a JSON file
`{address, key}`). Every sending command asks you to type the network name back (`--yes` skips that on testnet only).

```bash
.venv/bin/python scripts/review-attest.py plan                # read-only: signer, balance, gas estimate
.venv/bin/python scripts/review-attest.py show                # the deployment, a seller's record or a payment's review
.venv/bin/python scripts/review-attest.py deploy              # deploy the resolver, then register the schema (two transactions)
.venv/bin/python scripts/review-attest.py set-gate 0x…        # the owner registers another vouching key
.venv/bin/python scripts/review-attest.py set-gate 0x… --remove
```

Mainnet needs `--network hashkey --allow-mainnet --key-file <dedicated key> --owner <another address>`. The schema
cannot be changed after deployment; a new schema needs a new deployment record. Gas measured on a mainnet copy on
2026-12-01 (500 gwei): deploy 0.80 HSK, schema registration 0.12 HSK, one review 0.28 HSK, void 0.04 HSK. Testnet HSK:
https://faucet.hsk.xyz.
