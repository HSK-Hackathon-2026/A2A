"""Signature explainer — spells out what an EIP-712 signature request allows.

Input
  typed_data       one signature request {domain, primaryType, message, ...}   or
  items            several signature requests (batch audit)
  now              (optional) reference time in Unix seconds. Defaults to the current time
  decimals         (optional) token decimals. Default 6 (USDC)
  known_spenders   (optional) spender addresses you trust
  expected_to, expected_amount  (optional) the recipient address and the amount you meant to send. The amount is
                   an integer in the token's smallest unit (1 USDC = "1000000"). A difference is flagged as danger
Output (per request)
  kind, summary, payer, receiver, token, amount, amount_units, valid_from, valid_until, seconds_left,
  chain_id, risks [{code, level, detail}], verdict (ok | caution | danger)

The verdict comes from the input alone (no network). An unknown signature type is "danger": there is no telling
what it allows.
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
        return "effectively never"
    return datetime.fromtimestamp(ts, tz=UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _human(units, decimals):
    if units is None:
        return None
    if units >= UNLIMITED:
        return "unlimited"
    return format(Decimal(units) / (Decimal(10) ** decimals), "f")


def _read(td):
    """→ kind, payer, receiver, token, units, valid_from, valid_until, receiver_role"""
    domain, msg, primary = td.get("domain") or {}, td.get("message") or {}, td.get("primaryType")
    contract = _addr(domain.get("verifyingContract"))
    if primary in ("TransferWithAuthorization", "ReceiveWithAuthorization"):
        return ("EIP-3009 " + primary, _addr(msg.get("from")), _addr(msg.get("to")), contract, _int(msg.get("value")),
                _int(msg.get("validAfter")), _int(msg.get("validBefore")), "recipient address")
    if primary == "Permit":
        return ("EIP-2612 Permit", _addr(msg.get("owner")), _addr(msg.get("spender")), contract, _int(msg.get("value")),
                None, _int(msg.get("deadline")), "spender address")
    if primary in ("PermitTransferFrom", "PermitWitnessTransferFrom"):
        permitted = msg.get("permitted") or {}
        return ("Permit2 " + primary, None, _addr(msg.get("spender")), _addr(permitted.get("token")),
                _int(permitted.get("amount")), None, _int(msg.get("deadline")), "spender address")
    if primary == "PermitSingle":
        details = msg.get("details") or {}
        return ("Permit2 PermitSingle", None, _addr(msg.get("spender")), _addr(details.get("token")),
                _int(details.get("amount")), None, _int(details.get("expiration")), "spender address")
    return None


def explain(td, now, decimals, known, expected_to, expected_amount):
    if not isinstance(td, dict):
        return {"kind": "unknown", "summary": "The signature request is not a JSON object", "verdict": "danger",
                "risks": [{"code": "NOT_TYPED_DATA", "level": "danger", "detail": "The request cannot be read"}]}
    domain = td.get("domain") or {}
    read = _read(td)
    chain_id = _int(domain.get("chainId"))
    if read is None:
        return {"kind": "unknown", "primary_type": td.get("primaryType"), "chain_id": chain_id, "verdict": "danger",
                "summary": "Unknown signature type. What it allows cannot be checked, so do not sign it",
                "risks": [{"code": "UNKNOWN_TYPE", "level": "danger",
                           "detail": "Supported types: EIP-3009, EIP-2612 Permit, Permit2"}]}
    kind, payer, receiver, token, units, valid_from, valid_until, role = read
    risks = []

    def risk(code, level, detail):
        risks.append({"code": code, "level": level, "detail": detail})

    if kind.startswith("Permit2") and _addr(domain.get("verifyingContract")) != PERMIT2:
        risk("FAKE_PERMIT2", "danger",
             "The type is Permit2, but the verifying contract is not the official Permit2 address")
    if receiver is None:
        risk("NO_RECEIVER", "danger", "The " + role + " is missing or is not an address")
    elif int(receiver, 16) == 0:
        risk("ZERO_RECEIVER", "danger", "The " + role + " is the zero address")
    if units is None or units < 0:
        risk("NO_AMOUNT", "danger", "The amount cannot be read")
        units = None
    elif units >= UNLIMITED:
        risk("UNLIMITED_AMOUNT", "danger", "The amount is effectively unlimited. All of this token can be withdrawn")
    if valid_until is None or valid_until < 0:
        risk("NO_DEADLINE", "danger", "There is no expiry time")
        valid_until = None
    else:
        left = valid_until - now
        if valid_until >= MILLIS:  # max values, or milliseconds where seconds belong: either way it never ends
            risk("VERY_LONG_VALIDITY", "danger", "There is effectively no expiry time (it is in the far future)")
        elif left <= 0:
            risk("EXPIRED", "info", "The request has already expired")
        elif left > MONTH:
            risk("VERY_LONG_VALIDITY", "danger",
                 "Valid for more than 30 days. The signature stays usable for a long time")
        elif left > HOUR:
            risk("LONG_VALIDITY", "caution", "Valid for more than 1 hour")
    if valid_from is not None and valid_from > now:
        risk("NOT_YET_VALID", "info", "The request cannot be used yet (it starts later)")
    if kind != "EIP-3009 TransferWithAuthorization" and kind != "EIP-3009 ReceiveWithAuthorization":
        if receiver is not None and receiver not in known:
            risk("UNKNOWN_SPENDER", "caution",
                 "An address that is not on the trusted list gets the right to withdraw tokens")
    elif expected_to is None and expected_amount is None:
        risk("NOT_COMPARED", "info",
             "Not compared: the address and amount you meant to send (expected_to, expected_amount) were not given")
    if expected_to is not None and receiver != expected_to:
        risk("RECEIVER_MISMATCH", "danger", "Differs from the address you meant to send to")
    if expected_amount is not None and units != expected_amount:
        risk("AMOUNT_MISMATCH", "danger", "Differs from the amount you meant to send")
    levels = {r["level"] for r in risks}
    verdict = "danger" if "danger" in levels else "caution" if "caution" in levels else "ok"
    amount = _human(units, decimals)
    until = _when(valid_until)
    summary = "{kind}: {amount} tokens ({token}) to {role} {receiver}, expires {until}".format(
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
        return _bad("now must be in Unix seconds (not milliseconds)")
    decimals = _int(input.get("decimals"))
    decimals = 6 if decimals is None or not 0 <= decimals <= 36 else decimals
    spenders = input.get("known_spenders") or []
    if not isinstance(spenders, list):
        return _bad("known_spenders must be an array of addresses")
    known = {a for a in (_addr(x) for x in spenders) if a}
    expected_to, expected_amount = _addr(input.get("expected_to")), _int(input.get("expected_amount"))
    if input.get("expected_to") is not None and expected_to is None:
        return _bad("expected_to is not an address")
    if input.get("expected_amount") is not None and (expected_amount is None or expected_amount < 0):
        return _bad("expected_amount must be an integer in the token's smallest unit (1 USDC = 1000000)")
    items = input.get("items")
    if items is not None and input.get("typed_data") is not None:
        return _bad("Send either typed_data or items, not both")
    if items is not None:
        if not isinstance(items, list) or not 0 < len(items) <= MAX_ITEMS:
            return _bad(f"items must be an array of 1 to {MAX_ITEMS} requests")
        results = [explain(td, now, decimals, known, expected_to, expected_amount) for td in items]
        worst = "danger" if any(r["verdict"] == "danger" for r in results) else \
            "caution" if any(r["verdict"] == "caution" for r in results) else "ok"
        return {"count": len(results), "verdict": worst, "results": results,
                "counts": {v: sum(1 for r in results if r["verdict"] == v) for v in ("ok", "caution", "danger")}}
    return explain(input.get("typed_data"), now, decimals, known, expected_to, expected_amount)
