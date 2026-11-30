"""Pre-signature checks for the HSP MCP path.

prepare_payment returns the EIP-712 data the wallet is about to sign. These checks compare it, and the order
get_order returns, field by field against what the payer agreed to (``Expected``).

Nothing the server says is used as the reference. Decimals, protocol, EIP-712 domain and the Permit2 spender
come from local data (``networks.TOKENS`` and ``HSP_PERMIT2_SPENDERS``); get_chain_config is only checked for
agreement with it. The wallet then signs ``signable()``: an object rebuilt from the canonical type definitions
and the values that were checked, so a field the checks did not look at can never be part of the signature.

Pure functions, no I/O. Results reuse ``policy.Check`` so they sit next to the Spend Guard's own checks:
``block`` denies the signature, ``approval`` needs a human.
"""
from __future__ import annotations

import base64
import copy
import hashlib
import json
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import Any

from .canonical import fmt_amount, to_decimal
from .networks import PERMIT2_ADDRESS, Token, find_token_by_contract
from .policy import Check, Severity
from .util import parse_iso

# Spender HSP uses for Permit2 payments (QA). Read from get_chain_config on 2026-11-30 and pinned here: a spender
# announced later by the server is not trusted until a human adds it.
HSP_PERMIT2_SPENDERS = frozenset({"0x85afd346143690afbec392524a8bae1e9ea8f500"})


def _f(*pairs: str) -> list[dict[str, str]]:
    return [{"name": n, "type": t} for n, t in (p.split(":") for p in pairs)]


# Canonical type definitions. The order of fields is part of the EIP-712 type hash.
_TYPES: dict[str, tuple[str, dict[str, list[dict[str, str]]]]] = {
    "eip3009": ("TransferWithAuthorization", {
        "EIP712Domain": _f("name:string", "version:string", "chainId:uint256", "verifyingContract:address"),
        "TransferWithAuthorization": _f("from:address", "to:address", "value:uint256", "validAfter:uint256",
                                        "validBefore:uint256", "nonce:bytes32"),
    }),
    "permit2": ("PermitTransferFrom", {
        "EIP712Domain": _f("name:string", "chainId:uint256", "verifyingContract:address"),
        "PermitTransferFrom": _f("permitted:TokenPermissions", "spender:address", "nonce:uint256", "deadline:uint256"),
        "TokenPermissions": _f("token:address", "amount:uint256"),
    }),
}


@dataclass(frozen=True)
class Expected:
    """What the payer agreed to. Fill it from trusted local state, never from the server's reply."""
    merchant_name: str
    pay_to: str
    amount_usd: str
    payer: str
    chain_id: int
    token: str  # contract of the token the payer agreed to pay with
    max_fee_usd: str = "0.50"  # gas / base fee the quote may add on top of the price
    # Longest signature lifetime that passes without a human look. HSP QA signs for one hour
    # (accepted.maxTimeoutSeconds = 3600, seen 2026-11-30) although the quote itself lasts five minutes.
    max_validity_sec: int = 3600
    allow_mainnet: bool = False

    @property
    def local_token(self) -> Token | None:
        return find_token_by_contract(self.chain_id, self.token)

    @property
    def protocol(self) -> str | None:
        t = self.local_token
        return t.protocol if t else None


class _Checks(list[Check]):
    def add(self, code: str, name: str, ok: Any, detail: str, severity: Severity = "block") -> None:
        self.append(Check(code=code, name=name, ok=bool(ok), severity=severity, detail=detail))


def _same(a: Any, b: Any) -> bool:
    return isinstance(a, str) and isinstance(b, str) and a != "" and a.lower() == b.lower()


def _int(v: Any) -> int | None:
    """An unsigned integer given as an int, a decimal string or a 0x hex string (HSP sends chainId as hex).
    ``signable`` writes the same parsed value back as a decimal string, so what is checked is what is signed."""
    n: int | None = None
    if isinstance(v, bool):
        return None
    if isinstance(v, int):
        n = v
    elif isinstance(v, str) and v.isascii():
        if v.isdigit():
            n = int(v)
        elif v[:2] in ("0x", "0X") and len(v) > 2 and all(ch in "0123456789abcdefABCDEF" for ch in v[2:]):
            n = int(v, 16)
    return n if n is not None and 0 <= n < 2**256 else None


def _dict(v: Any) -> dict[str, Any]:
    return v if isinstance(v, dict) else {}


def _usd(v: Any) -> Decimal | None:
    if isinstance(v, dict):
        if v.get("currency") not in (None, "USD"):
            return None
        return _usd(v.get("value", v.get("amount")))
    try:
        return to_decimal(repr(v) if isinstance(v, float) else v)  # a JSON number is still a price
    except (ArithmeticError, ValueError, TypeError):
        return None


def _when(v: Any) -> datetime | None:
    try:
        return parse_iso(v) if isinstance(v, str) else None
    except ValueError:
        return None


def _method(m: Any) -> dict[str, Any]:
    """A method_data item, whether the fields sit under ``data`` (CartMandate shape) or at the top level."""
    m = _dict(m)
    return m["data"] if isinstance(m.get("data"), dict) else m


def _config_token(chain_config: dict[str, Any], chain_id: int, contract: str) -> dict[str, Any] | None:
    for t in _dict(chain_config).get("tokens") or []:
        if isinstance(t, dict) and _int(t.get("chain_id")) == chain_id and _same(t.get("address"), contract):
            return t
    return None


def _check_token(c: _Checks, expected: Expected, chain_config: dict[str, Any]) -> Token | None:
    tok = expected.local_token
    c.add("TOKEN_UNKNOWN", "토큰 기준", tok is not None,
          f"{tok.coin} · {tok.network}" if tok else f"체인 {expected.chain_id} 의 {expected.token} 은 로컬 토큰 표에 없습니다")
    if tok is None:
        return None
    c.add("TOKEN_MAINNET", "테스트넷", tok.testnet or expected.allow_mainnet,
          "테스트넷 토큰" if tok.testnet else "메인넷 토큰입니다. 실제 자금이 나갑니다")
    cfg = _config_token(chain_config, expected.chain_id, expected.token)
    if cfg is None:
        c.add("CONFIG_MISMATCH", "서버 설정 일치", False, "get_chain_config 에 이 토큰이 없습니다")
    else:
        same = (_int(cfg.get("decimals")) == tok.decimals and cfg.get("payment_protocol") == tok.protocol
                and bool(cfg.get("is_stablecoin")) == tok.stable)
        c.add("CONFIG_MISMATCH", "서버 설정 일치", same,
              "서버 설정이 로컬 기준과 같습니다" if same
              else f"서버 설정(decimals {cfg.get('decimals')}, {cfg.get('payment_protocol')}, 스테이블 {cfg.get('is_stablecoin')})이 "
                   f"로컬 기준(decimals {tok.decimals}, {tok.protocol}, 스테이블 {tok.stable})과 다릅니다")
    return tok


ORDER_OPEN = "payment-required"  # the only order status a payment may be signed for
VALIDITY_SLACK_SEC = 60


def check_order(expected: Expected, order: dict[str, Any], chain_config: dict[str, Any]) -> list[Check]:
    """The order stored by HSP (get_order) against what was agreed."""
    c = _Checks()
    order = _dict(order)
    status = order.get("status")
    c.add("ORDER_STATUS", "주문 상태", status == ORDER_OPEN,
          "결제를 기다리는 주문" if status == ORDER_OPEN
          else f"주문 상태가 '{status}' 입니다. 이미 결제됐거나 끝난 주문에는 서명하지 않습니다")
    name = order.get("merchant_name")
    c.add("ORDER_MERCHANT", "주문 가맹점", name == expected.merchant_name,
          f"주문의 가맹점 '{name}' / 합의한 가맹점 '{expected.merchant_name}'")
    price, want = _usd(order.get("payment_amount")), to_decimal(expected.amount_usd)
    c.add("ORDER_AMOUNT", "주문 금액", price is not None and price == want,
          f"주문 금액 ${fmt_amount(price)} / 합의한 금액 ${fmt_amount(want)}" if price is not None
          else "주문 금액을 읽을 수 없습니다 (USD 가 아니거나 형식이 다름)")
    methods = [_method(m) for m in order.get("method_data") or []]
    wrong_payee = [str(m.get("pay_to")) for m in methods if not _same(m.get("pay_to"), expected.pay_to)]
    c.add("ORDER_PAYEE", "주문의 받는 주소", bool(methods) and not wrong_payee,
          f"받는 주소 {expected.pay_to}" if methods and not wrong_payee
          else f"주문의 받는 주소 {', '.join(wrong_payee) or '없음'} 가 합의한 주소 {expected.pay_to} 와 다릅니다")
    offered = any(_int(m.get("chain_id")) == expected.chain_id and _same(m.get("contract_address"), expected.token)
                  for m in methods)
    c.add("ORDER_TOKEN", "주문의 토큰", offered,
          "합의한 토큰으로 결제할 수 있는 주문" if offered
          else f"주문에 합의한 결제 수단(체인 {expected.chain_id}, 토큰 {expected.token})이 없습니다")
    _check_token(c, expected, chain_config)
    return c


def _check_shape(c: _Checks, eip: dict[str, Any], protocol: str) -> None:
    """primaryType, the type definitions and the key sets must be exactly the canonical ones."""
    primary, types = _TYPES[protocol]
    got = _dict(eip.get("types"))
    problems = []
    if eip.get("primaryType") != primary:
        problems.append(f"primaryType {eip.get('primaryType')}")
    for name, fields in types.items():
        if name == "EIP712Domain" and name not in got:
            continue  # some servers leave the domain type out; the canonical one is used for signing
        if got.get(name) != fields:
            problems.append(f"types.{name}")
    problems += [f"types.{n} (정의에 없는 타입)" for n in got if n not in types]
    domain, msg = _dict(eip.get("domain")), _dict(eip.get("message"))
    if set(domain) != {f["name"] for f in types["EIP712Domain"]}:
        problems.append(f"domain 필드 {sorted(domain)}")
    if set(msg) != {f["name"] for f in types[primary]}:
        problems.append(f"message 필드 {sorted(msg)}")
    if protocol == "permit2" and set(_dict(msg.get("permitted"))) != {"token", "amount"}:
        problems.append("permitted 필드")
    c.add("TYPED_DATA_TYPE", "서명 종류와 구성", not problems,
          f"{primary} 표준 구성" if not problems else f"표준 구성과 다릅니다: {', '.join(problems)}")


def check_quote(expected: Expected, order: dict[str, Any], prepared: dict[str, Any],
                chain_config: dict[str, Any], now: datetime) -> list[Check]:
    """The data about to be signed (prepare_payment) against the agreement and local token data."""
    c = _Checks()
    prepared = _dict(prepared)
    tok = _check_token(c, expected, chain_config)
    if tok is None:
        return c
    eip = _dict(prepared.get("eip712"))
    domain, msg = _dict(eip.get("domain")), _dict(eip.get("message"))
    raw = _int(prepared.get("token_total_raw"))

    c.add("QUOTE_PAYEE", "견적의 받는 주소", _same(prepared.get("pay_to"), expected.pay_to),
          f"견적 {prepared.get('pay_to')} / 합의 {expected.pay_to}")
    c.add("QUOTE_PAYER", "견적의 내는 주소", _same(prepared.get("payer"), expected.payer),
          f"견적 {prepared.get('payer')} / 내 지갑 {expected.payer}")
    expires = _when(prepared.get("quote_expires_at"))
    c.add("QUOTE_EXPIRED", "견적 유효", expires is not None and expires > now,
          f"견적 만료 {prepared.get('quote_expires_at')}")
    _check_shape(c, eip, tok.protocol)
    c.add("TYPED_DATA_CHAIN", "서명 체인", _int(domain.get("chainId")) == expected.chain_id,
          f"서명 체인 {domain.get('chainId')} / 합의 체인 {expected.chain_id}")

    if tok.protocol == "eip3009":
        c.add("TYPED_DATA_TOKEN", "서명 토큰", _same(domain.get("verifyingContract"), expected.token),
              f"서명 {domain.get('verifyingContract')} / 합의 {expected.token}")
        c.add("TYPED_DATA_DOMAIN", "토큰 서명 도메인",
              domain.get("name") == tok.eip712_name and domain.get("version") == tok.eip712_version,
              f"서명 '{domain.get('name')}' v{domain.get('version')} / 기준 '{tok.eip712_name}' v{tok.eip712_version}")
        c.add("TYPED_DATA_FROM", "서명의 내는 주소", _same(msg.get("from"), expected.payer),
              f"서명 {msg.get('from')} / 내 지갑 {expected.payer}")
        c.add("TYPED_DATA_TO", "서명의 받는 주소", _same(msg.get("to"), expected.pay_to),
              f"서명 {msg.get('to')} / 합의 {expected.pay_to}")
        value, deadline = _int(msg.get("value")), _int(msg.get("validBefore"))
    else:
        permitted = _dict(msg.get("permitted"))
        c.add("PERMIT2_CONTRACT", "Permit2 컨트랙트",
              _same(domain.get("verifyingContract"), PERMIT2_ADDRESS) and domain.get("name") == "Permit2",
              f"서명 대상 '{domain.get('name')}' {domain.get('verifyingContract')}")
        c.add("TYPED_DATA_TOKEN", "서명 토큰", _same(permitted.get("token"), expected.token),
              f"서명 {permitted.get('token')} / 합의 {expected.token}")
        spender = msg.get("spender")
        c.add("PERMIT2_SPENDER", "Permit2 spender", isinstance(spender, str) and spender.lower() in HSP_PERMIT2_SPENDERS,
              f"서명 {spender}" + ("" if isinstance(spender, str) and spender.lower() in HSP_PERMIT2_SPENDERS
                                  else " — 등록된 HSP spender 가 아닙니다"))
        c.add("PERMIT2_PAYEE_UNBOUND", "받는 주소 묶임", False,
              "Permit2 서명은 받는 주소를 묶지 않습니다. spender 가 보낼 곳을 정하므로 사람이 확인해야 합니다", "approval")
        value, deadline = _int(permitted.get("amount")), _int(msg.get("deadline"))

    c.add("TYPED_DATA_VALUE", "서명 금액", value is not None and value == raw, f"서명 {msg.get('value', value)} / 견적 {raw}")
    if value is not None:
        if tok.stable:
            usd = Decimal(value) / (Decimal(10) ** tok.decimals)
            cap = to_decimal(expected.amount_usd) + to_decimal(expected.max_fee_usd)
            c.add("TYPED_DATA_AMOUNT_OVER", "금액 상한", usd <= cap,
                  f"서명 금액 ${fmt_amount(usd)} / 합의 금액 + 수수료 상한 ${fmt_amount(cap)}")
        else:
            c.add("TYPED_DATA_AMOUNT_OVER", "금액 상한", False,
                  "스테이블코인이 아니라 달러 금액을 확인할 수 없습니다", "approval")

    left = None if deadline is None else deadline - int(now.timestamp())
    if left is None or left <= 0:
        c.add("TYPED_DATA_VALIDITY", "서명 유효 기간", False,
              "유효 기간을 읽을 수 없습니다" if left is None else "이미 만료된 서명 내용입니다")
    else:
        # a few seconds over is clock difference, not a longer signature; far over is not a quote we agreed to
        c.add("TYPED_DATA_VALIDITY", "서명 유효 기간", left <= expected.max_validity_sec + VALIDITY_SLACK_SEC,
              f"남은 유효 기간 {left}초 (기준 {expected.max_validity_sec}초)",
              "block" if left > 2 * expected.max_validity_sec else "approval")

    _check_x402(c, "PAYLOAD_MATCH", "제출 내용 일치", expected, tok, prepared.get("payment_payload"), msg, raw)
    return c


def _check_x402(c: _Checks, code: str, name: str, expected: Expected, tok: Token, payload: Any,
                msg: dict[str, Any], raw: int | None) -> None:
    """An x402 payload must describe the same transfer as the signed message."""
    accepted = _dict(_dict(payload).get("accepted"))
    auth = _dict(_dict(_dict(payload).get("payload")).get("authorization"))
    if not accepted or not auth:
        # eip3009 binds the recipient in the signature; permit2 does not, so an unreadable payload cannot pass
        c.add(code, name, False, "제출될 결제 내용(x402)을 읽지 못해 확인하지 못했습니다",
              "approval" if tok.protocol == "eip3009" else "block")
        return
    bad = []
    if not _same(accepted.get("payTo"), expected.pay_to):
        bad.append("payTo")
    if not _same(accepted.get("asset"), expected.token):
        bad.append("asset")
    if accepted.get("network") != f"eip155:{expected.chain_id}":
        bad.append("network")
    if _dict(accepted.get("extra")).get("protocol") not in (None, tok.protocol):
        bad.append("extra.protocol")
    if "amount" in accepted and _int(accepted.get("amount")) not in (0, raw):  # a quote may carry 0
        bad.append("amount")
    def equal(kind: str, a: Any, b: Any) -> bool:  # numbers by value, everything else as case-insensitive text
        if kind.startswith("uint"):
            return _int(a) is not None and _int(a) == _int(b)
        return _same(a, b)

    if tok.protocol == "eip3009":
        bad += [f"authorization.{f['name']}" for f in _TYPES["eip3009"][1]["TransferWithAuthorization"]
                if not equal(f["type"], auth.get(f["name"]), msg.get(f["name"]))]
    else:
        permitted, signed = _dict(auth.get("permitted")), _dict(msg.get("permitted"))
        if not _same(auth.get("owner"), expected.payer):
            bad.append("authorization.owner")
        if not _same(auth.get("spender"), msg.get("spender")):
            bad.append("authorization.spender")
        if not _same(permitted.get("token"), signed.get("token")) or not equal("uint256", permitted.get("amount"), signed.get("amount")):
            bad.append("authorization.permitted")
    c.add(code, name, not bad,
          "서명 내용과 제출 내용이 같습니다" if not bad else f"제출될 내용이 서명 내용과 다릅니다: {', '.join(bad)}")


def _count_key(node: Any, key: str, depth: int = 0) -> int:
    if depth > 12:
        return 99  # too deep to be sure: treat as ambiguous
    if isinstance(node, dict):
        return sum((1 if k == key else 0) + _count_key(v, key, depth + 1) for k, v in node.items())
    if isinstance(node, list):
        return sum(_count_key(v, key, depth + 1) for v in node)
    return 0


def _find_payload(mandate: Any) -> Any:
    """The x402 payload of a PaymentMandate, read from the one place HSP puts it:
    payment_mandate.payment_mandate_contents.payment_response.details.payment_payload (standard-base64 JSON).
    A mandate that carries a second ``payment_payload`` anywhere is not read at all: one could be a decoy."""
    if _count_key(mandate, "payment_payload") != 1:
        return None
    node = mandate
    for key in ("payment_mandate", "payment_mandate_contents", "payment_response", "details", "payment_payload"):
        node = node.get(key) if isinstance(node, dict) else None
    if isinstance(node, str):
        try:
            node = json.loads(base64.b64decode(node, validate=True))
        except ValueError:
            return None
    return node if isinstance(node, dict) else None


def check_final(expected: Expected, signed: dict[str, Any], final: dict[str, Any], raw: int | None) -> list[Check]:
    """finalize_payment's PaymentMandate (what will actually be submitted) against the signed message."""
    c = _Checks()
    tok = expected.local_token
    if tok is None:
        c.add("TOKEN_UNKNOWN", "토큰 기준", False, "로컬 토큰 표에 없는 토큰입니다")
        return c
    try:
        mandate = json.loads(_dict(final).get("payment_mandate_json") or "")
    except (ValueError, TypeError):
        mandate = None
    _check_x402(c, "FINAL_MATCH", "최종 제출 내용 일치", expected, tok, _find_payload(mandate), _dict(signed.get("message")), raw)
    return c


def signable(eip712: dict[str, Any], protocol: str) -> dict[str, Any]:
    """The object the wallet signs: canonical types plus only the checked domain and message fields.

    Call it after check_quote passes. If the server's object was canonical the signature is identical to one
    over the server's object; if it was not, the server rejects the signature and no money moves.
    """
    primary, types = _TYPES[protocol]

    def pick(kind: str, value: Any) -> dict[str, Any]:
        out: dict[str, Any] = {}
        for f in types[kind]:
            v = _dict(value)[f["name"]]
            if f["type"] in types:
                out[f["name"]] = pick(f["type"], v)
            elif f["type"].startswith("uint"):
                n = _int(v)
                if n is None:
                    raise ValueError(f"{kind}.{f['name']} is not an unsigned integer")
                out[f["name"]] = str(n)  # one number format for the checks and the signer
            else:
                out[f["name"]] = v
        return out

    return {"types": copy.deepcopy(types), "primaryType": primary,
            "domain": pick("EIP712Domain", eip712.get("domain")), "message": pick(primary, eip712.get("message"))}


def signed_deadline(to_sign: dict[str, Any]) -> int | None:
    """Unix time after which the signature can no longer be used on-chain."""
    msg = _dict(to_sign.get("message"))
    return _int(msg.get("validBefore", msg.get("deadline")))


# The eight tools of the HSP QA server (https://mcp-qa.hashkeymerchant.com/) as they were on 2026-11-30, when this
# client and its checks were written against them. See tool_fingerprint for what is hashed.
HSP_QA_TOOL_PINS = {
    "create_order": "4e25225f4af7cc1805224273b7ab34936ec1d542c58bb514b122df5f00229386",
    "estimate_fee": "9c821346c8cb56ca00d870bed2834174c4c18dc4ebbb97446df4a7ca0291bda4",
    "finalize_payment": "6bb142bb2632453767ac0a5f9e73c903240ae73e4187c700cd5a67a31b1bdd14",
    "get_chain_config": "c27d0ce6e8d8f3aadbcc1a31e1db429bc52298d071c3a7d9e9d7234124514ab1",
    "get_order": "dbafa39eb44ca0d2cbcdb02569cdbb41935fb77a511dab4757c92616ff1fcc69",
    "prepare_payment": "e6aa0da3460bdc190ad8ad03848447f0a9ec07003a6b8be09c147530072fbc70",
    "query_payment": "5ce5859c374c5cc25621ff386d521fc9eca66451151be1d06ff9e73334ed7938",
    "submit_payment": "5584b1ff4fdffeafe92ee171c48d80cecd7dfb6d84b0be4cac8b40df35f41d7b",
}


def tool_fingerprint(tool: dict[str, Any]) -> str:
    """sha256 over a tool's name, description and schemas: what a caller, human or model, goes by."""
    core = {k: _dict(tool).get(k) for k in ("name", "description", "inputSchema", "outputSchema")}
    return hashlib.sha256(json.dumps(core, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()).hexdigest()


def check_tools(tools: list[dict[str, Any]], pins: dict[str, str]) -> list[Check]:
    """The server's tool definitions against the recorded ones. A tool whose description or schema changed after
    it was reviewed may mean something else now (a "rug pull"), so a person looks before anything is paid."""
    got = {str(_dict(t).get("name")): tool_fingerprint(t) for t in tools}
    notes = [f"{label}: {', '.join(names)}" for label, names in (
        ("바뀐 도구", sorted(n for n, h in pins.items() if n in got and got[n] != h)),
        ("없어진 도구", sorted(n for n in pins if n not in got)),
        ("새 도구", sorted(n for n in got if n not in pins))) if names]
    return [Check(code="TOOLS_PINNED", name="MCP 도구 정의", ok=not notes, severity="approval",
                  detail="기록해 둔 정의와 같습니다" if not notes else "기록해 둔 정의와 다릅니다 — " + " · ".join(notes))]


def violations(checks: list[Check]) -> list[Check]:
    return [c for c in checks if not c.ok and c.severity != "info"]


def verdict(checks: list[Check]) -> str:
    """allow | approval_required | deny — the same three results as ``policy.evaluate``."""
    bad = violations(checks)
    if any(c.severity == "block" for c in bad):
        return "deny"
    return "approval_required" if bad else "allow"


def summary(checks: list[Check]) -> str:
    bad = violations(checks)
    return "; ".join(f"[{c.code}] {c.name} — {c.detail}" for c in bad) if bad else "모든 대조 통과"
