"""HTTP 402 payment flow on top of HSP.

Provider side — ``Paywall``
    Creates an HSP one-time order (Cart Mandate) per paid request and answers
    ``402 Payment Required`` with the payment requirements. When the client retries
    with ``X-HSP-Payment: <payment_id>`` the paywall checks the payment status with
    the HSP merchant API (or the webhook-updated record) before serving the result.

Consumer side — ``PayingClient``
    Calls a paid endpoint, and on 402 asks the Spend Guard to evaluate/sign/submit the
    Payment Mandate (agents never touch keys), then retries with the payment header.
    Every step is emitted as an event so UIs can render
    ``Cart Mandate → policy check → wallet signature → HSP Gateway → result``.
"""
from __future__ import annotations

import asyncio
import base64
import json
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

import httpx

from .canonical import fmt_amount, hash_canonical, to_decimal
from .db import Database, dumps, loads
from .guard_client import ApprovalPending, GuardClient, GuardError, PaymentBlocked
from .merchant import SUCCESS_STATES, HspError, HspMerchantClient, amount_due, meets_confirmation
from .networks import Token
from .util import iso_now, new_id, now, parse_iso

log = logging.getLogger("hspkit.x402")

PAYMENT_HEADER = "X-HSP-Payment"

PAYWALL_SCHEMA = """
CREATE TABLE IF NOT EXISTS paywall_orders (
  id TEXT PRIMARY KEY,
  merchant TEXT NOT NULL,
  resource TEXT NOT NULL,
  sku TEXT,
  description TEXT,
  request_hash TEXT,
  items TEXT,
  fees TEXT,
  amount TEXT NOT NULL,
  cart_mandate_id TEXT UNIQUE,
  payment_request_id TEXT,
  flow_id TEXT,
  payment_url TEXT,
  cart_expiry TEXT,
  confirmation TEXT,
  hsp_status TEXT DEFAULT 'payment-required',
  status TEXT DEFAULT 'pending',
  payer TEXT,
  pay_to TEXT,
  token TEXT,
  network TEXT,
  tx_hash TEXT,
  payment TEXT,
  meta TEXT,
  consumed INTEGER DEFAULT 0,
  created_at TEXT,
  updated_at TEXT,
  paid_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_paywall_flow ON paywall_orders(flow_id);
CREATE INDEX IF NOT EXISTS idx_paywall_prid ON paywall_orders(payment_request_id);
"""


def _row(o: dict[str, Any] | None) -> dict[str, Any] | None:
    if o is None:
        return None
    o = dict(o)
    for k in ("items", "fees", "payment", "meta"):
        o[k] = loads(o.get(k), None)
    o["consumed"] = bool(o.get("consumed"))
    return o


class Paywall:
    def __init__(self, db: Database, merchant: HspMerchantClient, *, prefix: str = "PW",
                 confirmation: str = "payment-included", default_ttl: int = 1800):
        self.db = db
        self.merchant = merchant
        self.prefix = prefix
        self.confirmation = confirmation
        self.default_ttl = default_ttl
        db.execute("SELECT 1")
        for stmt in PAYWALL_SCHEMA.strip().split(";"):
            if stmt.strip():
                db.execute(stmt)

    @property
    def name(self) -> str:
        return self.merchant.cfg.merchant_name

    def get(self, payment_id: str) -> dict[str, Any] | None:
        return _row(self.db.one("SELECT * FROM paywall_orders WHERE id = ?", (payment_id,)))

    def by_payment_request(self, prid: str) -> dict[str, Any] | None:
        return _row(self.db.one("SELECT * FROM paywall_orders WHERE payment_request_id = ?", (prid,)))

    def list(self, limit: int = 200) -> list[dict[str, Any]]:
        rows = self.db.query("SELECT * FROM paywall_orders WHERE merchant = ? ORDER BY created_at DESC LIMIT ?",
                             (self.name, limit))
        return [r for r in (_row(x) for x in rows) if r]

    async def create(self, *, resource: str, items: list[dict[str, Any]], fees: list[dict[str, Any]] | None = None,
                     sku: str | None = None, description: str = "", request_hash: str | None = None,
                     meta: dict[str, Any] | None = None, ttl: int | None = None, redirect_url: str | None = None,
                     confirmation: str | None = None, methods: list[Token] | None = None) -> dict[str, Any]:
        pid = new_id(self.prefix.lower())
        cart_id = f"{self.prefix}-{pid.split('_', 1)[1]}".upper()
        prid = f"{cart_id}-PR"
        contents = self.merchant.build_cart_contents(cart_id=cart_id, payment_request_id=prid, items=items,
                                                     fees=fees, expires_in=ttl or self.default_ttl, methods=methods)
        data = await self.merchant.create_order(contents, redirect_url=redirect_url)
        due = amount_due(contents, 0)
        method0 = contents["payment_request"]["method_data"][0]["data"]
        row = {
            "id": pid, "merchant": self.name, "resource": resource, "sku": sku, "description": description,
            "request_hash": request_hash, "items": dumps(items), "fees": dumps(fees or []), "amount": due,
            "cart_mandate_id": cart_id, "payment_request_id": prid, "flow_id": data["flow_id"],
            "payment_url": data["payment_url"], "cart_expiry": contents["cart_expiry"],
            "confirmation": confirmation or self.confirmation, "pay_to": method0["pay_to"],
            "token": method0["coin"], "network": method0["network"], "meta": dumps(meta or {}),
            "created_at": iso_now(), "updated_at": iso_now(),
        }
        self.db.insert("paywall_orders", row)
        return self.get(pid)  # type: ignore[return-value]

    def requirement(self, order: dict[str, Any]) -> dict[str, Any]:
        """402 response body for ``order``."""
        return {
            "error": "payment_required",
            "x402Version": 2,
            "payment_id": order["id"],
            "resource": order["resource"],
            "description": order.get("description") or "",
            "accepts": [{
                "scheme": "hsp-cart-mandate",
                "protocol": "hsp",
                "network": order["network"],
                "asset": order["token"],
                "amount": order["amount"],
                "currency": "USD",
                "pay_to": order["pay_to"],
                "max_timeout_seconds": max(0, int((parse_iso(order["cart_expiry"]) - now()).total_seconds()))
                if order.get("cart_expiry") else 0,
                "extra": {
                    "gateway": self.merchant.cfg.base_url,
                    "merchant_name": self.name,
                    "flow_id": order["flow_id"],
                    "payment_url": order["payment_url"],
                    "cart_mandate_id": order["cart_mandate_id"],
                    "payment_request_id": order["payment_request_id"],
                    "cart_expiry": order["cart_expiry"],
                    "confirmation": order["confirmation"],
                    "items": order.get("items"),
                    "fees": order.get("fees"),
                },
            }],
            "retry": {"header": PAYMENT_HEADER, "value": order["id"]},
        }

    def requirement_header(self, order: dict[str, Any]) -> str:
        return base64.b64encode(json.dumps(self.requirement(order), ensure_ascii=False).encode()).decode()

    def _apply(self, order: dict[str, Any], payment: dict[str, Any] | None) -> dict[str, Any]:
        if not payment:
            return order
        status = payment.get("status") or order.get("hsp_status")
        upd: dict[str, Any] = {
            "hsp_status": status,
            "payer": payment.get("payer_address") or order.get("payer"),
            "tx_hash": payment.get("tx_signature") or order.get("tx_hash"),
            "payment": dumps(payment),
            "updated_at": iso_now(),
        }
        if status == "payment-failed":
            upd["status"] = "failed"
        elif meets_confirmation(status, order.get("confirmation") or self.confirmation):
            upd["status"] = "paid"
            if not order.get("paid_at"):
                upd["paid_at"] = iso_now()
        elif status in SUCCESS_STATES or status:
            upd["status"] = "pending"
        self.db.update("paywall_orders", "id", order["id"], upd)
        return self.get(order["id"])  # type: ignore[return-value]

    async def refresh(self, payment_id: str) -> dict[str, Any] | None:
        order = self.get(payment_id)
        if order is None:
            return None
        if order["status"] in ("paid", "failed") and order.get("hsp_status") in ("payment-finalized", "payment-failed"):
            return order
        try:
            payment = await self.merchant.get_payment(payment_request_id=order["payment_request_id"])
        except HspError as e:
            log.warning("payment query failed for %s: %s", payment_id, e)
            return order
        return self._apply(order, payment)

    def handle_webhook(self, payload: dict[str, Any]) -> dict[str, Any] | None:
        prid = payload.get("payment_request_id")
        order = self.by_payment_request(prid) if prid else None
        if order is None:
            return None
        payment = {**(order.get("payment") or {}), **payload, "tx_signature": payload.get("tx_signature")}
        return self._apply(order, payment)

    async def verify(self, payment_id: str | None, *, request_hash: str | None = None,
                     resource: str | None = None) -> tuple[dict[str, Any] | None, str]:
        """Return (order, reason). reason == 'paid' when the request may be served."""
        if not payment_id:
            return None, "missing_payment"
        order = await self.refresh(payment_id)
        if order is None:
            return None, "unknown_payment"
        if resource and order["resource"] != resource:
            return order, "payment_resource_mismatch"
        if request_hash and order.get("request_hash") and order["request_hash"] != request_hash:
            return order, "payment_request_mismatch"
        if order["status"] == "failed":
            return order, "payment_failed"
        if order["status"] != "paid":
            exp = parse_iso(order.get("cart_expiry"))
            if exp and exp < now() and order.get("hsp_status") in (None, "payment-required"):
                return order, "payment_expired"
            return order, "payment_pending"
        return order, "paid"

    def consume(self, payment_id: str) -> bool:
        """Mark single-use; returns False when already consumed."""
        n = self.db.execute("UPDATE paywall_orders SET consumed = 1, updated_at = ? WHERE id = ? AND consumed = 0",
                            (iso_now(), payment_id))
        return bool(n)

    def receipt(self, order: dict[str, Any]) -> dict[str, Any]:
        p = order.get("payment") or {}
        return {
            "payment_id": order["id"], "merchant": self.name, "amount": order["amount"], "currency": "USD",
            "token": order["token"], "network": order["network"], "pay_to": order["pay_to"],
            "payer": order.get("payer"), "cart_mandate_id": order["cart_mandate_id"],
            "payment_request_id": order["payment_request_id"], "flow_id": order["flow_id"],
            "status": order.get("hsp_status"), "tx_hash": order.get("tx_hash"),
            "chain": p.get("chain"), "paid_at": order.get("paid_at"),
        }


def request_fingerprint(*parts: Any) -> str:
    return hash_canonical(list(parts))


# =============================================================== consumer side
EventCb = Callable[[dict[str, Any]], Awaitable[None] | None]


class PriceExceeded(RuntimeError):
    def __init__(self, amount: str, limit: str):
        super().__init__(f"price {amount} exceeds client max {limit}")
        self.amount = amount
        self.limit = limit


class PaymentFailed(RuntimeError):
    pass


@dataclass
class PaidResult:
    status_code: int
    data: Any
    paid: bool = False
    receipt: dict[str, Any] | None = None
    decision: dict[str, Any] | None = None
    events: list[dict[str, Any]] = field(default_factory=list)


class PayingClient:
    """x402-style consumer: request → 402 → guard authorize → retry with payment header."""

    def __init__(self, guard: GuardClient, wallet_id: str, *, agent: str, scope_id: str | None = None,
                 purpose: str | None = None, wait_for: str = "payment-included",
                 on_event: EventCb | None = None, timeout: float = 120.0, default_headers: dict | None = None):
        self.guard = guard
        self.wallet_id = wallet_id
        self.agent = agent
        self.scope_id = scope_id
        self.purpose = purpose
        self.wait_for = wait_for
        self.on_event = on_event
        self.timeout = timeout
        self.default_headers = default_headers or {}

    async def _emit(self, events: list[dict[str, Any]], step: str, status: str, title: str, **data: Any) -> None:
        ev = {"step": step, "status": status, "title": title, "at": iso_now(), **data}
        events.append(ev)
        if self.on_event:
            r = self.on_event(ev)
            if asyncio.iscoroutine(r):
                await r

    async def request(self, method: str, url: str, *, json_body: Any = None, headers: dict | None = None,
                      max_price_usd: str | None = None, approval_wait_sec: float = 0,
                      label: str | None = None, simulate: str | None = None) -> PaidResult:
        events: list[dict[str, Any]] = []
        hdrs = {**self.default_headers, **(headers or {})}
        async with httpx.AsyncClient(timeout=self.timeout) as http:
            r = await http.request(method, url, json=json_body, headers=hdrs)
            if r.status_code != 402:
                return PaidResult(r.status_code, _json(r), events=events)
            req = _json(r) or {}
            accept = (req.get("accepts") or [{}])[0]
            extra = accept.get("extra") or {}
            amount = accept.get("amount", "0")
            await self._emit(events, "mandate", "done", "Cart Mandate received (HTTP 402)",
                             merchant=extra.get("merchant_name"), amount=amount, token=accept.get("asset"),
                             network=accept.get("network"), pay_to=accept.get("pay_to"),
                             flow_id=extra.get("flow_id"), cart_mandate_id=extra.get("cart_mandate_id"),
                             cart_expiry=extra.get("cart_expiry"), items=extra.get("items"), label=label)
            if max_price_usd is not None and to_decimal(amount) > to_decimal(max_price_usd):
                await self._emit(events, "guard", "blocked", "Client price cap exceeded",
                                 detail=f"${fmt_amount(amount)} > cap ${fmt_amount(max_price_usd)}")
                raise PriceExceeded(amount, max_price_usd)
            await self._emit(events, "guard", "running", "Checking the spend policy")
            try:
                auth = await self.guard.authorize(
                    self.wallet_id, extra["flow_id"], scope_id=self.scope_id, purpose=self.purpose,
                    agent=self.agent, wait_for=self.wait_for, simulate=simulate,
                    context={"resource": req.get("resource"), "url": url, "label": label},
                )
            except PaymentBlocked as e:
                d = e.decision
                await self._emit(events, "guard", "blocked", "Policy violation — not signed", detail=d.get("summary"),
                                 decision_id=d.get("decision_id"), violations=d.get("violations"))
                raise
            except ApprovalPending as e:
                d = e.decision
                await self._emit(events, "guard", "approval", "Waiting for human approval", detail=d.get("summary"),
                                 decision_id=d.get("decision_id"), approval_id=d.get("approval_id"))
                if approval_wait_sec <= 0:
                    raise
                auth = await self._wait_approval(d, approval_wait_sec, events)
            await self._emit(events, "guard", "done", "Policy check passed", detail=auth.get("summary"),
                             decision_id=auth.get("decision_id"), checks=auth.get("checks"))
            await self._emit(events, "sign", "done", "Payment Mandate signed by the wallet (EIP-712)",
                             payer=auth.get("payer"), mandate_hash=auth.get("mandate_hash"),
                             signature=(auth.get("signature") or "")[:20] + "…")
            pay = auth.get("payment") or {}
            if pay.get("status") == "payment-failed":
                await self._emit(events, "hsp", "failed", "HSP payment failed", detail=pay.get("status_reason"))
                raise PaymentFailed(pay.get("status_reason") or "payment failed")
            await self._emit(events, "hsp", "done", "HSP Gateway verified and executed on chain",
                             hsp_status=pay.get("status"), tx_hash=pay.get("tx_signature"), flow_id=extra.get("flow_id"),
                             block_number=pay.get("block_number"))
            pid = (req.get("retry") or {}).get("value") or req.get("payment_id")
            hdrs2 = {**hdrs, PAYMENT_HEADER: pid}
            deadline = asyncio.get_event_loop().time() + 30
            while True:
                r2 = await http.request(method, url, json=json_body, headers=hdrs2)
                body2 = _json(r2)
                if r2.status_code == 402 and isinstance(body2, dict) and body2.get("error") == "payment_pending" \
                        and asyncio.get_event_loop().time() < deadline:
                    await asyncio.sleep(0.6)
                    continue
                break
            receipt = (body2 or {}).get("receipt") if isinstance(body2, dict) else None
            await self._emit(events, "result", "done" if r2.status_code < 400 else "failed",
                             "Result received" if r2.status_code < 400 else f"Result failed ({r2.status_code})",
                             http_status=r2.status_code, tx_hash=(receipt or {}).get("tx_hash") or pay.get("tx_signature"))
            return PaidResult(r2.status_code, body2, paid=True,
                              receipt=receipt or {"amount": amount, "tx_hash": pay.get("tx_signature"),
                                                  "flow_id": extra.get("flow_id"), "merchant": extra.get("merchant_name")},
                              decision=auth, events=events)

    async def _wait_approval(self, pending: dict[str, Any], wait: float, events: list[dict[str, Any]]) -> dict[str, Any]:
        decision_id = pending["decision_id"]
        loop = asyncio.get_event_loop()
        end = loop.time() + wait
        while loop.time() < end:
            d = await self.guard.get_decision(decision_id)
            if d.get("execution_status") == "executed":
                return d
            if d.get("result") in ("deny", "rejected") or d.get("execution_status") in ("rejected", "failed"):
                await self._emit(events, "guard", "blocked", "Approval rejected", detail=d.get("summary"))
                raise PaymentBlocked(d.get("summary", "rejected"), 403, d)
            await asyncio.sleep(1.0)
        # give up: withdraw the pending approval so a late approval cannot execute an orphan payment
        cur: dict[str, Any] = pending
        if pending.get("approval_id"):
            try:
                cur = await self.guard.reject(pending["approval_id"], f"Approval timed out ({int(wait)}s) — the call was cancelled")
            except GuardError:
                cur = await self.guard.get_decision(decision_id)
                if cur.get("execution_status") == "executed":
                    return cur
        await self._emit(events, "guard", "blocked", "Approval timed out — request withdrawn",
                         detail=f"Not approved within {int(wait)}s, so nothing was signed")
        raise ApprovalPending("approval timeout", 202, {**cur, "decision_id": decision_id,
                                                         "approval_id": pending.get("approval_id")})


def _json(r: httpx.Response) -> Any:
    try:
        return r.json()
    except ValueError:
        return r.text
