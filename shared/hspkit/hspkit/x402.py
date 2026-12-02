"""HTTP 402 payment flow on the HSP MCP rail — the consumer side.

``PayingClient`` is the reference payer for a custodied wallet:

1. call the paid endpoint; the market answers ``402`` with the HSP order it opened for this call
   (``flow_id``, merchant, pay-to, amount, token, expiry, ``invocation_id``);
2. ask the Spend Guard to pay that order on exactly those terms (``GuardClient.authorize``: the 24 pre-signature
   checks, the spend policy, the wallet's signature, HSP submit and confirmation);
3. repeat the same request with ``X-HSP-Payment: <invocation id>``; while HSP has not confirmed the payment the
   market answers ``402 payment_not_confirmed`` and the client asks again until its wait ends.

Every step is emitted as an event so a UI can show
``HSP order → pre-signature checks and spend policy → wallet signature → HSP confirmation → result``.
A payment whose outcome is not known yet is never paid a second time: it ends as ``PaymentUnconfirmed`` with the
invocation id, and the result can be collected later.
"""
from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

import httpx

from .canonical import fmt_amount, hash_canonical, to_decimal
from .guard_client import ApprovalPending, GuardClient, GuardError, PaymentBlocked
from .util import iso_now

PAYMENT_HEADER = "X-HSP-Payment"   # the invocation id of a paid order (``hsp-mcp:<flow_id>`` is accepted too)
PAYER_HEADER = "X-Payer"           # the wallet that will pay, when it is not the account's own custodial wallet
NOT_CONFIRMED = "payment_not_confirmed"
EXPECTED_FIELDS = ("merchant_name", "pay_to", "amount_usd", "network", "coin")


def request_fingerprint(*parts: Any) -> str:
    """What a payment is bound to (agent and input): the paid retry must send the same request."""
    return hash_canonical(list(parts))


EventCb = Callable[[dict[str, Any]], Awaitable[None] | None]


class PriceExceeded(RuntimeError):
    def __init__(self, amount: str, limit: str):
        super().__init__(f"price {amount} exceeds client max {limit}")
        self.amount = amount
        self.limit = limit


class PaymentFailed(RuntimeError):
    """HSP or the guard reported that the payment failed: nothing was paid (or it was refused after signing)."""

    def __init__(self, message: str, decision: dict[str, Any] | None = None):
        super().__init__(message)
        self.decision = decision or {}


class PaymentUnconfirmed(RuntimeError):
    """The payment may have moved but is not confirmed (or the result could not be collected) within the wait.
    Never pay again: collect the result later with the invocation id."""

    def __init__(self, message: str, *, invocation_id: str | None, decision: dict[str, Any] | None = None,
                 order: dict[str, Any] | None = None):
        super().__init__(message)
        self.invocation_id = invocation_id
        self.decision = decision or {}
        self.order = order or {}


@dataclass
class PaidResult:
    status_code: int
    data: Any
    paid: bool = False
    receipt: dict[str, Any] | None = None
    decision: dict[str, Any] | None = None
    events: list[dict[str, Any]] = field(default_factory=list)
    invocation_id: str | None = None
    order: dict[str, Any] | None = None


def order_from_402(body: Any) -> dict[str, Any] | None:
    """The HSP order in a market's 402 answer, or None when the 402 is not an order to pay."""
    if not isinstance(body, dict) or body.get("rail") != "hsp-mcp" or not body.get("flow_id"):
        return None
    if any(not body.get(k) for k in EXPECTED_FIELDS):
        return None
    return body


def expected_from_order(order: dict[str, Any]) -> dict[str, str]:
    """The terms the buyer agrees to, from the market's answer (the buyer's own state, never HSP's)."""
    return {k: str(order[k]) for k in EXPECTED_FIELDS}


class PayingClient:
    """x402-style consumer on the HSP MCP rail: request → 402 order → guard authorize → retry with the payment id."""

    def __init__(self, guard: GuardClient, wallet_id: str, *, agent: str, scope_id: str | None = None,
                 purpose: str | None = None, wait_for: str | None = None, on_event: EventCb | None = None,
                 timeout: float = 180.0, redeem_wait: float = 120.0, poll: float = 1.0,
                 default_headers: dict | None = None, transport: httpx.AsyncBaseTransport | None = None):
        self.guard = guard
        self.wallet_id = wallet_id
        self.agent = agent
        self.scope_id = scope_id
        self.purpose = purpose
        self.wait_for = wait_for
        self.on_event = on_event
        self.timeout = timeout          # one HTTP request (an agent run can take a while) and the guard's payment wait
        self.redeem_wait = redeem_wait  # how long the paid retry keeps asking while HSP has not confirmed
        self.poll = poll
        self.default_headers = default_headers or {}
        self.transport = transport

    async def _emit(self, events: list[dict[str, Any]], step: str, status: str, title: str, **data: Any) -> None:
        ev = {"step": step, "status": status, "title": title, "at": iso_now(), **data}
        events.append(ev)
        if self.on_event:
            r = self.on_event(ev)
            if asyncio.iscoroutine(r):
                await r

    async def request(self, method: str, url: str, *, json_body: Any = None, headers: dict | None = None,
                      max_price_usd: str | None = None, approval_wait_sec: float = 0,
                      label: str | None = None) -> PaidResult:
        events: list[dict[str, Any]] = []
        hdrs = {**self.default_headers, **(headers or {})}
        async with httpx.AsyncClient(timeout=self.timeout, transport=self.transport) as http:
            r = await http.request(method, url, json=json_body, headers=hdrs)
            body = _json(r)
            order = order_from_402(body) if r.status_code == 402 else None
            if order is None:
                return PaidResult(r.status_code, body, events=events)
            inv_id = order.get("invocation_id") or order.get("payment_id")
            amount = str(order["amount_usd"])
            await self._emit(events, "mandate", "done", "HSP order received", label=label, invocation_id=inv_id,
                             flow_id=order["flow_id"], merchant=order["merchant_name"], amount=amount,
                             token=order["coin"], network=order["network"], chain_id=order.get("chain_id"),
                             pay_to=order["pay_to"], payer=order.get("payer"), expires_at=order.get("expires_at"),
                             payment_url=order.get("payment_url"))
            if max_price_usd is not None and to_decimal(amount) > to_decimal(max_price_usd):
                await self._emit(events, "guard", "blocked", "Client price cap exceeded",
                                 detail=f"${fmt_amount(amount)} > cap ${fmt_amount(max_price_usd)}")
                raise PriceExceeded(amount, max_price_usd)
            auth = await self._authorize(order, url, label, approval_wait_sec, events)
            pay = auth.get("payment") or {}
            unconfirmed = auth.get("execution_status") == "unconfirmed"
            hsp = {"hsp_status": pay.get("status"), "tx_hash": auth.get("tx_hash") or pay.get("tx_signature"),
                   "chain_id": order.get("chain_id"), "explorer_url": auth.get("explorer_url"),
                   "flow_id": order["flow_id"]}
            if unconfirmed:
                await self._emit(events, "hsp", "unconfirmed", "HSP has not confirmed the payment yet",
                                 detail=auth.get("error") or "Submitted; waiting for HSP to confirm it on chain", **hsp)
            else:
                await self._emit(events, "hsp", "done", "HSP submitted the payment · confirmed on chain", **hsp)
            hdrs2 = {**hdrs, PAYMENT_HEADER: inv_id}
            loop = asyncio.get_running_loop()
            deadline = loop.time() + self.redeem_wait
            while True:
                # the guard has paid (or may have): from here on no failure is "failed". A transport error or a
                # timeout of the paid retry (it includes the seller agent's run) is asked again until redeem_wait
                # is over, then reported as unconfirmed with the invocation id, to be collected later
                try:
                    r2 = await http.request(method, url, json=json_body, headers=hdrs2)
                except httpx.HTTPError as e:
                    r2, body2 = None, {"message": f"The market did not answer the paid request ({type(e).__name__}: {e})"}
                    waiting = True
                else:
                    body2 = _json(r2)
                    waiting = isinstance(body2, dict) and (
                        (r2.status_code == 402 and body2.get("error") == NOT_CONFIRMED)
                        or (r2.status_code == 502 and body2.get("error") == "hsp_unreachable"))
                if not waiting:
                    break
                if loop.time() >= deadline:
                    msg = (body2.get("message") if isinstance(body2, dict) else None) or "The payment is not confirmed yet"
                    await self._emit(events, "result", "unconfirmed", "Result not collected yet", detail=msg,
                                     http_status=r2.status_code if r2 is not None else None, invocation_id=inv_id)
                    raise PaymentUnconfirmed(msg, invocation_id=inv_id, decision=auth, order=order)
                await asyncio.sleep(self.poll)
            assert r2 is not None
            if unconfirmed and r2.status_code < 400:
                await self._emit(events, "hsp", "done", "HSP submitted the payment · confirmed on chain", **hsp)
            receipt = body2.get("receipt") if isinstance(body2, dict) else None
            ok = r2.status_code < 400
            await self._emit(events, "result", "done" if ok else "failed",
                             "Result received" if ok else f"Result failed ({r2.status_code})", http_status=r2.status_code,
                             invocation_id=inv_id, tx_hash=(receipt or {}).get("tx_hash") or hsp["tx_hash"])
            return PaidResult(r2.status_code, body2, paid=True, invocation_id=inv_id, order=order, decision=auth,
                              receipt=receipt or {"amount": amount, "tx_hash": hsp["tx_hash"], "flow_id": order["flow_id"],
                                                  "merchant": order["merchant_name"], "payment_id": inv_id},
                              events=events)

    async def _authorize(self, order: dict[str, Any], url: str, label: str | None, approval_wait_sec: float,
                         events: list[dict[str, Any]]) -> dict[str, Any]:
        await self._emit(events, "guard", "running", "Pre-signature checks and spend policy")
        try:
            auth = await self.guard.authorize(
                self.wallet_id, order["flow_id"], expected=expected_from_order(order), scope_id=self.scope_id,
                purpose=self.purpose, agent=self.agent, wait_for=self.wait_for, timeout_sec=self.timeout,
                context={"url": url, "label": label, "invocation_id": order.get("invocation_id")})
        except PaymentBlocked as e:
            d = e.decision
            await self._emit(events, "guard", "blocked", "Blocked before signing", detail=d.get("summary"),
                             decision_id=d.get("decision_id"), violations=d.get("violations"), checks=d.get("checks"))
            raise
        except ApprovalPending as e:
            d = e.decision
            await self._emit(events, "guard", "approval", "Waiting for human approval", detail=d.get("summary"),
                             decision_id=d.get("decision_id"), approval_id=d.get("approval_id"), checks=d.get("checks"))
            if approval_wait_sec <= 0:
                raise
            auth = await self._wait_approval(d, approval_wait_sec, events)
        except GuardError as e:
            body = e.body if isinstance(e.body, dict) else {}
            if body.get("execution_status") == "failed":  # signed (or not), and HSP or the guard said it failed
                await self._emit(events, "guard", "done", "Pre-signature checks and spend policy passed",
                                 decision_id=body.get("decision_id"), checks=body.get("checks"))
                await self._emit(events, "hsp", "failed", "The payment failed", detail=body.get("error") or str(e),
                                 tx_hash=body.get("tx_hash"))
                raise PaymentFailed(body.get("error") or str(e), body) from e
            detail = body.get("detail") if isinstance(body.get("detail"), dict) else {}
            await self._emit(events, "guard", "failed", "The payment could not be started",
                             detail=detail.get("message") or str(e), error=detail.get("error"))
            raise
        await self._emit(events, "guard", "done", "Pre-signature checks and spend policy passed",
                         detail=auth.get("summary"), decision_id=auth.get("decision_id"), checks=auth.get("checks"))
        await self._emit(events, "sign", "done", "Wallet signed the EIP-3009 authorization", payer=auth.get("payer"),
                         mandate_hash=auth.get("mandate_hash"), valid_until=auth.get("signed_until"))
        return auth

    async def _wait_approval(self, pending: dict[str, Any], wait: float, events: list[dict[str, Any]]) -> dict[str, Any]:
        decision_id = pending["decision_id"]
        loop = asyncio.get_running_loop()
        end = loop.time() + wait
        while loop.time() < end:
            d = await self.guard.get_decision(decision_id)
            if d.get("execution_status") in ("executed", "unconfirmed"):
                return d
            if d.get("result") in ("deny", "rejected") or d.get("execution_status") in ("rejected", "blocked"):
                await self._emit(events, "guard", "blocked", "Approval rejected", detail=d.get("summary"))
                raise PaymentBlocked(d.get("summary", "rejected"), 403, d)
            if d.get("execution_status") == "failed":
                await self._emit(events, "hsp", "failed", "The payment failed", detail=d.get("error"))
                raise PaymentFailed(d.get("error") or "The payment failed", d)
            await asyncio.sleep(1.0)
        # give up: withdraw the pending approval so a late approval cannot execute an orphan payment
        cur: dict[str, Any] = pending
        if pending.get("approval_id"):
            try:
                cur = await self.guard.reject(pending["approval_id"], f"Approval timed out ({int(wait)}s), the call was cancelled")
            except GuardError:
                cur = await self.guard.get_decision(decision_id)
                if cur.get("execution_status") in ("executed", "unconfirmed"):
                    return cur
        await self._emit(events, "guard", "blocked", "Approval timed out, request withdrawn",
                         detail=f"Not approved within {int(wait)}s, so nothing was signed")
        raise ApprovalPending("approval timeout", 202, {**cur, "decision_id": decision_id,
                                                         "approval_id": pending.get("approval_id")})


def _json(r: httpx.Response) -> Any:
    try:
        return r.json()
    except ValueError:
        return r.text
