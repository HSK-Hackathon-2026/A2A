"""MandatePay v0.1 — normative constants, wire objects and helpers.

MandatePay is a payment extension for MCP (the *protocol* binding) and for OpenAI-compatible
HTTP APIs (the *API* binding). Both bindings carry the same objects:

* ``PaymentRequired``   x402 v2 shaped challenge; each ``accepts[]`` entry uses scheme ``hsp-mandate``
                        and embeds the merchant-signed HSP Cart Mandate reference in ``extra.hsp``.
* ``PaymentPayload``    x402 v2 shaped credential; ``payload.type`` is ``hsp-payment`` (already settled by the
                        payer's policy guard through the HSP Gateway) or ``signed-mandate`` (AP2 Payment
                        Mandate + EIP-712 signature that the server relays to the HSP Gateway).
* ``SettlementResponse`` x402 v2 settlement summary, plus a full HSP ``Receipt``.

Everything here is plain ``dict`` based so it can be used without MCP (HTTP / OpenAI binding).
"""
from __future__ import annotations

import base64
import json
from decimal import Decimal
from typing import Any

from ..canonical import fmt_amount, to_decimal
from ..networks import find_token

VERSION = "0.1"
IDENTIFIER = "org.hsp2026/mandatepay"
_NS = IDENTIFIER + "/"

# ---- MCP `_meta` keys -------------------------------------------------------------------------
META_PRICING = _NS + "pricing"          # Tool._meta            : PricingInfo
META_PAYMENT = _NS + "payment"          # tools/call _meta      : PaymentPayload
META_MAX_PRICE = _NS + "max-price"      # tools/call _meta      : "0.10" (USD, client cap)
META_RECEIPT = _NS + "receipt"          # CallToolResult._meta  : Receipt
META_DECISION = _NS + "decision"        # CallToolResult._meta  : PolicyDecision (guard)
META_REFUND = _NS + "refund"            # CallToolResult._meta  : Refund
META_STATUS = _NS + "status"            # CallToolResult._meta  : {"code": ..., "callId": ...}
RESULT_PAYMENT_REQUIRED = _NS + "payment-required"   # claimed tools/call resultType
X402_META_PAYMENT = "x402/payment"                    # x402 v2 MCP transport compatibility
X402_META_RESPONSE = "x402/payment-response"

# ---- schemes / payload types ------------------------------------------------------------------
X402_VERSION = 2
SCHEME = "hsp-mandate"
PAYLOAD_HSP_PAYMENT = "hsp-payment"
PAYLOAD_SIGNED_MANDATE = "signed-mandate"
PAYLOAD_TYPES = (PAYLOAD_HSP_PAYMENT, PAYLOAD_SIGNED_MANDATE)

# ---- HTTP / OpenAI binding --------------------------------------------------------------------
HEADER_REQUIRED = "PAYMENT-REQUIRED"      # response, base64(JSON PaymentRequired)
HEADER_SIGNATURE = "PAYMENT-SIGNATURE"    # request,  base64(JSON PaymentPayload)
HEADER_RESPONSE = "PAYMENT-RESPONSE"      # response, base64(JSON SettlementResponse)
HEADER_HSP_PAYMENT = "X-HSP-Payment"      # request,  shorthand: HSP payment id (hsp-payment payload)
OPENAI_FIELD = "mandatepay"               # request option object / response extension object

# ---- modes ------------------------------------------------------------------------------------
MODE_NATIVE = "native"        # client advertises the extension and pays itself (claimed result)
MODE_X402 = "x402"            # client without the extension: x402 v2 isError signalling
MODE_DELEGATED = "delegated"  # authenticated client without the extension: server pays from the
                              # principal's custodied wallet, still through the spend-policy guard


class Codes:
    """Error codes shared by MCP results, OpenAI ``error.code`` and HTTP."""

    PAYMENT_REQUIRED = "payment_required"
    PAYMENT_INVALID = "payment_invalid"
    PAYMENT_PENDING = "payment_pending"
    PAYMENT_EXPIRED = "payment_expired"
    POLICY_BLOCKED = "spend_policy_blocked"
    APPROVAL_REQUIRED = "approval_required"
    APPROVAL_REJECTED = "approval_rejected"
    APPROVAL_TIMEOUT = "approval_timeout"
    PRICE_EXCEEDED = "price_exceeded"
    INPUT_MISMATCH = "input_mismatch"
    EXECUTION_FAILED = "execution_failed"
    SETTLEMENT_FAILED = "settlement_failed"
    UNAUTHORIZED = "unauthorized"


HTTP_STATUS: dict[str, int] = {
    Codes.PAYMENT_REQUIRED: 402, Codes.PAYMENT_INVALID: 402, Codes.PAYMENT_PENDING: 402,
    Codes.PAYMENT_EXPIRED: 402, Codes.APPROVAL_REQUIRED: 402, Codes.APPROVAL_TIMEOUT: 402, Codes.PRICE_EXCEEDED: 402,
    Codes.POLICY_BLOCKED: 403, Codes.APPROVAL_REJECTED: 403, Codes.INPUT_MISMATCH: 409,
    Codes.EXECUTION_FAILED: 502, Codes.SETTLEMENT_FAILED: 502, Codes.UNAUTHORIZED: 401,
}


# =============================================================================== encoding
def b64encode_json(obj: Any) -> str:
    return base64.b64encode(json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode()).decode()


def b64decode_json(value: str) -> Any:
    raw = base64.b64decode(value.strip() + "=" * (-len(value.strip()) % 4))
    return json.loads(raw)


def atomic_amount(amount_usd: str | Decimal, decimals: int) -> str:
    return str(int((to_decimal(amount_usd) * (Decimal(10) ** decimals)).to_integral_value()))


# =============================================================================== objects
def pricing_info(price_list: list[dict[str, Any]], *, merchant: str, model: str = "per_call",
                 currency: str = "USD", asset: str = "USDC", network: str = "hashkey-testnet",
                 quote_tool: str | None = None, description: str | None = None) -> dict[str, Any]:
    """Tool pricing advertised before any call (``Tool._meta[META_PRICING]`` / ``/v1/models``)."""
    totals = [to_decimal(p.get("total") or p.get("amount") or 0) for p in price_list] or [Decimal(0)]
    out: dict[str, Any] = {
        "version": VERSION, "currency": currency, "model": model, "merchant": merchant,
        "settlement": {"rail": "HSP", "scheme": SCHEME, "asset": asset, "network": network},
        "fromUsd": fmt_amount(min(totals)), "toUsd": fmt_amount(max(totals)), "priceList": price_list,
    }
    if quote_tool:
        out["quoteTool"] = quote_tool
    if description:
        out["description"] = description
    return out


def payment_required_from_paywall(body: dict[str, Any], *, resource_url: str, description: str = "",
                                  call: dict[str, Any] | None = None, quote: dict[str, Any] | None = None,
                                  error: str = Codes.PAYMENT_REQUIRED) -> dict[str, Any]:
    """Convert an hspkit ``Paywall.requirement()`` 402 body into an x402 v2 ``PaymentRequired``."""
    accepts = []
    for a in body.get("accepts") or []:
        ex = a.get("extra") or {}
        tok = find_token(a.get("network") or "", a.get("asset") or "")
        decimals = tok.decimals if tok else 6
        accepts.append({
            "scheme": SCHEME,
            "network": tok.caip2 if tok else a.get("network"),
            "amount": atomic_amount(a.get("amount") or "0", decimals),
            "asset": tok.contract if tok else a.get("asset"),
            "payTo": a.get("pay_to"),
            "maxTimeoutSeconds": int(a.get("max_timeout_seconds") or 0),
            "extra": {
                **({"name": tok.eip712_name, "version": tok.eip712_version} if tok and tok.eip712_name else {}),
                "symbol": a.get("asset"), "decimals": decimals, "currency": a.get("currency") or "USD",
                "amountUsd": fmt_amount(a.get("amount") or "0"), "networkName": a.get("network"),
                "protocol": tok.protocol if tok else None,
                "hsp": {
                    "gateway": ex.get("gateway"), "merchant": ex.get("merchant_name"),
                    "paymentId": body.get("payment_id"), "flowId": ex.get("flow_id"),
                    "paymentRequestId": ex.get("payment_request_id"), "cartMandateId": ex.get("cart_mandate_id"),
                    "cartExpiry": ex.get("cart_expiry"), "confirmation": ex.get("confirmation"),
                    "paymentUrl": ex.get("payment_url"), "items": ex.get("items"), "fees": ex.get("fees"),
                },
            },
        })
    ext: dict[str, Any] = {"version": VERSION}
    if call is not None:
        ext["call"] = call
    if quote is not None:
        ext["quote"] = quote
    return {
        "x402Version": X402_VERSION,
        "error": error,
        "resource": {"url": resource_url, "description": description or body.get("description") or "",
                     "mimeType": "application/json"},
        "accepts": accepts,
        "extensions": {IDENTIFIER: ext},
    }


def pick_requirement(required: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    for i, a in enumerate(required.get("accepts") or []):
        if a.get("scheme") == SCHEME:
            return i, a
    raise ValueError("no hsp-mandate requirement offered")


def requirement_amount_usd(required: dict[str, Any]) -> str:
    _, a = pick_requirement(required)
    return fmt_amount((a.get("extra") or {}).get("amountUsd") or "0")


def hsp_ref(required: dict[str, Any]) -> dict[str, Any]:
    _, a = pick_requirement(required)
    return dict((a.get("extra") or {}).get("hsp") or {})


def call_of(required: dict[str, Any]) -> dict[str, Any] | None:
    return ((required.get("extensions") or {}).get(IDENTIFIER) or {}).get("call")


def hsp_payment_payload(required: dict[str, Any], *, payment_id: str, flow_id: str, tx_hash: str | None,
                        payer: str | None, decision_id: str | None = None, status: str | None = None) -> dict[str, Any]:
    """``PaymentPayload`` for a payment already executed through the HSP Gateway (payer-side guard)."""
    _, accepted = pick_requirement(required)
    return {
        "x402Version": X402_VERSION, "resource": required.get("resource"), "accepted": accepted,
        "payload": {"type": PAYLOAD_HSP_PAYMENT, "paymentId": payment_id, "flowId": flow_id, "txHash": tx_hash,
                    "payer": payer, "status": status},
        "extensions": {IDENTIFIER: {"version": VERSION, **({"guardDecisionId": decision_id} if decision_id else {})}},
    }


def signed_mandate_payload(required: dict[str, Any], *, payment_mandate: dict[str, Any], payer: str) -> dict[str, Any]:
    """``PaymentPayload`` carrying a signed AP2 Payment Mandate for the server to relay (x402 ``exact`` style)."""
    _, accepted = pick_requirement(required)
    ref = hsp_ref(required)
    return {
        "x402Version": X402_VERSION, "resource": required.get("resource"), "accepted": accepted,
        "payload": {"type": PAYLOAD_SIGNED_MANDATE, "paymentId": ref.get("paymentId"), "flowId": ref.get("flowId"),
                    "payer": payer, "paymentMandate": payment_mandate},
        "extensions": {IDENTIFIER: {"version": VERSION}},
    }


def validate_payload(payload: Any) -> dict[str, Any]:
    if not isinstance(payload, dict):
        raise ValueError("payment payload must be an object")
    p = payload.get("payload")
    if not isinstance(p, dict) or p.get("type") not in PAYLOAD_TYPES:
        raise ValueError(f"payload.type must be one of {PAYLOAD_TYPES}")
    if not p.get("paymentId") and not p.get("flowId"):
        raise ValueError("payload.paymentId or payload.flowId required")
    if p["type"] == PAYLOAD_SIGNED_MANDATE and not isinstance(p.get("paymentMandate"), dict):
        raise ValueError("signed-mandate payload requires paymentMandate")
    return payload


def read_payment_meta(meta: dict[str, Any] | None) -> dict[str, Any] | None:
    """Return the PaymentPayload carried in tools/call ``_meta`` (MandatePay key first, then x402)."""
    if not meta:
        return None
    for key in (META_PAYMENT, X402_META_PAYMENT):
        v = meta.get(key)
        if v:
            return v
    return None


def settlement_response(receipt: dict[str, Any], *, success: bool = True, error: str | None = None) -> dict[str, Any]:
    tok = find_token(receipt.get("network") or "", receipt.get("token") or "")
    out = {"success": success, "transaction": receipt.get("tx_hash"),
           "network": tok.caip2 if tok else receipt.get("network"), "payer": receipt.get("payer")}
    if error:
        out["errorReason"] = error
    return out


def receipt_view(receipt: dict[str, Any], *, explorer: str | None = None) -> dict[str, Any]:
    """Normalise an hspkit paywall receipt for ``_meta[META_RECEIPT]`` / OpenAI ``mandatepay.receipts[]``."""
    out = {
        "paymentId": receipt.get("payment_id"), "flowId": receipt.get("flow_id"), "merchant": receipt.get("merchant"),
        "amountUsd": receipt.get("amount"), "currency": receipt.get("currency") or "USD", "asset": receipt.get("token"),
        "network": receipt.get("network"), "payTo": receipt.get("pay_to"), "payer": receipt.get("payer"),
        "cartMandateId": receipt.get("cart_mandate_id"), "paymentRequestId": receipt.get("payment_request_id"),
        "status": receipt.get("status"), "txHash": receipt.get("tx_hash"), "paidAt": receipt.get("paid_at"),
    }
    if explorer and receipt.get("flow_id"):
        out["verifyUrl"] = f"{explorer.rstrip('/')}/flow/{receipt['flow_id']}"
    return out


def decision_view(d: dict[str, Any] | None) -> dict[str, Any] | None:
    """Compact spend-policy guard decision (who said no, and why — before any signature)."""
    if not d:
        return None
    return {
        "decisionId": d.get("id") or d.get("decision_id"), "result": d.get("result"),
        "executionStatus": d.get("execution_status"), "summary": d.get("summary"),
        "amountUsd": d.get("amount_usd"), "merchant": d.get("merchant_name"), "signed": bool(d.get("signature")),
        "approvalId": d.get("approval_id"),
        "violations": [{"code": v.get("code"), "detail": v.get("detail"), "name": v.get("name")}
                       for v in (d.get("violations") or []) if isinstance(v, dict)],
    }


def total_usd(receipts: list[dict[str, Any]]) -> str:
    return fmt_amount(sum((to_decimal(r.get("amountUsd") or r.get("amount") or 0) for r in receipts), start=Decimal(0)))
