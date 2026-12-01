#!/usr/bin/env python3
"""The market's attester code against the contract we really deployed, on a local copy (fork) of HashKey testnet.

    .venv/bin/python scripts/review-fork-check.py        # needs anvil (Foundry) and the deployment record

Nothing here reaches the public chain: anvil copies the testnet state and every transaction stays on this machine.
On the copy, the owner adds a throwaway key as attester, a payment is made in wrapped HSK, and then the same
ReviewAttester the market uses writes a review, is asked again, and revokes it.
"""
import asyncio
import json
import subprocess
import sys
import time
from pathlib import Path

import httpx
from eth_abi import decode, encode
from eth_account import Account
from eth_utils import keccak, to_checksum_address
from hspkit.attestation import EAS_ADDRESS, decode_review
from hspkit.attester import REVOKED_UID, ZERO_UID, AttestError, ReviewAttester

FORK, PORT = "https://testnet.hsk.xyz", 8546
RPC = f"http://127.0.0.1:{PORT}"
ROOT = Path(__file__).resolve().parent.parent
DEPLOYMENT = json.loads((ROOT / "contracts" / "deployments" / "hashkey-testnet.json").read_text(encoding="utf-8"))
RESOLVER, OWNER = DEPLOYMENT["resolver"], DEPLOYMENT["owner"]
WRAPPED = "0x4200000000000000000000000000000000000006"  # OP-stack wrapped native token (an ERC-20)
# anvil's published development keys: they hold nothing anywhere but on a local anvil chain
ATTESTER_KEY = "0xac0974bec39a17e36ba4a6b4d238ff944bacb478cbed5efcae784d7bf4f2ff80"
PAYER_KEY = "0x59c6995e998f97a5a0044966f0945389dc9e86dae88c7a8412f4603b6b78690d"
ATTESTER, PAYER = Account.from_key(ATTESTER_KEY).address, Account.from_key(PAYER_KEY).address
SELLER, TREASURY = "0x3C44CdDdB6a900fa2b585dd299e03d12FA4293BC", "0xCDd6c69e04C8FE14877102A201037DCda3AAe092"
_id = 0


def rpc(method, params):
    global _id
    _id += 1
    r = httpx.post(RPC, json={"jsonrpc": "2.0", "id": _id, "method": method, "params": params}, timeout=30).json()
    if r.get("error"):
        raise RuntimeError(f"{method}: {r['error']}")
    return r["result"]


def call(to, sig, types=(), args=(), out=("uint256",)):
    data = "0x" + (keccak(text=sig)[:4] + encode(list(types), list(args))).hex()
    return decode(list(out), bytes.fromhex(rpc("eth_call", [{"to": to, "data": data}, "latest"])[2:]))


def send(key, to, data="0x", value=0):
    sender = Account.from_key(key).address
    tx = {"chainId": 133, "to": to, "data": data, "value": value, "gas": 300_000,
          "gasPrice": int(rpc("eth_gasPrice", []), 16), "nonce": int(rpc("eth_getTransactionCount", [sender, "pending"]), 16)}
    h = rpc("eth_sendRawTransaction", ["0x" + bytes(Account.sign_transaction(tx, key).raw_transaction).hex()])
    return mined(h)


def mined(h):
    for _ in range(50):
        receipt = rpc("eth_getTransactionReceipt", [h])
        if receipt:
            assert int(receipt["status"], 16) == 1, (h, receipt)
            return h
        time.sleep(0.2)
    raise RuntimeError(f"not mined: {h}")


def check(name, ok, detail=""):
    print(f" {'OK  ' if ok else 'FAIL'} {name}" + (f": {detail}" if detail else ""))
    if not ok:
        raise SystemExit(1)


async def main():
    check("fork is chain 133 and holds our contract", int(rpc("eth_chainId", []), 16) == 133
          and len(rpc("eth_getCode", [RESOLVER, "latest"])) > 2, f"resolver {RESOLVER}")
    at = ReviewAttester(DEPLOYMENT, RPC, lambda: ATTESTER_KEY, receipt_wait=10, poll=0.2)
    review = dict(ref="inv_forkcheck01", payment_chain_id=133, seller=SELLER, payer=PAYER, amount_usd="1.10", score=4,
                  reason="묶음 감사가 위험한 서명을 골라냈다")

    # 1. a key the owner has not registered cannot write
    try:
        await at.attest(**review, payment_tx="0x" + "ab" * 32)
        check("an unregistered key is refused by the resolver", False)
    except AttestError as e:
        check("an unregistered key is refused by the resolver", True, str(e)[:70])

    # 2. the owner registers it (on the copy only: the owner is impersonated, which no public chain allows)
    for addr in (ATTESTER, PAYER):
        rpc("anvil_setBalance", [addr, hex(10**18)])
    rpc("anvil_impersonateAccount", [OWNER])
    data = "0x" + (keccak(text="setAttester(address,bool)")[:4] + encode(["address", "bool"], [ATTESTER, True])).hex()
    mined(rpc("eth_sendTransaction", [{"from": OWNER, "to": RESOLVER, "data": data, "gas": hex(100_000)}]))
    rpc("anvil_stopImpersonatingAccount", [OWNER])
    check("owner added the test attester", call(RESOLVER, "isAttester(address)", ["address"], [ATTESTER], ["bool"])[0])

    # 3. a payment: the payer wraps HSK and sends 1.1 of it to the treasury (a real ERC-20 Transfer event)
    rpc("anvil_setBalance", [PAYER, hex(5 * 10**18)])
    send(PAYER_KEY, WRAPPED, "0x" + keccak(text="deposit()")[:4].hex(), value=2 * 10**18)
    amount = 11 * 10**17
    pay_tx = send(PAYER_KEY, WRAPPED, "0x" + (keccak(text="transfer(address,uint256)")[:4]
                                              + encode(["address", "uint256"], [TREASURY, amount])).hex())
    ok, why, later = await at.payment_settled(pay_tx, 133, PAYER, TREASURY, WRAPPED)
    check("the payment is found on-chain as the payer's transfer to the treasury", ok, pay_tx[:18] + "…")
    check("another payer's claim on that transaction is refused", not (await at.payment_settled(pay_tx, 133, SELLER, TREASURY, WRAPPED))[0])
    check("another token's claim is refused", not (await at.payment_settled(pay_tx, 133, PAYER, TREASURY, RESOLVER))[0])
    check("a made-up hash is 'not there (yet)'", (await at.payment_settled("0x" + "ab" * 32, 133, PAYER))[1:] ==
          ("체인 133 에 그 결제 거래가 없습니다", True))

    # 4. the market's attester writes the review; the hash is handed over before sending
    announced = []
    out = await at.attest(**review, payment_tx=pay_tx, on_sent=announced.append)
    check("review written, uid read back from the resolver", out["uid"] not in (ZERO_UID, REVOKED_UID) and announced == [out["tx_hash"]],
          f"uid {out['uid'][:18]}…")
    (att,) = call(EAS_ADDRESS, "getAttestation(bytes32)", ["bytes32"], [bytes.fromhex(out["uid"][2:])],
                  ["(bytes32,bytes32,uint64,uint64,uint64,bytes32,address,address,bool,bytes)"])
    fields = decode_review(att[9])
    check("EAS holds it under our schema, for the seller, by our attester",
          "0x" + att[1].hex() == DEPLOYMENT["schema_uid"] and to_checksum_address(att[6]) == to_checksum_address(SELLER)
          and to_checksum_address(att[7]) == ATTESTER)
    check("the record names the payment", fields["payment_tx"] == pay_tx and fields["payment_chain_id"] == 133
          and fields["payer"] == PAYER and fields["amount_micros"] == 1_100_000 and fields["score"] == 4,
          f"amount {fields['amount_micros']} micros, score {fields['score']}")
    check("the review text is on-chain only as its hash", fields["reason_hash"] == "0x" + keccak(text=review["reason"]).hex())
    count, avg = call(RESOLVER, "reviewCount(address)", ["address"], [SELLER], ["uint64"])[0], \
        call(RESOLVER, "averageTimes100(address)", ["address"], [SELLER])[0]
    check("the resolver counts it for the seller", (count, avg) == (1, 400), f"count {count}, average {avg / 100}")

    # 5. asked again: nothing is sent; a second review of the same payment is impossible
    nonce = rpc("eth_getTransactionCount", [ATTESTER, "latest"])
    again = await at.attest(**{**review, "score": 1}, payment_tx=pay_tx)
    check("asking again returns the same record and sends nothing",
          again == {"uid": out["uid"], "tx_hash": ""} and rpc("eth_getTransactionCount", [ATTESTER, "latest"]) == nonce)

    # 6. the operator withdraws it: revoked on-chain, the payment stays closed
    rv = await at.revoke(review["ref"])
    check("revoked", await at.review_state(review["ref"]) == REVOKED_UID and bool(rv["tx_hash"]), rv["tx_hash"][:18] + "…")
    check("counts go back", call(RESOLVER, "reviewCount(address)", ["address"], [SELLER], ["uint64"])[0] == 0)
    try:
        await at.attest(**review, payment_tx=pay_tx)
        check("a revoked payment cannot be reviewed again", False)
    except AttestError as e:
        check("a revoked payment cannot be reviewed again", True, str(e)[:40])


def public_chain_untouched() -> bool:
    """The throwaway attester exists only on the local copy: the real testnet still does not know it."""
    data = "0x" + (keccak(text="isAttester(address)")[:4] + encode(["address"], [ATTESTER])).hex()
    r = httpx.post(FORK, json={"jsonrpc": "2.0", "id": 1, "method": "eth_call",
                               "params": [{"to": RESOLVER, "data": data}, "latest"]}, timeout=20).json()
    return int(r["result"], 16) == 0


if __name__ == "__main__":
    anvil = subprocess.Popen(["anvil", "--fork-url", FORK, "--port", str(PORT), "--silent"], stdout=subprocess.DEVNULL,
                             stderr=subprocess.DEVNULL)
    try:
        for _ in range(60):
            try:
                rpc("eth_chainId", [])
                break
            except Exception:  # noqa: BLE001
                time.sleep(0.5)
        asyncio.run(main())
        check("the public testnet was not touched", public_chain_untouched(), "the test attester exists only on the local copy")
        print("all checks passed")
    finally:
        anvil.terminate()
        anvil.wait(timeout=10)
    sys.exit(0)
