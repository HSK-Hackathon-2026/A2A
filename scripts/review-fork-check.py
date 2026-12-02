#!/usr/bin/env python3
"""The market's review code against the real EAS, on a local copy (fork) of HashKey Chain.

    .venv/bin/python scripts/review-fork-check.py                      # a copy of the testnet
    .venv/bin/python scripts/review-fork-check.py --network hashkey    # a copy of the mainnet

Needs anvil (Foundry) and a built contract (``forge build`` in contracts/). Nothing here reaches the public chain:
anvil copies its state and every transaction stays on this machine. On the copy the resolver is deployed and its
schema registered, a payment is made in wrapped HSK, the gate vouches for a review of it, the buyer signs, the
gate carries it to EAS, and the review is voided. Along the way: what the market cannot do without the buyer,
what the buyer cannot do without the market, and what each step costs in gas at the public chain's price.
"""
import argparse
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
from hspkit.attestation import (
    EAS_ADDRESS,
    REVIEW_NETWORKS,
    REVIEW_SCHEMA,
    SCHEMA_REGISTRY_ADDRESS,
    attest_by_delegation_calldata,
    attest_digest,
    decode_review,
    eas_domain,
    parse_signature,
    register_calldata,
    review_data,
    review_facts,
    schema_uid,
    sign_digest,
    signature_hex,
    voucher_digest,
)
from hspkit.attester import RESOLVER_VERSION, VOIDED_UID, ZERO_UID, AttestError, AttestStale, ReviewAttester

PORT = 8546
RPC = f"http://127.0.0.1:{PORT}"
ROOT = Path(__file__).resolve().parent.parent
ARTIFACT = ROOT / "contracts" / "out" / "ReviewResolver.sol" / "ReviewResolver.json"
WRAPPED = "0x4200000000000000000000000000000000000006"  # OP-stack wrapped native token (an ERC-20)
# anvil's published development keys: they hold nothing anywhere but on a local anvil chain
GATE_KEY = "0xac0974bec39a17e36ba4a6b4d238ff944bacb478cbed5efcae784d7bf4f2ff80"
PAYER_KEY = "0x59c6995e998f97a5a0044966f0945389dc9e86dae88c7a8412f4603b6b78690d"
GATE, PAYER = Account.from_key(GATE_KEY).address, Account.from_key(PAYER_KEY).address
SELLER, OWNER = "0x3C44CdDdB6a900fa2b585dd299e03d12FA4293BC", "0x90F79bf6EB2c4f870365E785982E1f101E93b906"
TREASURY = "0xCDd6c69e04C8FE14877102A201037DCda3AAe092"
CHAIN = 0
_id = 0
gas_used: dict[str, int] = {}


def rpc(method, params, url=RPC):
    global _id
    _id += 1
    r = httpx.post(url, json={"jsonrpc": "2.0", "id": _id, "method": method, "params": params}, timeout=30).json()
    if r.get("error"):
        raise RuntimeError(f"{method}: {r['error']}")
    return r["result"]


def call(to, sig, types=(), args=(), out=("uint256",)):
    data = "0x" + (keccak(text=sig)[:4] + encode(list(types), list(args))).hex()
    return decode(list(out), bytes.fromhex(rpc("eth_call", [{"to": to, "data": data}, "latest"])[2:]))


def send(key, to, data="0x", value=0, gas=300_000):
    sender = Account.from_key(key).address
    tx = {"chainId": CHAIN, "data": data, "value": value, "gas": gas,
          "gasPrice": int(rpc("eth_gasPrice", []), 16), "nonce": int(rpc("eth_getTransactionCount", [sender, "pending"]), 16)}
    if to:
        tx["to"] = to
    return mined(rpc("eth_sendRawTransaction", ["0x" + bytes(Account.sign_transaction(tx, key).raw_transaction).hex()]))


def mined(h):
    for _ in range(100):
        receipt = rpc("eth_getTransactionReceipt", [h])
        if receipt:
            assert int(receipt["status"], 16) == 1, (h, receipt)
            return receipt
        time.sleep(0.2)
    raise RuntimeError(f"not mined: {h}")


def check(name, ok, detail=""):
    print(f" {'OK  ' if ok else 'FAIL'} {name}" + (f": {detail}" if detail else ""))
    if not ok:
        raise SystemExit(1)


def refused(calldata, sender, to=EAS_ADDRESS) -> bool:
    """Would the chain take this call? Asked the way a wallet asks before sending."""
    try:
        rpc("eth_estimateGas", [{"from": sender, "to": to, "data": calldata}])
        return False
    except RuntimeError:
        return True


def deploy() -> dict:
    code = json.loads(ARTIFACT.read_text(encoding="utf-8"))["bytecode"]["object"]
    receipt = send(GATE_KEY, None, code + encode(["address", "address", "address"], [EAS_ADDRESS, OWNER, GATE]).hex(), gas=3_000_000)
    resolver = to_checksum_address(receipt["contractAddress"])
    gas_used["deploy contract"] = int(receipt["gasUsed"], 16)
    gas_used["register schema"] = int(send(GATE_KEY, SCHEMA_REGISTRY_ADDRESS, register_calldata(resolver), gas=600_000)["gasUsed"], 16)
    return {"network": "fork", "chain_id": CHAIN, "resolver": resolver, "schema_uid": schema_uid(REVIEW_SCHEMA, resolver),
            "resolver_version": RESOLVER_VERSION, "register_tx": "fork"}


def buyer_signs(ticket: dict, dep: dict, review: dict) -> str:
    """What a careful buyer does with a ticket: rebuild the message from its own values and sign that."""
    fields = decode_review(bytes.fromhex(ticket["data"][2:]))
    assert fields["payer"] == PAYER and fields["score"] == review["score"]
    assert fields["reason_hash"] == "0x" + keccak(text=review["reason"]).hex()
    digest = attest_digest(chain_id=CHAIN, attester=PAYER, schema=schema_uid(REVIEW_SCHEMA, dep["resolver"]),
                           recipient=fields["seller"], data=bytes.fromhex(ticket["data"][2:]), nonce=ticket["nonce"],
                           deadline=ticket["deadline"])
    assert "0x" + digest.hex() == ticket["digest"], "the market's digest is not the one the buyer computes"
    return signature_hex(sign_digest(PAYER_KEY, digest))


async def main():
    check(f"fork is chain {CHAIN} and has EAS at the predeploy address", len(rpc("eth_getCode", [EAS_ADDRESS, "latest"])) > 2)
    check("EAS signs under the domain this code assumes",
          call(EAS_ADDRESS, "getDomainSeparator()", out=["bytes32"])[0] == eas_domain(CHAIN))
    for addr in (GATE, PAYER):
        rpc("anvil_setBalance", [addr, hex(50 * 10**18)])
    dep = deploy()
    resolver = dep["resolver"]
    check("resolver deployed, schema registered under the uid computed off-chain",
          "0x" + call(resolver, "schemaUid()", out=["bytes32"])[0].hex() == dep["schema_uid"]
          and call(resolver, "isGate(address)", ["address"], [GATE], ["bool"])[0], f"resolver {resolver}")
    at = ReviewAttester(dep, RPC, lambda: GATE_KEY, receipt_wait=20, poll=0.2)

    # 1. a payment: the payer wraps HSK and sends 1.1 of it to the treasury (a real ERC-20 Transfer event)
    send(PAYER_KEY, WRAPPED, "0x" + keccak(text="deposit()")[:4].hex(), value=2 * 10**18)
    pay_tx = send(PAYER_KEY, WRAPPED, "0x" + (keccak(text="transfer(address,uint256)")[:4]
                                              + encode(["address", "uint256"], [TREASURY, 11 * 10**17])).hex())["transactionHash"]
    ok, _why, _later = await at.payment_settled(pay_tx, CHAIN, PAYER, TREASURY, WRAPPED)
    check("the payment is found on-chain as the payer's transfer to the treasury", ok, pay_tx[:18] + "…")
    check("another payer's claim on that transaction is refused", not (await at.payment_settled(pay_tx, CHAIN, SELLER, TREASURY, WRAPPED))[0])
    review = dict(ref="inv_forkcheck01", payment_tx=pay_tx, payment_chain_id=CHAIN, seller=SELLER, payer=PAYER,
                  amount_usd="1.10", score=4, reason="The batch audit picked out the dangerous signature")

    # 2. the gate vouches; the buyer checks the ticket and signs
    ticket = await at.ticket(**review, now=time.time())
    signature = buyer_signs(ticket, dep, review)
    signed = dict(ref=review["ref"], data=ticket["data"], payer=PAYER, nonce=ticket["nonce"], deadline=ticket["deadline"])

    # 3. what the market cannot do alone
    forged = signature_hex(sign_digest(GATE_KEY, bytes.fromhex(ticket["digest"][2:])))
    try:
        await at.attest(**signed, signature=forged, now=time.time())
        check("the gate's own signature does not pass as the buyer's", False)
    except AttestError as e:
        check("the gate's own signature does not pass as the buyer's", True, str(e)[:40])
    raw = bytes.fromhex(ticket["data"][2:])
    check("sent anyway, EAS itself refuses it",
          refused(attest_by_delegation_calldata(dep["schema_uid"], SELLER, raw, parse_signature(forged), PAYER, ticket["deadline"]), GATE))
    five = review_facts(**{**review, "score": 5})
    swapped = review_data(five, sign_digest(GATE_KEY, voucher_digest(five, resolver, CHAIN)))
    check("the buyer's signature does not carry another score, even with a real voucher for it",
          refused(attest_by_delegation_calldata(dep["schema_uid"], SELLER, swapped, parse_signature(signature), PAYER, ticket["deadline"]), GATE))

    # 4. what the buyer cannot do alone: a voucher it made itself, sent by itself
    own = review_data(review_facts(**review), sign_digest(PAYER_KEY, voucher_digest(review_facts(**review), resolver, CHAIN)))
    direct = "0x" + (keccak(text="attest((bytes32,(address,uint64,bool,bytes32,bytes,uint256)))")[:4] + encode(
        ["(bytes32,(address,uint64,bool,bytes32,bytes,uint256))"],
        [(bytes.fromhex(dep["schema_uid"][2:]), (SELLER, 0, False, b"\x00" * 32, own, 0))])).hex()
    check("a review the buyer vouched for itself is refused by the resolver", refused(direct, PAYER))

    # 5. the gate carries the signed review; the hash is handed over before sending
    announced = []
    before = int(rpc("eth_getTransactionCount", [PAYER, "latest"]), 16)
    out = await at.attest(**signed, signature=signature, now=time.time(), on_sent=announced.append)
    check("review written, uid read back from the resolver", out["uid"] not in (ZERO_UID, VOIDED_UID) and announced == [out["tx_hash"]],
          f"uid {out['uid'][:18]}…")
    gas_used["write review"] = int(rpc("eth_getTransactionReceipt", [out["tx_hash"]])["gasUsed"], 16)
    (att,) = call(EAS_ADDRESS, "getAttestation(bytes32)", ["bytes32"], [bytes.fromhex(out["uid"][2:])],
                  ["(bytes32,bytes32,uint64,uint64,uint64,bytes32,address,address,bool,bytes)"])
    fields = decode_review(att[9])
    check("EAS names the buyer as the one who wrote it, though the gate sent it and paid",
          to_checksum_address(att[7]) == PAYER and int(rpc("eth_getTransactionCount", [PAYER, "latest"]), 16) == before
          and rpc("eth_getTransactionByHash", [out["tx_hash"]])["from"].lower() == GATE.lower())
    check("under our schema, for the seller, not revocable",
          "0x" + att[1].hex() == dep["schema_uid"] and to_checksum_address(att[6]) == to_checksum_address(SELLER) and not att[8])
    check("the record names the payment", fields["payment_tx"] == pay_tx and fields["payment_chain_id"] == CHAIN
          and fields["payer"] == PAYER and fields["amount_micros"] == 1_100_000 and fields["score"] == 4,
          f"amount {fields['amount_micros']} micros, score {fields['score']}")
    check("the review text is on-chain only as its hash", fields["reason_hash"] == "0x" + keccak(text=review["reason"]).hex())
    count, avg = call(resolver, "reviewCount(address)", ["address"], [SELLER], ["uint64"])[0], \
        call(resolver, "averageTimes100(address)", ["address"], [SELLER])[0]
    check("the resolver counts it for the seller", (count, avg) == (1, 400), f"count {count}, average {avg / 100}")

    # 6. asked again: nothing is sent; a signature whose turn has passed is not carried
    nonce = rpc("eth_getTransactionCount", [GATE, "latest"])
    again = await at.attest(**signed, signature=signature, now=time.time())
    check("asking again returns the same record and sends nothing",
          again == {"uid": out["uid"], "tx_hash": ""} and rpc("eth_getTransactionCount", [GATE, "latest"]) == nonce)
    other = {**review, "ref": "inv_forkcheck02"}
    late = await at.ticket(**other, now=time.time())
    stale_sig = signature_hex(sign_digest(PAYER_KEY, attest_digest(
        chain_id=CHAIN, attester=PAYER, schema=dep["schema_uid"], recipient=SELLER, data=bytes.fromhex(late["data"][2:]),
        nonce=late["nonce"] - 1, deadline=late["deadline"])))
    try:
        await at.attest(ref=other["ref"], data=late["data"], payer=PAYER, nonce=late["nonce"] - 1, deadline=late["deadline"],
                        signature=stale_sig, now=time.time())
        check("a signature whose turn has passed is not sent", False)
    except AttestStale as e:
        check("a signature whose turn has passed is not sent", True, str(e)[:30])

    # 7. the operator withdraws the review: voided on the resolver, still in EAS, the payment stays closed
    rv = await at.void(review["ref"])
    gas_used["void review"] = int(rpc("eth_getTransactionReceipt", [rv["tx_hash"]])["gasUsed"], 16)
    check("voided", await at.review_state(review["ref"]) == VOIDED_UID and bool(rv["tx_hash"]), rv["tx_hash"][:18] + "…")
    check("counts go back", call(resolver, "reviewCount(address)", ["address"], [SELLER], ["uint64"])[0] == 0)
    check("the buyer's own revoke through EAS is refused", refused(
        "0x" + (keccak(text="revoke((bytes32,(bytes32,uint256)))")[:4] + encode(
            ["(bytes32,(bytes32,uint256))"], [(bytes.fromhex(dep["schema_uid"][2:]), (bytes.fromhex(out["uid"][2:]), 0))])).hex(), PAYER))
    check("the buyer cannot void", refused("0x" + (keccak(text="voidReview(bytes32)")[:4] + keccak(text=other["ref"])).hex(), PAYER, resolver))

    # 8. a voucher is out for a review the market then withdraws: closing the payment makes it useless
    await at.void(other["ref"], close=True)
    good_sig = signature_hex(sign_digest(PAYER_KEY, bytes.fromhex(late["digest"][2:])))
    try:
        await at.attest(ref=other["ref"], data=late["data"], payer=PAYER, nonce=late["nonce"], deadline=late["deadline"],
                        signature=good_sig, now=time.time())
        check("a closed payment takes no review", False)
    except AttestError as e:
        check("a closed payment takes no review", True, str(e)[:40])
    check("nor when the buyer sends the vouched review itself", refused(
        "0x" + (keccak(text="attest((bytes32,(address,uint64,bool,bytes32,bytes,uint256)))")[:4] + encode(
            ["(bytes32,(address,uint64,bool,bytes32,bytes,uint256))"],
            [(bytes.fromhex(dep["schema_uid"][2:]), (SELLER, 0, False, b"\x00" * 32, bytes.fromhex(late["data"][2:]), 0))])).hex(), PAYER))


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--network", default="hashkey-testnet", choices=sorted(REVIEW_NETWORKS))
    spec = REVIEW_NETWORKS[ap.parse_args().network]
    CHAIN = spec["chain_id"]
    if not ARTIFACT.exists():
        sys.exit("contracts/out is missing. Run forge build in contracts/ first")
    public_before = rpc("eth_getTransactionCount", [GATE, "latest"], spec["rpc"]), rpc("eth_getTransactionCount", [PAYER, "latest"], spec["rpc"])
    anvil = subprocess.Popen(["anvil", "--fork-url", spec["rpc"], "--port", str(PORT), "--silent"], stdout=subprocess.DEVNULL,
                             stderr=subprocess.DEVNULL)
    try:
        for _ in range(60):
            try:
                rpc("eth_chainId", [])
                break
            except Exception:  # noqa: BLE001
                time.sleep(0.5)
        check("the copy has the public chain's id", int(rpc("eth_chainId", []), 16) == CHAIN)
        asyncio.run(main())
        price = int(rpc("eth_gasPrice", [], spec["rpc"]), 16)
        check("the public chain was not touched", public_before == (
            rpc("eth_getTransactionCount", [GATE, "latest"], spec["rpc"]), rpc("eth_getTransactionCount", [PAYER, "latest"], spec["rpc"])),
            "the test keys sent nothing there during this run")
        print(f"\n Gas (at the public chain's current gas price, {price / 1e9:g} gwei)")
        for name, used in gas_used.items():
            print(f"   {name:<16} {used:>9,} gas  ≈ {used * price / 1e18:.4f} HSK")
        print("all checks passed")
    finally:
        anvil.terminate()
        anvil.wait(timeout=10)
    sys.exit(0)
