"""MandatePay MCP server extension (SEP-2133 ``Extension``).

Usage::

    server = MCPServer("my-market", extensions=[MandatePayServer(backend, settings={...})])

The extension intercepts ``tools/call`` for priced tools and negotiates one of three modes:

``native``     the client advertised ``org.hsp2026/mandatepay`` → unpaid calls get the claimed
               ``payment-required`` result; the client pays and retries with ``_meta[...payment]``.
``x402``       the client did not advertise it → x402 v2 MCP-transport signalling (``isError`` result
               whose ``structuredContent`` is the ``PaymentRequired``); retries may carry
               ``_meta["x402/payment"]`` or ``_meta[...payment]``.
``delegated``  an authenticated principal without the extension (e.g. Claude) → the backend pays from
               the principal's custodied wallet through the spend-policy guard.

The backend owns pricing, Cart Mandate creation, payment verification/relay and execution.
"""
from __future__ import annotations

import json
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any, Protocol

import mcp_types as mt
from mcp.server.extension import Extension

from .mcp_models import PaymentRequiredResult
from .spec import (
    IDENTIFIER,
    META_DECISION,
    META_MAX_PRICE,
    META_RECEIPT,
    META_REFUND,
    META_STATUS,
    MODE_DELEGATED,
    MODE_NATIVE,
    MODE_X402,
    PAYLOAD_TYPES,
    SCHEME,
    VERSION,
    X402_META_RESPONSE,
    Codes,
    read_payment_meta,
)


@dataclass
class PaidCall:
    tool: str
    arguments: dict[str, Any]
    mode: str
    payment: dict[str, Any] | None = None
    max_price_usd: str | None = None
    principal: Any = None
    ctx: Any = None                      # ServerRequestContext (headers, session, elicitation)
    supports_url_elicitation: bool = False


@dataclass
class PaidOutcome:
    """What the backend decided for one priced call."""

    kind: str                                         # "payment_required" | "result" | "error"
    payment_required: dict[str, Any] | None = None    # x402 v2 PaymentRequired (with MandatePay extension block)
    quote: dict[str, Any] | None = None
    content: list[Any] = field(default_factory=list)  # MCP content blocks for "result"
    structured: dict[str, Any] | None = None
    receipt: dict[str, Any] | None = None             # spec.receipt_view()
    settlement: dict[str, Any] | None = None          # spec.settlement_response()
    decision: dict[str, Any] | None = None            # spec.decision_view()
    refund: dict[str, Any] | None = None
    code: str | None = None                           # Codes.* for "error"
    message: str | None = None
    status: dict[str, Any] | None = None              # extra status (callId, approvalId, …)


class PaidToolBackend(Protocol):
    def is_paid(self, tool: str) -> bool: ...

    async def call(self, call: PaidCall) -> PaidOutcome: ...


PrincipalResolver = Callable[[Any], Awaitable[Any] | Any]


def client_extension_settings(ctx: Any) -> dict[str, Any] | None:
    """MandatePay settings the client advertised at initialize (``None`` if not advertised)."""
    try:
        caps = ctx.session.client_params.capabilities
    except AttributeError:
        return None
    exts = getattr(caps, "extensions", None) or {}
    return exts.get(IDENTIFIER)


def client_supports_url_elicitation(ctx: Any) -> bool:
    try:
        el = ctx.session.client_params.capabilities.elicitation
    except AttributeError:
        return False
    return bool(el and getattr(el, "url", None) is not None)


def request_headers(ctx: Any) -> dict[str, str]:
    req = getattr(ctx, "request", None)
    h = getattr(req, "headers", None)
    return {k.lower(): v for k, v in dict(h).items()} if h else {}


def default_settings(*, gateway: str | None = None, network: str = "hashkey-testnet", assets: list[str] | None = None,
                     delegated: bool = True) -> dict[str, Any]:
    return {
        "version": VERSION, "schemes": [SCHEME], "payloads": list(PAYLOAD_TYPES),
        "modes": [MODE_NATIVE, MODE_X402] + ([MODE_DELEGATED] if delegated else []),
        "settlement": {"rail": "HSP", "gateway": gateway, "network": network, "assets": assets or ["USDC"]},
        "x402": {"version": 2, "metaKeys": ["x402/payment", X402_META_RESPONSE]},
        "policy": {"guard": "spend-policy guard signs only after limits, allowed recipients and expiry pass"},
    }


class MandatePayServer(Extension):
    identifier = IDENTIFIER

    def __init__(self, backend: PaidToolBackend, *, settings: dict[str, Any] | None = None,
                 principal: PrincipalResolver | None = None, delegated: bool = True):
        self.backend = backend
        self._settings = settings or default_settings(delegated=delegated)
        self._principal = principal
        self.delegated = delegated

    def settings(self) -> dict[str, Any]:
        return self._settings

    async def _resolve_principal(self, ctx: Any) -> Any:
        if self._principal is None:
            return None
        r = self._principal(ctx)
        if hasattr(r, "__await__"):
            r = await r  # type: ignore[misc]
        return r

    async def intercept_tool_call(self, params: mt.CallToolRequestParams, ctx: Any, call_next: Any) -> Any:
        if not self.backend.is_paid(params.name):
            return await call_next(ctx)
        meta = dict(params.meta or {})
        payment = read_payment_meta(meta)
        principal = await self._resolve_principal(ctx)
        native = client_extension_settings(ctx) is not None
        if native:
            mode = MODE_NATIVE
        elif payment is None and principal is not None and self.delegated:
            mode = MODE_DELEGATED
        else:
            mode = MODE_X402
        call = PaidCall(tool=params.name, arguments=dict(params.arguments or {}), mode=mode, payment=payment,
                        max_price_usd=(str(meta.get(META_MAX_PRICE)) if meta.get(META_MAX_PRICE) else None),
                        principal=principal, ctx=ctx, supports_url_elicitation=client_supports_url_elicitation(ctx))
        outcome = await self.backend.call(call)
        return render_outcome(outcome, call)


def _text(s: str) -> mt.TextContent:
    return mt.TextContent(type="text", text=s)


def render_outcome(o: PaidOutcome, call: PaidCall) -> Any:
    if o.kind == "payment_required":
        assert o.payment_required is not None
        if call.mode == MODE_NATIVE:
            return PaymentRequiredResult(payment_required=o.payment_required,
                                         call={"name": call.tool, "arguments": call.arguments}, quote=o.quote)
        # x402 v2 MCP transport: isError result, PaymentRequired in structuredContent and content[0].text
        return mt.CallToolResult(is_error=True, structured_content=o.payment_required,
                                 content=[_text(json.dumps(o.payment_required, ensure_ascii=False))])
    meta: dict[str, Any] = {}
    if o.receipt:
        meta[META_RECEIPT] = o.receipt
    if o.settlement:
        meta[X402_META_RESPONSE] = o.settlement
    if o.decision:
        meta[META_DECISION] = o.decision
    if o.refund:
        meta[META_REFUND] = o.refund
    if o.status or o.code:
        meta[META_STATUS] = {**(o.status or {}), **({"code": o.code} if o.code else {}), "mode": call.mode}
    if o.kind == "result":
        return mt.CallToolResult(content=o.content or [_text("ok")], structured_content=o.structured, meta=meta or None)
    # error
    payload = {"error": o.code or Codes.PAYMENT_INVALID, "message": o.message or "", "mode": call.mode,
               **({"decision": o.decision} if o.decision else {}), **({"refund": o.refund} if o.refund else {}),
               **({"status": o.status} if o.status else {})}
    if o.payment_required:
        payload["paymentRequired"] = o.payment_required
    lines = [f"[{o.code}] {o.message or ''}".strip()]
    for v in (o.decision or {}).get("violations") or []:
        lines.append(f"- {v.get('code')}: {v.get('detail')}")
    return mt.CallToolResult(is_error=True, content=[_text("\n".join(lines))], structured_content=payload,
                             meta=meta or None)
