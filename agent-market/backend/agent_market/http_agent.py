"""Proxy calls to provider-hosted HTTP agents (registered by API endpoint).

The market signs every call so the provider can verify it came from the market
after payment:  X-Market-Signature = hex(HMAC-SHA256(secret, f"{timestamp}.{raw_body}")).
"""
from __future__ import annotations

import hmac
import ipaddress
import json
import os
import socket
import time
from typing import Any
from urllib.parse import urlparse

import httpx
from hspkit.hmac_auth import hmac_hex


class HttpAgentError(RuntimeError):
    pass


OWN_PATHS = "/examples/agents/"  # where the market serves its own example agents


def _origin(url: str) -> tuple[str, str, int]:
    u = urlparse(url)
    return u.scheme, (u.hostname or "").lower(), u.port or (443 if u.scheme == "https" else 80)


def validate_endpoint(url: str, own_origin: str | None = None) -> str:
    """A seller names the URL the market will call. It must not be a way to make the market call its own
    network: loopback, private and link-local addresses (the gateway, cloud metadata, the admin's machine) are
    refused, whatever name they hide behind. Of the market's own origin only its example endpoints are allowed:
    any other path there would be the market calling its own API from the inside (a route that trusts loopback
    callers would take the seller's call for the operator's). ``AGENT_ENDPOINT_ALLOW_PRIVATE=1`` turns the check
    off for development on one machine."""
    u = urlparse(url)
    if u.scheme not in ("http", "https") or not u.hostname or u.username or u.password:
        raise HttpAgentError("The endpoint must be an http(s) URL")
    if os.environ.get("AGENT_ENDPOINT_ALLOW_PRIVATE") == "1":
        return url
    if own_origin and _origin(url) == _origin(own_origin):
        ours = urlparse(own_origin).path.rstrip("/") + OWN_PATHS  # the market may be served under a path prefix
        if not u.path.startswith(ours) or ".." in u.path or "%" in u.path or "\\" in u.path:
            raise HttpAgentError("On the market's own address only the example endpoints can be used")
        return url
    try:
        found = socket.getaddrinfo(u.hostname, _origin(url)[2], type=socket.SOCK_STREAM)
    except (socket.gaierror, UnicodeError) as e:
        raise HttpAgentError("The endpoint host could not be found") from e
    for info in found:
        ip = ipaddress.ip_address(info[4][0].split("%")[0])
        if not ip.is_global:
            raise HttpAgentError("Internal and private addresses cannot be used as an endpoint")
    return url


async def call_http_agent(endpoint: str, secret: str | None, *, agent_id: str, invocation_id: str,
                          input_: dict[str, Any], timeout: float = 25.0, own_origin: str | None = None) -> Any:
    validate_endpoint(endpoint, own_origin)  # again at call time: the name may point somewhere else by now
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
    return hmac.compare_digest(hmac_hex(secret, f"{ts}.{raw_body.decode('utf-8')}"), sig)
