"""MandatePay — OpenAI-compatible API binding helpers.

Server side: OpenAI-shaped errors (``{"error": {...}}``), ``chat.completion`` / ``chat.completion.chunk``
objects with the ``mandatepay`` extension field, SSE framing and x402 HTTP headers.

Client side: ``MandatePayTransport`` — drop-in ``httpx`` transport for the official OpenAI SDK::

    http = httpx.AsyncClient(transport=MandatePayTransport(payer))
    client = AsyncOpenAI(base_url="http://localhost:4100/v1", api_key="-", http_client=http)
    await client.chat.completions.create(model="skill/translator", messages=[...])   # 402 → pay → retry

A paid call needs an account at the merchant: send ``Authorization: Bearer <API token with the pay scope>`` (for
the SDK: ``api_key``). A payer that holds its own key (``LocalKeyPayer``) is named in ``X-Payer`` on every request
so the merchant binds the HSP order to that wallet; without the header the account's custodial wallet pays.

Only a ``payment_required`` answer is a payment challenge (HTTP 402 with ``PAYMENT-REQUIRED``). Other errors, such
as ``price_exceeded`` (the client's own cap), carry no ``PAYMENT-REQUIRED`` header and are never paid. When the payer
refuses an order, the transport tells the merchant with the same request and ``X-HSP-Payment-Rejected: <payment
id>``, so the order is closed and does not count against the account's open orders.
"""
from __future__ import annotations

import json
import logging
import time
import uuid
from typing import Any

import httpx

from .spec import (
    HEADER_HSP_PAYMENT,
    HEADER_PAYER,
    HEADER_REJECTED,
    HEADER_REQUIRED,
    HEADER_RESPONSE,
    HEADER_SIGNATURE,
    HTTP_STATUS,
    OPENAI_FIELD,
    Codes,
    b64decode_json,
    b64encode_json,
    hsp_ref,
)

log = logging.getLogger("hspkit.mandatepay.openai")

_TYPES = {Codes.UNAUTHORIZED: "authentication_error", Codes.POLICY_BLOCKED: "permission_error",
          Codes.APPROVAL_REJECTED: "permission_error", Codes.OWN_AGENT: "permission_error",
          Codes.OVER_CREDIT_CAP: "permission_error", Codes.INPUT_MISMATCH: "invalid_request_error",
          Codes.PAYER_REQUIRED: "invalid_request_error", Codes.PAYER_MISMATCH: "invalid_request_error",
          Codes.TOO_MANY_OPEN_ORDERS: "rate_limit_error", Codes.EXECUTION_FAILED: "server_error",
          Codes.SETTLEMENT_FAILED: "server_error", Codes.HSP_UNREACHABLE: "server_error",
          Codes.HSP_ORDER_REFUSED: "server_error", Codes.RAIL_NOT_READY: "server_error"}


def error(code: str, message: str, *, status: int | None = None, param: str | None = None,
          ext: dict[str, Any] | None = None) -> tuple[int, dict[str, Any], dict[str, str]]:
    """Return ``(http_status, body, headers)`` for an OpenAI-style error carrying MandatePay details."""
    st = status or HTTP_STATUS.get(code, 400)
    body: dict[str, Any] = {"error": {"message": message, "type": _TYPES.get(code, "payment_error" if st == 402 else
                                                                               "invalid_request_error"),
                                      "param": param, "code": code}}
    headers: dict[str, str] = {}
    if ext:
        body[OPENAI_FIELD] = ext
        pr = ext.get("paymentRequired")
        if pr and code == Codes.PAYMENT_REQUIRED:   # only a challenge is announced to x402 clients
            headers[HEADER_REQUIRED] = b64encode_json(pr)
    return st, body, headers


def completion_id() -> str:
    return "chatcmpl-" + uuid.uuid4().hex[:24]


def completion(model: str, content: str, *, cid: str | None = None, usage: dict[str, int] | None = None,
               ext: dict[str, Any] | None = None, finish_reason: str = "stop") -> dict[str, Any]:
    out: dict[str, Any] = {
        "id": cid or completion_id(), "object": "chat.completion", "created": int(time.time()), "model": model,
        "choices": [{"index": 0, "message": {"role": "assistant", "content": content}, "finish_reason": finish_reason,
                     "logprobs": None}],
        "usage": usage or {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0},
        "system_fingerprint": "mandatepay-0.1",
    }
    if ext is not None:
        out[OPENAI_FIELD] = ext
    return out


def chunk(cid: str, model: str, *, delta: dict[str, Any] | None = None, finish_reason: str | None = None,
          ext: dict[str, Any] | None = None, usage: dict[str, int] | None = None) -> dict[str, Any]:
    out: dict[str, Any] = {"id": cid, "object": "chat.completion.chunk", "created": int(time.time()), "model": model,
                           "system_fingerprint": "mandatepay-0.1",
                           "choices": [{"index": 0, "delta": delta or {}, "finish_reason": finish_reason, "logprobs": None}]}
    if usage is not None:
        out["usage"] = usage
    if ext is not None:
        out[OPENAI_FIELD] = ext
    return out


def sse(obj: Any) -> str:
    return "data: " + json.dumps(obj, ensure_ascii=False, default=str) + "\n\n"


SSE_DONE = "data: [DONE]\n\n"


def settlement_header(settlement: dict[str, Any]) -> dict[str, str]:
    return {HEADER_RESPONSE: b64encode_json(settlement)}


def read_payment_header(headers: Any) -> dict[str, Any] | None:
    raw = headers.get(HEADER_SIGNATURE) or headers.get(HEADER_SIGNATURE.lower())
    if not raw:
        return None
    try:
        return b64decode_json(raw)
    except (ValueError, json.JSONDecodeError):
        return {"_invalid": True}


class MandatePayTransport(httpx.AsyncBaseTransport):
    """``httpx`` transport that answers HTTP 402 + ``PAYMENT-REQUIRED`` by paying the HSP order and retrying once.

    ``payer_address``: the wallet named in ``X-Payer`` (default: the payer's own ``address``, e.g. a
    ``LocalKeyPayer``; a ``GuardPayer`` names none, so the account's custodial wallet is asked for)."""

    def __init__(self, payer: Any, *, inner: httpx.AsyncBaseTransport | None = None, on_event: Any = None,
                 payer_address: str | None = None):
        self.payer = payer
        self.inner = inner or httpx.AsyncHTTPTransport()
        self.on_event = on_event
        address = payer_address or getattr(payer, "address", None)
        self.payer_address = address if isinstance(address, str) and address else None
        self.last_payment: dict[str, Any] | None = None
        self.last_result: Any = None

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        if self.payer_address and HEADER_PAYER.lower() not in {k.lower() for k in request.headers}:
            request.headers[HEADER_PAYER] = self.payer_address
        resp = await self.inner.handle_async_request(request)
        if resp.status_code != 402:
            return resp
        await resp.aread()
        required = _challenge(resp)
        if not required:
            return resp
        res = await self.payer.pay(required, call=None, emit=self.on_event)
        self.last_result = res
        ref = hsp_ref(required)
        if res.status not in ("paid", Codes.PAYMENT_UNCONFIRMED) or not res.payload:
            if getattr(res, "refused", False) and ref.get("paymentId"):
                await self._reject(request, str(ref["paymentId"]))
            return resp
        self.last_payment = res.payload
        retry = self._copy(request, {HEADER_SIGNATURE: b64encode_json(res.payload)})
        try:
            out = await self.inner.handle_async_request(retry)
        except httpx.HTTPError as e:
            # the payment may have moved: never "failed", the client asks again with the same payment
            return _pending(request, ref, f"The paid retry did not get an answer ({e!r}). The money may have moved: "
                                          f"do not pay again. Retry with {HEADER_SIGNATURE} or {HEADER_HSP_PAYMENT} "
                                          f"{ref.get('paymentId')}")
        if out.status_code == 200 and res.status == Codes.PAYMENT_UNCONFIRMED and ref.get("flowId"):
            await track_settled(self.payer, str(ref["flowId"]))
        return out

    @staticmethod
    def _copy(request: httpx.Request, extra: dict[str, str]) -> httpx.Request:
        body = request.content if request.content else b""
        headers = {k: v for k, v in request.headers.items() if k.lower() not in ("content-length",)}
        headers.update(extra)
        return httpx.Request(request.method, request.url, headers=headers, content=body, extensions=request.extensions)

    async def _reject(self, request: httpx.Request, payment_id: str) -> None:
        """Tell the merchant this order will not be paid (best effort: an unanswered notice changes nothing)."""
        try:
            r = await self.inner.handle_async_request(self._copy(request, {HEADER_REJECTED: payment_id}))
            await r.aread()
            await r.aclose()
        except httpx.HTTPError as e:
            log.info("payment-rejected notice failed: %s", e)

    async def aclose(self) -> None:
        await self.inner.aclose()


def _challenge(resp: httpx.Response) -> dict[str, Any] | None:
    """The ``PaymentRequired`` of a 402 that is a payment challenge (``error.code == payment_required``), else None.
    A 402 for anything else (``payment_pending``, ``price_exceeded`` …) is never paid."""
    try:
        body = resp.json()
    except ValueError:
        body = None
    code = ((body or {}).get("error") or {}).get("code") if isinstance(body, dict) else None
    if code is not None and code != Codes.PAYMENT_REQUIRED:
        return None
    required = None
    if resp.headers.get(HEADER_REQUIRED):
        try:
            required = b64decode_json(resp.headers[HEADER_REQUIRED])
        except (ValueError, json.JSONDecodeError):
            required = None
    if not required and isinstance(body, dict):
        required = (body.get(OPENAI_FIELD) or {}).get("paymentRequired")
    if not isinstance(required, dict) or not required.get("accepts"):
        return None
    if required.get("error") not in (None, Codes.PAYMENT_REQUIRED):
        return None
    return required


def _pending(request: httpx.Request, ref: dict[str, Any], message: str) -> httpx.Response:
    st, body, headers = error(Codes.PAYMENT_PENDING, message, ext={"status": {
        "paymentId": ref.get("paymentId"), "invocationId": ref.get("paymentId"), "flowId": ref.get("flowId"),
        "resume": "retry with the same payment"}})
    return httpx.Response(st, json=body, headers=headers, request=request)


async def track_settled(payer: Any, flow_id: str) -> None:
    """The merchant delivered the result of a payment the payer had not seen confirmed: let a payer that keeps its
    own records (``LocalKeyPayer``) ask HSP again, so its wallet is not held by that payment."""
    track = getattr(payer, "track", None)
    if track is None:
        return
    try:
        await track(flow_id)
    except Exception as e:  # noqa: BLE001 - bookkeeping only; the result is already delivered
        log.info("tracking %s failed: %s", flow_id, e)
