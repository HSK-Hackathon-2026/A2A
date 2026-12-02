"""Calculator — fees, compound interest, conversion and token units, with no floating-point error.

Input
  op = fee       amount, rate_pct (or rate_bps), fixed (optional)            → fee, net, gross
  op = compound  principal, rate_pct, years, periods_per_year (default 1)    → final, interest
  op = convert   amount, price, decimals (default 6)                         → value
  op = units     amount, decimals, to ("units" | "human")                    → result
Amounts are returned as strings. The same input always gives the same values.
"""
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation, getcontext

getcontext().prec = 60


def _d(value, name):
    if isinstance(value, bool) or value is None:
        raise ValueError(name + " is required")
    try:
        d = Decimal(str(value))
    except InvalidOperation:
        raise ValueError(name + " must be a number")
    if not d.is_finite():
        raise ValueError(name + " must be a finite number")
    return d


def _q(value, places):
    return format(value.quantize(Decimal(1).scaleb(-places), rounding=ROUND_HALF_UP), "f")


def run(input):
    op = input.get("op")
    try:
        if op == "fee":
            amount = _d(input.get("amount"), "amount")
            rate = _d(input.get("rate_bps"), "rate_bps") / 10000 if input.get("rate_bps") is not None \
                else _d(input.get("rate_pct"), "rate_pct") / 100
            fixed = _d(input.get("fixed", 0), "fixed")
            places = int(input.get("decimals", 6))
            fee = amount * rate + fixed
            return {"fee": _q(fee, places), "net": _q(amount - fee, places), "gross": _q(amount + fee, places)}
        if op == "compound":
            principal, rate = _d(input.get("principal"), "principal"), _d(input.get("rate_pct"), "rate_pct") / 100
            years, periods = _d(input.get("years"), "years"), int(input.get("periods_per_year", 1))
            n = years * periods
            if periods < 1 or n != n.to_integral_value() or not 0 <= n <= 100000:
                raise ValueError("years × periods_per_year must be an integer from 0 to 100000")
            final = principal * (1 + rate / periods) ** int(n)
            places = int(input.get("decimals", 2))
            return {"final": _q(final, places), "interest": _q(final - principal, places), "periods": int(n)}
        if op == "convert":
            amount, price = _d(input.get("amount"), "amount"), _d(input.get("price"), "price")
            return {"value": _q(amount * price, int(input.get("decimals", 6)))}
        if op == "units":
            amount, decimals = _d(input.get("amount"), "amount"), int(input.get("decimals", 6))
            if not 0 <= decimals <= 36:
                raise ValueError("decimals must be from 0 to 36")
            if input.get("to") == "human":
                return {"result": format(amount.scaleb(-decimals), "f")}
            units = amount.scaleb(decimals)
            if units != units.to_integral_value():
                raise ValueError("amount has more decimal places than decimals")
            return {"result": str(int(units))}
    except (ValueError, TypeError, ArithmeticError) as e:
        return {"error": str(e)}
    return {"error": "op must be one of fee, compound, convert, units"}
