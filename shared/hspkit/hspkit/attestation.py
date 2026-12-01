"""Reviews as EAS attestations on HashKey Chain: schema, data, the two signatures, and calldata encoding.

EAS and its SchemaRegistry are predeployed on HashKey Chain (testnet 133 and mainnet 177) at the OP-stack
addresses below. Reviews are attested under a schema whose resolver is ``contracts/src/ReviewResolver.sol``. A
review counts there only when two parties agree, and neither can make one alone:

- the buyer writes it. The buyer signs EAS's ``Attest`` message (a delegated attestation); whoever carries it to
  the chain pays the gas, and EAS records the signer as the attester. The resolver takes a review only when that
  attester is the payer the review names;
- the market vouches for the payment. A gate key signs a voucher over every field of the review, and the review
  carries that signature. The resolver takes a review only with a voucher from a gate its owner registered.

Pure encoding and hashing, no I/O. The review text stays off-chain; only its keccak256 goes on-chain. The text is
public in the market, so the hash is there to show the text was not changed afterwards, not to hide it.
"""
from __future__ import annotations

import re
from typing import Any

from eth_abi import decode, encode
from eth_abi.packed import encode_packed
from eth_account import Account
from eth_utils import keccak, to_checksum_address

from .canonical import to_units

EAS_ADDRESS = "0x4200000000000000000000000000000000000021"
SCHEMA_REGISTRY_ADDRESS = "0x4200000000000000000000000000000000000020"
_FACTS = ("bytes32 paymentRef,bytes32 paymentTx,uint64 paymentChainId,address seller,address payer,"
          "uint64 amountMicros,uint8 score,bytes32 reasonHash")
REVIEW_SCHEMA = _FACTS + ",bytes32 gateR,bytes32 gateS,uint8 gateV"
_FACT_TYPES = ["bytes32", "bytes32", "uint64", "address", "address", "uint64", "uint8", "bytes32"]
_REVIEW_TYPES = [*_FACT_TYPES, "bytes32", "bytes32", "uint8"]
REVIEW_DATA_BYTES = 32 * len(_REVIEW_TYPES)
_REQUEST = "(address,uint64,bool,bytes32,bytes,uint256)"
_ATTEST_BY_DELEGATION = f"attestByDelegation((bytes32,{_REQUEST},(uint8,bytes32,bytes32),address,uint64))"
_REGISTER = "register(string,address,bool)"
_VOID = "voidReview(bytes32)"
ZERO32 = b"\x00" * 32
_UINT64 = 2**64
_HALF_N = 0x7FFFFFFFFFFFFFFFFFFFFFFFFFFFFFFF5D576E7357A4501DDFE92F46681B20A0
_DOMAIN_TYPE = keccak(text="EIP712Domain(string name,string version,uint256 chainId,address verifyingContract)")
_VOUCHER_TYPE = keccak(text=f"Voucher({_FACTS})")
# EAS 1.3 delegated attestation (eas-contracts EIP1271Verifier). ``getAttestTypeHash()`` on both chains is this.
_ATTEST_FIELDS = [("attester", "address"), ("schema", "bytes32"), ("recipient", "address"), ("expirationTime", "uint64"),
                  ("revocable", "bool"), ("refUID", "bytes32"), ("data", "bytes"), ("value", "uint256"),
                  ("nonce", "uint256"), ("deadline", "uint64")]
ATTEST_TYPE = keccak(text="Attest(" + ",".join(f"{t} {n}" for n, t in _ATTEST_FIELDS) + ")")
# The EIP-712 name and version of the predeployed EAS. The version is not what ``version()`` answers (1.4.x, the
# OP-stack release): it is the one the contract signs with. ``eas_domain`` is compared with the chain's own
# ``getDomainSeparator()`` before anything is signed (ReviewAttester, a2a-buy.py), so a wrong guess stops there.
EAS_NAME, EAS_SIGNING_VERSION = "EAS", "1.3.0"
# where reviews can be written: EAS is predeployed on both
REVIEW_NETWORKS: dict[str, dict[str, Any]] = {
    "hashkey-testnet": {"chain_id": 133, "rpc": "https://testnet.hsk.xyz", "explorer": "https://testnet-explorer.hskchain.net"},
    "hashkey": {"chain_id": 177, "rpc": "https://mainnet.hsk.xyz", "explorer": "https://hsk.blockscout.com", "mainnet": True},
}
Signature = tuple[int, bytes, bytes]  # v (27 or 28), r, s


def selector(signature: str) -> bytes:
    return keccak(text=signature)[:4]


def schema_uid(schema: str, resolver: str, revocable: bool = False) -> str:
    """The UID SchemaRegistry.register assigns: keccak256(abi.encodePacked(schema, resolver, revocable)).
    The review schema is registered as not revocable."""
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


def review_facts(*, ref: str, payment_tx: str, payment_chain_id: int, seller: str, payer: str, amount_usd: str,
                 score: int, reason: str) -> list[Any]:
    """The eight fields both signatures cover. ``payment_tx`` on ``payment_chain_id`` is where the payment settled,
    so anyone can look it up."""
    if not (isinstance(score, int) and not isinstance(score, bool) and 1 <= score <= 5):
        raise ValueError("score must be an integer from 1 to 5")
    if not (isinstance(payment_chain_id, int) and not isinstance(payment_chain_id, bool) and 0 < payment_chain_id < _UINT64):
        raise ValueError("payment_chain_id must be the chain id the payment settled on")
    micros = to_units(amount_usd, 6)
    if not 0 < micros < _UINT64:
        raise ValueError("amount must be more than zero")
    return [payment_ref(ref), _tx_hash(payment_tx), payment_chain_id, to_checksum_address(seller),
            to_checksum_address(payer), micros, score, keccak(text=reason)]


def _domain(name: str, version: str, chain_id: int, contract: str) -> bytes:
    return keccak(encode(["bytes32", "bytes32", "bytes32", "uint256", "address"],
                         [_DOMAIN_TYPE, keccak(text=name), keccak(text=version), chain_id, to_checksum_address(contract)]))


def voucher_digest(facts: list[Any], resolver: str, chain_id: int) -> bytes:
    """What a gate signs to vouch for one review (ReviewResolver.voucherDigest): every field, on that resolver
    and chain only."""
    body = keccak(encode(["bytes32", *_FACT_TYPES], [_VOUCHER_TYPE, *facts]))
    return keccak(b"\x19\x01" + _domain("ReviewResolver", "2", chain_id, resolver) + body)


def sign_digest(key: str, digest: bytes) -> Signature:
    signed = Account.unsafe_sign_hash(digest, key)
    return signed.v, signed.r.to_bytes(32, "big"), signed.s.to_bytes(32, "big")


def signature_hex(sig: Signature) -> str:
    v, r, s = sig
    return "0x" + r.hex() + s.hex() + bytes([v]).hex()


def parse_signature(value: str) -> Signature:
    """65 bytes, r then s then v, as wallets give it. Only the low-s form with v of 27 or 28 is taken."""
    if not isinstance(value, str) or not re.fullmatch(r"0x[0-9a-fA-F]{130}", value):
        raise ValueError("signature must be 0x and 130 hex digits")
    raw = bytes.fromhex(value[2:])
    v, r, s = raw[64], raw[:32], raw[32:64]
    if v not in (27, 28) or int.from_bytes(s, "big") > _HALF_N or int.from_bytes(r, "big") == 0:
        raise ValueError("signature must be in the low-s form with v of 27 or 28")
    return v, r, s


def signer_of(digest: bytes, sig: Signature) -> str:
    v, r, s = sig
    return Account._recover_hash(digest, vrs=(v, int.from_bytes(r, "big"), int.from_bytes(s, "big")))


def review_data(facts: list[Any], voucher: Signature) -> bytes:
    """The attestation data: the eight facts, then the gate's signature over them."""
    v, r, s = voucher
    return encode(_REVIEW_TYPES, [*facts, r, s, v])


def decode_review(data: bytes) -> dict[str, Any]:
    if len(data) != REVIEW_DATA_BYTES:
        raise ValueError("review data must be eleven words")
    ref, tx, chain_id, seller, payer, micros, score, reason_hash, r, s, v = decode(_REVIEW_TYPES, data)
    return {"payment_ref": "0x" + ref.hex(), "payment_tx": "0x" + tx.hex(), "payment_chain_id": chain_id,
            "seller": to_checksum_address(seller), "payer": to_checksum_address(payer),
            "amount_micros": micros, "score": score, "reason_hash": "0x" + reason_hash.hex(),
            "facts": [ref, tx, chain_id, to_checksum_address(seller), to_checksum_address(payer), micros, score, reason_hash],
            "voucher": (v, r, s)}


def eas_domain(chain_id: int) -> bytes:
    """EIP-712 domain separator of the predeployed EAS on that chain. Compare with ``getDomainSeparator()``."""
    return _domain(EAS_NAME, EAS_SIGNING_VERSION, chain_id, EAS_ADDRESS)


def attest_digest(*, chain_id: int, attester: str, schema: str, recipient: str, data: bytes, nonce: int,
                  deadline: int) -> bytes:
    """What the buyer signs: EAS's ``Attest`` for one review. No expiry, not revocable, no reference, no value."""
    body = keccak(encode(["bytes32", *[t if t != "bytes" else "bytes32" for _, t in _ATTEST_FIELDS]],
                         [ATTEST_TYPE, to_checksum_address(attester), bytes.fromhex(schema.removeprefix("0x")),
                          to_checksum_address(recipient), 0, False, ZERO32, keccak(data), 0, nonce, deadline]))
    return keccak(b"\x19\x01" + eas_domain(chain_id) + body)


def attest_typed_data(*, chain_id: int, attester: str, schema: str, recipient: str, data: bytes, nonce: int,
                      deadline: int) -> dict[str, Any]:
    """The same message as EIP-712 typed data, for a wallet that signs by showing the fields
    (``eth_signTypedData_v4``). Its hash is ``attest_digest``."""
    return {
        "types": {"EIP712Domain": [{"name": "name", "type": "string"}, {"name": "version", "type": "string"},
                                   {"name": "chainId", "type": "uint256"}, {"name": "verifyingContract", "type": "address"}],
                  "Attest": [{"name": n, "type": t} for n, t in _ATTEST_FIELDS]},
        "primaryType": "Attest",
        "domain": {"name": EAS_NAME, "version": EAS_SIGNING_VERSION, "chainId": chain_id, "verifyingContract": EAS_ADDRESS},
        "message": {"attester": to_checksum_address(attester), "schema": schema, "recipient": to_checksum_address(recipient),
                    "expirationTime": 0, "revocable": False, "refUID": "0x" + ZERO32.hex(), "data": "0x" + data.hex(),
                    "value": 0, "nonce": nonce, "deadline": deadline},
    }


def register_calldata(resolver: str, schema: str = REVIEW_SCHEMA, revocable: bool = False) -> str:
    return "0x" + (selector(_REGISTER) + encode(["string", "address", "bool"], [schema, resolver, revocable])).hex()


def attest_by_delegation_calldata(schema: str, recipient: str, data: bytes, signature: Signature, attester: str,
                                  deadline: int) -> str:
    """EAS.attestByDelegation for one review the buyer signed: no expiry, not revocable, no reference, no value."""
    v, r, s = signature
    request = (bytes.fromhex(schema.removeprefix("0x")), (to_checksum_address(recipient), 0, False, ZERO32, data, 0),
               (v, r, s), to_checksum_address(attester), deadline)
    return "0x" + (selector(_ATTEST_BY_DELEGATION)
                   + encode([f"(bytes32,{_REQUEST},(uint8,bytes32,bytes32),address,uint64)"], [request])).hex()


def void_calldata(ref: str) -> str:
    """ReviewResolver.voidReview for one payment. Only a registered gate can send this, to the resolver itself."""
    return "0x" + (selector(_VOID) + encode(["bytes32"], [payment_ref(ref)])).hex()
