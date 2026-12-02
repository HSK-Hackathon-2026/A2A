"""The market's side of an on-chain review: vouch for the payment, then carry the review the buyer signed.

The buyer writes the review, not this key. ``ticket`` checks nothing about the payment itself (the caller has done
that) and returns the review data with this gate's voucher in it, plus the message the buyer has to sign.
``attest`` takes the buyer's signature and sends ``EAS.attestByDelegation``: this key pays the gas, EAS records the
buyer as the attester. ``void`` takes a review out of the count on the resolver.

The deployment record (``contracts/deployments/<network>.json``, written by ``scripts/review-attest.py deploy``)
says where the resolver is and which schema to use. The key is read from a file only when something is signed.
One review is one transaction; the attestation UID is read back from the resolver afterwards, so a review is
reported as recorded only when the chain says so.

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
from eth_utils import keccak, to_checksum_address

from .attestation import (
    EAS_ADDRESS,
    attest_by_delegation_calldata,
    attest_digest,
    attest_typed_data,
    decode_review,
    eas_domain,
    parse_signature,
    payment_ref,
    review_data,
    review_facts,
    sign_digest,
    signer_of,
    void_calldata,
    voucher_digest,
)

ZERO_UID = "0x" + "00" * 32
VOIDED_UID = "0x" + "00" * 31 + "01"
RESOLVER_VERSION = "2.0.0"  # the deployment record must say so: a version 1 resolver takes none of this
TRANSFER_TOPIC = "0x" + keccak(text="Transfer(address,address,uint256)").hex()


class AttestError(Exception):
    """``rejected`` is True when the node itself answered with an error: it did not take what was asked."""

    def __init__(self, message: str, rejected: bool = False):
        super().__init__(message)
        self.rejected = rejected


class AttestStale(AttestError):
    """The buyer's signature can no longer be used (its turn in EAS's count has passed, or its deadline has).
    Nothing was sent; the buyer has to sign again."""


class AttestPending(AttestError):
    """A transaction was handed to the node (or may have been) and its outcome is not known: no receipt in time,
    or the connection failed after sending. It may still be mined: never send it again before looking at
    ``tx_hash``."""

    def __init__(self, tx_hash: str, why: str = "No receipt in time"):
        super().__init__(f"{why} (the transaction may still go through): {tx_hash}")
        self.tx_hash = tx_hash


def _topic_address(topic: str) -> str:
    return "0x" + topic[-40:].lower()


class ReviewAttester:
    def __init__(self, deployment: dict[str, Any], rpc_url: str, key: Callable[[], str], *,
                 payment_rpcs: dict[int, str] | None = None, explorer: str | None = None,
                 transport: Any = None, timeout: float = 30.0, receipt_wait: float = 120.0, poll: float = 2.0,
                 sign_window: float = 86400.0):
        self.resolver, self.schema_uid = deployment["resolver"], deployment["schema_uid"]
        self.chain_id, self.network = int(deployment["chain_id"]), deployment.get("network")
        self.rpc_url, self._key, self.explorer = rpc_url, key, explorer
        # where a payment's settlement transaction can be looked up: this chain, plus any the operator names
        self.payment_rpcs = {self.chain_id: rpc_url, **(payment_rpcs or {})}
        self._transport, self._timeout, self._receipt_wait, self._poll = transport, timeout, receipt_wait, poll
        self._lock = asyncio.Lock()  # one transaction at a time: the nonce comes from the node
        self._id = 0
        self.sign_window = sign_window  # how long a buyer's signature may be carried to the chain
        self._domain_ok = False

    @classmethod
    def from_files(cls, deployment_file: str | Path, key_file: str | Path, rpc_url: str, **kw: Any) -> ReviewAttester | None:
        """None when either file is missing: attesting is simply off."""
        dep, key = Path(deployment_file), Path(key_file)
        if not dep.exists() or not key.exists():
            return None
        record = json.loads(dep.read_text(encoding="utf-8"))
        if not record.get("register_tx") or record.get("resolver_version") != RESOLVER_VERSION:
            return None  # the schema is not registered yet, or this is a record of the version 1 resolver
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

    async def _read(self, http: httpx.AsyncClient, to: str, signature: str, types: list[str], args: list[Any],
                    out: str) -> Any:
        data = "0x" + (keccak(text=signature)[:4] + encode(types, args)).hex()
        raw = await self._rpc(http, "eth_call", [{"to": to, "data": data}, "latest"])
        try:
            return decode([out], bytes.fromhex(str(raw)[2:]))[0]
        except Exception as e:  # noqa: BLE001  (an empty or short answer: not the contract we expect)
            raise AttestError(f"{signature}: the chain's answer could not be read") from e

    async def _review_of(self, http: httpx.AsyncClient, ref: str) -> str:
        return "0x" + (await self._read(http, self.resolver, "reviewOf(bytes32)", ["bytes32"], [payment_ref(ref)], "bytes32")).hex()

    async def review_state(self, ref: str) -> str:
        """What the resolver holds for a payment: ``ZERO_UID`` (never reviewed), ``VOIDED_UID`` or the UID."""
        async with self._client() as http:
            return await self._review_of(http, ref)

    async def review_uid(self, ref: str) -> str | None:
        """UID of the attestation for a payment, or None if it has none (or it was voided)."""
        uid = await self.review_state(ref)
        return None if uid in (ZERO_UID, VOIDED_UID) else uid

    async def _check_domain(self, http: httpx.AsyncClient) -> None:
        """The message the buyer signs is built here, not asked from the chain. Before the first one, make sure the
        EAS on this chain signs under the domain this code assumes."""
        if self._domain_ok:
            return
        got = await self._read(http, EAS_ADDRESS, "getDomainSeparator()", [], [], "bytes32")
        if got != eas_domain(self.chain_id):
            raise AttestError("The EAS signing domain on this chain is not the expected one. "
                              "No review signature is made")
        self._domain_ok = True

    async def ticket(self, *, ref: str, payment_tx: str, payment_chain_id: int, seller: str, payer: str,
                     amount_usd: str, score: int, reason: str, now: float) -> dict[str, Any]:
        """Vouch for one review and say what its buyer has to sign. The caller has checked the payment: this only
        signs. Returns the review data (with the voucher), the buyer's turn in EAS's count, a deadline, and the
        message to sign both as a digest and as EIP-712 typed data."""
        facts = review_facts(ref=ref, payment_tx=payment_tx, payment_chain_id=payment_chain_id, seller=seller,
                             payer=payer, amount_usd=amount_usd, score=score, reason=reason)
        key = self._key()
        gate = Account.from_key(key).address
        voucher = sign_digest(key, voucher_digest(facts, self.resolver, self.chain_id))
        del key
        async with self._client() as http:
            await self._check_domain(http)
            if not await self._read(http, self.resolver, "isGate(address)", ["address"], [gate], "bool"):
                raise AttestError("This key is not registered as a gate on the resolver")
            nonce = int(await self._read(http, EAS_ADDRESS, "getNonce(address)", ["address"],
                                         [to_checksum_address(payer)], "uint256"))
        data = review_data(facts, voucher)
        fields: dict[str, Any] = {"chain_id": self.chain_id, "attester": payer, "schema": self.schema_uid,
                                  "recipient": seller, "data": data, "nonce": nonce, "deadline": int(now + self.sign_window)}
        return {"review_chain_id": self.chain_id, "resolver": self.resolver, "schema": self.schema_uid,
                "recipient": to_checksum_address(seller), "attester": to_checksum_address(payer),
                "data": "0x" + data.hex(), "nonce": nonce, "deadline": fields["deadline"],
                "digest": "0x" + attest_digest(**fields).hex(), "typed_data": attest_typed_data(**fields)}

    def signed_by_payer(self, *, ref: str, data: str, signature: str, payer: str, nonce: int, deadline: int) -> dict[str, Any]:
        """Is this the buyer's signature over exactly this review? Returns the decoded review; ValueError if not.
        The payer has to be a plain key: a contract wallet's signature is not checked here."""
        raw = bytes.fromhex(data.removeprefix("0x"))
        review = decode_review(raw)
        if review["payment_ref"] != "0x" + payment_ref(ref).hex() or review["payer"].lower() != payer.lower():
            raise ValueError("The review to sign does not belong to this payment")
        digest = attest_digest(chain_id=self.chain_id, attester=payer, schema=self.schema_uid,
                               recipient=review["seller"], data=raw, nonce=nonce, deadline=deadline)
        if signer_of(digest, parse_signature(signature)).lower() != payer.lower():
            raise ValueError("The signature is not from the paying wallet")
        return {**review, "raw": raw}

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
            return False, f"No RPC for chain {payment_chain_id}, so the payment transaction could not be checked", False
        async with self._client() as http:
            receipt = await self._rpc(http, "eth_getTransactionReceipt", [payment_tx], url)
        if not receipt:
            return False, f"The payment transaction is not on chain {payment_chain_id}", True
        if int(receipt["status"], 16) != 1:
            return False, "The payment transaction failed", False
        want_from, want_to, want_token = payer.lower(), (pay_to or "").lower(), (token or "").lower()
        for log in receipt.get("logs") or []:
            topics = log.get("topics") or []
            if (len(topics) == 3 and topics[0].lower() == TRANSFER_TOPIC and _topic_address(topics[1]) == want_from
                    and (not want_to or _topic_address(topics[2]) == want_to)
                    and (not want_token or str(log.get("address") or "").lower() == want_token)
                    and int(log.get("data") or "0x0", 16) > 0):
                return True, "", False
        return False, "The payment transaction shows no transfer of the payment token from the payer", False

    async def _send(self, http: httpx.AsyncClient, to: str, calldata: str,
                    on_sent: Callable[[str], Any] | None = None) -> str:
        """Sign and send one call (to EAS or the resolver) and wait for it. Returns the transaction hash once it
        succeeded.

        ``on_sent(tx_hash)`` runs after signing and before the node is given the transaction, so the caller can
        write the hash down first. From that moment every failure that is not the node's own refusal is
        ``AttestPending``: a lost reply does not mean the transaction is not on its way."""
        key = self._key()
        sender = Account.from_key(key).address
        call = {"from": sender, "to": to, "data": calldata}
        gas = int(await self._rpc(http, "eth_estimateGas", [call]), 16)  # reverts here if the resolver refuses
        tx = {"chainId": self.chain_id, "to": to, "data": calldata, "value": 0, "gas": gas * 12 // 10,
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
            raise AttestPending(tx_hash, "No reply after sending") from e
        waited = 0.0
        while True:
            try:
                receipt = await self._rpc(http, "eth_getTransactionReceipt", [tx_hash])
            except AttestError as e:
                raise AttestPending(tx_hash, "The receipt could not be fetched") from e
            if receipt:
                break
            if waited >= self._receipt_wait:
                raise AttestPending(tx_hash)
            await asyncio.sleep(self._poll)
            waited += self._poll
        if int(receipt["status"], 16) != 1:
            raise AttestError(f"The transaction failed: {tx_hash}")
        return tx_hash

    async def attest(self, *, ref: str, data: str, signature: str, payer: str, nonce: int, deadline: int,
                     now: float, on_sent: Callable[[str], Any] | None = None) -> dict[str, str]:
        """Carry one review the buyer signed to the chain. Returns ``{"uid", "tx_hash"}``; if the payment already
        has a review on-chain, that one is returned and nothing is sent."""
        try:
            review = self.signed_by_payer(ref=ref, data=data, signature=signature, payer=payer, nonce=nonce, deadline=deadline)
        except ValueError as e:
            raise AttestError(str(e)) from e
        calldata = attest_by_delegation_calldata(self.schema_uid, review["seller"], review["raw"],
                                                 parse_signature(signature), payer, deadline)
        async with self._lock, self._client() as http:
            existing = await self._review_of(http, ref)
            if existing == VOIDED_UID:
                raise AttestError("The review of this payment was voided on-chain and cannot be written again")
            if existing != ZERO_UID:
                return {"uid": existing, "tx_hash": ""}
            if deadline <= now:
                raise AttestStale("The buyer's signature is past its deadline. The buyer has to sign again")
            turn = int(await self._read(http, EAS_ADDRESS, "getNonce(address)", ["address"],
                                        [to_checksum_address(payer)], "uint256"))
            if turn != nonce:
                raise AttestStale("The EAS nonce the buyer signed for has already passed. The buyer has to sign again")
            tx_hash = await self._send(http, EAS_ADDRESS, calldata, on_sent)
            try:
                uid = await self._review_of(http, ref)
            except AttestError as e:  # mined; only the read-back failed
                raise AttestPending(tx_hash, "The record could not be read back") from e
            if uid in (ZERO_UID, VOIDED_UID):
                raise AttestError(f"The transaction went through, but the resolver has no review: {tx_hash}")
            return {"uid": uid, "tx_hash": tx_hash}

    async def void(self, ref: str, on_sent: Callable[[str], Any] | None = None, *, close: bool = False) -> dict[str, str]:
        """Take the review of one payment out of the count (the operator withdrew it). Returns ``{"tx_hash"}``; if
        it is already voided nothing is sent. The payment stays closed to further reviews. With ``close`` a
        payment that has no review yet is closed too, so a voucher that is out for it can no longer be used."""
        async with self._lock, self._client() as http:
            existing = await self._review_of(http, ref)
            if existing == VOIDED_UID:
                return {"tx_hash": ""}
            if existing == ZERO_UID and not close:
                raise AttestError("This payment has no review on-chain")
            tx_hash = await self._send(http, self.resolver, void_calldata(ref), on_sent)
            try:
                state = await self._review_of(http, ref)
            except AttestError as e:
                raise AttestPending(tx_hash, "The record could not be read back") from e
            if state != VOIDED_UID:
                raise AttestError(f"The transaction went through, but the review was not voided: {tx_hash}")
            return {"tx_hash": tx_hash}
