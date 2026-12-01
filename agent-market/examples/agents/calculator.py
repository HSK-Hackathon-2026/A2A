"""계산기 — 수수료, 복리, 환산, 토큰 단위 변환. 소수 오차 없이 계산한다.

입력
  op = fee       amount, rate_pct (또는 rate_bps), fixed(선택)          → fee, net, gross
  op = compound  principal, rate_pct, years, periods_per_year(기본 1)  → final, interest
  op = convert   amount, price, decimals(기본 6)                        → value
  op = units     amount, decimals, to ("units" | "human")               → result
출력은 모두 문자열이다. 같은 입력에는 항상 같은 값이 나온다.
"""
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation, getcontext

getcontext().prec = 60


def _d(value, name):
    if isinstance(value, bool) or value is None:
        raise ValueError(name + " 값이 필요합니다")
    try:
        d = Decimal(str(value))
    except InvalidOperation:
        raise ValueError(name + " 는 숫자여야 합니다")
    if not d.is_finite():
        raise ValueError(name + " 는 유한한 숫자여야 합니다")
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
                raise ValueError("years × periods_per_year 는 0 이상 100000 이하의 정수여야 합니다")
            final = principal * (1 + rate / periods) ** int(n)
            places = int(input.get("decimals", 2))
            return {"final": _q(final, places), "interest": _q(final - principal, places), "periods": int(n)}
        if op == "convert":
            amount, price = _d(input.get("amount"), "amount"), _d(input.get("price"), "price")
            return {"value": _q(amount * price, int(input.get("decimals", 6)))}
        if op == "units":
            amount, decimals = _d(input.get("amount"), "amount"), int(input.get("decimals", 6))
            if not 0 <= decimals <= 36:
                raise ValueError("decimals 는 0~36 입니다")
            if input.get("to") == "human":
                return {"result": format(amount.scaleb(-decimals), "f")}
            units = amount.scaleb(decimals)
            if units != units.to_integral_value():
                raise ValueError("소수 자릿수가 decimals 보다 많습니다")
            return {"result": str(int(units))}
    except (ValueError, TypeError, ArithmeticError) as e:
        return {"error": str(e)}
    return {"error": "op 는 fee, compound, convert, units 중 하나입니다"}
