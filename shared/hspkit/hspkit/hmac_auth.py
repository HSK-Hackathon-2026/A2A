"""HMAC-SHA256 request authentication (merchant API) and webhook signatures.

message = "{METHOD}\\n{PATH}\\n{QUERY}\\n{bodyHash}\\n{timestamp}\\n{nonce}"
signature = hex(HMAC-SHA256(app_secret, message))
bodyHash = hex(SHA256(canonicalJSON(body))) or "" without body.

Webhook: ``X-Signature: t=<unix>,v1=<hex(HMAC-SHA256(app_secret, f"{t}.{raw_body}"))>``
"""
from __future__ import annotations

import hashlib
import hmac
import secrets
import time
from typing import Any

from .canonical import canonical_json, sha256_hex

MAX_SKEW_SECONDS = 300


def body_hash(body: Any | None) -> str:
    if body is None:
        return ""
    return sha256_hex(canonical_json(body))


def build_message(method: str, path: str, query: str, bhash: str, ts: str, nonce: str) -> str:
    return "\n".join([method.upper(), path, query or "", bhash, ts, nonce])


def hmac_hex(secret: str, message: str | bytes) -> str:
    if isinstance(message, str):
        message = message.encode("utf-8")
    return hmac.new(secret.encode("utf-8"), message, hashlib.sha256).hexdigest()


def safe_equal(a: str, b: str) -> bool:
    return hmac.compare_digest(a.encode(), b.encode())


def sign_headers(app_key: str, app_secret: str, method: str, path: str, query: str = "",
                 body: Any | None = None, *, ts: int | None = None, nonce: str | None = None) -> dict[str, str]:
    ts_s = str(int(ts if ts is not None else time.time()))
    nonce = nonce or secrets.token_hex(16)
    msg = build_message(method, path, query, body_hash(body), ts_s, nonce)
    return {
        "X-App-Key": app_key,
        "X-Signature": hmac_hex(app_secret, msg),
        "X-Timestamp": ts_s,
        "X-Nonce": nonce,
    }


def sign_webhook(app_secret: str, raw_body: bytes, ts: int | None = None) -> str:
    t = str(int(ts if ts is not None else time.time()))
    return f"t={t},v1={hmac_hex(app_secret, t.encode() + b'.' + raw_body)}"


class WebhookSignatureError(ValueError):
    pass


def verify_webhook(app_secret: str, raw_body: bytes, header: str | None,
                   tolerance: int = MAX_SKEW_SECONDS, now: int | None = None) -> None:
    if not header:
        raise WebhookSignatureError("missing X-Signature header")
    parts: dict[str, str] = {}
    for kv in header.split(","):
        k, _, v = kv.strip().partition("=")
        parts[k] = v
    t, v1 = parts.get("t"), parts.get("v1")
    if not t or not v1:
        raise WebhookSignatureError("malformed X-Signature header")
    try:
        ts = int(t)
    except ValueError as e:
        raise WebhookSignatureError("bad timestamp") from e
    current = int(now if now is not None else time.time())
    if abs(current - ts) > tolerance:
        raise WebhookSignatureError("timestamp outside tolerance")
    expected = hmac_hex(app_secret, t.encode() + b"." + raw_body)
    if not safe_equal(expected, v1):
        raise WebhookSignatureError("signature mismatch")
