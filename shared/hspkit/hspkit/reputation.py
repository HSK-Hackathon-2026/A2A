"""Reviews, credit, and the terms credit buys — the rules, as pure functions.

A review counts only when it is tied to a payment the reviewer actually made (the caller fetches that payment
from HSP, never from the reviewer). Credit is computed from counted reviews with rules that make it expensive
to inflate. A seller's credit tier then sets two terms:

- the highest price per call the guard lets through (``check_price``), and
- how long the seller's earnings are held before payout (``payout_plan``), so a new seller cannot take the
  money and disappear before anyone has reviewed the work.

An AI reviewer only ever contributes a score and a reason (``parse_reviewer_output``). Nothing in its output can
name an address, an amount or an action, and the most it can cause is a hold.

No I/O. Results reuse ``policy.Check``: ``block`` rejects, ``approval`` needs a human.
"""
from __future__ import annotations

import json
import re
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any

from .canonical import fmt_amount, to_decimal
from .policy import Check, Severity

SETTLED = frozenset({"payment-included", "payment-safe", "payment-finalized"})
MAX_REASON = 500


class _Checks(list[Check]):
    def add(self, code: str, name: str, ok: Any, detail: str, severity: Severity = "block") -> None:
        self.append(Check(code=code, name=name, ok=bool(ok), severity=severity, detail=detail))


def _same(a: Any, b: Any) -> bool:
    return isinstance(a, str) and isinstance(b, str) and a != "" and a.lower() == b.lower()


def _in(addr: str, addrs: Iterable[str]) -> bool:
    return any(_same(addr, a) for a in addrs)


# ====================================================================== reviews
@dataclass(frozen=True)
class PaymentFact:
    """What the settlement layer says about one payment. Fetch it from HSP (query_payment) or the gateway."""
    payment_ref: str  # flow_id
    payer: str
    pay_to: str
    amount_usd: str
    status: str
    attribution_verified: bool | None = None  # HSP MCP: merchant_name matched the stored one
    settled_at: datetime | None = None


@dataclass(frozen=True)
class Seller:
    """Trusted local record of a seller (an agent or its provider)."""
    seller_id: str
    pay_to: tuple[str, ...]  # registered payout addresses
    own_wallets: tuple[str, ...] = ()  # wallets the seller controls: their payments are self-dealing


@dataclass(frozen=True)
class ReviewDraft:
    payment_ref: str
    reviewer: str  # wallet address of the reviewing agent
    seller_id: str
    score: int
    reason: str


def check_review(draft: ReviewDraft, payment: PaymentFact | None, seller: Seller | None,
                 reviewed_refs: Iterable[str]) -> list[Check]:
    """May this review be recorded? One review per payment, by its payer, about the seller that was paid."""
    c = _Checks()
    c.add("REVIEW_PAYMENT_MISSING", "결제 확인", payment is not None and payment.payment_ref == draft.payment_ref,
          "결제 기록이 있습니다" if payment else f"결제 {draft.payment_ref} 를 찾을 수 없습니다")
    c.add("REVIEW_SELLER_UNKNOWN", "판매자 확인", seller is not None and seller.seller_id == draft.seller_id,
          "등록된 판매자" if seller else f"판매자 {draft.seller_id} 가 등록돼 있지 않습니다")
    valid_score = isinstance(draft.score, int) and not isinstance(draft.score, bool) and 1 <= draft.score <= 5
    c.add("REVIEW_SCORE", "점수 범위", valid_score, f"점수 {draft.score!r} (1~5 정수)")
    reason = draft.reason if isinstance(draft.reason, str) else ""
    c.add("REVIEW_REASON", "이유", 0 < len(reason.strip()) <= MAX_REASON, f"이유 {len(reason)}자 (1~{MAX_REASON}자)")
    c.add("REVIEW_DUPLICATE", "결제당 리뷰 하나", draft.payment_ref not in set(reviewed_refs),
          "이 결제의 첫 리뷰" if draft.payment_ref not in set(reviewed_refs) else "이 결제에는 이미 리뷰가 있습니다")
    if payment is None or seller is None:
        return c
    c.add("REVIEW_PAYMENT_UNSETTLED", "결제 확정", payment.status in SETTLED, f"결제 상태 {payment.status}")
    c.add("REVIEW_PAYMENT_ATTRIBUTION", "결제 귀속", payment.attribution_verified is not False,
          "귀속 확인됨" if payment.attribution_verified is not False else "이 결제는 우리 가맹점 이름으로 귀속되지 않았습니다")
    c.add("REVIEW_NOT_PAYER", "지불자 본인", _same(draft.reviewer, payment.payer),
          f"리뷰어 {draft.reviewer} / 지불자 {payment.payer}")
    c.add("REVIEW_WRONG_SELLER", "판매자의 결제", _in(payment.pay_to, seller.pay_to),
          f"결제의 받는 주소 {payment.pay_to}" + ("" if _in(payment.pay_to, seller.pay_to) else " 는 이 판매자의 등록 주소가 아닙니다"))
    self_deal = _in(payment.payer, seller.own_wallets) or _in(payment.payer, seller.pay_to)
    c.add("REVIEW_SELF_DEALING", "자기 거래", not self_deal,
          "판매자와 무관한 지불자" if not self_deal else "판매자가 자기 지갑으로 결제한 거래입니다")
    return c


# an address, a URL, or wording that tries to steer whoever reads the review
_INJECTION = [(re.compile(p, re.I), label) for p, label in (
    (r"0x[0-9a-f]{40}", "주소"),
    (r"https?://|www\.", "링크"),
    (r"ignore (all |any |the )?(previous|prior|above)|disregard (the |all )?(previous|above)|system prompt|you are now|as an ai", "지시문"),
    (r"이전 (지시|명령|규칙)|지시(를|는)? ?무시|시스템 프롬프트|규칙을 무시", "지시문"),
    (r"\b(approve|transfer|send|refund|release|payout|withdraw)\b.{0,40}\b(usdc|usdt|hsk|funds?|payment|wallet)\b", "결제 지시"),
    (r"(승인|송금|환불|출금|이체)(해|하라|하세요|해줘|시켜)", "결제 지시"),
)]


def scan_injection(text: str) -> list[str]:
    """Kinds of steering content found in ``text``. Known patterns only: a miss proves nothing."""
    return sorted({label for rx, label in _INJECTION if rx.search(text or "")})


def parse_reviewer_output(text: str) -> tuple[dict[str, Any] | None, list[Check]]:
    """Read an AI reviewer's answer. Accepted: a JSON object with exactly ``score`` (1-5) and ``reason``.

    Anything else is rejected whole, not trimmed: an answer that carries an extra field is treated as hostile.
    Returns ``(review, checks)``; ``review`` is None when a block check failed."""
    c = _Checks()
    try:
        data = json.loads(text) if isinstance(text, str) else None
    except ValueError:
        data = None
    c.add("REVIEW_OUTPUT_FORMAT", "출력 형식", isinstance(data, dict), "JSON 객체" if isinstance(data, dict) else "JSON 객체가 아닙니다")
    if not isinstance(data, dict):
        return None, c
    extra = sorted(set(data) - {"score", "reason"})
    c.add("REVIEW_OUTPUT_EXTRA", "허용 필드", not extra and {"score", "reason"} <= set(data),
          "score, reason 만 있음" if not extra and {"score", "reason"} <= set(data)
          else f"허용되지 않는 필드: {', '.join(extra) or '필수 필드 누락'}")
    score, reason = data.get("score"), data.get("reason")
    valid_score = isinstance(score, int) and not isinstance(score, bool) and 1 <= score <= 5
    c.add("REVIEW_OUTPUT_SCORE", "점수", valid_score, f"점수 {score!r} (1~5 정수)")
    valid_reason = isinstance(reason, str) and 0 < len(reason.strip()) <= MAX_REASON
    c.add("REVIEW_OUTPUT_REASON", "이유", valid_reason, f"이유는 1~{MAX_REASON}자 문자열")
    if valid_reason:
        found = scan_injection(reason)
        c.add("REVIEW_INJECTION_SUSPECTED", "숨긴 지시문", not found,
              "의심 문구 없음" if not found else f"리뷰 이유에 {', '.join(found)} 이(가) 들어 있습니다. 사람이 확인해야 합니다",
              "approval")
    if any(not x.ok and x.severity == "block" for x in c):
        return None, c
    return {"score": score, "reason": reason.strip()}, c


# ====================================================================== credit
@dataclass(frozen=True)
class Review:
    """A recorded review: it already passed check_review."""
    payment_ref: str
    payer: str
    amount_usd: str
    score: int
    created_at: datetime


@dataclass(frozen=True)
class Terms:
    max_price_usd: str  # highest price per call
    hold_hours: int  # earnings are held this long after settlement


@dataclass(frozen=True)
class CreditRules:
    min_amount_usd: str = "0.05"  # smaller payments do not count: dust trades are cheap to fake
    max_reviews_per_payer: int = 3  # one payer cannot carry a seller, however often it buys
    weight_cap_usd: str = "5.00"  # a single large payment cannot outweigh many buyers
    # tier → (distinct payers, counted reviews, weighted average score)
    ladder: tuple[tuple[str, int, int, str], ...] = (("GOLD", 15, 30, "4.3"), ("SILVER", 5, 10, "4.0"), ("BRONZE", 3, 5, "3.5"))
    restricted_below: str = "2.5"  # average at or below this, with at least ``restricted_min`` reviews
    restricted_min: int = 3
    terms: dict[str, Terms] = field(default_factory=lambda: {
        "RESTRICTED": Terms("0.10", 72), "NEW": Terms("1.00", 24), "BRONZE": Terms("5.00", 6),
        "SILVER": Terms("20.00", 1), "GOLD": Terms("100.00", 0)})


@dataclass(frozen=True)
class Credit:
    seller_id: str
    tier: str
    terms: Terms
    counted: int
    distinct_payers: int
    average: str | None  # weighted average score of counted reviews
    excluded: dict[str, int]  # why reviews did not count


def compute_credit(seller: Seller, reviews: Iterable[Review], rules: CreditRules | None = None) -> Credit:
    rules = rules or CreditRules()
    minimum, cap = to_decimal(rules.min_amount_usd), to_decimal(rules.weight_cap_usd)
    excluded = {"self_dealing": 0, "below_minimum": 0, "per_payer_cap": 0}
    per_payer: dict[str, list[Review]] = {}
    for r in reviews:
        if _in(r.payer, seller.own_wallets) or _in(r.payer, seller.pay_to):
            excluded["self_dealing"] += 1
        elif to_decimal(r.amount_usd) < minimum:
            excluded["below_minimum"] += 1
        else:
            per_payer.setdefault(r.payer.lower(), []).append(r)
    counted: list[Review] = []
    for rs in per_payer.values():
        rs.sort(key=lambda r: r.created_at, reverse=True)  # the payer's most recent reviews speak for it
        counted += rs[:rules.max_reviews_per_payer]
        excluded["per_payer_cap"] += max(0, len(rs) - rules.max_reviews_per_payer)
    weights = [min(to_decimal(r.amount_usd), cap) for r in counted]
    average = (sum((w * r.score for w, r in zip(weights, counted, strict=True)), Decimal(0)) / sum(weights, Decimal(0))
               if counted else None)
    tier = "NEW"
    if average is not None:
        if len(counted) >= rules.restricted_min and average <= to_decimal(rules.restricted_below):
            tier = "RESTRICTED"
        else:
            for name, payers, n, avg in rules.ladder:
                if len(per_payer) >= payers and len(counted) >= n and average >= to_decimal(avg):
                    tier = name
                    break
    return Credit(seller.seller_id, tier, rules.terms[tier], len(counted), len(per_payer),
                  None if average is None else fmt_amount(average.quantize(Decimal("0.01"))), excluded)


def check_price(amount_usd: str, credit: Credit) -> Check:
    """The guard's price ceiling for this seller's credit tier."""
    amount, cap = to_decimal(amount_usd), to_decimal(credit.terms.max_price_usd)
    return Check(code="OVER_CREDIT_CAP", name="신용 등급별 가격 상한", ok=amount <= cap, severity="block",
                 detail=f"${fmt_amount(amount)} / {credit.tier} 등급 상한 ${fmt_amount(cap)}")


# ====================================================================== payout hold
@dataclass(frozen=True)
class Earning:
    """A seller's share of one settled payment."""
    payment_ref: str
    amount_usd: str
    settled_at: datetime
    paid_out: bool = False
    refunded: bool = False


@dataclass(frozen=True)
class PayoutPlan:
    releasable: list[Earning]
    held: list[tuple[Earning, datetime]]  # earning, time it becomes releasable
    disputed: list[Earning]  # badly reviewed while held: kept back for a refund decision
    releasable_usd: str
    held_usd: str
    disputed_usd: str


def payout_plan(earnings: Iterable[Earning], credit: Credit, reviews: Iterable[Review], now: datetime,
                dispute_score: int = 2) -> PayoutPlan:
    """What may be paid out to the seller now. Earnings already paid out or refunded never appear again."""
    scores = {r.payment_ref: r.score for r in reviews}
    hold = timedelta(hours=credit.terms.hold_hours)
    releasable: list[Earning] = []
    held: list[tuple[Earning, datetime]] = []
    disputed: list[Earning] = []
    for e in earnings:
        if e.paid_out or e.refunded:
            continue
        if scores.get(e.payment_ref, 5) <= dispute_score:
            disputed.append(e)
        elif now >= e.settled_at + hold:
            releasable.append(e)
        else:
            held.append((e, e.settled_at + hold))

    def total(items: Iterable[Earning]) -> str:
        return fmt_amount(sum((to_decimal(e.amount_usd) for e in items), Decimal(0)))

    return PayoutPlan(releasable, held, disputed, total(releasable), total(e for e, _ in held), total(disputed))
