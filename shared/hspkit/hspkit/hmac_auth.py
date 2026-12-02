"""HMAC-SHA256 helpers.

The market signs every call it makes to a provider-hosted agent endpoint (``X-Market-Signature`` =
hex(HMAC-SHA256(endpoint secret, f"{timestamp}.{body}"))); providers check it with the same function.
"""
from __future__ import annotations

import hashlib
import hmac


def hmac_hex(secret: str, message: str | bytes) -> str:
    if isinstance(message, str):
        message = message.encode("utf-8")
    return hmac.new(secret.encode("utf-8"), message, hashlib.sha256).hexdigest()


def safe_equal(a: str, b: str) -> bool:
    return hmac.compare_digest(a.encode(), b.encode())
