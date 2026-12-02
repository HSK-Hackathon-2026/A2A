"""HSP payment statuses and the USD money object, shared by the payer (Spend Guard) and the merchant rail.

These lived in ``hspkit.merchant`` (the HMAC merchant client of the gateway sandbox). They are small and both sides
of the HSP MCP path need them, so they have their own module now; ``hspkit.merchant`` re-exports them until it goes.
"""
from __future__ import annotations

from typing import Any

from .canonical import fmt_amount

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


def confirmed_states(level: str) -> frozenset[str]:
    """The success statuses that are at least ``level`` (``wait_for`` of ``hsp_mcp_pay.pay_order``).
    A level below "payment-included" still waits for inclusion: nothing earlier proves money moved."""
    floor = max(status_rank(level), status_rank("payment-included"))
    return frozenset(s for s in SUCCESS_STATES if status_rank(s) >= floor)


def money(value: Any) -> dict[str, str]:
    return {"currency": "USD", "value": fmt_amount(value)}
