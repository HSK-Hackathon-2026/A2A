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
    c.add("TOKEN_UNKNOWN", "Known token", tok is not None,
          f"{tok.coin} · {tok.network}" if tok
          else f"{expected.token} on chain {expected.chain_id} is not in the local token table")
    if tok is None:
        return None
    c.add("TOKEN_MAINNET", "Testnet only", tok.testnet or expected.allow_mainnet,
          "Testnet token" if tok.testnet else "Mainnet token. Real funds will move")
    cfg = _config_token(chain_config, expected.chain_id, expected.token)
    if cfg is None:
        c.add("CONFIG_MISMATCH", "Server configuration match", False, "get_chain_config does not list this token")
    else:
        same = (_int(cfg.get("decimals")) == tok.decimals and cfg.get("payment_protocol") == tok.protocol
                and bool(cfg.get("is_stablecoin")) == tok.stable)
        c.add("CONFIG_MISMATCH", "Server configuration match", same,
              "Server configuration matches the local reference" if same
              else f"Server configuration (decimals {cfg.get('decimals')}, {cfg.get('payment_protocol')}, "
                   f"stablecoin {cfg.get('is_stablecoin')}) differs from the local reference "
                   f"(decimals {tok.decimals}, {tok.protocol}, stablecoin {tok.stable})")
    return tok


ORDER_OPEN = "payment-required"  # the only order status a payment may be signed for
VALIDITY_SLACK_SEC = 60


def check_order(expected: Expected, order: dict[str, Any], chain_config: dict[str, Any]) -> list[Check]:
    """The order stored by HSP (get_order) against what was agreed."""
    c = _Checks()
    order = _dict(order)
    status = order.get("status")
    c.add("ORDER_STATUS", "Order status", status == ORDER_OPEN,
          "The order is awaiting payment" if status == ORDER_OPEN
          else f"Order status is '{status}'. An order that is already paid or closed is not signed for")
    name = order.get("merchant_name")
    c.add("ORDER_MERCHANT", "Order merchant", name == expected.merchant_name,
          f"Order merchant '{name}' / agreed merchant '{expected.merchant_name}'")
    price, want = _usd(order.get("payment_amount")), to_decimal(expected.amount_usd)
    c.add("ORDER_AMOUNT", "Order amount", price is not None and price == want,
          f"Order amount ${fmt_amount(price)} / agreed amount ${fmt_amount(want)}" if price is not None
          else "The order amount cannot be read (not USD, or an unexpected format)")
    methods = [_method(m) for m in order.get("method_data") or []]
    wrong_payee = [str(m.get("pay_to")) for m in methods if not _same(m.get("pay_to"), expected.pay_to)]
    c.add("ORDER_PAYEE", "Order recipient address", bool(methods) and not wrong_payee,
          f"Recipient address {expected.pay_to}" if methods and not wrong_payee
          else f"Order recipient address {', '.join(wrong_payee) or 'none'} differs from the agreed address "
               f"{expected.pay_to}")
    offered = any(_int(m.get("chain_id")) == expected.chain_id and _same(m.get("contract_address"), expected.token)
                  for m in methods)
    c.add("ORDER_TOKEN", "Order token", offered,
          "The order can be paid with the agreed token" if offered
          else f"The order does not offer the agreed payment method (chain {expected.chain_id}, token {expected.token})")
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
    problems += [f"types.{n} (not a standard type)" for n in got if n not in types]
    domain, msg = _dict(eip.get("domain")), _dict(eip.get("message"))
    if set(domain) != {f["name"] for f in types["EIP712Domain"]}:
        problems.append(f"domain fields {sorted(domain)}")
    if set(msg) != {f["name"] for f in types[primary]}:
        problems.append(f"message fields {sorted(msg)}")
    if protocol == "permit2" and set(_dict(msg.get("permitted"))) != {"token", "amount"}:
        problems.append("permitted fields")
    c.add("TYPED_DATA_TYPE", "Signature type and structure", not problems,
          f"Standard {primary} structure" if not problems
          else f"Differs from the standard structure: {', '.join(problems)}")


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

    c.add("QUOTE_PAYEE", "Quote recipient address", _same(prepared.get("pay_to"), expected.pay_to),
          f"Quote {prepared.get('pay_to')} / agreed {expected.pay_to}")
    c.add("QUOTE_PAYER", "Quote payer address", _same(prepared.get("payer"), expected.payer),
          f"Quote {prepared.get('payer')} / paying wallet {expected.payer}")
    expires = _when(prepared.get("quote_expires_at"))
    c.add("QUOTE_EXPIRED", "Quote validity", expires is not None and expires > now,
          f"Quote expiry {prepared.get('quote_expires_at')}")
    _check_shape(c, eip, tok.protocol)
    c.add("TYPED_DATA_CHAIN", "Signed chain", _int(domain.get("chainId")) == expected.chain_id,
          f"Signed chain {domain.get('chainId')} / agreed chain {expected.chain_id}")

    if tok.protocol == "eip3009":
        c.add("TYPED_DATA_TOKEN", "Signed token", _same(domain.get("verifyingContract"), expected.token),
              f"Signed {domain.get('verifyingContract')} / agreed {expected.token}")
        c.add("TYPED_DATA_DOMAIN", "Token signing domain",
              domain.get("name") == tok.eip712_name and domain.get("version") == tok.eip712_version,
              f"Signed '{domain.get('name')}' v{domain.get('version')} / reference '{tok.eip712_name}' v{tok.eip712_version}")
        c.add("TYPED_DATA_FROM", "Signed payer address", _same(msg.get("from"), expected.payer),
              f"Signed {msg.get('from')} / paying wallet {expected.payer}")
        c.add("TYPED_DATA_TO", "Signed recipient address", _same(msg.get("to"), expected.pay_to),
              f"Signed {msg.get('to')} / agreed {expected.pay_to}")
        value, deadline = _int(msg.get("value")), _int(msg.get("validBefore"))
    else:
        permitted = _dict(msg.get("permitted"))
        c.add("PERMIT2_CONTRACT", "Permit2 contract",
              _same(domain.get("verifyingContract"), PERMIT2_ADDRESS) and domain.get("name") == "Permit2",
              f"Signature target '{domain.get('name')}' {domain.get('verifyingContract')}")
        c.add("TYPED_DATA_TOKEN", "Signed token", _same(permitted.get("token"), expected.token),
              f"Signed {permitted.get('token')} / agreed {expected.token}")
        spender = msg.get("spender")
        c.add("PERMIT2_SPENDER", "Permit2 spender", isinstance(spender, str) and spender.lower() in HSP_PERMIT2_SPENDERS,
              f"Signed {spender}" + ("" if isinstance(spender, str) and spender.lower() in HSP_PERMIT2_SPENDERS
                                     else " — not a registered HSP spender"))
        c.add("PERMIT2_PAYEE_UNBOUND", "Recipient binding", False,
              "A Permit2 signature does not bind the recipient. The spender decides where the funds go, so a person "
              "must confirm", "approval")
        value, deadline = _int(permitted.get("amount")), _int(msg.get("deadline"))

    c.add("TYPED_DATA_VALUE", "Signed amount", value is not None and value == raw,
          f"Signed {msg.get('value', value)} / quote {raw}")
    if value is not None:
        if tok.stable:
            usd = Decimal(value) / (Decimal(10) ** tok.decimals)
            cap = to_decimal(expected.amount_usd) + to_decimal(expected.max_fee_usd)
            c.add("TYPED_DATA_AMOUNT_OVER", "Amount cap", usd <= cap,
                  f"Signed amount ${fmt_amount(usd)} / agreed amount + fee cap ${fmt_amount(cap)}")
        else:
            c.add("TYPED_DATA_AMOUNT_OVER", "Amount cap", False,
                  "Not a stablecoin, so the dollar amount cannot be verified", "approval")

    left = None if deadline is None else deadline - int(now.timestamp())
    if left is None or left <= 0:
        c.add("TYPED_DATA_VALIDITY", "Signature validity", False,
              "The validity period cannot be read" if left is None else "The data to sign has already expired")
    else:
        # a few seconds over is clock difference, not a longer signature; far over is not a quote we agreed to
        c.add("TYPED_DATA_VALIDITY", "Signature validity", left <= expected.max_validity_sec + VALIDITY_SLACK_SEC,
              f"{left}s of validity left (limit {expected.max_validity_sec}s)",
              "block" if left > 2 * expected.max_validity_sec else "approval")

    _check_x402(c, "PAYLOAD_MATCH", "Payload consistency", expected, tok, prepared.get("payment_payload"), msg, raw)
    return c


def _check_x402(c: _Checks, code: str, name: str, expected: Expected, tok: Token, payload: Any,
                msg: dict[str, Any], raw: int | None) -> None:
    """An x402 payload must describe the same transfer as the signed message."""
    accepted = _dict(_dict(payload).get("accepted"))
    auth = _dict(_dict(_dict(payload).get("payload")).get("authorization"))
    if not accepted or not auth:
        # eip3009 binds the recipient in the signature; permit2 does not, so an unreadable payload cannot pass
        c.add(code, name, False, "The payment to be submitted (x402) could not be read, so it was not verified",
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
          "The payload to submit matches the signed data" if not bad
          else f"The payload to submit differs from the signed data: {', '.join(bad)}")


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
        c.add("TOKEN_UNKNOWN", "Known token", False, "The token is not in the local token table")
        return c
    try:
        mandate = json.loads(_dict(final).get("payment_mandate_json") or "")
    except (ValueError, TypeError):
        mandate = None
    _check_x402(c, "FINAL_MATCH", "Final payload consistency", expected, tok, _find_payload(mandate),
                _dict(signed.get("message")), raw)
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
        ("changed tools", sorted(n for n, h in pins.items() if n in got and got[n] != h)),
        ("missing tools", sorted(n for n in pins if n not in got)),
        ("new tools", sorted(n for n in got if n not in pins))) if names]
    return [Check(code="TOOLS_PINNED", name="MCP tool definitions", ok=not notes, severity="approval",
                  detail="Same as the recorded definitions" if not notes
                  else "Differs from the recorded definitions — " + " · ".join(notes))]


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
    return "; ".join(f"[{c.code}] {c.name} — {c.detail}" for c in bad) if bad else "All checks passed"
