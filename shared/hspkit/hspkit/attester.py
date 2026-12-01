"""Writes reviews to EAS on HashKey Chain as the registered attester of a deployed ReviewResolver.

The deployment record (``contracts/deployments/<network>.json``, written by ``scripts/review-attest.py deploy``)
says where the resolver is and which schema to use. The key is read from a file only when a transaction is
signed. One review is one transaction; the attestation UID is read back from the resolver afterwards, so a
review is reported as recorded only when the chain says so.

A review names the settlement transaction of its payment. ``payment_settled`` looks that transaction up on the
chain it is said to be on, so a hash that does not exist there (a simulated chain, a made-up value) or that moved
no money from the payer never reaches the public record.
"""
from __future__ import annotations

import asyncio
import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx
from eth_abi import decode, encode
from eth_account import Account
from eth_utils import keccak

from .attestation import EAS_ADDRESS, attest_calldata, payment_ref, review_data, revoke_calldata

ZERO_UID = "0x" + "00" * 32
REVOKED_UID = "0x" + "00" * 31 + "01"
TRANSFER_TOPIC = "0x" + keccak(text="Transfer(address,address,uint256)").hex()


class AttestError(Exception):
    """``rejected`` is True when the node itself answered with an error: it did not take what was asked."""

    def __init__(self, message: str, rejected: bool = False):
        super().__init__(message)
        self.rejected = rejected


class AttestPending(AttestError):
    """A transaction was handed to the node (or may have been) and its outcome is not known: no receipt in time,
    or the connection failed after sending. It may still be mined: never send it again before looking at
    ``tx_hash``."""

    def __init__(self, tx_hash: str, why: str = "영수증을 받지 못했습니다"):
        super().__init__(f"{why}(처리 중일 수 있음): {tx_hash}")
        self.tx_hash = tx_hash


def _topic_address(topic: str) -> str:
    return "0x" + topic[-40:].lower()


class ReviewAttester:
    def __init__(self, deployment: dict[str, Any], rpc_url: str, key: Callable[[], str], *,
                 payment_rpcs: dict[int, str] | None = None, explorer: str | None = None,
                 transport: Any = None, timeout: float = 30.0, receipt_wait: float = 120.0, poll: float = 2.0):
        self.resolver, self.schema_uid = deployment["resolver"], deployment["schema_uid"]
        self.chain_id, self.network = int(deployment["chain_id"]), deployment.get("network")
        self.rpc_url, self._key, self.explorer = rpc_url, key, explorer
        # where a payment's settlement transaction can be looked up: this chain, plus any the operator names
        self.payment_rpcs = {self.chain_id: rpc_url, **(payment_rpcs or {})}
        self._transport, self._timeout, self._receipt_wait, self._poll = transport, timeout, receipt_wait, poll
        self._lock = asyncio.Lock()  # one transaction at a time: the nonce comes from the node
        self._id = 0

    @classmethod
    def from_files(cls, deployment_file: str | Path, key_file: str | Path, rpc_url: str, **kw: Any) -> ReviewAttester | None:
        """None when either file is missing: attesting is simply off."""
        dep, key = Path(deployment_file), Path(key_file)
        if not dep.exists() or not key.exists():
            return None
        record = json.loads(dep.read_text(encoding="utf-8"))
        if not record.get("register_tx"):
            return None  # deployed but the schema is not registered yet
        return cls(record, rpc_url, lambda: json.loads(key.read_text(encoding="utf-8"))["key"], **kw)

    async def _rpc(self, http: httpx.AsyncClient, method: str, params: list[Any], url: str | None = None) -> Any:
        self._id += 1
        try:
            r = (await http.post(url or self.rpc_url,
                                 json={"jsonrpc": "2.0", "id": self._id, "method": method, "params": params})).json()
        except (httpx.HTTPError, ValueError) as e:
            raise AttestError(f"{method}: {e!r}") from e
        if r.get("error"):
            raise AttestError(f"{method}: {r['error'].get('message')}", rejected=True)
        return r.get("result")

    def _client(self) -> httpx.AsyncClient:
        if self._transport is not None:
            return httpx.AsyncClient(transport=self._transport, timeout=self._timeout)
        return httpx.AsyncClient(timeout=self._timeout)

    async def _review_of(self, http: httpx.AsyncClient, ref: str) -> str:
        data = "0x" + (keccak(text="reviewOf(bytes32)")[:4] + encode(["bytes32"], [payment_ref(ref)])).hex()
        out = await self._rpc(http, "eth_call", [{"to": self.resolver, "data": data}, "latest"])
        return "0x" + decode(["bytes32"], bytes.fromhex(out[2:]))[0].hex()

    async def review_state(self, ref: str) -> str:
        """What the resolver holds for a payment: ``ZERO_UID`` (never reviewed), ``REVOKED_UID`` or the UID."""
        async with self._client() as http:
            return await self._review_of(http, ref)

    async def review_uid(self, ref: str) -> str | None:
        """UID of the attestation for a payment, or None if it has none (or it was revoked)."""
        uid = await self.review_state(ref)
        return None if uid in (ZERO_UID, REVOKED_UID) else uid

    async def receipt_ok(self, tx_hash: str) -> bool | None:
        """True or False once the transaction has a receipt, None while it has none."""
        async with self._client() as http:
            receipt = await self._rpc(http, "eth_getTransactionReceipt", [tx_hash])
        return None if not receipt else int(receipt["status"], 16) == 1

    async def payment_settled(self, payment_tx: str, payment_chain_id: int, payer: str, pay_to: str | None = None,
                              token: str | None = None) -> tuple[bool, str, bool]:
        """Is ``payment_tx`` a successful transaction on that chain in which the payment token moved out of
        ``payer`` (and, when given, into ``pay_to``)? ``(ok, why, later)``: ``later`` is True when the chain simply
        has not shown the transaction yet, so asking again may give another answer."""
        url = self.payment_rpcs.get(int(payment_chain_id))
        if not url:
            return False, f"체인 {payment_chain_id} 의 RPC 가 없어 결제 거래를 확인하지 못했습니다", False
        async with self._client() as http:
            receipt = await self._rpc(http, "eth_getTransactionReceipt", [payment_tx], url)
        if not receipt:
            return False, f"체인 {payment_chain_id} 에 그 결제 거래가 없습니다", True
        if int(receipt["status"], 16) != 1:
            return False, "결제 거래가 실패한 거래입니다", False
        want_from, want_to, want_token = payer.lower(), (pay_to or "").lower(), (token or "").lower()
        for log in receipt.get("logs") or []:
            topics = log.get("topics") or []
            if (len(topics) == 3 and topics[0].lower() == TRANSFER_TOPIC and _topic_address(topics[1]) == want_from
                    and (not want_to or _topic_address(topics[2]) == want_to)
                    and (not want_token or str(log.get("address") or "").lower() == want_token)
                    and int(log.get("data") or "0x0", 16) > 0):
                return True, "", False
        return False, "결제 거래에 지불자가 결제 토큰을 보낸 기록이 없습니다", False

    async def _send(self, http: httpx.AsyncClient, calldata: str, on_sent: Callable[[str], Any] | None = None) -> str:
        """Sign and send one call to EAS and wait for it. Returns the transaction hash once it succeeded.

        ``on_sent(tx_hash)`` runs after signing and before the node is given the transaction, so the caller can
        write the hash down first. From that moment every failure that is not the node's own refusal is
        ``AttestPending``: a lost reply does not mean the transaction is not on its way."""
        key = self._key()
        sender = Account.from_key(key).address
        call = {"from": sender, "to": EAS_ADDRESS, "data": calldata}
        gas = int(await self._rpc(http, "eth_estimateGas", [call]), 16)  # reverts here if the resolver refuses
        tx = {"chainId": self.chain_id, "to": EAS_ADDRESS, "data": calldata, "value": 0, "gas": gas * 12 // 10,
              "gasPrice": int(await self._rpc(http, "eth_gasPrice", []), 16),
              "nonce": int(await self._rpc(http, "eth_getTransactionCount", [sender, "pending"]), 16)}
        signed = Account.sign_transaction(tx, key)
        del key
        raw, tx_hash = "0x" + bytes(signed.raw_transaction).hex(), "0x" + bytes(signed.hash).hex()
        if on_sent is not None:
            on_sent(tx_hash)
        try:
            await self._rpc(http, "eth_sendRawTransaction", [raw])
        except AttestError as e:
            if e.rejected and "known" not in str(e).lower():  # "already known" means the node does have it
                raise
            raise AttestPending(tx_hash, "보낸 뒤 응답을 받지 못했습니다") from e
        waited = 0.0
        while True:
            try:
                receipt = await self._rpc(http, "eth_getTransactionReceipt", [tx_hash])
            except AttestError as e:
                raise AttestPending(tx_hash, "영수증을 조회하지 못했습니다") from e
            if receipt:
                break
            if waited >= self._receipt_wait:
                raise AttestPending(tx_hash)
            await asyncio.sleep(self._poll)
            waited += self._poll
        if int(receipt["status"], 16) != 1:
            raise AttestError(f"거래가 실패했습니다: {tx_hash}")
        return tx_hash

    async def attest(self, *, ref: str, payment_tx: str, payment_chain_id: int, seller: str, payer: str,
                     amount_usd: str, score: int, reason: str,
                     on_sent: Callable[[str], Any] | None = None) -> dict[str, str]:
        """Write one review. Returns ``{"uid", "tx_hash"}``; if the payment already has a review on-chain, that
        one is returned and nothing is sent."""
        calldata = attest_calldata(self.schema_uid, seller, review_data(
            ref=ref, payment_tx=payment_tx, payment_chain_id=payment_chain_id, seller=seller, payer=payer,
            amount_usd=amount_usd, score=score, reason=reason))
        async with self._lock, self._client() as http:
            existing = await self._review_of(http, ref)
            if existing == REVOKED_UID:
                raise AttestError("이 결제의 리뷰는 체인에서 취소됐고 다시 쓸 수 없습니다")
            if existing != ZERO_UID:
                return {"uid": existing, "tx_hash": ""}
            tx_hash = await self._send(http, calldata, on_sent)
            try:
                uid = await self._review_of(http, ref)
            except AttestError as e:  # mined; only the read-back failed
                raise AttestPending(tx_hash, "기록을 다시 읽지 못했습니다") from e
            if uid in (ZERO_UID, REVOKED_UID):
                raise AttestError(f"거래는 처리됐지만 리졸버에 리뷰가 없습니다: {tx_hash}")
            return {"uid": uid, "tx_hash": tx_hash}

    async def revoke(self, ref: str, on_sent: Callable[[str], Any] | None = None) -> dict[str, str]:
        """Revoke the review of one payment (the operator withdrew it). Returns ``{"tx_hash"}``; if it is already
        revoked nothing is sent. The payment stays closed to further reviews."""
        async with self._lock, self._client() as http:
            existing = await self._review_of(http, ref)
            if existing == REVOKED_UID:
                return {"tx_hash": ""}
            if existing == ZERO_UID:
                raise AttestError("체인에 이 결제의 리뷰가 없습니다")
            tx_hash = await self._send(http, revoke_calldata(self.schema_uid, existing), on_sent)
            try:
                state = await self._review_of(http, ref)
            except AttestError as e:
                raise AttestPending(tx_hash, "기록을 다시 읽지 못했습니다") from e
            if state != REVOKED_UID:
                raise AttestError(f"거래는 처리됐지만 리뷰가 취소되지 않았습니다: {tx_hash}")
            return {"tx_hash": tx_hash}
