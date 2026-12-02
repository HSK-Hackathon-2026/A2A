"""Paying one HSP order through the MCP path, with the pre-signature checks in between.

    get_chain_config → get_order → check_order → prepare_payment → check_quote → human approval → sign
    → finalize_payment → check_final → human approval → submit_payment → query_payment

``sign`` receives the canonical object rebuilt from the checked values (``hsp_mcp_checks.signable``) and returns
the signature, so the key never enters this module. ``approve`` is the human: the HSP server's own rules ask for
a confirmation of pay_to, the payer address and the amount before signing and again before submitting. A
``block`` finding stops the payment and is never offered for approval.

Rules that keep one order from being paid twice:
- a new quote is signed only after the previous signature can no longer be used (its deadline plus a margin for
  clock differences has passed). ``PayResult.signed_until`` says when that is; pass it back as
  ``prior_signed_until`` when the same order is paid again in a later run;
- once a request that carries the signature got no answer (finalize or submit), the outcome is ``unknown``
  (the server may have it), never ``failed``.
"""
from __future__ import annotations

import asyncio
import inspect
import time
from collections.abc import Awaitable, Callable
from dataclasses import asdict, dataclass, field
from datetime import datetime
from decimal import Decimal
from typing import Any

from .canonical import fmt_amount
from .hsp_mcp import HspMcpClient, HspMcpError
from .hsp_mcp_checks import (
    Expected,
    check_final,
    check_order,
    check_quote,
    signable,
    signed_deadline,
    summary,
    verdict,
    violations,
)
from .hsp_status import money
from .mandate import typed_data_hash
from .networks import X402_METHOD, Token
from .policy import Check
from .util import iso, now

Signer = Callable[[dict[str, Any]], Awaitable[str] | str]
Approver = Callable[[str, dict[str, Any]], Awaitable[bool] | bool]  # step is "sign" or "submit"; True approves

SETTLED = frozenset({"payment-included", "payment-safe", "payment-finalized"})
CLOCK_MARGIN_SEC = 120  # our clock may run ahead of the chain's: wait this much past a signature's deadline


@dataclass
class PayResult:
    outcome: str  # settled | pending | unknown | blocked | declined | failed
    reason: str = ""
    flow_id: str | None = None
    payment_request_id: str | None = None
    token_total_raw: str | None = None
    status: str | None = None
    attribution_verified: bool | None = None
    payment: dict[str, Any] | None = None
    signed_until: int | None = None  # unix time until which a signature made in this run stays usable
    signed_hash: str | None = None  # EIP-712 digest of what the wallet signed: evidence of the exact terms
    checks: list[Check] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["checks"] = [c.model_dump() for c in self.checks]
        return d

    def stop(self, outcome: str, reason: str) -> PayResult:
        self.outcome, self.reason = outcome, reason
        return self


async def _maybe(v: Any) -> Any:
    return await v if inspect.isawaitable(v) else v


def cart_mandate(*, order_id: str, payment_request_id: str, label: str, amount_usd: str, token: Token,
                 cart_expiry: datetime) -> dict[str, Any]:
    """A one-item CartMandate for create_order, paid with ``token`` (an entry of ``networks.TOKENS``).
    The server writes pay_to and merchant_authorization itself."""
    return {"contents": {
        "id": order_id,
        "cart_expiry": iso(cart_expiry),
        "payment_request": {
            "method_data": [{"supported_methods": X402_METHOD, "data": {
                "x402Version": 2, "network": token.network, "chain_id": token.chain_id,
                "contract_address": token.contract, "coin": token.coin}}],
            "details": {"id": payment_request_id,
                        "display_items": [{"label": label, "amount": money(amount_usd)}],
                        "total": {"label": "Total", "amount": money(amount_usd)}},
        },
    }}


def _facts(expected: Expected, tok: Token, prepared: dict[str, Any], to_sign: dict[str, Any], checks: list[Check],
           at: datetime) -> dict[str, Any]:
    """What the human sees before approving: every value comes from the object that will be signed."""
    msg = to_sign["message"]
    value = int(msg["value"] if tok.protocol == "eip3009" else msg["permitted"]["amount"])
    deadline = signed_deadline(to_sign) or 0
    return {"merchant_name": expected.merchant_name, "pay_to": expected.pay_to, "payer": expected.payer,
            "amount_usd": expected.amount_usd, "token": tok.coin, "token_address": expected.token,
            "network": tok.network, "chain_id": expected.chain_id, "token_total_raw": str(value),
            "token_amount": f"{fmt_amount(Decimal(value) / (Decimal(10) ** tok.decimals))} {tok.coin}",
            "signed_to": msg.get("to"), "spender": msg.get("spender"),
            # for an approver that asks the chain: the domain the signature binds to, and its one-time number
            "domain": dict(to_sign.get("domain") or {}), "nonce": msg.get("nonce"), "protocol": tok.protocol,
            "valid_for_sec": deadline - int(at.timestamp()), "quote_expires_at": prepared.get("quote_expires_at"),
            "warnings": [f"[{c.code}] {c.detail}" for c in violations(checks)]}


def _alive(until: int | None, at: datetime) -> int:
    """Seconds a signature with deadline ``until`` must still be treated as usable (0 when it is safely dead)."""
    return max(0, (until or 0) + CLOCK_MARGIN_SEC - int(at.timestamp()))


async def pay_order(client: HspMcpClient, flow_id: str, expected: Expected, *, sign: Signer, approve: Approver,
                    clock: Callable[[], datetime] = now, wait_for: frozenset[str] = SETTLED,
                    timeout: float = 120.0, poll: float = 2.0, prior_signed_until: int | None = None,
                    on_signing: Callable[[int], Any] | None = None) -> PayResult:
    """``prior_signed_until``: deadline of a signature this payer may still have out (from any earlier run).
    ``on_signing(deadline)`` is called right before the wallet signs; the caller must write the deadline down
    there, so that a crash after this point cannot lose it."""
    res = PayResult("failed", flow_id=flow_id, signed_until=prior_signed_until)
    if _alive(prior_signed_until, clock()):
        return res.stop("failed", f"An earlier signature is still valid for {_alive(prior_signed_until, clock())}s. "
                                  "To avoid paying twice, pay again after it expires")
    try:
        cfg = await client.get_chain_config()
        order = await client.get_order(flow_id)
        res.payment_request_id = order.get("payment_request_id")
        order_checks = check_order(expected, order, cfg)
        res.checks = list(order_checks)
        tok = expected.local_token
        if tok is None or verdict(res.checks) == "deny":
            return res.stop("blocked", summary(res.checks))
        for attempt in (1, 2):
            if attempt == 2:  # before a second quote: the order may have been paid or closed in the meantime
                order = await client.get_order(flow_id)
                order_checks = check_order(expected, order, cfg)
                if verdict(order_checks) == "deny":
                    res.checks = list(order_checks)
                    return res.stop("blocked", summary(res.checks))
            prepared = await client.prepare_payment(flow_id, expected.payer, tok.protocol)
            res.token_total_raw = str(prepared.get("token_total_raw"))
            res.checks = order_checks + check_quote(expected, order, prepared, cfg, clock())
            if verdict(res.checks) == "deny":
                return res.stop("blocked", summary(res.checks))
            to_sign = signable(prepared["eip712"], tok.protocol)
            facts = _facts(expected, tok, prepared, to_sign, res.checks, clock())
            if await _maybe(approve("sign", facts)) is not True:
                return res.stop("declined", "Approval before signing was declined")
            if verdict(check_quote(expected, order, prepared, cfg, clock())) == "deny":
                # the human took longer than the quote lives; nothing was signed, so a new quote is safe
                if attempt == 1:
                    continue
                return res.stop("failed", "The quote expired while waiting for approval")
            deadline = signed_deadline(to_sign) or 0
            if on_signing is not None:
                await _maybe(on_signing(deadline))
            try:
                signature = await _maybe(sign(to_sign))
            except Exception as e:  # noqa: BLE001 - the signer failed, so no signature left this process
                return res.stop("failed", f"Could not sign ({e})")
            res.signed_until, res.signed_hash = deadline, typed_data_hash(to_sign)
            # from here on the server may hold a usable signature, whatever happens next
            kept = ("The signature was made and sent to the server, but the payment was not submitted. "
                    "Do not pay again until the signature expires")
            try:
                final = await client.finalize_payment(signature, prepared)
            except HspMcpError as e:
                if e.kind == "tool":
                    return res.stop("failed", f"finalize_payment: {e} — {kept}")
                return res.stop("unknown", f"No response to finalize_payment ({e}). {kept}")
            final_checks = check_final(expected, to_sign, final, int(facts["token_total_raw"]))
            res.checks = res.checks + final_checks
            mandate_json = final.get("payment_mandate_json")
            if verdict(final_checks) == "deny" or not isinstance(mandate_json, str):
                return res.stop("blocked", f"{summary(final_checks)} — {kept}")
            facts = {**facts, "warnings": [f"[{c.code}] {c.detail}" for c in violations(res.checks)],
                     "final_verified": verdict(final_checks) == "allow"}
            if await _maybe(approve("submit", facts)) is not True:
                return res.stop("declined", f"Approval before submitting was declined. {kept}")
            try:
                await client.submit_payment(mandate_json)
                break
            except HspMcpError as e:
                if e.kind != "tool":  # no answer from the server: the payment may have been accepted
                    return res.stop("unknown", f"No response to submit_payment ({e}). The payment may have been accepted. "
                                               "Check with track_payment")
                if not e.quote_expired:
                    # an error after the server had the signed payment in hand: it does not prove nothing was taken
                    return res.stop("unknown", f"submit_payment ended with an error ({e}). The server already had the "
                                               "signed payment, so it may have been accepted. Check with track_payment "
                                               "and do not pay again until the signature expires")
                left = _alive(res.signed_until, clock())
                if left > 0:
                    return res.stop("failed", "The quote expired, but the signature made for it is still valid for "
                                              f"{left}s. To avoid paying twice, pay again after it expires")
                if attempt == 2:
                    return res.stop("failed", f"The quote expired twice ({e}). Create a new order and pay that one")
    except HspMcpError as e:
        return res.stop("failed", f"{e.tool + ': ' if e.tool else ''}{e}")
    try:
        return await track_payment(client, expected, flow_id, res, wait_for=wait_for, timeout=timeout, poll=poll)
    except Exception as e:  # noqa: BLE001 - after submit, no error may read as "not paid"
        return res.stop("unknown", f"The payment was submitted, but its status could not be queried ({e}). "
                                   "Check again with track_payment")


async def track_payment(client: HspMcpClient, expected: Expected, flow_id: str, res: PayResult | None = None, *,
                        wait_for: frozenset[str] = SETTLED, timeout: float = 120.0, poll: float = 2.0) -> PayResult:
    """Poll query_payment until the payment reaches ``wait_for``, fails, or ``timeout`` passes."""
    res = res or PayResult("pending", flow_id=flow_id)
    deadline = time.monotonic() + timeout
    while True:
        q = await client.query_payment(expected.merchant_name, flow_id=flow_id)
        res.status, res.attribution_verified, res.payment = q.get("status"), q.get("attribution_verified"), q.get("payment")
        if res.status == "payment-failed":
            return res.stop("failed", str((res.payment or {}).get("status_reason") or "The payment failed"))
        if res.status in wait_for:
            res.stop("settled", "")
            break
        if time.monotonic() >= deadline:
            res.stop("pending", "Not confirmed yet. Query again with track_payment")
            break
        await asyncio.sleep(poll)
    if res.attribution_verified is not True:
        res.reason = ((res.reason + " · " if res.reason else "")
                      + "Team attribution check failed: merchant_name differs from the stored value")
    return res
