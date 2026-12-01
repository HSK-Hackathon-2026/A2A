"""Proxy calls to provider-hosted HTTP agents (registered by API endpoint).

The market signs every call so the provider can verify it came from the market
after payment:  X-Market-Signature = hex(HMAC-SHA256(secret, f"{timestamp}.{raw_body}")).
"""
from __future__ import annotations

import json
import time
from typing import Any
from urllib.parse import urlparse

import httpx
from hspkit.hmac_auth import hmac_hex


class HttpAgentError(RuntimeError):
    pass


def validate_endpoint(url: str) -> str:
    u = urlparse(url)
    if u.scheme not in ("http", "https") or not u.netloc:
        raise HttpAgentError("The endpoint must be an http(s) URL")
    return url


async def call_http_agent(endpoint: str, secret: str | None, *, agent_id: str, invocation_id: str,
                          input_: dict[str, Any], timeout: float = 25.0) -> Any:
    body = json.dumps({"input": input_, "invocation_id": invocation_id, "agent_id": agent_id}, ensure_ascii=False)
    ts = str(int(time.time()))
    headers = {"Content-Type": "application/json", "X-Market-Agent": agent_id, "X-Market-Invocation": invocation_id,
               "X-Market-Timestamp": ts, "User-Agent": "HSP-Agent-Market/1.0"}
    if secret:
        headers["X-Market-Signature"] = hmac_hex(secret, f"{ts}.{body}")
    try:
        async with httpx.AsyncClient(timeout=timeout) as c:
            r = await c.post(endpoint, content=body.encode("utf-8"), headers=headers)
    except httpx.HTTPError as e:
        raise HttpAgentError(f"Endpoint call failed: {e}") from e
    if r.status_code >= 400:
        raise HttpAgentError(f"Endpoint error HTTP {r.status_code}: {r.text[:200]}")
    try:
        data = r.json()
    except ValueError as e:
        raise HttpAgentError("The endpoint did not return JSON") from e
    if isinstance(data, dict) and "output" in data:
        return data["output"]
    return data


def verify_market_signature(secret: str, raw_body: bytes, ts: str | None, sig: str | None, tolerance: int = 300) -> bool:
    """Helper for provider implementations (see examples/external_agent_server.py)."""
    if not ts or not sig:
        return False
    try:
        if abs(int(time.time()) - int(ts)) > tolerance:
            return False
    except ValueError:
        return False
    return hmac_hex(secret, f"{ts}.{raw_body.decode('utf-8')}") == sig
