"""서명 내용 해설 — EIP-712 서명 요청이 무엇을 허락하는지 풀어 쓴다.

입력
  typed_data       서명 요청 하나 {domain, primaryType, message, ...}   또는
  items            서명 요청 여러 개 (묶음 감사)
  now              (선택) 기준 시각, 유닉스 초. 없으면 지금
  decimals         (선택) 토큰 소수 자릿수. 기본 6 (USDC)
  known_spenders   (선택) 믿는 spender 주소 목록
  expected_to, expected_amount  (선택) 내가 보내려던 받는 주소와 금액. 금액은 토큰 최소 단위의 정수
                   (1 USDC = "1000000"). 다르면 위험으로 표시
출력 (요청마다)
  kind, summary, payer, receiver, token, amount, amount_units, valid_from, valid_until, seconds_left,
  chain_id, risks [{code, level, detail}], verdict (ok | caution | danger)

입력만 보고 판정한다(네트워크 없음). 모르는 서명 유형은 "위험"으로 본다: 무엇을 허락하는지 알 수 없기 때문이다.
"""
import time
from datetime import UTC, datetime
from decimal import Decimal

PERMIT2 = "0x000000000022d473030f116ddee9f6b43ac78ba3"
UNLIMITED = 2 ** 96  # no real balance is this large: treat it as "everything"
HOUR, MONTH = 3600, 30 * 86400
MILLIS = 10 ** 11  # a clock value this large is milliseconds, not seconds
MAX_ITEMS = 50


def _int(value):
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str):
        text = value.strip()
        try:
            return int(text, 16) if text.lower().startswith("0x") else int(text)
        except ValueError:
            return None
    return None


def _addr(value):
    return value.lower() if isinstance(value, str) and len(value) == 42 and value.lower().startswith("0x") else None


def _when(ts):
    if ts is None or ts <= 0:
        return None
    if ts >= 10 ** 11:
        return "기한 없음에 가까움"
    return datetime.fromtimestamp(ts, tz=UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _human(units, decimals):
    if units is None:
        return None
    if units >= UNLIMITED:
        return "무제한"
    return format(Decimal(units) / (Decimal(10) ** decimals), "f")


def _read(td):
    """→ kind, payer, receiver, token, units, valid_from, valid_until, receiver_role"""
    domain, msg, primary = td.get("domain") or {}, td.get("message") or {}, td.get("primaryType")
    contract = _addr(domain.get("verifyingContract"))
    if primary in ("TransferWithAuthorization", "ReceiveWithAuthorization"):
        return ("EIP-3009 " + primary, _addr(msg.get("from")), _addr(msg.get("to")), contract, _int(msg.get("value")),
                _int(msg.get("validAfter")), _int(msg.get("validBefore")), "받는 주소")
    if primary == "Permit":
        return ("EIP-2612 Permit", _addr(msg.get("owner")), _addr(msg.get("spender")), contract, _int(msg.get("value")),
                None, _int(msg.get("deadline")), "꺼내 갈 수 있는 주소")
    if primary in ("PermitTransferFrom", "PermitWitnessTransferFrom"):
        permitted = msg.get("permitted") or {}
        return ("Permit2 " + primary, None, _addr(msg.get("spender")), _addr(permitted.get("token")),
                _int(permitted.get("amount")), None, _int(msg.get("deadline")), "꺼내 갈 수 있는 주소")
    if primary == "PermitSingle":
        details = msg.get("details") or {}
        return ("Permit2 PermitSingle", None, _addr(msg.get("spender")), _addr(details.get("token")),
                _int(details.get("amount")), None, _int(details.get("expiration")), "꺼내 갈 수 있는 주소")
    return None


def explain(td, now, decimals, known, expected_to, expected_amount):
    if not isinstance(td, dict):
        return {"kind": "unknown", "summary": "서명 요청이 JSON 객체가 아닙니다", "verdict": "danger",
                "risks": [{"code": "NOT_TYPED_DATA", "level": "danger", "detail": "읽을 수 없는 요청입니다"}]}
    domain = td.get("domain") or {}
    read = _read(td)
    chain_id = _int(domain.get("chainId"))
    if read is None:
        return {"kind": "unknown", "primary_type": td.get("primaryType"), "chain_id": chain_id, "verdict": "danger",
                "summary": "알 수 없는 서명 유형입니다. 무엇을 허락하는지 확인할 수 없으니 서명하지 마세요",
                "risks": [{"code": "UNKNOWN_TYPE", "level": "danger",
                           "detail": "지원 유형: EIP-3009, EIP-2612 Permit, Permit2"}]}
    kind, payer, receiver, token, units, valid_from, valid_until, role = read
    risks = []

    def risk(code, level, detail):
        risks.append({"code": code, "level": level, "detail": detail})

    if kind.startswith("Permit2") and _addr(domain.get("verifyingContract")) != PERMIT2:
        risk("FAKE_PERMIT2", "danger", "Permit2 유형인데 검증 컨트랙트가 공식 Permit2 주소가 아닙니다")
    if receiver is None:
        risk("NO_RECEIVER", "danger", role + "가 없거나 주소 형식이 아닙니다")
    elif int(receiver, 16) == 0:
        risk("ZERO_RECEIVER", "danger", role + "가 0 주소입니다")
    if units is None or units < 0:
        risk("NO_AMOUNT", "danger", "금액을 읽을 수 없습니다")
        units = None
    elif units >= UNLIMITED:
        risk("UNLIMITED_AMOUNT", "danger", "금액이 사실상 무제한입니다. 이 토큰 전부를 꺼내 갈 수 있습니다")
    if valid_until is None or valid_until < 0:
        risk("NO_DEADLINE", "danger", "만료 시각이 없습니다")
        valid_until = None
    else:
        left = valid_until - now
        if valid_until >= MILLIS:  # max values, or milliseconds where seconds belong: either way it never ends
            risk("VERY_LONG_VALIDITY", "danger", "만료 시각이 사실상 없습니다(아주 먼 미래)")
        elif left <= 0:
            risk("EXPIRED", "info", "이미 만료된 요청입니다")
        elif left > MONTH:
            risk("VERY_LONG_VALIDITY", "danger", "유효 기간이 30일을 넘습니다. 서명이 오래 살아 있습니다")
        elif left > HOUR:
            risk("LONG_VALIDITY", "caution", "유효 기간이 1시간을 넘습니다")
    if valid_from is not None and valid_from > now:
        risk("NOT_YET_VALID", "info", "아직 쓸 수 없는 요청입니다(시작 시각이 나중)")
    if kind != "EIP-3009 TransferWithAuthorization" and kind != "EIP-3009 ReceiveWithAuthorization":
        if receiver is not None and receiver not in known:
            risk("UNKNOWN_SPENDER", "caution", "믿는 목록에 없는 주소가 토큰을 꺼내 갈 권한을 받습니다")
    elif expected_to is None and expected_amount is None:
        risk("NOT_COMPARED", "info", "보내려던 주소·금액(expected_to, expected_amount)을 주지 않아 대조하지 않았습니다")
    if expected_to is not None and receiver != expected_to:
        risk("RECEIVER_MISMATCH", "danger", "보내려던 주소와 다릅니다")
    if expected_amount is not None and units != expected_amount:
        risk("AMOUNT_MISMATCH", "danger", "보내려던 금액과 다릅니다")
    levels = {r["level"] for r in risks}
    verdict = "danger" if "danger" in levels else "caution" if "caution" in levels else "ok"
    amount = _human(units, decimals)
    until = _when(valid_until)
    summary = "{kind}: {amount} 토큰({token})을 {role} {receiver} 에게, {until} 까지".format(
        kind=kind, amount=amount or "?", token=token or "?", role=role, receiver=receiver or "?", until=until or "?")
    return {"kind": kind, "summary": summary, "payer": payer, "receiver": receiver, "receiver_role": role,
            "token": token, "amount": amount, "amount_units": None if units is None else str(units),
            "valid_from": _when(valid_from), "valid_until": until,
            "seconds_left": None if valid_until is None else valid_until - now, "chain_id": chain_id,
            "risks": risks, "verdict": verdict}


def _bad(detail):
    """An input this tool cannot judge is never "ok": the caller would read silence as safe."""
    return {"kind": "unknown", "summary": detail, "verdict": "danger",
            "risks": [{"code": "BAD_INPUT", "level": "danger", "detail": detail}]}


def run(input):
    now = int(time.time()) if input.get("now") is None else _int(input.get("now"))
    if now is None or not 0 < now < MILLIS:
        return _bad("now 는 유닉스 초입니다(밀리초가 아님)")
    decimals = _int(input.get("decimals"))
    decimals = 6 if decimals is None or not 0 <= decimals <= 36 else decimals
    spenders = input.get("known_spenders") or []
    if not isinstance(spenders, list):
        return _bad("known_spenders 는 주소 배열입니다")
    known = {a for a in (_addr(x) for x in spenders) if a}
    expected_to, expected_amount = _addr(input.get("expected_to")), _int(input.get("expected_amount"))
    if input.get("expected_to") is not None and expected_to is None:
        return _bad("expected_to 가 주소 형식이 아닙니다")
    if input.get("expected_amount") is not None and (expected_amount is None or expected_amount < 0):
        return _bad("expected_amount 는 토큰 최소 단위의 정수입니다(1 USDC = 1000000)")
    items = input.get("items")
    if items is not None and input.get("typed_data") is not None:
        return _bad("typed_data 와 items 중 하나만 보내세요")
    if items is not None:
        if not isinstance(items, list) or not 0 < len(items) <= MAX_ITEMS:
            return _bad(f"items 는 1~{MAX_ITEMS}건의 배열입니다")
        results = [explain(td, now, decimals, known, expected_to, expected_amount) for td in items]
        worst = "danger" if any(r["verdict"] == "danger" for r in results) else \
            "caution" if any(r["verdict"] == "caution" for r in results) else "ok"
        return {"count": len(results), "verdict": worst, "results": results,
                "counts": {v: sum(1 for r in results if r["verdict"] == v) for v in ("ok", "caution", "danger")}}
    return explain(input.get("typed_data"), now, decimals, known, expected_to, expected_amount)
