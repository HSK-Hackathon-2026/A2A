"""Canonical JSON, hashing and money helpers.

HSP uses Canonical JSON (keys sorted lexicographically, no whitespace, arrays keep
order) for HMAC body hashes and for ``cart_hash`` (RFC 8785 on ``cart_mandate.contents``).
All signed payloads in this toolkit only contain strings, ints, bools, lists and
objects — never floats — so the RFC 8785 number rules are trivially satisfied.
"""
from __future__ import annotations

import hashlib
import json
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Any

TOKEN_DECIMALS = 6


def canonical_json(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":"), sort_keys=True, allow_nan=False)


def sha256_hex(data: str | bytes) -> str:
    if isinstance(data, str):
        data = data.encode("utf-8")
    return hashlib.sha256(data).hexdigest()


def hash_canonical(obj: Any) -> str:
    return sha256_hex(canonical_json(obj))


class AmountError(ValueError):
    pass


def to_decimal(value: Any) -> Decimal:
    """Parse a money value (str/int/Decimal). Floats are rejected to avoid drift."""
    if isinstance(value, bool) or isinstance(value, float):
        raise AmountError(f"amount must be a decimal string, got {type(value).__name__}")
    try:
        d = Decimal(str(value).strip())
    except (InvalidOperation, ValueError) as e:  # pragma: no cover - defensive
        raise AmountError(f"invalid amount: {value!r}") from e
    if not d.is_finite():
        raise AmountError(f"invalid amount: {value!r}")
    return d


def quantize(value: Any, places: int = TOKEN_DECIMALS) -> Decimal:
    return to_decimal(value).quantize(Decimal(1).scaleb(-places), rounding=ROUND_HALF_UP)


def fmt_amount(value: Any, min_places: int = 2, max_places: int = TOKEN_DECIMALS) -> str:
    """Format a decimal amount: at least ``min_places`` decimals, trailing zeros trimmed."""
    d = quantize(value, max_places)
    s = format(d, "f")
    if "." in s:
        whole, frac = s.split(".")
        frac = frac.rstrip("0")
        if len(frac) < min_places:
            frac = frac.ljust(min_places, "0")
        return f"{whole}.{frac}" if frac else whole
    return f"{s}.{'0' * min_places}" if min_places else s


def to_units(value: Any, decimals: int = TOKEN_DECIMALS) -> int:
    d = to_decimal(value)
    units = d.scaleb(decimals)
    if units != units.to_integral_value():
        raise AmountError(f"amount {value} has more than {decimals} decimals")
    return int(units)


def from_units(units: int | str, decimals: int = TOKEN_DECIMALS) -> Decimal:
    return Decimal(int(units)).scaleb(-decimals)


def amounts_equal(a: Any, b: Any) -> bool:
    """`10.0` and `10.00` compare equal as decimals (HSP rule)."""
    return to_decimal(a) == to_decimal(b)
