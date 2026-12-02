"""MandatePay MCP client extension and payers.

Usage::

    payer = GuardPayer(guard_client, wallet_id, scope_id="chat:123", approval_wait_sec=120)
    async with Client("http://localhost:4100/mcp", extensions=[MandatePayClient(payer, on_event=cb)]) as c:
        result = await c.call_tool("skill_translator", {"text": "Hello", "target_lang": "ko"})
        result.meta[META_RECEIPT]   # receipt: the settlement transaction on the payment chain

When the server answers with the claimed ``payment-required`` result (the HSP order it opened for this call), the
extension asks the ``Payer`` to pay that order and retries the identical call with
``_meta[org.hsp2026/mandatepay/payment]`` (payload ``hsp-payment``: the order the payer has paid). Every payer pays
through HSP's Agentic Payment MCP server itself, after the pre-signature checks, and never hands a key to anyone:

* ``GuardPayer``    — custodial account wallet behind the Spend Guard (pre-signature checks, spend policy, limits,
                      recipients, seller rules, human approval; the guard signs and submits).
* ``LocalKeyPayer`` — self-custody: a local key and the owner's ``auto_pay.AutoPolicy`` plus questions to the payment
                      chain decide; one live signature per wallet, kept in ``PaymentRecords``.
"""
from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from decimal import Decimal
from pathlib import Path
from typing import Any, Protocol

import httpx
import mcp_types as mt
from mcp.client.extension import ClaimContext, ClientExtension, ResultClaim

from ..auto_pay import (
    AutoPolicy,
    ChainView,
    PolicyError,
    chain_reasons,
    decide,
    screen_address,
    seller_chain_reason,
    seller_ok,
)
from ..canonical import fmt_amount, to_decimal
from ..guard_client import ApprovalPending, GuardClient, GuardError, PaymentBlocked
from ..hsp_mcp import MCP_QA_URL, HspMcpClient
from ..hsp_mcp_checks import HSP_QA_TOOL_PINS, Expected, check_tools
from ..hsp_mcp_pay import SETTLED, pay_order, track_payment
from ..hsp_mcp_pay import PayResult as HspPayResult
from ..hsp_status import confirmed_states
from ..mandate import new_wallet, sign_typed_data
from ..networks import find_token_by_contract
from ..rail import RailConfig
from .mcp_models import PaymentRequiredResult
from .openai_binding import track_settled
from .records import PaymentRecords, RecordError
from .spec import (
    IDENTIFIER,
    META_DECISION,
    META_PAYMENT,
    META_REJECTED,
    META_STATUS,
    PAYLOAD_TYPES,
    RESULT_PAYMENT_REQUIRED,
    SCHEME,
    VERSION,
    Codes,
    credit_of,
    decision_view,
    expected_terms,
    hsp_payment_payload,
    hsp_ref,
    requirement_amount_usd,
)

log = logging.getLogger("hspkit.mandatepay.client")

EventFn = Callable[[dict[str, Any]], Awaitable[None] | None]
# statuses after which the payer hands over a payload: the order was paid, or may have been (the merchant asks HSP)
PAID_STATES = ("paid", Codes.PAYMENT_UNCONFIRMED)
# final refusals: nothing will pay this order any more, so the client tells the merchant to close it. Not
# ``approval_required``: a person may still approve it and the guard then pays.
REFUSED_STATES = (Codes.POLICY_BLOCKED, Codes.PRICE_EXCEEDED, Codes.APPROVAL_REJECTED, Codes.APPROVAL_TIMEOUT, "failed")

# step titles shared with hspkit.x402.PayingClient (the web console shows the same five steps everywhere)
T_ORDER = "HSP order received"
T_CHECKING = "Pre-signature checks and spend policy"
T_PASSED = "Pre-signature checks and spend policy passed"
T_BLOCKED = "Blocked before signing"
T_APPROVAL = "Waiting for human approval"
T_SIGNED = "Wallet signed the EIP-3009 authorization"
T_SETTLED = "HSP submitted the payment · confirmed on chain"
T_UNCONFIRMED = "HSP has not confirmed the payment yet"
T_FAILED = "The payment failed"


async def _emit(cb: EventFn | None, step: str, status: str, title: str, **data: Any) -> None:
    if cb is None:
        return
    r = cb({"step": step, "status": status, "title": title, **{k: v for k, v in data.items() if v is not None}})
    if asyncio.iscoroutine(r):
        await r


@dataclass
class PayResult:
    # paid | payment_unconfirmed | spend_policy_blocked | approval_required | approval_timeout | approval_rejected
    # | price_exceeded | failed
    status: str
    payload: dict[str, Any] | None = None      # PaymentPayload when paid (or maybe paid: payment_unconfirmed)
    decision: dict[str, Any] | None = None     # guard decision (or the local payer's equivalent)
    message: str = ""
    extra: dict[str, Any] = field(default_factory=dict)

    @property
    def submitted(self) -> bool:
        """A payload exists for the merchant to redeem (paid, or paid but not confirmed yet)."""
        return self.status in PAID_STATES and self.payload is not None

    @property
    def refused(self) -> bool:
        """The payer will not pay this order (the merchant may close it)."""
        return self.status in REFUSED_STATES


class Payer(Protocol):
    async def pay(self, required: dict[str, Any], *, call: dict[str, Any] | None, emit: EventFn | None) -> PayResult: ...


def _price_cap(required: dict[str, Any], cap: str | None) -> str | None:
    amount = requirement_amount_usd(required)
    if cap and to_decimal(amount) > to_decimal(cap):
        return f"Price ${amount} exceeds the cap ${fmt_amount(cap)}"
    return None


class GuardPayer:
    """Pays with an account wallet custodied by the Spend Guard. The guard asks HSP for the order, runs the
    pre-signature checks and the spend policy, and only then signs and submits."""

    def __init__(self, guard: GuardClient, wallet_id: str, *, scope_id: str | None = None, agent: str = "mcp-client",
                 purpose: str = "mcp-tool-call", approval_wait_sec: float = 0, max_price_usd: str | None = None,
                 wait_for: str | None = None, on_approval: EventFn | None = None, timeout_sec: float = 180):
        self.guard = guard
        self.wallet_id = wallet_id
        self.scope_id = scope_id
        self.agent = agent
        self.purpose = purpose
        self.approval_wait_sec = approval_wait_sec
        self.max_price_usd = max_price_usd
        self.wait_for = wait_for
        self.on_approval = on_approval
        # how long the guard waits for HSP's confirmation (a public testnet can take minutes). Kept well below the
        # guard client's HTTP timeout (300 s), so the guard answers "unconfirmed" before the request times out
        self.timeout_sec = timeout_sec

    async def pay(self, required: dict[str, Any], *, call: dict[str, Any] | None, emit: EventFn | None) -> PayResult:
        amount = requirement_amount_usd(required)
        ref = hsp_ref(required)
        over = _price_cap(required, self.max_price_usd)
        if over:
            await _emit(emit, "guard", "blocked", "Client price cap exceeded", detail=over)
            return PayResult(Codes.PRICE_EXCEEDED, message=over)
        if not ref.get("flowId"):
            return PayResult("failed", message="The payment request names no HSP order")
        await _emit(emit, "guard", "running", T_CHECKING, amount=amount, flow_id=ref["flowId"])
        try:
            auth = await self.guard.authorize(
                self.wallet_id, ref["flowId"], expected=expected_terms(required), scope_id=self.scope_id,
                purpose=self.purpose, agent=self.agent, wait_for=self.wait_for, timeout_sec=self.timeout_sec,
                context={"resource": (required.get("resource") or {}).get("url"), "tool": (call or {}).get("name"),
                         "protocol": "mandatepay", "invocation_id": ref.get("paymentId")})
        except PaymentBlocked as e:
            d = e.decision
            await _emit(emit, "guard", "blocked", T_BLOCKED, detail=d.get("summary"), decision_id=d.get("decision_id"),
                        violations=d.get("violations"), checks=d.get("checks"))
            return PayResult(Codes.POLICY_BLOCKED, decision=d, message=d.get("summary") or "blocked")
        except ApprovalPending as e:
            d = e.decision
            await _emit(emit, "guard", "approval", T_APPROVAL, detail=d.get("summary"), decision_id=d.get("decision_id"),
                        approval_id=d.get("approval_id"), amount=amount, wait_sec=self.approval_wait_sec,
                        checks=d.get("checks"))
            if self.on_approval:
                r = self.on_approval({**d, "amount_usd": d.get("amount_usd") or amount, "call": call})
                if asyncio.iscoroutine(r):
                    await r
            if self.approval_wait_sec <= 0:
                return PayResult(Codes.APPROVAL_REQUIRED, decision=d, message=T_APPROVAL)
            res = await self._wait_approval(d, emit)
            if res is not None:
                return res
            auth = await self.guard.get_decision(d["decision_id"])
            auth = {**auth, "decision_id": auth.get("id") or d["decision_id"]}
        except GuardError as e:
            body = e.body if isinstance(e.body, dict) else {}
            if body.get("execution_status") == "failed":
                return await self._failed(body, emit, str(e))
            if _maybe_sent(e):
                return await self._lost(required, ref, emit, str(e))
            detail = body.get("detail") if isinstance(body.get("detail"), dict) else {}
            msg = detail.get("message") or str(e)
            await _emit(emit, "guard", "failed", "The payment could not be started", detail=msg, error=detail.get("error"))
            return PayResult("failed", message=msg, extra={"error": detail.get("error")})
        return await self._outcome(required, ref, auth, emit)

    async def _lost(self, required: dict[str, Any], ref: dict[str, Any], emit: EventFn | None, why: str) -> PayResult:
        """The authorize request reached the guard but its answer was lost (timeout, dropped connection): the guard
        may have signed and HSP may have the payment. Look the decision up by its order; when that does not tell,
        the outcome is unknown, never "failed": the merchant asks HSP when the payload is redeemed."""
        d: dict[str, Any] | None = None
        try:
            rows = await self.guard.list_decisions(wallet_id=self.wallet_id, kind="payment", limit=50)
            d = next((x for x in rows if isinstance(x, dict) and x.get("flow_id") == ref["flowId"]), None)
        except GuardError as e2:
            log.info("guard decision lookup failed: %s", e2)
        if d is not None:
            d = {**d, "decision_id": d.get("decision_id") or d.get("id")}
            st = d.get("execution_status")
            if st in ("executed", "unconfirmed", "failed"):
                return await self._outcome(required, ref, d, emit)
            if st in ("blocked", "rejected") or d.get("result") == "deny":
                await _emit(emit, "guard", "blocked", T_BLOCKED, detail=d.get("summary"), decision_id=d["decision_id"],
                            violations=d.get("violations"), checks=d.get("checks"))
                return PayResult(Codes.POLICY_BLOCKED, decision=d, message=d.get("summary") or "blocked")
        msg = (f"The Spend Guard did not answer ({why}). It may have paid this order: do not pay again; the merchant "
               "asks HSP when the payment is presented")
        payload = hsp_payment_payload(required, payment_id=ref.get("paymentId") or "", flow_id=ref.get("flowId") or "",
                                      tx_hash=None, payer=ref.get("payer"), decision_id=(d or {}).get("decision_id"))
        await _emit(emit, "hsp", "unconfirmed", T_UNCONFIRMED, detail=msg, flow_id=ref.get("flowId"),
                    chain_id=ref.get("chainId"))
        return PayResult(Codes.PAYMENT_UNCONFIRMED, payload=payload, decision=d, message=msg)

    async def _failed(self, d: dict[str, Any], emit: EventFn | None, fallback: str) -> PayResult:
        signed = bool(d.get("mandate_hash") or d.get("signed_until"))
        await _emit(emit, "guard", "done", T_PASSED, decision_id=d.get("decision_id") or d.get("id"), checks=d.get("checks"))
        if signed:
            await _emit(emit, "sign", "done", T_SIGNED, payer=d.get("payer"), mandate_hash=d.get("mandate_hash"),
                        valid_until=d.get("signed_until"))
        await _emit(emit, "hsp", "failed", T_FAILED, detail=d.get("error") or fallback, tx_hash=d.get("tx_hash"))
        return PayResult("failed", decision=d, message=d.get("error") or fallback)

    async def _outcome(self, required: dict[str, Any], ref: dict[str, Any], auth: dict[str, Any],
                       emit: EventFn | None) -> PayResult:
        st = auth.get("execution_status")
        if st == "failed":
            return await self._failed(auth, emit, "The payment failed")
        pay = auth.get("payment") or {}
        tx = auth.get("tx_hash") or pay.get("tx_signature") or None
        payer = ref.get("payer") or auth.get("payer") or pay.get("payer_address")
        did = auth.get("decision_id") or auth.get("id")
        await _emit(emit, "guard", "done", T_PASSED, detail=auth.get("summary"), decision_id=did, checks=auth.get("checks"))
        await _emit(emit, "sign", "done", T_SIGNED, payer=payer, mandate_hash=auth.get("mandate_hash"),
                    valid_until=auth.get("signed_until"))
        hsp = {"hsp_status": pay.get("status"), "tx_hash": tx, "chain_id": ref.get("chainId"),
               "explorer_url": auth.get("explorer_url"), "flow_id": ref.get("flowId")}
        payload = hsp_payment_payload(required, payment_id=ref.get("paymentId") or "", flow_id=ref.get("flowId") or "",
                                      tx_hash=tx, payer=payer, decision_id=did, status=pay.get("status"))
        if st == "unconfirmed":
            msg = auth.get("error") or "Submitted; HSP has not confirmed it yet. Do not pay again"
            await _emit(emit, "hsp", "unconfirmed", T_UNCONFIRMED, detail=msg, **hsp)
            return PayResult(Codes.PAYMENT_UNCONFIRMED, payload=payload, decision=auth, message=msg)
        await _emit(emit, "hsp", "done", T_SETTLED, **hsp)
        return PayResult("paid", payload=payload, decision=auth)

    async def _wait_approval(self, d: dict[str, Any], emit: EventFn | None) -> PayResult | None:
        """None: approved and executed (or executed but not confirmed); otherwise the refusal."""
        loop = asyncio.get_running_loop()
        end = loop.time() + self.approval_wait_sec
        while loop.time() < end:
            cur = await self.guard.get_decision(d["decision_id"])
            if cur.get("execution_status") in ("executed", "unconfirmed"):
                await _emit(emit, "guard", "done", "Human approval granted", detail=cur.get("summary"))
                return None
            if cur.get("execution_status") == "failed":
                return await self._failed({**cur, "decision_id": cur.get("id")}, emit, "The payment failed")
            if cur.get("result") in ("deny", "rejected") or cur.get("execution_status") in ("rejected", "blocked"):
                await _emit(emit, "guard", "blocked", "Approval rejected", detail=cur.get("summary"))
                return PayResult(Codes.APPROVAL_REJECTED, decision=cur, message=cur.get("summary") or "rejected")
            await asyncio.sleep(1.0)
        # give up: withdraw the pending approval so a late click can never execute an orphan payment
        cur: dict[str, Any] = d
        if d.get("approval_id"):
            try:
                cur = await self.guard.reject(d["approval_id"], f"Approval timed out ({int(self.approval_wait_sec)}s), "
                                                                "the agent withdrew the payment request")
            except GuardError:
                cur = await self.guard.get_decision(d["decision_id"])     # approved at the last moment?
                if cur.get("execution_status") in ("executed", "unconfirmed"):
                    await _emit(emit, "guard", "done", "Human approval granted", detail=cur.get("summary"))
                    return None
        await _emit(emit, "guard", "blocked", "Approval timed out, request withdrawn",
                    detail=f"Not approved within {int(self.approval_wait_sec)}s, so nothing was signed")
        return PayResult(Codes.APPROVAL_TIMEOUT, decision={**cur, "approval_id": d.get("approval_id")},
                         message="Approval timed out, the approval request was withdrawn")


def _maybe_sent(e: GuardError) -> bool:
    """A transport error of the guard client after the request may have reached the guard (not a refused
    connection): the guard may be paying."""
    cause = e.__cause__
    return e.status == 0 and isinstance(cause, httpx.HTTPError) and not isinstance(
        cause, httpx.ConnectError | httpx.ConnectTimeout | httpx.UnsupportedProtocol)


ClientFactory = Callable[[], HspMcpClient]


class LocalKeyPayer:
    """Self-custody payer: the reference for an external agent with its own key.

    It pays the order through HSP's MCP server with ``hspkit.hsp_mcp_pay.pay_order`` (the pre-signature checks)
    and signs only what the owner's ``AutoPolicy`` allows: the seller rules (``auto_pay.seller_ok`` on the credit
    block the merchant attached to the order, plus ``seller_chain_reason`` when the policy names a review chain),
    the HSP server (the pinned QA server with matching tool definitions, or one of ``policy.servers``), then
    ``auto_pay.decide`` (team, recipient, amount, 24-hour total) and ``auto_pay.chain_reasons`` (token domain,
    freeze list, nonce, balance). Nobody is asked: whatever the policy does not allow is refused. One live
    signature per wallet (``PaymentRecords``; with ``records_dir`` the same JSON files as
    ``scripts/hsp-mcp-pay.py``). A payment whose result was not confirmed is asked about again at HSP before the
    next one (and by ``track``), so one slow confirmation does not hold the wallet.

    ``rail``: a ``RailConfig`` (MCP server, proxy, node, confirmation level) or a factory of ``HspMcpClient``.
    ``chain``: the payment chain's node; default: the policy's ``rpcs`` entry for the chain, else the rail's node.
    """

    def __init__(self, private_key: str, address: str, *, policy: AutoPolicy | None,
                 rail: RailConfig | ClientFactory | None = None, chain: ChainView | None = None,
                 records_dir: str | Path | None = None, timeout: float = 180.0, poll: float = 2.0):
        self.private_key = private_key
        self.address = address
        self.policy = policy
        self.rail = rail
        self.chain = chain
        self.records = PaymentRecords(records_dir)
        self.timeout = timeout
        self.poll = poll
        self._lock = asyncio.Lock()

    @classmethod
    def generate(cls, **kw: Any) -> LocalKeyPayer:
        key, address = new_wallet()
        return cls(key, address, **kw)

    def _client(self) -> HspMcpClient:
        if isinstance(self.rail, RailConfig):
            return self.rail.client()
        if callable(self.rail):
            return self.rail()
        return HspMcpClient()

    def _view(self, chain_id: int) -> ChainView | None:
        if self.chain is not None:
            return self.chain
        if self.policy is not None and chain_id in self.policy.rpcs:
            return ChainView(self.policy.rpcs[chain_id])
        if isinstance(self.rail, RailConfig) and self.rail.token.chain_id == chain_id:
            return self.rail.chain_view()
        return None

    def _wait_for(self) -> frozenset[str]:
        return confirmed_states(self.rail.confirmation) if isinstance(self.rail, RailConfig) else SETTLED

    async def _refuse(self, emit: EventFn | None, code: str, why: str, **extra: Any) -> PayResult:
        viol = [{"code": code, "detail": why, "name": "Owner's payment policy"}]
        await _emit(emit, "guard", "blocked", T_BLOCKED, detail=why, violations=viol)
        return PayResult(Codes.POLICY_BLOCKED, decision={"result": "deny", "summary": why, "violations": viol, **extra},
                         message=why)

    def _precheck(self, ref: dict[str, Any]) -> tuple[str, str] | None:
        """What stops the payment before HSP is asked: the policy's own limits on the merchant's stated terms."""
        p = self.policy
        if p is None:
            return "NO_POLICY", "No payment policy: a self-custody payer signs only what its owner's policy allows"
        if str(ref.get("payer") or "").lower() != self.address.lower():
            return "PAYER", f"The order is bound to another wallet ({ref.get('payer')}), not {self.address}"
        if self.address.lower() != p.payer:
            return "PAYER", f"This policy belongs to wallet {p.payer}"
        if ref.get("merchant") not in p.merchants:
            return "MERCHANT", f"Team name not in the policy: {ref.get('merchant')!r}"
        pay_to = str(ref.get("payTo") or "")
        why = screen_address(pay_to, p.payees)
        if why or pay_to.lower() not in p.payees:
            return "PAYEE", f"Recipient address {pay_to}: {why or 'not in the policy'}"
        tok = find_token_by_contract(int(ref.get("chainId") or 0), str(ref.get("token") or ""))
        if tok is None or not tok.testnet or not tok.stable:
            return "TOKEN", "Only dollar stablecoins on a testnet are paid automatically (the limits are in dollars)"
        if to_decimal(ref.get("amountUsd") or "0") > p.max_usd:
            return "PER_TX_LIMIT", f"Amount ${ref.get('amountUsd')} is over the per-payment limit of ${p.max_usd}"
        return None

    async def _seller_check(self, required: dict[str, Any], ref: dict[str, Any]) -> tuple[str, str] | None:
        """The owner's seller rules on the merchant's credit block for this seller (as ``scripts/a2a-buy.py``)."""
        p = self.policy
        assert p is not None
        credit = credit_of(required)
        if credit is not None and credit.get("tier") is None and credit.get("exempt") is None:
            credit = None                                   # the merchant keeps no credit for its sellers
        if credit is None:
            if _seller_rules(p):
                return "SELLER_CREDIT", ("The merchant sent no credit for this seller, and the policy has seller rules "
                                         "(tier, average, new-seller cap or on-chain reviews)")
            return None
        c = {**credit, "counted": credit.get("counted", credit.get("reviews"))}
        try:
            why = seller_ok(p, c, ref["amountUsd"])
        except PolicyError as e:
            why = str(e)
        if why:
            return "SELLER", why
        if p.review_rpc and p.review_resolver and not credit.get("exempt"):
            seller = credit.get("payoutAddress")
            record = await ChainView(p.review_rpc).review_record(p.review_resolver, seller) if seller else None
            why = seller_chain_reason(p, record, int(credit.get("onchainRecorded") or 0), ref["amountUsd"])
            if why:
                return "SELLER_ONCHAIN", why
        return None

    async def _server_check(self, client: HspMcpClient) -> tuple[str, str] | None:
        """Pay only through the HSP server whose tool definitions are pinned (and match), or one the policy
        lists in ``servers`` (as ``scripts/hsp-mcp-pay.py``)."""
        assert self.policy is not None
        url = str(getattr(client, "url", "") or "").rstrip("/")
        if url == MCP_QA_URL.rstrip("/"):
            (pinned,) = check_tools(await client.list_tools(), HSP_QA_TOOL_PINS)
            return None if pinned.ok else ("TOOLS_PINNED", f"{pinned.name}: {pinned.detail}")
        if url not in {u.rstrip("/") for u in self.policy.servers}:
            return "SERVER", (f"No tool definitions are recorded for this HSP server and it is not in the policy's "
                              f"servers: {url or '(unknown)'}")
        return None

    async def _track_one(self, client: HspMcpClient, record: dict[str, Any]) -> HspPayResult | None:
        """Ask HSP once more about a recorded payment and keep the answer (a settled record frees the wallet)."""
        flow_id = str(record.get("flow_id") or "")
        merchants = sorted(self.policy.merchants) if self.policy else []
        merchant = record.get("merchant") or (merchants[0] if len(merchants) == 1 else None)
        if not flow_id or not merchant:
            return None
        exp = Expected(merchant_name=str(merchant), pay_to="", amount_usd="0", payer=self.address,
                       chain_id=int(record.get("chain_id") or 0), token=str(record.get("token") or ""))
        res = await track_payment(client, exp, flow_id, wait_for=self._wait_for(), timeout=0, poll=0)
        if record.get("payer"):
            self.records.save(res, self.address, paid_through=False)   # a status query keeps the signing note
        return res

    async def _resolve_open(self, client: HspMcpClient) -> int:
        """Ask HSP about this wallet's payments whose result is not confirmed yet. Returns how many settled."""
        settled = 0
        for r in self.records.unresolved(self.address):
            try:
                res = await self._track_one(client, r)
            except Exception as e:  # noqa: BLE001 - HSP not answering leaves the record as it is (and the wallet held)
                log.info("tracking %s failed: %s", r.get("flow_id"), e)
                continue
            settled += bool(res is not None and res.outcome == "settled")
        return settled

    async def track(self, flow_id: str) -> HspPayResult | None:
        """Ask HSP about one of this wallet's payments (e.g. after the merchant delivered the result of a payment
        reported ``payment_unconfirmed``) and record the answer. None when nothing is recorded for that order."""
        async with self._lock:
            held = self.records.lock(self.address)
            try:
                record = self.records.read(flow_id)
                if not record or not same_wallet(record, self.address):
                    return None
                async with self._client() as client:
                    return await self._track_one(client, record)
            finally:
                if held is not None:
                    held.close()

    async def pay(self, required: dict[str, Any], *, call: dict[str, Any] | None, emit: EventFn | None) -> PayResult:
        ref = hsp_ref(required)
        amount = ref["amountUsd"]
        await _emit(emit, "guard", "running", T_CHECKING, amount=amount, flow_id=ref.get("flowId"))
        stop = self._precheck(ref) or await self._seller_check(required, ref)
        if stop:
            return await self._refuse(emit, *stop)
        async with self._lock:  # one payment of this wallet at a time: two runs would not see each other's signature
            try:
                held = self.records.lock(self.address)
            except RecordError as e:
                return await self._refuse(emit, "RECORDS", str(e))
            try:
                return await self._pay(required, ref, emit)
            except RecordError as e:
                await _emit(emit, "hsp", "failed", T_FAILED, detail=str(e))
                return PayResult("failed", message=str(e))
            finally:
                if held is not None:
                    held.close()

    async def _pay(self, required: dict[str, Any], ref: dict[str, Any], emit: EventFn | None) -> PayResult:
        async with self._client() as client:
            stop = await self._server_check(client)
            if stop:
                return await self._refuse(emit, *stop)
            return await self._pay_with(client, required, ref, emit)

    async def _pay_with(self, client: HspMcpClient, required: dict[str, Any], ref: dict[str, Any],
                        emit: EventFn | None) -> PayResult:
        assert self.policy is not None
        policy, payer, flow_id = self.policy, self.address, str(ref["flowId"])
        tok = find_token_by_contract(int(ref["chainId"]), str(ref["token"]))
        assert tok is not None
        view = self._view(tok.chain_id)
        if view is not None:
            await self.records.refresh_spent(view, payer, tok.chain_id)
        # an earlier payment not confirmed yet: ask HSP again first (a settled one stops holding the wallet)
        if await self._resolve_open(client) and view is not None:
            await self.records.refresh_spent(view, payer, tok.chain_id)
        open_flows = [f for f in self.records.paid_but_open(payer) if f != flow_id]
        if open_flows:
            return await self._refuse(emit, "PAYMENT_UNRESOLVED", (
                f"The signature for an earlier order ({', '.join(open_flows)}) was used on chain, but HSP has not "
                "confirmed its result. The money may have left the wallet, so no new payment is made"))
        if not same_wallet(self.records.read(flow_id), payer):
            return await self._refuse(emit, "PAYER", "This order was signed for with another wallet")
        alive = self.records.live_signature(payer)
        left = self.records.seconds_left(payer)
        if left > 0:
            return await self._refuse(emit, "SIGNATURE_OUTSTANDING", (
                f"An earlier signature from this wallet is still valid for {left}s. To avoid paying twice, it pays again "
                "after that (or as soon as the chain shows that signature used)"))
        meta: dict[str, Any] = {"merchant": str(ref["merchant"])}
        why_not: list[str] = []

        async def approve(step: str, facts: dict[str, Any]) -> bool:
            meta.update(nonce=facts.get("nonce"), token=facts.get("token_address"), chain_id=facts.get("chain_id"),
                        protocol=facts.get("protocol"), amount_token=str(facts["token_amount"]).split()[0])
            why = decide(policy, step, facts, self.records.spent_24h(payer, tok.decimals, str(facts.get("nonce") or "")))
            if why is None and step == "sign":
                if view is not None:
                    why = "; ".join(await chain_reasons(view, facts)) or None
                elif policy.chain_checks:
                    why = f"No node of the payment chain ({tok.chain_id}) is configured, so the chain cannot be asked"
            if why:
                why_not.append(why)
            return why is None

        expected = Expected(merchant_name=str(ref["merchant"]), pay_to=str(ref["payTo"]), amount_usd=str(ref["amountUsd"]),
                            payer=payer, chain_id=tok.chain_id, token=tok.contract)
        signed: list[int] = []

        def on_signing(deadline: int) -> None:
            self.records.note_signing(flow_id, payer, deadline, meta)
            signed.append(deadline)

        res = await pay_order(client, flow_id, expected, sign=lambda td: sign_typed_data(self.private_key, td),
                              approve=approve, prior_signed_until=alive, on_signing=on_signing,
                              wait_for=self._wait_for(), timeout=self.timeout, poll=self.poll)
        if signed or self.records.read(flow_id):
            self.records.save(res, payer, extra={"approved_by": "policy", "policy_limits": {
                "max_usd": str(policy.max_usd), "daily_usd": str(policy.daily_usd)}})
        checks = [c.model_dump() for c in res.checks]
        decision = {"result": "allow" if signed else "deny", "summary": res.reason or res.outcome, "checks": checks,
                    "violations": [c for c in checks if not c.get("ok")], "pay_outcome": res.outcome,
                    "flow_id": flow_id, "signed_until": res.signed_until if signed else None,
                    "mandate_hash": res.signed_hash, "amount_usd": ref["amountUsd"], "merchant_name": ref["merchant"]}
        if res.outcome in ("blocked", "declined"):
            reason = "; ".join(why_not) or res.reason
            decision["summary"] = reason
            if not decision["violations"]:
                decision["violations"] = [{"code": "POLICY", "detail": reason, "name": "Owner's payment policy"}]
            await _emit(emit, "guard", "blocked", T_BLOCKED, detail=reason, violations=decision["violations"],
                        checks=checks)
            return PayResult(Codes.POLICY_BLOCKED, decision=decision, message=reason)
        await _emit(emit, "guard", "done", T_PASSED, checks=checks)
        if signed:
            await _emit(emit, "sign", "done", T_SIGNED, payer=payer, mandate_hash=res.signed_hash,
                        valid_until=res.signed_until)
        pay = res.payment or {}
        tx = pay.get("tx_signature") or None
        hsp = {"hsp_status": res.status, "tx_hash": tx, "chain_id": tok.chain_id, "flow_id": flow_id,
               "explorer_url": self.rail.tx_url(tx) if isinstance(self.rail, RailConfig) else None}
        if res.outcome == "failed":
            await _emit(emit, "hsp", "failed", T_FAILED, detail=res.reason, **hsp)
            return PayResult("failed", decision=decision, message=res.reason)
        payload = hsp_payment_payload(required, payment_id=str(ref.get("paymentId") or ""), flow_id=flow_id, tx_hash=tx,
                                      payer=payer, status=res.status)
        if res.outcome == "settled":
            await _emit(emit, "hsp", "done", T_SETTLED, **hsp)
            return PayResult("paid", payload=payload, decision=decision)
        msg = res.reason or "Submitted; HSP has not confirmed it yet. Do not pay again"
        await _emit(emit, "hsp", "unconfirmed", T_UNCONFIRMED, detail=msg, **hsp)
        return PayResult(Codes.PAYMENT_UNCONFIRMED, payload=payload, decision=decision, message=msg)

    def spent_24h(self) -> Decimal:
        return self.records.spent_24h(self.address, 6)


def _seller_rules(p: AutoPolicy) -> bool:
    """The policy sets a seller rule beyond the default (any tier from NEW up; RESTRICTED is always refused)."""
    return (p.min_tier != "NEW" or p.min_score is not None or p.new_seller_max_usd is not None
            or p.min_onchain_reviews > 0)


def same_wallet(record: dict[str, Any], payer: str) -> bool:
    return not record.get("payer") or str(record["payer"]).lower() == payer.lower()


class MandatePayClient(ClientExtension):
    """Client side of MandatePay: advertises support and resolves ``payment-required`` claims."""

    identifier = IDENTIFIER

    def __init__(self, payer: Payer, *, on_event: EventFn | None = None, on_message: EventFn | None = None):
        self.payer = payer
        self.on_event = on_event
        self.on_message = on_message   # protocol inspector hook (JSON-RPC level summaries)

    def settings(self) -> dict[str, Any]:
        out: dict[str, Any] = {"version": VERSION, "schemes": [SCHEME], "payloads": list(PAYLOAD_TYPES)}
        address = getattr(self.payer, "address", None)
        if isinstance(address, str) and address:
            out["payer"] = address   # a self-custody payer: the server binds its orders to this wallet
        return out

    def claims(self) -> list[ResultClaim[Any]]:
        return [ResultClaim(result_type=RESULT_PAYMENT_REQUIRED, model=PaymentRequiredResult, resolve=self._resolve)]

    async def _log(self, direction: str, method: str, payload: Any, summary: str) -> None:
        if self.on_message:
            r = self.on_message({"direction": direction, "method": method, "summary": summary,
                                 "payload": _clip(payload)})
            if asyncio.iscoroutine(r):
                await r

    async def _resolve(self, r: PaymentRequiredResult, cctx: ClaimContext) -> mt.CallToolResult:
        required = r.payment_required
        name = r.call.get("name") or cctx.tool_name
        args = r.call.get("arguments") or {}
        amount = requirement_amount_usd(required)
        ref = hsp_ref(required)
        await self._log("in", "tools/call", r.model_dump(by_alias=True, exclude_none=True),
                        f"← payment-required ${amount} ({ref.get('merchant')})")
        await _emit(self.on_event, "mandate", "done", T_ORDER, merchant=ref.get("merchant"), amount=amount,
                    flow_id=ref.get("flowId"), invocation_id=ref.get("paymentId"), token=ref.get("coin"),
                    network=ref.get("network"), chain_id=ref.get("chainId"), pay_to=ref.get("payTo"),
                    payer=ref.get("payer"), expires_at=ref.get("expiresAt"), payment_url=ref.get("paymentUrl"), tool=name)
        res = await self.payer.pay(required, call={"name": name, "arguments": args}, emit=self.on_event)
        if not res.submitted:
            if res.refused and ref.get("paymentId"):
                await self._reject(cctx, name, args, str(ref["paymentId"]))
            dv = decision_view(res.decision)
            body = {"error": res.status, "message": res.message, "decision": dv, "paymentRequired": required}
            lines = [f"[{res.status}] {res.message}"] + [f"- {v['code']}: {v['detail']}" for v in (dv or {}).get("violations") or []]
            return mt.CallToolResult(is_error=True, content=[mt.TextContent(type="text", text="\n".join(lines))],
                                     structured_content=body,
                                     meta={META_DECISION: dv, META_STATUS: {"code": res.status, "mode": "native",
                                                                            "approvalId": (res.decision or {}).get("approval_id")}})
        assert res.payload is not None
        await self._log("out", "tools/call", {"name": name, "arguments": args, "_meta": {META_PAYMENT: res.payload}},
                        f"→ retry with _meta payment ({res.payload['payload']['type']})")
        await _emit(self.on_event, "result", "running", "Retrying with the payment", tool=name)
        try:
            final = await cctx.session.call_tool(name, args, read_timeout_seconds=cctx.read_timeout_seconds,
                                                 meta={META_PAYMENT: res.payload})
        except Exception as e:  # noqa: BLE001 - after paying, any failure of the retry is "pending", never "failed"
            return await self._pending(ref, e)
        ok = isinstance(final, mt.CallToolResult) and not final.is_error
        if ok and res.status == Codes.PAYMENT_UNCONFIRMED and ref.get("flowId"):
            await track_settled(self.payer, str(ref["flowId"]))   # the merchant saw it paid: the payer's records too
        rc = ((getattr(final, "meta", None) or {}).get(f"{IDENTIFIER}/receipt") or {})
        await self._log("in", "tools/call", {"isError": getattr(final, "is_error", None), "_meta": getattr(final, "meta", None)},
                        "← result + receipt" if ok else "← error")
        await _emit(self.on_event, "result", "done" if ok else "failed", "Result received" if ok else "Result failed",
                    tx_hash=rc.get("txHash"), hsp_status=rc.get("status"), invocation_id=ref.get("paymentId"))
        return final  # type: ignore[return-value]


    async def _reject(self, cctx: ClaimContext, name: str, args: dict[str, Any], payment_id: str) -> None:
        """Tell the merchant the payer will not pay this order, so it is closed and stops counting against the
        account's open orders (best effort: the same call with ``_meta[…/rejected]``)."""
        try:
            await cctx.session.call_tool(name, args, read_timeout_seconds=cctx.read_timeout_seconds,
                                         meta={META_REJECTED: payment_id})
            await self._log("out", "tools/call", {"name": name, "_meta": {META_REJECTED: payment_id}},
                            f"→ payment rejected ({payment_id})")
        except Exception as e:  # noqa: BLE001 - a lost notice changes nothing (the order expires by itself)
            log.info("payment-rejected notice failed: %s", e)

    async def _pending(self, ref: dict[str, Any], e: Exception) -> mt.CallToolResult:
        pid = ref.get("paymentId")
        msg = (f"The paid retry did not get an answer ({e!r}). The money may have moved: do not pay again. Ask for "
               f"the result with payment_status(payment_id=\"{pid}\").")
        await _emit(self.on_event, "result", "unconfirmed", "Result not collected yet", detail=msg, invocation_id=pid)
        status = {"code": Codes.PAYMENT_PENDING, "mode": "native", "paymentId": pid, "invocationId": pid,
                  "flowId": ref.get("flowId"), "resume": "payment_status"}
        return mt.CallToolResult(is_error=True, content=[mt.TextContent(type="text", text=f"[{Codes.PAYMENT_PENDING}] {msg}")],
                                 structured_content={"error": Codes.PAYMENT_PENDING, "message": msg, "mode": "native",
                                                     "status": status}, meta={META_STATUS: status})


def _clip(obj: Any, limit: int = 4000) -> Any:
    s = json.dumps(obj, ensure_ascii=False, default=str)
    return obj if len(s) <= limit else json.loads(json.dumps({"_truncated": s[:limit] + "…"}))
