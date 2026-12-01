"""Reviews as EAS attestations on HashKey Chain: schema, data and calldata encoding.

EAS and its SchemaRegistry are predeployed on HashKey Chain (testnet 133 and mainnet 177) at the OP-stack
addresses below. Reviews are attested under a schema whose resolver is ``contracts/src/ReviewResolver.sol``: it
accepts a review only from a registered attester, once per payment, with a score of 1 to 5, and only when the
review names the settlement transaction of its payment.

Pure encoding, no I/O. The review text stays off-chain; only its keccak256 goes on-chain. The text is public in
the market, so the hash is there to show the text was not changed afterwards, not to hide it.
"""
from __future__ import annotations

import re
from typing import Any

from eth_abi import decode, encode
from eth_abi.packed import encode_packed
from eth_utils import keccak, to_checksum_address

from .canonical import to_units

EAS_ADDRESS = "0x4200000000000000000000000000000000000021"
SCHEMA_REGISTRY_ADDRESS = "0x4200000000000000000000000000000000000020"
REVIEW_SCHEMA = ("bytes32 paymentRef,bytes32 paymentTx,uint64 paymentChainId,address seller,address payer,"
                 "uint64 amountMicros,uint8 score,bytes32 reasonHash")
_REVIEW_TYPES = ["bytes32", "bytes32", "uint64", "address", "address", "uint64", "uint8", "bytes32"]
_ATTEST = "attest((bytes32,(address,uint64,bool,bytes32,bytes,uint256)))"
_REGISTER = "register(string,address,bool)"
_REVOKE = "revoke((bytes32,(bytes32,uint256)))"
ZERO32 = b"\x00" * 32
_UINT64 = 2**64
# where reviews can be written: EAS is predeployed on both
REVIEW_NETWORKS: dict[str, dict[str, Any]] = {
    "hashkey-testnet": {"chain_id": 133, "rpc": "https://testnet.hsk.xyz", "explorer": "https://testnet-explorer.hskchain.net"},
    "hashkey": {"chain_id": 177, "rpc": "https://mainnet.hsk.xyz", "explorer": "https://hsk.blockscout.com", "mainnet": True},
}


def selector(signature: str) -> bytes:
    return keccak(text=signature)[:4]


def schema_uid(schema: str, resolver: str, revocable: bool = True) -> str:
    """The UID SchemaRegistry.register assigns: keccak256(abi.encodePacked(schema, resolver, revocable))."""
    return "0x" + keccak(encode_packed(["string", "address", "bool"], [schema, resolver, revocable])).hex()


def payment_ref(ref: str) -> bytes:
    """bytes32 key of a payment: one review per key. Use one kind of id for all reviews (the market's invocation
    id), because the same payment under two different ids would count twice. The text must be the exact id in
    lower case: no spaces, no capitals, no other characters, so a look-alike spelling cannot make a second key."""
    if not isinstance(ref, str) or not re.fullmatch(r"[a-z0-9_:-]{1,128}", ref):
        raise ValueError("payment reference must be 1-128 characters of a-z 0-9 _ : -")
    return keccak(text=ref)


def _tx_hash(value: str) -> bytes:
    if not isinstance(value, str) or not re.fullmatch(r"0x[0-9a-fA-F]{64}", value) or int(value, 16) == 0:
        raise ValueError("payment_tx must be a transaction hash: 0x and 64 hex digits, not zero")
    return bytes.fromhex(value[2:])


def review_data(*, ref: str, payment_tx: str, payment_chain_id: int, seller: str, payer: str, amount_usd: str,
                score: int, reason: str) -> bytes:
    """``payment_tx`` on ``payment_chain_id`` is where the payment settled, so anyone can look it up."""
    if not (isinstance(score, int) and not isinstance(score, bool) and 1 <= score <= 5):
        raise ValueError("score must be an integer from 1 to 5")
    if not (isinstance(payment_chain_id, int) and not isinstance(payment_chain_id, bool) and 0 < payment_chain_id < _UINT64):
        raise ValueError("payment_chain_id must be the chain id the payment settled on")
    micros = to_units(amount_usd, 6)
    if not 0 < micros < _UINT64:
        raise ValueError("amount must be more than zero")
    return encode(_REVIEW_TYPES, [payment_ref(ref), _tx_hash(payment_tx), payment_chain_id, to_checksum_address(seller),
                                  to_checksum_address(payer), micros, score, keccak(text=reason)])


def decode_review(data: bytes) -> dict[str, Any]:
    ref, tx, chain_id, seller, payer, micros, score, reason_hash = decode(_REVIEW_TYPES, data)
    return {"payment_ref": "0x" + ref.hex(), "payment_tx": "0x" + tx.hex(), "payment_chain_id": chain_id,
            "seller": to_checksum_address(seller), "payer": to_checksum_address(payer),
            "amount_micros": micros, "score": score, "reason_hash": "0x" + reason_hash.hex()}


def register_calldata(resolver: str, schema: str = REVIEW_SCHEMA, revocable: bool = True) -> str:
    return "0x" + (selector(_REGISTER) + encode(["string", "address", "bool"], [schema, resolver, revocable])).hex()


def attest_calldata(schema: str, recipient: str, data: bytes, *, revocable: bool = True) -> str:
    """EAS.attest(AttestationRequest) for one review: no expiry, no reference, no value."""
    request = (bytes.fromhex(schema.removeprefix("0x")), (to_checksum_address(recipient), 0, revocable, ZERO32, data, 0))
    return "0x" + (selector(_ATTEST) + encode(["(bytes32,(address,uint64,bool,bytes32,bytes,uint256))"], [request])).hex()


def revoke_calldata(schema: str, uid: str) -> str:
    """EAS.revoke(RevocationRequest) for one review. Only the attester that wrote it can send this."""
    request = (bytes.fromhex(schema.removeprefix("0x")), (bytes.fromhex(uid.removeprefix("0x")), 0))
    return "0x" + (selector(_REVOKE) + encode(["(bytes32,(bytes32,uint256))"], [request])).hex()
