"""HSP merchant-side client (HashKey Merchant API v2.3.0).

* Cart Mandate builder (x402 v2 ``method_data``, display items, fee ``modifiers``)
* ``merchant_authorization`` ES256K JWT with ``cart_hash`` (Canonical JSON SHA-256)
* HMAC-signed calls: create one-time / reusable orders, query payments
* Webhook verification
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import timedelta
from typing import Any
from urllib.parse import urlencode

import httpx

from . import es256k
from .canonical import canonical_json, fmt_amount, hash_canonical, to_decimal
from .hmac_auth import sign_headers, verify_webhook
from .networks import X402_METHOD, Token
from .util import iso, now

STATUS_FLOW = [
    "payment-required",
    "payment-submitted",
    "payment-verified",
    "payment-processing",
    "payment-included",
    "payment-safe",
    "payment-finalized",
]
TERMINAL = {"payment-finalized", "payment-failed"}
SUCCESS_STATES = {"payment-included", "payment-safe", "payment-finalized"}


def status_rank(status: str | None) -> int:
    if not status:
        return -1
    try:
        return STATUS_FLOW.index(status)
    except ValueError:
        return -1


def meets_confirmation(status: str | None, level: str) -> bool:
    if status == "payment-failed" or status is None:
        return False
    return status_rank(status) >= status_rank(level)


class HspError(Exception):
    def __init__(self, code: int, msg: str, http_status: int = 0, data: Any = None):
        super().__init__(f"HSP {code}: {msg}")
        self.code = code
        self.msg = msg
        self.http_status = http_status
        self.data = data


@dataclass
class MerchantConfig:
    base_url: str
    app_key: str
    app_secret: str
    merchant_name: str
    private_key_pem: str
    pay_to: str
    methods: list[Token] = field(default_factory=list)

    @property
    def public_key_pem(self) -> str:
        return es256k.public_pem_from_private(self.private_key_pem)


def money(value: Any) -> dict[str, str]:
    return {"currency": "USD", "value": fmt_amount(value)}


def flow_id_from_url(payment_url: str) -> str:
    return payment_url.rstrip("/").split("/")[-1].split("?")[0]


def amount_due(contents: dict, method_index: int = 0) -> str:
    """Amount the payer must pay for a given method (modifier total if it applies)."""
    details = contents["payment_request"]["details"]
    base = to_decimal(details["total"]["amount"]["value"])
    methods = contents["payment_request"]["method_data"]
    method = methods[method_index]
    for mod in details.get("modifiers") or []:
        if mod.get("supported_methods", "").strip().rstrip("/") != method.get("supported_methods", "").strip().rstrip("/"):
            continue
        idx = (mod.get("data") or {}).get("method_data_indexes")
        if idx is not None and method_index not in idx:
            continue
        if mod.get("total"):
            return fmt_amount(mod["total"]["amount"]["value"])
        extra = sum((to_decimal(i["amount"]["value"]) for i in mod.get("additional_display_items", [])), start=to_decimal(0))
        return fmt_amount(base + extra)
    return fmt_amount(base)


class HspMerchantClient:
    def __init__(self, config: MerchantConfig, *, timeout: float = 15.0,
                 transport: httpx.AsyncBaseTransport | None = None):
        self.cfg = config
        self._timeout = timeout
        self._transport = transport
        self._client: httpx.AsyncClient | None = None

    # ------------------------------------------------------------------ cart
    def build_cart_contents(
        self,
        *,
        cart_id: str,
        payment_request_id: str,
        items: list[dict[str, Any]],
        fees: list[dict[str, Any]] | None = None,
        expires_in: int = 7200,
        methods: list[Token] | None = None,
        user_cart_confirmation_required: bool = True,
        merchant_name: str | None = None,
    ) -> dict[str, Any]:
        methods = methods or self.cfg.methods
        if not methods:
            raise ValueError("at least one payment method required")
        if not items:
            raise ValueError("at least one display item required")
        total = sum((to_decimal(i["amount"]) for i in items), start=to_decimal(0))
        if total <= 0:
            raise ValueError("total must be > 0")
        details: dict[str, Any] = {
            "id": payment_request_id,
            "display_items": [{"label": i["label"], "amount": money(i["amount"])} for i in items],
            "total": {"label": "Total", "amount": money(total)},
        }
        fees = [f for f in (fees or []) if to_decimal(f["amount"]) > 0]
        if fees:
            extra = sum((to_decimal(f["amount"]) for f in fees), start=to_decimal(0))
            details["modifiers"] = [
                {
                    "supported_methods": X402_METHOD,
                    "additional_display_items": [{"label": f["label"], "amount": money(f["amount"])} for f in fees],
                    "total": {"label": "Amount due", "amount": money(total + extra)},
                }
            ]
        return {
            "id": cart_id,
            "user_cart_confirmation_required": user_cart_confirmation_required,
            "payment_request": {
                "method_data": [
                    {
                        "supported_methods": X402_METHOD,
                        "data": {
                            "x402Version": 2,
                            "network": t.network,
                            "chain_id": t.chain_id,
                            "contract_address": t.contract,
                            "pay_to": self.cfg.pay_to,
                            "coin": t.coin,
                        },
                    }
                    for t in methods
                ],
                "details": details,
            },
            "cart_expiry": iso(now() + timedelta(seconds=expires_in)),
            "merchant_name": merchant_name or self.cfg.merchant_name,
        }

    def sign_merchant_authorization(self, contents: dict[str, Any], ttl: int = 3600) -> str:
        claims = es256k.merchant_claims(self.cfg.merchant_name, hash_canonical(contents), ttl)
        return es256k.sign_jwt(claims, self.cfg.private_key_pem)

    # ------------------------------------------------------------------ http
    async def _http(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient(timeout=self._timeout, transport=self._transport)
        return self._client

    async def aclose(self) -> None:
        if self._client is not None:
            await self._client.aclose()
            self._client = None

    async def request(self, method: str, path: str, *, query: dict[str, Any] | None = None,
                      body: Any | None = None) -> Any:
        qs = urlencode(query or {})
        headers = sign_headers(self.cfg.app_key, self.cfg.app_secret, method, path, qs, body)
        url = f"{self.cfg.base_url.rstrip('/')}{path}" + (f"?{qs}" if qs else "")
        content = canonical_json(body).encode("utf-8") if body is not None else None
        if content is not None:
            headers["Content-Type"] = "application/json"
        client = await self._http()
        try:
            resp = await client.request(method, url, headers=headers, content=content)
        except httpx.HTTPError as e:
            raise HspError(10005, f"gateway unreachable: {e}", 0) from e
        try:
            payload = resp.json()
        except json.JSONDecodeError as e:
            raise HspError(10005, f"non-JSON response ({resp.status_code})", resp.status_code) from e
        if resp.status_code >= 400 or payload.get("code", 0) != 0:
            raise HspError(int(payload.get("code") or 10005), str(payload.get("msg") or resp.reason_phrase),
                           resp.status_code, payload.get("data"))
        return payload.get("data")

    async def create_order(self, contents: dict[str, Any], *, redirect_url: str | None = None,
                           reusable: bool = False, jwt_ttl: int = 3600) -> dict[str, Any]:
        body: dict[str, Any] = {
            "cart_mandate": {
                "contents": contents,
                "merchant_authorization": self.sign_merchant_authorization(contents, jwt_ttl),
            }
        }
        if redirect_url:
            body["redirect_url"] = redirect_url
        path = "/api/v1/merchant/orders/reusable" if reusable else "/api/v1/merchant/orders"
        data = await self.request("POST", path, body=body)
        data = dict(data or {})
        data.setdefault("flow_id", flow_id_from_url(data.get("payment_url", "")))
        data["cart_mandate_id"] = contents["id"]
        data["cart_hash"] = hash_canonical(contents)
        return data

    async def get_payment(self, *, cart_mandate_id: str | None = None, payment_request_id: str | None = None,
                          flow_id: str | None = None) -> Any:
        """Exactly one filter. ``cart_mandate_id`` returns a list; others a single object.
        Returns ``None`` (or ``[]``) when no payment exists yet."""
        q = {k: v for k, v in {"cart_mandate_id": cart_mandate_id, "payment_request_id": payment_request_id,
                               "flow_id": flow_id}.items() if v}
        if len(q) != 1:
            raise ValueError("exactly one of cart_mandate_id / payment_request_id / flow_id")
        try:
            return await self.request("GET", "/api/v1/merchant/payments", query=q)
        except HspError as e:
            if e.code == 10003:
                return [] if cart_mandate_id else None
            raise

    async def list_reusable_payments(self, cart_mandate_id: str, page: int = 1, page_size: int = 20) -> Any:
        return await self.request("GET", "/api/v1/merchant/payments/reusable",
                                  query={"cart_mandate_id": cart_mandate_id, "page": page, "page_size": page_size})

    def verify_webhook(self, raw_body: bytes, header: str | None) -> dict[str, Any]:
        verify_webhook(self.cfg.app_secret, raw_body, header)
        return json.loads(raw_body)
