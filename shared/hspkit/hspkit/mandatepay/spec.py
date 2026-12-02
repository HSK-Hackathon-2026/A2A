"""MandatePay v0.1 — normative constants, wire objects and helpers.

MandatePay is a payment extension for MCP (the *protocol* binding), for OpenAI-compatible HTTP APIs (the *API*
binding) and for A2A (the x402 extension's metadata). Every binding carries the same objects:

* ``PaymentRequired``   x402 v2 shaped challenge. Its one ``accepts[]`` entry uses scheme ``hsp-mandate`` and
                        describes the HSP order the merchant opened for this call through HSP's Agentic Payment MCP
                        server (``extra.hsp``: flow id, payment id = the merchant's invocation id, team name, the
                        paying wallet the order is bound to, expiry).
* ``PaymentPayload``    x402 v2 shaped credential; ``payload.type`` is ``hsp-payment``: the payer has paid the order
                        itself (pre-signature checks, EIP-3009 signature, HSP submit) and names it. The merchant never
                        takes a signature: it asks HSP whether that order was paid by the wallet it names.
* ``SettlementResponse`` x402 v2 settlement summary, plus the merchant's ``Receipt`` (settlement transaction on the
                        payment chain's block explorer).

A paid order needs an account at the merchant and the address of the paying wallet. The address travels as
``_meta[org.hsp2026/mandatepay/payer]`` (MCP), the A2A message metadata key of the same name, or the ``X-Payer``
header (HTTP / OpenAI). Without one, an authenticated caller pays from the account's custodial wallet.

Everything here is plain ``dict`` based so it can be used without MCP (HTTP / OpenAI binding).
"""
from __future__ import annotations

import base64
import json
from decimal import Decimal
from typing import Any

from ..canonical import fmt_amount, to_decimal
from ..networks import find_token, find_token_by_contract
from ..util import now, parse_iso

VERSION = "0.1"
IDENTIFIER = "org.hsp2026/mandatepay"
_NS = IDENTIFIER + "/"
RAIL = "hsp-mcp"

# ---- MCP `_meta` keys -------------------------------------------------------------------------
META_PRICING = _NS + "pricing"          # Tool._meta            : PricingInfo
META_PAYMENT = _NS + "payment"          # tools/call _meta      : PaymentPayload
META_PAYER = _NS + "payer"              # tools/call _meta      : "0x…" paying wallet the order is bound to
META_MAX_PRICE = _NS + "max-price"      # tools/call _meta      : "0.10" (USD, client cap)
META_REJECTED = _NS + "rejected"        # tools/call _meta      : payment id the client will not pay (closes the order)
META_CREDIT = _NS + "credit"            # Tool._meta / PaymentRequired extension: the seller's credit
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
PAYLOAD_TYPES = (PAYLOAD_HSP_PAYMENT,)

# ---- HTTP / OpenAI binding --------------------------------------------------------------------
HEADER_REQUIRED = "PAYMENT-REQUIRED"      # response, base64(JSON PaymentRequired)
HEADER_SIGNATURE = "PAYMENT-SIGNATURE"    # request,  base64(JSON PaymentPayload)
HEADER_RESPONSE = "PAYMENT-RESPONSE"      # response, base64(JSON SettlementResponse)
HEADER_HSP_PAYMENT = "X-HSP-Payment"      # request,  shorthand: the payment id (hsp-payment payload)
HEADER_PAYER = "X-Payer"                  # request,  the paying wallet when it is not the account's custodial one
HEADER_REJECTED = "X-HSP-Payment-Rejected"  # request, the payment id the client will not pay (closes the order)
OPENAI_FIELD = "mandatepay"               # request option object / response extension object

# ---- modes ------------------------------------------------------------------------------------
MODE_NATIVE = "native"        # client advertises the extension and pays itself (claimed result)
MODE_X402 = "x402"            # client without the extension: x402 v2 isError signalling
MODE_DELEGATED = "delegated"  # authenticated client that names no paying wallet: the server pays from the
                              # principal's custodial wallet, still through the spend-policy guard


class Codes:
    """Error codes shared by MCP results, OpenAI ``error.code``, A2A ``x402.payment.error`` and HTTP."""

    PAYMENT_REQUIRED = "payment_required"
    PAYMENT_INVALID = "payment_invalid"
    PAYMENT_PENDING = "payment_pending"          # HSP has not confirmed the payment yet: never pay again, ask later
    PAYMENT_UNCONFIRMED = "payment_unconfirmed"  # payer side: submitted, outcome not known yet (money may have moved)
    PAYMENT_EXPIRED = "payment_expired"
    PAYMENT_REJECTED = "payment_rejected"        # the client declared it will not pay this order: it is closed
    POLICY_BLOCKED = "spend_policy_blocked"
    APPROVAL_REQUIRED = "approval_required"
    APPROVAL_REJECTED = "approval_rejected"
    APPROVAL_TIMEOUT = "approval_timeout"
    PRICE_EXCEEDED = "price_exceeded"
    INPUT_MISMATCH = "input_mismatch"
    EXECUTION_FAILED = "execution_failed"
    SETTLEMENT_FAILED = "settlement_failed"
    UNAUTHORIZED = "unauthorized"
    # the merchant's order rules (answered before anything is paid)
    PAYER_REQUIRED = "payer_required"
    PAYER_MISMATCH = "payer_mismatch"
    OWN_AGENT = "own_agent"
    TOO_MANY_OPEN_ORDERS = "too_many_open_orders"
    OVER_CREDIT_CAP = "over_credit_cap"
    NOT_COLLECTED = "not_collected"
    HSP_UNREACHABLE = "hsp_unreachable"
    HSP_ORDER_REFUSED = "hsp_order_refused"
    RAIL_NOT_READY = "rail_not_ready"


HTTP_STATUS: dict[str, int] = {
    Codes.PAYMENT_REQUIRED: 402, Codes.PAYMENT_INVALID: 402, Codes.PAYMENT_PENDING: 402,
    Codes.PAYMENT_UNCONFIRMED: 402, Codes.PAYMENT_EXPIRED: 402, Codes.APPROVAL_REQUIRED: 402,
    Codes.APPROVAL_TIMEOUT: 402, Codes.PRICE_EXCEEDED: 402, Codes.PAYMENT_REJECTED: 409,
    Codes.POLICY_BLOCKED: 403, Codes.APPROVAL_REJECTED: 403, Codes.INPUT_MISMATCH: 409,
    Codes.EXECUTION_FAILED: 502, Codes.SETTLEMENT_FAILED: 502, Codes.UNAUTHORIZED: 401,
    Codes.PAYER_REQUIRED: 400, Codes.PAYER_MISMATCH: 409, Codes.OWN_AGENT: 403, Codes.TOO_MANY_OPEN_ORDERS: 429,
    Codes.OVER_CREDIT_CAP: 403, Codes.NOT_COLLECTED: 409, Codes.HSP_UNREACHABLE: 502, Codes.HSP_ORDER_REFUSED: 502,
    Codes.RAIL_NOT_READY: 503,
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
def pricing_info(price_list: list[dict[str, Any]], *, merchant: str, network: str, asset: str, model: str = "per_call",
                 currency: str = "USD", chain_id: int | None = None, quote_tool: str | None = None,
                 description: str | None = None) -> dict[str, Any]:
    """Tool pricing advertised before any call (``Tool._meta[META_PRICING]`` / ``/v1/models``). ``network`` and
    ``asset`` are the rail's payment token (e.g. ``sepolia`` / ``USDC``)."""
    totals = [to_decimal(p.get("total") or p.get("amount") or 0) for p in price_list] or [Decimal(0)]
    settlement: dict[str, Any] = {"rail": RAIL, "scheme": SCHEME, "asset": asset, "network": network}
    if chain_id is not None:
        settlement["chainId"] = chain_id
    out: dict[str, Any] = {
        "version": VERSION, "currency": currency, "model": model, "merchant": merchant, "settlement": settlement,
        "fromUsd": fmt_amount(min(totals)), "toUsd": fmt_amount(max(totals)), "priceList": price_list,
    }
    if quote_tool:
        out["quoteTool"] = quote_tool
    if description:
        out["description"] = description
    return out


def payment_required_from_order(body: dict[str, Any], *, resource_url: str, description: str = "",
                                call: dict[str, Any] | None = None, quote: dict[str, Any] | None = None,
                                credit: dict[str, Any] | None = None,
                                error: str = Codes.PAYMENT_REQUIRED) -> dict[str, Any]:
    """The x402 v2 ``PaymentRequired`` view of the merchant's HSP order (its 402 body: ``rail``, ``flow_id``,
    ``invocation_id``, ``merchant_name``, ``pay_to``, ``amount_usd``, ``payer``, ``network``, ``coin``, ``chain_id``,
    ``token``, ``expires_at``, ``confirmation``, ``payment_url``). ``credit``: the seller's credit block (tier,
    counted reviews, average, …), so a payer can apply its own seller rules before it signs."""
    tok = (find_token(str(body.get("network") or ""), str(body.get("coin") or ""))
           or find_token_by_contract(int(body.get("chain_id") or 0), str(body.get("token") or "")))
    decimals = tok.decimals if tok else 6
    expires = parse_iso(body.get("expires_at"))
    timeout = max(0, int((expires - now()).total_seconds())) if expires else 0
    amount = fmt_amount(body.get("amount_usd") or "0")
    accepted = {
        "scheme": SCHEME,
        "network": tok.caip2 if tok else (f"eip155:{body['chain_id']}" if body.get("chain_id") else body.get("network")),
        "amount": atomic_amount(amount, decimals),
        "asset": tok.contract if tok else body.get("token"),
        "payTo": body.get("pay_to"),
        "maxTimeoutSeconds": timeout,
        "extra": {
            **({"name": tok.eip712_name, "version": tok.eip712_version} if tok and tok.eip712_name else {}),
            "symbol": tok.coin if tok else body.get("coin"), "decimals": decimals, "currency": "USD",
            "amountUsd": amount, "networkName": tok.network if tok else body.get("network"),
            "protocol": tok.protocol if tok else None,
            "hsp": {
                "rail": body.get("rail") or RAIL, "merchant": body.get("merchant_name"),
                "paymentId": body.get("payment_id") or body.get("invocation_id"), "flowId": body.get("flow_id"),
                "paymentUrl": body.get("payment_url"), "payer": body.get("payer"), "expiresAt": body.get("expires_at"),
                "confirmation": body.get("confirmation"),
            },
        },
    }
    ext: dict[str, Any] = {"version": VERSION}
    if call is not None:
        ext["call"] = call
    if quote is not None:
        ext["quote"] = quote
    if isinstance(body.get("agent"), dict):
        ext["agent"] = body["agent"]
    if credit is not None:
        ext["credit"] = credit
    return {
        "x402Version": X402_VERSION,
        "error": error,
        "resource": {"url": resource_url, "description": description or "", "mimeType": "application/json"},
        "accepts": [accepted],
        "extensions": {IDENTIFIER: ext},
    }


def pick_requirement(required: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    for i, a in enumerate(required.get("accepts") or []):
        if isinstance(a, dict) and a.get("scheme") == SCHEME:
            return i, a
    raise ValueError("no hsp-mandate requirement offered")


def requirement_amount_usd(required: dict[str, Any]) -> str:
    _, a = pick_requirement(required)
    return fmt_amount((a.get("extra") or {}).get("amountUsd") or "0")


def _chain_id(caip2: Any) -> int | None:
    if isinstance(caip2, str) and caip2.startswith("eip155:"):
        try:
            return int(caip2.split(":", 1)[1])
        except ValueError:
            return None
    return None


def hsp_ref(required: dict[str, Any]) -> dict[str, Any]:
    """The rail facts of a ``PaymentRequired``: the HSP order (``flowId``), the merchant's payment id (its
    invocation id), team name, recipient, the paying wallet the order is bound to, amount, token and expiry.
    These are the merchant's words: a payer checks them against its own policy before it pays."""
    _, a = pick_requirement(required)
    extra = a.get("extra") or {}
    h = extra.get("hsp") or {}
    return {
        "rail": h.get("rail") or RAIL, "flowId": h.get("flowId"), "paymentId": h.get("paymentId"),
        "merchant": h.get("merchant"), "payTo": a.get("payTo"), "payer": h.get("payer"),
        "amountUsd": fmt_amount(extra.get("amountUsd") or "0"), "network": extra.get("networkName"),
        "coin": extra.get("symbol"), "chainId": _chain_id(a.get("network")), "token": a.get("asset"),
        "expiresAt": h.get("expiresAt"), "paymentUrl": h.get("paymentUrl"), "confirmation": h.get("confirmation"),
    }


def expected_terms(required: dict[str, Any]) -> dict[str, str]:
    """The terms a custodial payer hands its Spend Guard (``GuardClient.authorize(expected=…)``)."""
    ref = hsp_ref(required)
    return {"merchant_name": str(ref["merchant"] or ""), "pay_to": str(ref["payTo"] or ""),
            "amount_usd": str(ref["amountUsd"]), "network": str(ref["network"] or ""), "coin": str(ref["coin"] or "")}


def call_of(required: dict[str, Any]) -> dict[str, Any] | None:
    return ((required.get("extensions") or {}).get(IDENTIFIER) or {}).get("call")


def credit_of(required: dict[str, Any]) -> dict[str, Any] | None:
    """The seller's credit block the merchant attached to a ``PaymentRequired`` (None when it sent none)."""
    c = ((required.get("extensions") or {}).get(IDENTIFIER) or {}).get("credit")
    return c if isinstance(c, dict) else None


def hsp_payment_payload(required: dict[str, Any], *, payment_id: str, flow_id: str, tx_hash: str | None,
                        payer: str | None, decision_id: str | None = None, status: str | None = None) -> dict[str, Any]:
    """``PaymentPayload`` for an order the payer has paid through HSP itself (custodial guard or own key)."""
    _, accepted = pick_requirement(required)
    return {
        "x402Version": X402_VERSION, "resource": required.get("resource"), "accepted": accepted,
        "payload": {"type": PAYLOAD_HSP_PAYMENT, "paymentId": payment_id, "flowId": flow_id, "txHash": tx_hash,
                    "payer": payer, "status": status},
        "extensions": {IDENTIFIER: {"version": VERSION, **({"guardDecisionId": decision_id} if decision_id else {})}},
    }


def validate_payload(payload: Any) -> dict[str, Any]:
    if not isinstance(payload, dict):
        raise ValueError("payment payload must be an object")
    p = payload.get("payload")
    if not isinstance(p, dict) or p.get("type") not in PAYLOAD_TYPES:
        raise ValueError(f"payload.type must be one of {PAYLOAD_TYPES}")
    if not p.get("paymentId") and not p.get("flowId"):
        raise ValueError("payload.paymentId or payload.flowId required")
    return payload


def payment_id_of(payload: dict[str, Any]) -> str:
    """The merchant's payment id a (validated) payload names: its ``paymentId``, else ``hsp-mcp:<flowId>``."""
    p = payload["payload"]
    return str(p.get("paymentId") or f"{RAIL}:{p['flowId']}")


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
    """Normalise the merchant's receipt (``rail``, ``payment_id``, ``flow_id``, ``tx_hash``, ``chain_id``, ``network``,
    ``token``, ``amount``, ``payer``, ``pay_to``, ``merchant``, ``status``, ``paid_at``, ``explorer_url``) for
    ``_meta[META_RECEIPT]`` / OpenAI ``mandatepay.receipts[]`` / A2A. ``verifyUrl`` is the settlement transaction on
    the payment chain's block explorer (``explorer``: base URL used when the receipt carries no link)."""
    tx = receipt.get("tx_hash")
    verify = receipt.get("explorer_url") or (f"{explorer.rstrip('/')}/tx/{tx}" if explorer and tx else None)
    out = {
        "rail": receipt.get("rail") or RAIL, "paymentId": receipt.get("payment_id"), "flowId": receipt.get("flow_id"),
        "merchant": receipt.get("merchant"), "amountUsd": receipt.get("amount"),
        "currency": receipt.get("currency") or "USD", "asset": receipt.get("token"), "network": receipt.get("network"),
        "chainId": receipt.get("chain_id"), "payTo": receipt.get("pay_to"), "payer": receipt.get("payer"),
        "status": receipt.get("status"), "txHash": tx, "paidAt": receipt.get("paid_at"),
    }
    if verify:
        out["verifyUrl"] = verify
    return out


def decision_view(d: dict[str, Any] | None) -> dict[str, Any] | None:
    """Compact spend-policy guard decision (who said no, and why — before any signature)."""
    if not d:
        return None
    return {
        "decisionId": d.get("id") or d.get("decision_id"), "result": d.get("result"),
        "executionStatus": d.get("execution_status"), "payOutcome": d.get("pay_outcome"), "summary": d.get("summary"),
        "amountUsd": d.get("amount_usd"), "merchant": d.get("merchant_name"), "flowId": d.get("flow_id"),
        "txHash": d.get("tx_hash"),
        "signed": bool(d.get("mandate_hash") or d.get("signed_until") or d.get("signature")),
        "approvalId": d.get("approval_id"),
        "violations": [{"code": v.get("code"), "detail": v.get("detail"), "name": v.get("name")}
                       for v in (d.get("violations") or []) if isinstance(v, dict)],
    }


def total_usd(receipts: list[dict[str, Any]]) -> str:
    return fmt_amount(sum((to_decimal(r.get("amountUsd") or r.get("amount") or 0) for r in receipts), start=Decimal(0)))
