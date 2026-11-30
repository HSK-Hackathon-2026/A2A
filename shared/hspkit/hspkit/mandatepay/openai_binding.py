"""MandatePay — OpenAI-compatible API binding helpers.

Server side: OpenAI-shaped errors (``{"error": {...}}``), ``chat.completion`` / ``chat.completion.chunk``
objects with the ``mandatepay`` extension field, SSE framing and x402 HTTP headers.

Client side: ``MandatePayTransport`` — drop-in ``httpx`` transport for the official OpenAI SDK::

    http = httpx.AsyncClient(transport=MandatePayTransport(payer))
    client = AsyncOpenAI(base_url="http://localhost:4100/v1", api_key="-", http_client=http)
    await client.chat.completions.create(model="skill/translator", messages=[...])   # 402 → pay → retry
"""
from __future__ import annotations

import json
import time
import uuid
from typing import Any

import httpx

from .spec import (
    HEADER_REQUIRED,
    HEADER_RESPONSE,
    HEADER_SIGNATURE,
    HTTP_STATUS,
    OPENAI_FIELD,
    Codes,
    b64decode_json,
    b64encode_json,
)

_TYPES = {Codes.UNAUTHORIZED: "authentication_error", Codes.POLICY_BLOCKED: "permission_error",
          Codes.APPROVAL_REJECTED: "permission_error", Codes.INPUT_MISMATCH: "invalid_request_error",
          Codes.EXECUTION_FAILED: "server_error", Codes.SETTLEMENT_FAILED: "server_error"}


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
        if pr:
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
    """``httpx`` transport that answers HTTP 402 + ``PAYMENT-REQUIRED`` by paying and retrying once."""

    def __init__(self, payer: Any, *, inner: httpx.AsyncBaseTransport | None = None, on_event: Any = None):
        self.payer = payer
        self.inner = inner or httpx.AsyncHTTPTransport()
        self.on_event = on_event
        self.last_payment: dict[str, Any] | None = None

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        resp = await self.inner.handle_async_request(request)
        if resp.status_code != 402:
            return resp
        await resp.aread()
        required = None
        if resp.headers.get(HEADER_REQUIRED):
            try:
                required = b64decode_json(resp.headers[HEADER_REQUIRED])
            except (ValueError, json.JSONDecodeError):
                required = None
        if not required:
            try:
                required = (resp.json().get(OPENAI_FIELD) or {}).get("paymentRequired")
            except (ValueError, AttributeError):
                required = None
        if not required or not required.get("accepts"):
            return resp
        res = await self.payer.pay(required, call=None, emit=self.on_event)
        if res.status != "paid" or not res.payload:
            return resp
        self.last_payment = res.payload
        body = request.content if request.content else b""
        headers = {k: v for k, v in request.headers.items() if k.lower() not in ("content-length",)}
        headers[HEADER_SIGNATURE] = b64encode_json(res.payload)
        retry = httpx.Request(request.method, request.url, headers=headers, content=body, extensions=request.extensions)
        return await self.inner.handle_async_request(retry)

    async def aclose(self) -> None:
        await self.inner.aclose()
