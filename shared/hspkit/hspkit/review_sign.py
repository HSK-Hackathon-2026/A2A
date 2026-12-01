"""The buyer's side of an on-chain review: check the market's ticket, then sign.

The market hands over a ticket: the review data with its voucher in it, and the message EAS wants signed. A buyer
that signed whatever it was handed could be made to sign another score, another seller, or a message for some
other contract. So nothing is signed as received. ``review_to_sign`` compares the ticket with what the buyer
itself asked for and read from the chain, and returns the digest rebuilt from the buyer's own values: the chain
id and the EAS turn it read from its own node, and the review contract its owner named in the policy.
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from eth_account import Account
from eth_utils import keccak

from .attestation import (
    REVIEW_NETWORKS,
    REVIEW_SCHEMA,
    attest_digest,
    decode_review,
    eas_domain,
    payment_ref,
    schema_uid,
    sign_digest,
    signature_hex,
    signer_of,
    voucher_digest,
)

MAX_AHEAD = 2 * 86400.0  # a signature that could be carried to the chain later than this is not given


def review_to_sign(ticket: dict[str, Any], *, payer: str, invocation_id: str, score: int, reason: str,
                   resolver: str, chain_id: int | None, chain_domain: bytes | None, eas_nonce: int | None,
                   now: float) -> tuple[bytes | None, list[str], dict[str, Any]]:
    """``(digest, reasons, review)``. Sign ``digest`` only when ``reasons`` is empty. ``resolver`` is the review
    contract from the owner's policy; ``chain_id``, ``chain_domain`` (EAS's own ``getDomainSeparator()``) and
    ``eas_nonce`` (``getNonce(payer)``) are what the buyer's own node answered, None when it did not."""
    reasons: list[str] = []
    if chain_id is None or chain_domain is None or eas_nonce is None:
        return None, ["리뷰 체인의 노드에 물어볼 수 없어 서명하지 않습니다"], {}
    if chain_id not in {n["chain_id"] for n in REVIEW_NETWORKS.values()}:
        return None, [f"체인 {chain_id} 은 리뷰를 적는 체인이 아닙니다"], {}
    if chain_domain != eas_domain(chain_id):
        return None, ["이 체인의 EAS 서명 도메인이 예상과 다릅니다"], {}
    try:
        raw = bytes.fromhex(str(ticket.get("data") or "").removeprefix("0x"))
        review = decode_review(raw)
        ref = payment_ref(invocation_id)
        nonce, deadline = int(ticket["nonce"]), int(ticket["deadline"])
    except (ValueError, KeyError, TypeError) as e:
        return None, [f"마켓이 준 서명 대상을 읽을 수 없습니다: {e}"], {}
    if review["payer"].lower() != payer.lower():
        reasons.append(f"결제한 지갑이 내 지갑이 아닙니다: {review['payer']}")
    if review["payment_ref"] != "0x" + ref.hex():
        reasons.append("다른 결제의 리뷰입니다")
    if review["score"] != score:
        reasons.append(f"점수가 내가 준 것과 다릅니다: {review['score']} (내 점수 {score})")
    if review["reason_hash"] != "0x" + keccak(text=reason).hex():
        reasons.append("리뷰 글이 내가 쓴 것과 다릅니다")
    if review["seller"].lower() == payer.lower():
        reasons.append("판매자가 내 지갑입니다")
    schema = schema_uid(REVIEW_SCHEMA, resolver)
    if str(ticket.get("schema") or "").lower() != schema:
        reasons.append("마켓이 내민 스키마가 정책에 적힌 리뷰 컨트랙트의 것이 아닙니다")
    if nonce != eas_nonce:
        reasons.append(f"EAS 순번이 체인과 다릅니다: 마켓 {nonce}, 체인 {eas_nonce}")
    if not now < deadline <= now + MAX_AHEAD:
        reasons.append("서명 기한이 지났거나 너무 멉니다")
    gate = signer_of(voucher_digest(review["facts"], resolver, chain_id), review["voucher"])
    digest = attest_digest(chain_id=chain_id, attester=payer, schema=schema, recipient=review["seller"], data=raw,
                           nonce=eas_nonce, deadline=deadline)
    return (None if reasons else digest), reasons, {**review, "gate": gate, "nonce": nonce, "deadline": deadline}


def sign_with_key_file(digest: bytes, key_file: str | Path, payer: str) -> str:
    """Sign with the paying wallet's key. The file is read here and nowhere earlier; a key that is not the
    payer's signs nothing."""
    key = json.loads(Path(key_file).read_text(encoding="utf-8"))["key"]
    if Account.from_key(key).address.lower() != payer.lower():
        raise ValueError("키 파일이 결제 지갑의 것이 아닙니다")
    return signature_hex(sign_digest(key, digest))
