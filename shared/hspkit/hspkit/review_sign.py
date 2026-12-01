"""The buyer's side of an on-chain review: check the market's ticket, then sign.

The market hands over a ticket: the review data with its voucher in it, and the message EAS wants signed. A buyer
that signed whatever it was handed could be made to sign another score, another seller, or a message for some
other contract. So nothing is signed as received. ``review_to_sign`` compares the ticket with what the buyer
itself asked for, bought and read from the chain, and returns the digest rebuilt from the buyer's own values: the
chain id and the EAS turn it read from its own node, and the review contract its owner named in the policy.

Which address a seller is paid at is the market's word: the buyer has no other source for it. What it can do, and
does, is hold the review to the address it was shown when it bought (the one whose record it judged), and to the
payment its own wallet made: the settlement transaction and the amount HSP reported to it.
"""
from __future__ import annotations

import json
import re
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
from .canonical import to_units

MAX_AHEAD = 2 * 86400.0  # a signature that could be carried to the chain later than this is not given


def review_to_sign(ticket: dict[str, Any], *, payer: str, invocation_id: str, score: int, reason: str,
                   resolver: str, chain_id: int | None, chain_domain: bytes | None, eas_nonce: int | None,
                   now: float, bought: dict[str, Any]) -> tuple[bytes | None, list[str], dict[str, Any]]:
    """``(digest, reasons, review)``. Sign ``digest`` only when ``reasons`` is empty. ``resolver`` is the review
    contract from the owner's policy; ``chain_id``, ``chain_domain`` (EAS's own ``getDomainSeparator()``) and
    ``eas_nonce`` (``getNonce(payer)``) are what the buyer's own node answered, None when it did not.
    ``bought`` is the buyer's own record of the purchase: ``seller`` (the payout address it was shown when it
    bought), ``payment_tx`` and ``payment_chain_id`` (where its payment settled, as HSP told its wallet) and
    ``paid_usd`` (what it paid). A review is signed only for that seller and that payment, and for no more than
    was paid. A purchase with any of these missing is not reviewed on-chain."""
    reasons: list[str] = []
    try:
        want_seller, want_tx = str(bought["seller"]).lower(), str(bought["payment_tx"]).lower()
        want_chain, paid = int(bought["payment_chain_id"]), to_units(str(bought["paid_usd"]), 6)
        if not (re.fullmatch(r"0x[0-9a-f]{40}", want_seller) and re.fullmatch(r"0x[0-9a-f]{64}", want_tx) and paid > 0):
            raise ValueError("형식이 맞지 않습니다")
    except (KeyError, ValueError, TypeError, ArithmeticError) as e:
        return None, [f"내 구매 기록(판매자 주소·결제 거래·체인·낸 금액)이 없어 대조할 수 없습니다: {e}"], {}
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
    if review["seller"].lower() != want_seller:
        reasons.append(f"판매자 주소가 내가 살 때 본 주소가 아닙니다: {review['seller']}")
    if review["payment_tx"].lower() != want_tx or review["payment_chain_id"] != want_chain:
        reasons.append(f"결제 거래가 내 지갑의 결제 기록과 다릅니다: {review['payment_tx']} (chain {review['payment_chain_id']})")
    if not 0 < review["amount_micros"] <= paid:
        reasons.append(f"금액이 내가 낸 것보다 큽니다: {review['amount_micros'] / 1e6:g} USD")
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
