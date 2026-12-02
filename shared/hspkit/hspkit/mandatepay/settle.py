"""Server-side settlement helpers: relay a ``signed-mandate`` payload to the HSP Gateway."""
from __future__ import annotations

import asyncio
import time
from typing import Any

import httpx

from ..hsp_status import meets_confirmation


class RelayError(RuntimeError):
    pass


def _data(body: Any) -> Any:
    return body.get("data", body) if isinstance(body, dict) else body


async def relay_signed_mandate(gateway_url: str, flow_id: str, payment_mandate: dict[str, Any], *,
                               wait_for: str = "payment-included", timeout: float = 30) -> dict[str, Any]:
    """POST the signed AP2 Payment Mandate to the gateway and wait for ``wait_for`` (returns the payment)."""
    gw = gateway_url.rstrip("/")
    try:
        request_id = payment_mandate["payment_mandate_contents"]["payment_response"]["request_id"]
    except (KeyError, TypeError) as e:
        raise RelayError("malformed payment mandate") from e
    async with httpx.AsyncClient(timeout=15) as http:
        r = await http.post(f"{gw}/api/v1/payment/pay-mandate", json={"flow_id": flow_id, "payment_mandate": payment_mandate})
        try:
            body = r.json()
        except ValueError as e:
            raise RelayError(f"gateway HTTP {r.status_code}") from e
        if body.get("code") not in (0, None) or r.status_code >= 400:
            raise RelayError(str(body.get("msg") or body.get("detail") or f"gateway HTTP {r.status_code}"))
        end = time.time() + timeout
        payment: dict[str, Any] | None = None
        while True:
            fr = await http.get(f"{gw}/api/v1/payment/flow/{flow_id}")
            flow = _data(fr.json()) if fr.status_code == 200 else {}
            payment = next((p for p in (flow or {}).get("payments") or [] if p.get("request_id") == request_id), None)
            st = (payment or {}).get("status")
            if st == "payment-failed":
                raise RelayError(str((payment or {}).get("status_reason") or "payment failed"))
            if meets_confirmation(st, wait_for):
                return payment or {}
            if time.time() > end:
                raise RelayError(f"payment not confirmed in {timeout:.0f}s (status {st})")
            await asyncio.sleep(0.25)
