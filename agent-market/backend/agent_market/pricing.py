"""Agent price lists and quotes.

Supported models
----------------
per_call   {"model": "per_call", "price": "0.01"}
per_unit   {"model": "per_unit", "field": "text", "unit_size": 1000, "unit_label": "1,000 chars",
            "price_per_unit": "0.01", "min": "0.005", "max": "0.50"}
tiered     {"model": "tiered", "field": "quality", "default": "standard",
            "tiers": {"standard": {"price": "0.04", "label": "512px"}, ...}}
A platform fee (``fee_rate``) is added as an HSP ``modifiers.additional_display_items`` line.
"""
from __future__ import annotations

import math
from decimal import ROUND_UP, Decimal
from typing import Any

from hspkit.canonical import fmt_amount, to_decimal

MIN_CHARGE = Decimal("0.001")


class PricingError(ValueError):
    pass


def validate_pricing(p: dict[str, Any]) -> dict[str, Any]:
    model = p.get("model")
    if model == "per_call":
        price = to_decimal(p.get("price"))
        if price < MIN_CHARGE:
            raise PricingError("price must be ≥ 0.001")
        return {"model": "per_call", "price": fmt_amount(price)}
    if model == "per_unit":
        ppu = to_decimal(p.get("price_per_unit"))
        size = int(p.get("unit_size") or 1)
        if ppu <= 0 or size <= 0:
            raise PricingError("price_per_unit and unit_size must be > 0")
        out = {"model": "per_unit", "field": p.get("field") or "text", "unit_size": size,
               "unit_label": p.get("unit_label") or f"{size} units", "price_per_unit": fmt_amount(ppu),
               "min": fmt_amount(p.get("min") or ppu), "max": fmt_amount(p["max"]) if p.get("max") else None}
        return out
    if model == "tiered":
        tiers = p.get("tiers") or {}
        if not tiers:
            raise PricingError("tiers required")
        norm = {}
        for k, v in tiers.items():
            v = v if isinstance(v, dict) else {"price": v}
            price = to_decimal(v.get("price"))
            if price < MIN_CHARGE:
                raise PricingError(f"tier {k} price must be ≥ 0.001")
            norm[str(k)] = {"price": fmt_amount(price), "label": v.get("label") or str(k)}
        default = p.get("default") if p.get("default") in norm else next(iter(norm))
        return {"model": "tiered", "field": p.get("field") or "tier", "default": default, "tiers": norm}
    raise PricingError("pricing.model must be per_call | per_unit | tiered")


def price_list(p: dict[str, Any], fee_rate: str) -> list[dict[str, str]]:
    """Human-readable price list rows."""
    fr = to_decimal(fee_rate)

    def row(label: str, base: Decimal, note: str = "") -> dict[str, str]:
        fee = (base * fr).quantize(Decimal("0.000001"), rounding=ROUND_UP)
        return {"label": label, "price": fmt_amount(base), "fee": fmt_amount(fee), "total": fmt_amount(base + fee),
                "note": note}

    if p["model"] == "per_call":
        return [row("Per call", to_decimal(p["price"]))]
    if p["model"] == "per_unit":
        rows = [row(f"per {p['unit_label']}", to_decimal(p["price_per_unit"]), f"min ${p['min']}")]
        if p.get("max"):
            rows[0]["note"] += f", max ${p['max']}"
        return rows
    return [row(t["label"], to_decimal(t["price"]), k) for k, t in p["tiers"].items()]


def quote(p: dict[str, Any], fee_rate: str, input_: dict[str, Any]) -> dict[str, Any]:
    fr = to_decimal(fee_rate)
    detail = ""
    if p["model"] == "per_call":
        base = to_decimal(p["price"])
        detail = "flat price"
    elif p["model"] == "per_unit":
        val = input_.get(p["field"], "")
        length = len(val) if isinstance(val, str) else len(str(val))
        units = max(1, math.ceil(length / int(p["unit_size"])))
        base = to_decimal(p["price_per_unit"]) * units
        base = max(base, to_decimal(p["min"]))
        if p.get("max"):
            base = min(base, to_decimal(p["max"]))
        detail = f"{length:,} chars → {units} × {p['unit_label']}"
    else:
        tier = str(input_.get(p["field"]) or p["default"])
        if tier not in p["tiers"]:
            raise PricingError(f"unknown {p['field']} '{tier}' (options: {', '.join(p['tiers'])})")
        base = to_decimal(p["tiers"][tier]["price"])
        detail = f"{p['tiers'][tier]['label']} · {tier}"
    base = base.quantize(Decimal("0.000001"), rounding=ROUND_UP)
    fee = (base * fr).quantize(Decimal("0.000001"), rounding=ROUND_UP)
    return {"base": fmt_amount(base), "fee": fmt_amount(fee), "total": fmt_amount(base + fee),
            "fee_rate": fmt_amount(fr), "detail": detail, "currency": "USD"}


def summary(p: dict[str, Any]) -> str:
    if p["model"] == "per_call":
        return f"${p['price']}/call"
    if p["model"] == "per_unit":
        return f"${p['price_per_unit']}/{p['unit_label']}"
    prices = sorted(to_decimal(t["price"]) for t in p["tiers"].values())
    return f"${fmt_amount(prices[0])}~${fmt_amount(prices[-1])}/call"
