"""MandatePay v0.1 — a payment extension for MCP (protocol) and OpenAI-compatible APIs (API).

* ``spec``            normative constants and wire objects (x402 v2 compatible; the HSP order of the MCP rail)
* ``server``          MCP server extension (SEP-2133) — priced tools, payment-required, receipts, delegated mode
* ``client``          MCP client extension (result claim) + payers (``GuardPayer``, ``LocalKeyPayer``)
* ``records``         a self-custody payer's payment records (one live signature per wallet)
* ``openai_binding``  OpenAI-compatible HTTP binding helpers + ``MandatePayTransport`` for the OpenAI SDK

The specification lives in ``docs/standards/MandatePay-v0.1.md``.
"""
from .spec import (
    HEADER_HSP_PAYMENT,
    HEADER_PAYER,
    HEADER_REJECTED,
    HEADER_REQUIRED,
    HEADER_RESPONSE,
    HEADER_SIGNATURE,
    IDENTIFIER,
    META_CREDIT,
    META_DECISION,
    META_MAX_PRICE,
    META_PAYER,
    META_PAYMENT,
    META_PRICING,
    META_RECEIPT,
    META_REFUND,
    META_REJECTED,
    META_STATUS,
    MODE_DELEGATED,
    MODE_NATIVE,
    MODE_X402,
    OPENAI_FIELD,
    PAYLOAD_HSP_PAYMENT,
    RAIL,
    RESULT_PAYMENT_REQUIRED,
    SCHEME,
    VERSION,
    X402_META_PAYMENT,
    X402_META_RESPONSE,
    Codes,
)

__all__ = [
    "HEADER_HSP_PAYMENT", "HEADER_PAYER", "HEADER_REJECTED", "HEADER_REQUIRED", "HEADER_RESPONSE", "HEADER_SIGNATURE",
    "IDENTIFIER", "META_CREDIT", "META_DECISION", "META_MAX_PRICE", "META_PAYER", "META_PAYMENT", "META_PRICING",
    "META_RECEIPT", "META_REFUND", "META_REJECTED", "META_STATUS", "MODE_DELEGATED", "MODE_NATIVE", "MODE_X402",
    "OPENAI_FIELD", "PAYLOAD_HSP_PAYMENT", "RAIL", "RESULT_PAYMENT_REQUIRED", "SCHEME", "VERSION", "X402_META_PAYMENT",
    "X402_META_RESPONSE", "Codes",
]
