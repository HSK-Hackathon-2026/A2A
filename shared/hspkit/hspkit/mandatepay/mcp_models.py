"""MCP wire models shared by the MandatePay server and client extensions."""
from __future__ import annotations

from typing import Any, Literal

import mcp_types as mt

from .spec import RESULT_PAYMENT_REQUIRED


class PaymentRequiredResult(mt.Result):
    """Claimed ``tools/call`` result (``resultType = org.hsp2026/mandatepay/payment-required``).

    Only sent to clients that advertised the MandatePay extension at initialize. ``call`` echoes the
    tool name and arguments so the client can retry the identical call with a payment credential
    (the Cart Mandate is bound to the hash of these arguments).
    """

    result_type: Literal["org.hsp2026/mandatepay/payment-required"] = RESULT_PAYMENT_REQUIRED
    payment_required: dict[str, Any]
    call: dict[str, Any]
    quote: dict[str, Any] | None = None
