"""MandatePay MCP client extension and payers.

Usage::

    payer = GuardPayer(guard_client, wallet_id, scope_id="chat:123", approval_wait_sec=120)
    async with Client("http://localhost:4100/mcp", extensions=[MandatePayClient(payer, on_event=cb)]) as c:
        result = await c.call_tool("skill_translator", {"text": "Hello", "target_lang": "ko"})
        result.meta[META_RECEIPT]   # HSP receipt

When the server answers with the claimed ``payment-required`` result, the extension asks the
``Payer`` for a credential and retries the identical call with ``_meta[org.hsp2026/mandatepay/payment]``.
Payers never hand a raw key to the server:

* ``GuardPayer``    — custodial wallet behind the spend-policy guard (limits, recipients, expiry,
                      budgets, human approval) → payload ``hsp-payment``.
* ``LocalKeyPayer`` — local private key + local ``SpendPolicy`` check before signing → payload
                      ``signed-mandate`` (the server relays it to the HSP Gateway).
"""
from __future__ import annotations

import asyncio
import json
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any, Protocol

import httpx
import mcp_types as mt
from mcp.client.extension import ClaimContext, ClientExtension, ResultClaim

from .. import es256k
from ..canonical import fmt_amount, hash_canonical, to_decimal
from ..guard_client import ApprovalPending, GuardClient, GuardError, PaymentBlocked
from ..mandate import attach_signature, new_wallet, sign_typed_data
from ..policy import GuardContext, PaymentIntent, SpendPolicy, evaluate
from ..util import now, parse_iso
from .mcp_models import PaymentRequiredResult
from .spec import (
    IDENTIFIER,
    META_DECISION,
    META_PAYMENT,
    META_STATUS,
    PAYLOAD_TYPES,
    RESULT_PAYMENT_REQUIRED,
    SCHEME,
    VERSION,
    Codes,
    decision_view,
    hsp_payment_payload,
    hsp_ref,
    pick_requirement,
    requirement_amount_usd,
    signed_mandate_payload,
)

EventFn = Callable[[dict[str, Any]], Awaitable[None] | None]


async def _emit(cb: EventFn | None, step: str, status: str, title: str, **data: Any) -> None:
    if cb is None:
        return
    r = cb({"step": step, "status": status, "title": title, **{k: v for k, v in data.items() if v is not None}})
    if asyncio.iscoroutine(r):
        await r


@dataclass
class PayResult:
    status: str                                # paid | blocked | approval_timeout | approval_rejected | price_exceeded | failed
    payload: dict[str, Any] | None = None      # PaymentPayload when paid
    decision: dict[str, Any] | None = None     # raw guard decision
    message: str = ""
    extra: dict[str, Any] = field(default_factory=dict)


class Payer(Protocol):
    async def pay(self, required: dict[str, Any], *, call: dict[str, Any] | None, emit: EventFn | None) -> PayResult: ...


class GuardPayer:
    """Pays with a wallet custodied by the spend-policy guard (sign happens only if the policy passes)."""

    def __init__(self, guard: GuardClient, wallet_id: str, *, scope_id: str | None = None, agent: str = "mcp-client",
                 purpose: str = "mcp-tool-call", approval_wait_sec: float = 0, max_price_usd: str | None = None,
                 wait_for: str = "payment-included", on_approval: EventFn | None = None):
        self.guard = guard
        self.wallet_id = wallet_id
        self.scope_id = scope_id
        self.agent = agent
        self.purpose = purpose
        self.approval_wait_sec = approval_wait_sec
        self.max_price_usd = max_price_usd
        self.wait_for = wait_for
        self.on_approval = on_approval

    async def pay(self, required: dict[str, Any], *, call: dict[str, Any] | None, emit: EventFn | None) -> PayResult:
        amount = requirement_amount_usd(required)
        ref = hsp_ref(required)
        if self.max_price_usd and to_decimal(amount) > to_decimal(self.max_price_usd):
            await _emit(emit, "guard", "blocked", "Client price cap exceeded",
                        detail=f"${amount} > cap ${fmt_amount(self.max_price_usd)}")
            return PayResult(Codes.PRICE_EXCEEDED, message=f"Price ${amount} exceeds the cap ${fmt_amount(self.max_price_usd)}")
        await _emit(emit, "guard", "running", "Checking the spend policy", amount=amount)
        try:
            auth = await self.guard.authorize(self.wallet_id, ref["flowId"], scope_id=self.scope_id, purpose=self.purpose,
                                              agent=self.agent, wait_for=self.wait_for,
                                              context={"resource": (required.get("resource") or {}).get("url"),
                                                       "tool": (call or {}).get("name"), "protocol": "mcp+mandatepay"})
        except PaymentBlocked as e:
            d = e.decision
            await _emit(emit, "guard", "blocked", "Policy violation — not signed", detail=d.get("summary"),
                        decision_id=d.get("decision_id"), violations=d.get("violations"))
            return PayResult(Codes.POLICY_BLOCKED, decision=d, message=d.get("summary") or "blocked")
        except ApprovalPending as e:
            d = e.decision
            await _emit(emit, "guard", "approval", "Waiting for human approval", detail=d.get("summary"),
                        decision_id=d.get("decision_id"), approval_id=d.get("approval_id"), amount=amount,
                        wait_sec=self.approval_wait_sec)
            if self.on_approval:
                r = self.on_approval({**d, "amount_usd": d.get("amount_usd") or amount, "call": call})
                if asyncio.iscoroutine(r):
                    await r
            if self.approval_wait_sec <= 0:
                return PayResult(Codes.APPROVAL_REQUIRED, decision=d, message="Waiting for human approval")
            res = await self._wait_approval(d, emit)
            if res.status != "paid":
                return res
            auth = res.decision or {}
        except GuardError as e:
            await _emit(emit, "guard", "failed", "Guard error", detail=str(e))
            return PayResult("failed", message=str(e))
        await _emit(emit, "guard", "done", "Policy check passed", detail=auth.get("summary"),
                    decision_id=auth.get("decision_id") or auth.get("id"), checks=auth.get("checks"))
        await _emit(emit, "sign", "done", "Payment Mandate signed by the wallet (EIP-712)", payer=auth.get("payer"),
                    mandate_hash=auth.get("mandate_hash"), signature=(auth.get("signature") or "")[:20] + "…")
        pay = auth.get("payment") or {}
        if pay.get("status") == "payment-failed" or auth.get("execution_status") == "failed":
            await _emit(emit, "hsp", "failed", "HSP payment failed", detail=pay.get("status_reason") or auth.get("error"))
            return PayResult("failed", decision=auth, message=pay.get("status_reason") or "payment failed")
        await _emit(emit, "hsp", "done", "HSP Gateway verified and executed on chain", hsp_status=pay.get("status"),
                    tx_hash=pay.get("tx_signature"), flow_id=ref.get("flowId"), block_number=pay.get("block_number"))
        payload = hsp_payment_payload(required, payment_id=ref.get("paymentId") or "", flow_id=ref.get("flowId") or "",
                                      tx_hash=pay.get("tx_signature"), payer=auth.get("payer") or pay.get("payer_address"),
                                      decision_id=auth.get("decision_id") or auth.get("id"), status=pay.get("status"))
        return PayResult("paid", payload=payload, decision=auth)

    async def _wait_approval(self, d: dict[str, Any], emit: EventFn | None) -> PayResult:
        loop = asyncio.get_running_loop()
        end = loop.time() + self.approval_wait_sec
        while loop.time() < end:
            cur = await self.guard.get_decision(d["decision_id"])
            if cur.get("execution_status") == "executed":
                await _emit(emit, "guard", "done", "Human approval granted", detail=cur.get("summary"))
                return PayResult("paid", decision={**cur, "decision_id": cur.get("id")})
            if cur.get("result") in ("deny", "rejected") or cur.get("execution_status") in ("rejected", "failed", "blocked"):
                await _emit(emit, "guard", "blocked", "Approval rejected", detail=cur.get("summary"))
                return PayResult(Codes.APPROVAL_REJECTED, decision=cur, message=cur.get("summary") or "rejected")
            await asyncio.sleep(1.0)
        # give up: withdraw the pending approval so a late click can never execute an orphan payment
        cur: dict[str, Any] = d
        if d.get("approval_id"):
            try:
                cur = await self.guard.reject(d["approval_id"], f"Approval timed out ({int(self.approval_wait_sec)}s) — "
                                                                "the agent withdrew the payment request")
            except GuardError:
                cur = await self.guard.get_decision(d["decision_id"])     # approved at the last moment?
                if cur.get("execution_status") == "executed":
                    await _emit(emit, "guard", "done", "Human approval granted", detail=cur.get("summary"))
                    return PayResult("paid", decision={**cur, "decision_id": cur.get("id")})
        await _emit(emit, "guard", "blocked", "Approval timed out — request withdrawn",
                    detail=f"Not approved within {int(self.approval_wait_sec)}s, so nothing was signed")
        return PayResult(Codes.APPROVAL_TIMEOUT, decision={**cur, "approval_id": d.get("approval_id")},
                         message="Approval timed out — the approval request was withdrawn")


class LocalKeyPayer:
    """Signs the AP2 Payment Mandate with a local key after a local spend-policy check (no custodian).

    ``trusted_merchants`` is the payer's pinned merchant directory ``{name: {"public_key_pem", "pay_to": [...]}}``:
    the merchant's ES256K Cart Mandate signature and recipient address are verified against it before signing.
    """

    def __init__(self, private_key: str, address: str, *, policy: SpendPolicy | None = None,
                 spent_today_usd: str = "0", timeout: float = 20,
                 trusted_merchants: dict[str, dict[str, Any]] | None = None):
        self.private_key = private_key
        self.address = address
        self.policy = policy or SpendPolicy(max_per_tx_usd="1.00", daily_limit_usd="10.00")
        self.spent_today = to_decimal(spent_today_usd)
        self.timeout = timeout
        self.trusted = trusted_merchants or {}

    @staticmethod
    async def sandbox_directory(gateway_url: str) -> dict[str, dict[str, Any]]:
        """Pin the sandbox gateway's merchant directory (HSP sandbox only; production pins keys out of band)."""
        async with httpx.AsyncClient(timeout=10) as http:
            rows = (await http.get(f"{gateway_url.rstrip('/')}/sandbox/merchants")).json()
        return {m["merchant_name"]: {"public_key_pem": m["public_key_pem"], "pay_to": m.get("pay_to") or []} for m in rows}

    def _merchant_signature(self, flow: dict[str, Any]) -> str:
        contents = flow["cart_mandate"]["contents"]
        m = self.trusted.get(contents.get("merchant_name") or flow.get("merchant_name") or "")
        if not m or not m.get("public_key_pem"):
            return "unknown_merchant"
        try:
            claims = es256k.verify_jwt(flow["cart_mandate"]["merchant_authorization"], m["public_key_pem"], leeway=10 ** 9)
        except es256k.JwtError:
            return "invalid"
        return "valid" if claims.get("cart_hash") == hash_canonical(contents) else "hash_mismatch"

    @classmethod
    def generate(cls, **kw: Any) -> LocalKeyPayer:
        key, address = new_wallet()
        return cls(key, address, **kw)

    async def pay(self, required: dict[str, Any], *, call: dict[str, Any] | None, emit: EventFn | None) -> PayResult:
        idx, accepted = pick_requirement(required)
        ref = hsp_ref(required)
        amount = requirement_amount_usd(required)
        extra = accepted.get("extra") or {}
        await _emit(emit, "guard", "running", "Checking the local spend policy", amount=amount)
        gateway = ref.get("gateway") or ""
        async with httpx.AsyncClient(timeout=self.timeout) as http:
            fr = await http.get(f"{gateway}/api/v1/payment/flow/{ref['flowId']}")
        flow = fr.json().get("data", {}) if fr.status_code == 200 else {}
        sig = self._merchant_signature(flow) if flow else "unknown_merchant"
        intent = PaymentIntent(payer=self.address, merchant_name=ref.get("merchant"), pay_to=accepted.get("payTo") or "",
                               amount_usd=amount, token=extra.get("symbol") or "", network=extra.get("networkName") or "",
                               cart_mandate_id=ref.get("cartMandateId"), payment_request_id=ref.get("paymentRequestId"),
                               cart_expiry=parse_iso(ref.get("cartExpiry")), purpose="mcp-tool-call", merchant_signature=sig)
        directory = {name: list(m.get("pay_to") or []) for name, m in self.trusted.items()}
        decision = evaluate(self.policy, intent, GuardContext(now=now(), spent_24h_usd=fmt_amount(self.spent_today),
                                                              merchant_addresses=directory))
        if decision.result != "allow":
            # a local key has no human-approval channel: anything not plainly allowed is not signed
            viol = [v.model_dump() for v in decision.violations]
            await _emit(emit, "guard", "blocked", "Local policy violation — not signed", detail=decision.summary, violations=viol)
            return PayResult(Codes.POLICY_BLOCKED, decision={"result": "deny", "summary": decision.summary, "violations": viol},
                             message=decision.summary)
        await _emit(emit, "guard", "done", "Local policy passed", detail=decision.summary)
        async with httpx.AsyncClient(timeout=self.timeout) as http:
            r = await http.get(f"{gateway}/api/v1/payment/flow/{ref['flowId']}/typed-data",
                               params={"payer": self.address, "method_index": 0})
            body = r.json()
        unsigned = body.get("data") if isinstance(body, dict) and "data" in body else body
        signature = sign_typed_data(self.private_key, unsigned["typed_data"])
        signed = attach_signature(unsigned, signature)
        self.spent_today += to_decimal(amount)
        await _emit(emit, "sign", "done", "Payment Mandate signed locally (EIP-712)", payer=self.address,
                    mandate_hash=unsigned.get("mandate_hash"), signature=signature[:20] + "…")
        return PayResult("paid", payload=signed_mandate_payload(required, payment_mandate=signed, payer=self.address),
                         extra={"method_index": idx})


class MandatePayClient(ClientExtension):
    """Client side of MandatePay: advertises support and resolves ``payment-required`` claims."""

    identifier = IDENTIFIER

    def __init__(self, payer: Payer, *, on_event: EventFn | None = None, on_message: EventFn | None = None):
        self.payer = payer
        self.on_event = on_event
        self.on_message = on_message   # protocol inspector hook (JSON-RPC level summaries)

    def settings(self) -> dict[str, Any]:
        return {"version": VERSION, "schemes": [SCHEME], "payloads": list(PAYLOAD_TYPES)}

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
        await _emit(self.on_event, "mandate", "done", "Cart Mandate received (payment-required)", merchant=ref.get("merchant"),
                    amount=amount, flow_id=ref.get("flowId"), cart_mandate_id=ref.get("cartMandateId"),
                    cart_expiry=ref.get("cartExpiry"), items=ref.get("items"), tool=name)
        res = await self.payer.pay(required, call={"name": name, "arguments": args}, emit=self.on_event)
        if res.status != "paid" or not res.payload:
            dv = decision_view(res.decision)
            body = {"error": res.status, "message": res.message, "decision": dv, "paymentRequired": required}
            lines = [f"[{res.status}] {res.message}"] + [f"- {v['code']}: {v['detail']}" for v in (dv or {}).get("violations") or []]
            return mt.CallToolResult(is_error=True, content=[mt.TextContent(type="text", text="\n".join(lines))],
                                     structured_content=body,
                                     meta={META_DECISION: dv, META_STATUS: {"code": res.status, "mode": "native",
                                                                            "approvalId": (res.decision or {}).get("approval_id")}})
        await self._log("out", "tools/call", {"name": name, "arguments": args, "_meta": {META_PAYMENT: res.payload}},
                        f"→ retry with _meta payment ({res.payload['payload']['type']})")
        await _emit(self.on_event, "result", "running", "Retrying with payment proof", tool=name)
        final = await cctx.session.call_tool(name, args, read_timeout_seconds=cctx.read_timeout_seconds,
                                             meta={META_PAYMENT: res.payload})
        ok = isinstance(final, mt.CallToolResult) and not final.is_error
        rc = ((getattr(final, "meta", None) or {}) .get(f"{IDENTIFIER}/receipt") or {})
        await self._log("in", "tools/call", {"isError": getattr(final, "is_error", None), "_meta": getattr(final, "meta", None)},
                        "← result + receipt" if ok else "← error")
        await _emit(self.on_event, "result", "done" if ok else "failed", "Result received" if ok else "Result failed",
                    tx_hash=rc.get("txHash"), hsp_status=rc.get("status"))
        return final  # type: ignore[return-value]


def _clip(obj: Any, limit: int = 4000) -> Any:
    s = json.dumps(obj, ensure_ascii=False, default=str)
    return obj if len(s) <= limit else json.loads(json.dumps({"_truncated": s[:limit] + "…"}))
