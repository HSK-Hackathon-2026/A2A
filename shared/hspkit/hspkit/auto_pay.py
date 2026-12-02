"""Paying with no person at the keyboard.

Two things stand where the person stood. A policy the wallet's owner wrote says what the wallet may sign by
itself: which team and which addresses it may pay, how much at once and per day. And the payment chain is asked
what a careful person would look up before sending money to an address: is this the token contract we think it
is, is either side frozen by the token's issuer, is the money there.

The policy is read from the owner's file. The agent that asks for a payment cannot raise its own limits: nothing
in a request, an order or a server's answer is read as policy. Whatever the policy does not allow is refused, not
asked about: an automatic payer that falls back to "ask someone" has nobody to ask.
"""
from __future__ import annotations

import json
import os
from collections.abc import Iterable
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

import httpx
from eth_abi import decode, encode
from eth_utils import keccak

from .attester import RESOLVER_VERSION as REVIEW_RESOLVER_VERSION

TIERS = ("RESTRICTED", "NEW", "BRONZE", "SILVER", "GOLD")
ZERO = "0x" + "00" * 20
_DOMAIN_TYPE = keccak(text="EIP712Domain(string name,string version,uint256 chainId,address verifyingContract)")


class PolicyError(ValueError):
    pass


@dataclass(frozen=True)
class AutoPolicy:
    max_usd: Decimal                       # the most one payment may move
    daily_usd: Decimal                     # the most this wallet may sign for in 24 hours
    payees: frozenset[str]                 # addresses it may pay (lower case)
    merchants: frozenset[str]              # team names a payment may be attributed to
    rpcs: dict[int, str] = field(default_factory=dict)   # payment chain id → node to ask before signing
    chain_checks: bool = True              # refuse when the chain cannot be asked
    min_tier: str = "NEW"                  # sellers below this tier are not bought from
    min_score: Decimal | None = None       # …nor sellers whose average is below this, once they have min_reviews
    min_reviews: int = 3
    new_seller_max_usd: Decimal | None = None   # a smaller ceiling for sellers nobody has reviewed yet
    payer: str = ""                        # the one wallet this policy is for (lower case)
    servers: frozenset[str] = frozenset()  # HSP servers accepted besides the one whose tool definitions are pinned
    review_rpc: str | None = None          # node of the chain the reviews are recorded on
    review_resolver: str | None = None     # the review contract there
    min_onchain_reviews: int = 0           # below this many reviews on that chain a seller counts as new


def _money(value: Any, name: str) -> Decimal:
    try:
        d = Decimal(str(value))
    except (InvalidOperation, ValueError) as e:
        raise PolicyError(f"{name}: 금액이 아닙니다") from e
    if not d.is_finite() or d <= 0:
        raise PolicyError(f"{name}: 0 보다 큰 금액이어야 합니다")
    return d


def load_policy(path: str | Path) -> AutoPolicy:
    """Strict on purpose: an unknown or missing key is an error, so a typo cannot quietly mean "no limit"."""
    try:
        raw = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        raise PolicyError(f"정책 파일을 읽지 못했습니다: {path} ({e})") from e
    known = {"max_usd", "daily_usd", "payees", "merchants", "rpcs", "chain_checks", "min_tier", "min_score",
             "min_reviews", "new_seller_max_usd", "payer", "servers", "review_rpc", "review_resolver",
             "min_onchain_reviews"}
    try:  # whoever can write this file sets the limits: it must be the owner's alone
        if os.name == "posix" and os.stat(path).st_mode & 0o022:
            raise PolicyError(f"정책 파일을 다른 사용자가 쓸 수 있습니다(chmod go-w 필요): {path}")
    except OSError as e:
        raise PolicyError(f"정책 파일을 읽지 못했습니다: {path} ({e})") from e
    if not isinstance(raw, dict) or set(raw) - known:
        raise PolicyError(f"정책 파일에 모르는 항목이 있습니다: {sorted(set(raw) - known) if isinstance(raw, dict) else raw!r}")
    for need in ("max_usd", "daily_usd", "payees", "merchants", "payer"):
        if need not in raw:
            raise PolicyError(f"정책 파일에 {need} 가 없습니다")
    payees, merchants = raw["payees"], raw["merchants"]
    if (not isinstance(payees, list) or not payees or not all(isinstance(p, str) and _is_address(p) for p in payees)
            or not isinstance(merchants, list) or not merchants or not all(isinstance(m, str) and m for m in merchants)):
        raise PolicyError("payees 는 주소 목록, merchants 는 팀 이름 목록이어야 합니다(비어 있으면 안 됩니다)")
    for p in payees:
        why = screen_address(p, ())
        if why:
            raise PolicyError(f"payees 의 {p}: {why}")
    tier = raw.get("min_tier", "NEW")
    if tier not in TIERS:
        raise PolicyError(f"min_tier 는 {', '.join(TIERS)} 중 하나입니다")
    rpcs = raw.get("rpcs", {})
    if not isinstance(rpcs, dict) or not all(str(k).isdigit() and _node_url(v) for k, v in rpcs.items()):
        raise PolicyError('rpcs 는 {"체인 번호": "https://…"} 모양이어야 합니다(https 만, 이 기기의 노드는 http 도)')
    if not _is_address(raw["payer"]):
        raise PolicyError("payer 는 이 정책이 적용되는 지갑 주소입니다")
    servers, review_rpc, resolver = raw.get("servers", []), raw.get("review_rpc"), raw.get("review_resolver")
    if not isinstance(servers, list) or not all(isinstance(u, str) and u.startswith("https://") for u in servers):
        raise PolicyError("servers 는 https 주소 목록입니다")
    if (review_rpc is None) != (resolver is None) or (review_rpc is not None and not (_node_url(review_rpc) and _is_address(resolver))):
        raise PolicyError("review_rpc 와 review_resolver 는 함께, 노드 주소와 컨트랙트 주소로 적습니다")
    if not isinstance(raw.get("min_onchain_reviews", 0), int) or raw.get("min_onchain_reviews", 0) < 0:
        raise PolicyError("min_onchain_reviews 는 0 이상의 정수입니다")
    checks = raw.get("chain_checks", True)
    if not isinstance(checks, bool) or not isinstance(raw.get("min_reviews", 3), int):
        raise PolicyError("chain_checks 는 true/false, min_reviews 는 정수입니다")
    max_usd, daily = _money(raw["max_usd"], "max_usd"), _money(raw["daily_usd"], "daily_usd")
    if daily < max_usd:
        raise PolicyError("daily_usd 가 max_usd 보다 작습니다")
    return AutoPolicy(
        max_usd=max_usd, daily_usd=daily, payees=frozenset(p.lower() for p in payees), merchants=frozenset(merchants),
        rpcs={int(k): v for k, v in rpcs.items()}, chain_checks=checks, min_tier=tier,
        min_score=None if raw.get("min_score") is None else _money(raw["min_score"], "min_score"),
        min_reviews=raw.get("min_reviews", 3),
        new_seller_max_usd=None if raw.get("new_seller_max_usd") is None else _money(raw["new_seller_max_usd"], "new_seller_max_usd"),
        payer=raw["payer"].lower(), servers=frozenset(u.rstrip("/") for u in servers), review_rpc=review_rpc,
        review_resolver=resolver, min_onchain_reviews=raw.get("min_onchain_reviews", 0))


def _node_url(value: Any) -> bool:
    """A node is believed about money, so its answers must not be changeable on the way: https, or this machine."""
    return isinstance(value, str) and (value.startswith("https://") or value.startswith(("http://127.0.0.1", "http://localhost")))


def _is_address(value: Any) -> bool:
    return isinstance(value, str) and len(value) == 42 and value.startswith("0x") and all(
        c in "0123456789abcdefABCDEF" for c in value[2:])


def screen_address(address: Any, known: Iterable[str]) -> str | None:
    """Why this address must not be paid, or None. ``known``: addresses the owner trusts. An address that shows
    the same first and last characters as a trusted one but is another address is the mark of address poisoning:
    people (and agents) compare the ends, and the attacker makes the ends match."""
    if not _is_address(address):
        return "주소가 아닙니다"
    a = address.lower()
    n = int(a, 16)
    if n == 0:
        return "0 주소입니다(보낸 돈은 사라집니다)"
    if n == 0xDEAD or a == "0x" + "dead" * 10:  # before the range check below: 0x…dEaD is a small number too
        return "소각 주소입니다"
    if n < 0x10000:
        return "시스템 예약 주소(precompile)입니다"
    for k in known:
        kl = k.lower()
        if kl != a and kl[:6] == a[:6] and kl[-4:] == a[-4:]:
            return f"허용된 주소 {k[:6]}…{k[-4:]} 와 앞뒤만 같은 다른 주소입니다(주소 포이즈닝 의심)"
    return None


def seller_ok(policy: AutoPolicy, credit: dict[str, Any] | None, price_usd: Any) -> str | None:
    """Why this seller is not bought from at this price, or None. ``credit`` is the market's view of the seller
    (tier, counted reviews, average); a seller the market itself runs has no tier and is taken as trusted."""
    price = _money(price_usd, "가격")
    if price > policy.max_usd:
        return f"가격 {price} 달러가 한 번에 낼 수 있는 {policy.max_usd} 달러를 넘습니다"
    if not credit or credit.get("exempt"):
        return None
    tier = credit.get("tier")
    if tier not in TIERS:
        return f"판매자 등급을 알 수 없습니다({tier!r})"
    if tier == "RESTRICTED" or TIERS.index(tier) < TIERS.index(policy.min_tier):
        return f"판매자 등급이 {tier} 입니다(정책: {policy.min_tier} 이상)"
    try:
        counted, average = int(credit.get("counted") or 0), Decimal(str(credit.get("average") or 0))
    except (InvalidOperation, ValueError):
        return "판매자의 리뷰 수치를 읽을 수 없습니다"
    if policy.min_score is not None and counted >= policy.min_reviews and average < policy.min_score:
        return f"판매자 평균 {average} 점이 정책의 {policy.min_score} 점보다 낮습니다(리뷰 {counted}건)"
    if counted == 0 and policy.new_seller_max_usd is not None and price > policy.new_seller_max_usd:
        return f"리뷰가 없는 판매자에게는 {policy.new_seller_max_usd} 달러까지만 냅니다(가격 {price})"
    return None


def decide(policy: AutoPolicy, step: str, facts: dict[str, Any], spent_24h: Decimal) -> str | None:
    """Why the wallet does not sign (``step`` "sign") or submit ("submit") this by itself, or None.
    ``facts`` is what a person would be shown; every value in it comes from the object that will be signed.
    ``spent_24h``: what this wallet already signed for in the last 24 hours."""
    if facts.get("warnings"):
        return "대조에 경고가 있습니다: " + "; ".join(map(str, facts["warnings"]))
    if str(facts.get("payer") or "").lower() != policy.payer:
        return f"이 정책은 지갑 {policy.payer} 의 것입니다(내는 주소 {facts.get('payer')})"
    if facts.get("merchant_name") not in policy.merchants:
        return f"정책에 없는 팀 이름입니다: {facts.get('merchant_name')!r}"
    pay_to = str(facts.get("pay_to") or "")
    why = screen_address(pay_to, policy.payees)
    if why:
        return f"받는 주소 {pay_to}: {why}"
    if pay_to.lower() not in policy.payees:
        return f"정책에 없는 받는 주소입니다: {pay_to}"
    signed_to = facts.get("signed_to")
    if facts.get("protocol") == "eip3009" and str(signed_to or "").lower() != pay_to.lower():
        return f"서명에 들어가는 주소({signed_to})가 받는 주소와 다릅니다"
    try:
        moved = Decimal(str(facts["token_amount"]).split()[0])
        asked = Decimal(str(facts["amount_usd"]))
    except (KeyError, InvalidOperation, IndexError):
        return "금액을 읽을 수 없습니다"
    if not moved.is_finite() or moved <= 0 or max(moved, asked) > policy.max_usd:
        return f"금액 {max(moved, asked)} 이 한 번에 낼 수 있는 {policy.max_usd} 달러를 넘습니다"
    if spent_24h + moved > policy.daily_usd:
        return f"24시간 한도 {policy.daily_usd} 달러를 넘습니다(이미 {spent_24h}, 이번 {moved})"
    if step == "submit" and facts.get("final_verified") is not True:
        return "제출할 내용이 서명한 내용과 같다는 확인이 없습니다"
    if step not in ("sign", "submit"):
        return f"모르는 단계입니다: {step!r}"
    return None


def domain_separator(domain: dict[str, Any]) -> str | None:
    """EIP-712 domain separator of a name/version/chainId/verifyingContract domain; None for any other shape."""
    if set(domain) != {"name", "version", "chainId", "verifyingContract"} or not _is_address(domain.get("verifyingContract")):
        return None
    try:
        return "0x" + keccak(encode(["bytes32", "bytes32", "bytes32", "uint256", "address"], [
            _DOMAIN_TYPE, keccak(text=str(domain["name"])), keccak(text=str(domain["version"])),
            int(domain["chainId"]), domain["verifyingContract"]])).hex()
    except (ValueError, TypeError):
        return None


class ChainView:
    """Read-only questions to one chain's node. Any failure to get an answer is ``None``: "not known"."""

    def __init__(self, rpc_url: str, *, transport: httpx.AsyncBaseTransport | None = None, timeout: float = 15.0):
        self.rpc_url, self._transport, self._timeout, self._id = rpc_url, transport, timeout, 0

    async def _call(self, to: str, signature: str, types: list[str], args: list[Any], block: str = "latest") -> bytes | None:
        self._id += 1
        data = "0x" + (keccak(text=signature)[:4] + encode(types, args)).hex()
        body = {"jsonrpc": "2.0", "id": self._id, "method": "eth_call", "params": [{"to": to, "data": data}, block]}
        try:
            async with httpx.AsyncClient(transport=self._transport, timeout=self._timeout) as http:
                r = (await http.post(self.rpc_url, json=body)).json()
            out = r.get("result") if isinstance(r, dict) and not r.get("error") else None
            return bytes.fromhex(out[2:]) if isinstance(out, str) and out.startswith("0x") and len(out) > 2 else None
        except (httpx.HTTPError, ValueError, TypeError):
            return None

    async def chain_id(self) -> int | None:
        self._id += 1
        try:
            async with httpx.AsyncClient(transport=self._transport, timeout=self._timeout) as http:
                r = (await http.post(self.rpc_url, json={"jsonrpc": "2.0", "id": self._id, "method": "eth_chainId",
                                                         "params": []})).json()
            return int(r["result"], 16)
        except (httpx.HTTPError, ValueError, TypeError, KeyError):
            return None

    async def token_domain(self, token: str) -> str | None:
        out = await self._call(token, "DOMAIN_SEPARATOR()", [], [])
        return "0x" + out[:32].hex() if out and len(out) >= 32 else None

    async def _flag(self, token: str, signature: str, types: list[str], args: list[Any], block: str = "latest") -> bool | None:
        out = await self._call(token, signature, types, args, block)
        return None if not out or len(out) < 32 else int.from_bytes(out[:32], "big") != 0

    async def blacklisted(self, token: str, address: str) -> bool | None:
        """Circle's USDC keeps a list of frozen addresses: a transfer to or from one of them reverts."""
        return await self._flag(token, "isBlacklisted(address)", ["address"], [address])

    async def authorization_used(self, token: str, authorizer: str, nonce: str, block: str = "latest") -> bool | None:
        """EIP-3009: has a signed authorization with this nonce been used (or cancelled)? Once it has, that
        signature can never move money again. ``block``: "finalized" when the answer is used to drop a safeguard."""
        try:
            raw = bytes.fromhex(nonce.removeprefix("0x"))
        except (ValueError, AttributeError):
            return None
        if len(raw) != 32:
            return None
        return await self._flag(token, "authorizationState(address,bytes32)", ["address", "bytes32"], [authorizer, raw], block)

    async def review_record(self, resolver: str, seller: str) -> tuple[int, Decimal] | None:
        """What the review contract holds for a seller's payout address: (reviews that stand, their average).
        None also when the contract is not the version whose reviews need the buyer's signature: an older one
        counts reviews the market wrote alone."""
        version = await self._call(resolver, "version()", [], [])
        try:
            if not version or decode(["string"], version)[0] != REVIEW_RESOLVER_VERSION:
                return None
        except Exception:  # noqa: BLE001  (not a string: not our contract)
            return None
        n = await self._call(resolver, "reviewCount(address)", ["address"], [seller])
        avg = await self._call(resolver, "averageTimes100(address)", ["address"], [seller])
        if not n or not avg or len(n) < 32 or len(avg) < 32:
            return None
        return int.from_bytes(n[:32], "big"), Decimal(int.from_bytes(avg[:32], "big")) / 100

    async def balance(self, token: str, address: str) -> int | None:
        out = await self._call(token, "balanceOf(address)", ["address"], [address])
        return int.from_bytes(out[:32], "big") if out and len(out) >= 32 else None


async def chain_reasons(view: ChainView, facts: dict[str, Any]) -> list[str]:
    """What the payment chain says against signing this. Empty: nothing. An answer that could not be had is a
    reason too: the caller decides whether "not known" stops the payment."""
    token, payer, pay_to = str(facts.get("token_address") or ""), str(facts.get("payer") or ""), str(facts.get("pay_to") or "")
    out: list[str] = []
    if await view.chain_id() != facts.get("chain_id"):
        return [f"이 노드는 결제 체인({facts.get('chain_id')})의 노드가 아니거나 응답하지 않습니다"]
    if facts.get("protocol") == "eip3009":
        ours, theirs = domain_separator(facts.get("domain") or {}), await view.token_domain(token)
        if ours is None or theirs is None:
            out.append("토큰 컨트랙트의 서명 도메인을 체인에서 확인하지 못했습니다")
        elif ours != theirs:
            out.append("체인의 토큰 컨트랙트가 우리가 서명하려는 도메인과 다릅니다(다른 컨트랙트이거나 다른 체인)")
        used = await view.authorization_used(token, payer, str(facts.get("nonce") or ""))
        if used is None:
            out.append("이 서명 번호(nonce)가 쓰였는지 체인에서 확인하지 못했습니다")
        elif used:
            out.append("이 서명 번호(nonce)는 이미 쓰였습니다(재사용된 견적)")
    for who, address in (("받는 주소", pay_to), ("내는 주소", payer)):
        frozen = await view.blacklisted(token, address)
        if frozen is None:
            out.append(f"{who}가 토큰 발행사의 동결 목록에 있는지 확인하지 못했습니다")
        elif frozen:
            out.append(f"{who} {address} 는 토큰 발행사가 동결한 주소입니다")
    have = await view.balance(token, payer)
    try:
        need = int(str(facts.get("token_total_raw")))
    except ValueError:
        need = -1
    if have is None or need < 0:
        out.append("내는 지갑의 잔액을 체인에서 확인하지 못했습니다")
    elif have < need:
        out.append(f"내는 지갑의 잔액이 모자랍니다({have} < {need})")
    return out


def seller_chain_reason(policy: AutoPolicy, record: tuple[int, Decimal] | None, claimed_onchain: int,
                        price_usd: Any) -> str | None:
    """Why the seller is not bought from, judged by the review contract itself and not by what the market says.
    ``record``: (count, average) read from the chain, None when it could not be read. ``claimed_onchain``: how
    many of the seller's reviews the market says it has recorded there."""
    if record is None:
        if policy.chain_checks:
            return ("판매자의 리뷰 기록을 체인에서 읽지 못했습니다(노드가 답하지 않거나, 정책의 리뷰 컨트랙트가 구매자 서명 "
                    "방식(2.0.0)이 아닙니다)")
        # the owner chose to go on without the chain: the seller is then treated as one nobody has reviewed
        if policy.min_onchain_reviews > 0 and policy.new_seller_max_usd is not None \
                and _money(price_usd, "가격") > policy.new_seller_max_usd:
            return (f"체인의 리뷰 기록을 읽지 못한 판매자에게는 {policy.new_seller_max_usd} 달러까지만 냅니다"
                    f"(정책: 체인 리뷰 {policy.min_onchain_reviews}건부터 일반 한도)")
        return None
    count, average = record
    if count < claimed_onchain:
        return f"마켓은 리뷰 {claimed_onchain}건을 체인에 기록했다고 하는데 체인에는 {count}건뿐입니다"
    if policy.min_score is not None and count >= policy.min_reviews and average < policy.min_score:
        return f"체인에 기록된 평균 {average} 점이 정책의 {policy.min_score} 점보다 낮습니다(리뷰 {count}건)"
    if count < policy.min_onchain_reviews and policy.new_seller_max_usd is not None \
            and _money(price_usd, "가격") > policy.new_seller_max_usd:
        return (f"체인에 기록된 리뷰가 {count}건인 판매자에게는 {policy.new_seller_max_usd} 달러까지만 냅니다"
                f"(정책: {policy.min_onchain_reviews}건부터 일반 한도)")
    return None
