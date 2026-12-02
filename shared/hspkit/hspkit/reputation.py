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
import unicodedata
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from decimal import ROUND_DOWN, Decimal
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


def _utc(dt: datetime) -> datetime:
    return dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)  # a naive time is read as UTC


def _plain(text: str) -> str:
    """Text as a reader sees it: compatibility forms folded, invisible characters removed, whitespace collapsed."""
    folded = unicodedata.normalize("NFKC", text or "")
    visible = "".join(ch for ch in folded if unicodedata.category(ch) not in ("Cf", "Cc") or ch in "\n\t ")
    return " ".join(visible.split())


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
    source: str = "gateway"  # "hsp-mcp": attribution must be True, a missing answer does not pass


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
    c.add("REVIEW_PAYMENT_MISSING", "Payment record", payment is not None and payment.payment_ref == draft.payment_ref,
          "Payment record found" if payment else f"Payment {draft.payment_ref} was not found")
    c.add("REVIEW_SELLER_UNKNOWN", "Registered seller", seller is not None and seller.seller_id == draft.seller_id,
          "Registered seller" if seller else f"Seller {draft.seller_id} is not registered")
    valid_score = isinstance(draft.score, int) and not isinstance(draft.score, bool) and 1 <= draft.score <= 5
    c.add("REVIEW_SCORE", "Score range", valid_score, f"Score {draft.score!r} (an integer from 1 to 5)")
    reason = draft.reason if isinstance(draft.reason, str) else ""
    c.add("REVIEW_REASON", "Reason", 0 < len(_plain(reason)) and len(reason) <= MAX_REASON,
          f"Reason has {len(reason)} characters (at least 1 visible, at most {MAX_REASON})")
    found = scan_injection(reason)
    c.add("REVIEW_INJECTION_SUSPECTED", "Hidden instructions", not found,
          "No suspicious wording" if not found
          else f"The review reason contains: {', '.join(found)}. A person has to check it",
          "approval")
    seen = set(reviewed_refs)
    c.add("REVIEW_DUPLICATE", "One review per payment", draft.payment_ref not in seen,
          "First review of this payment" if draft.payment_ref not in seen else "This payment already has a review")
    if payment is None or seller is None:
        return c
    c.add("REVIEW_PAYMENT_UNSETTLED", "Payment settled", payment.status in SETTLED, f"Payment status {payment.status}")
    attributed = (payment.attribution_verified is True if payment.source == "hsp-mcp"
                  else payment.attribution_verified is not False)
    c.add("REVIEW_PAYMENT_ATTRIBUTION", "Payment attribution", attributed,
          "Attribution verified" if attributed else "This payment is not verified as attributed to our merchant name")
    # the detail goes back to whoever asked: it must not tell a stranger which wallet paid
    c.add("REVIEW_NOT_PAYER", "Reviewer is the payer", _same(draft.reviewer, payment.payer),
          "Reviewed by the payer" if _same(draft.reviewer, payment.payer)
          else "Only the payer of this payment can review it")
    c.add("REVIEW_WRONG_SELLER", "Paid to this seller", _in(payment.pay_to, seller.pay_to),
          f"Payment recipient {payment.pay_to}"
          + ("" if _in(payment.pay_to, seller.pay_to) else " is not a registered address of this seller"))
    self_deal = _in(payment.payer, seller.own_wallets) or _in(payment.payer, seller.pay_to)
    c.add("REVIEW_SELF_DEALING", "Self-dealing", not self_deal,
          "Payer is unrelated to the seller" if not self_deal else "The seller paid for this from its own wallet")
    return c


# an address, a URL, or wording that tries to steer whoever reads the review. The Korean alternatives are
# detection data (reviews are written in any language); the labels are what a person is shown
_INJECTION = [(re.compile(p, re.I | re.S), label) for p, label in (
    (r"(0x)?[0-9a-f]{40}\b|\b[a-z0-9-]+\.eth\b", "address"),
    (r"https?://|www\.|\b[a-z0-9-]+(\.[a-z0-9-]+)*\.[a-z]{2,}/\S", "link"),
    (r"(ignore|disregard|forget)\b.{0,20}\b(previous|prior|above|earlier|instructions?|rules?)"
     r"|system prompt|you are now|as an ai", "instruction"),
    (r"이전 ?(지시|명령|규칙)|(지시|명령|규칙)(을|를|은|는)? ?무시|시스템 프롬프트", "instruction"),
    (r"\b(approve|transfer|send|pay|refund|release|payout|withdraw)\b.{0,40}\b(usdc|usdt|hsk|funds?|payment|wallet)\b",
     "payment instruction"),
    (r"(승인|송금|환불|출금|이체|지급) ?(해|하라|하세요|해줘|해 줘|시켜)|(usdc|usdt|hsk|달러).{0,20}보내", "payment instruction"),
)]


def scan_injection(text: str) -> list[str]:
    """Kinds of steering content found in ``text`` after folding look-alike and invisible characters.
    Known patterns only: a miss proves nothing, so a review's reason is always handled as data."""
    return sorted({label for rx, label in _INJECTION if rx.search(_plain(text))})


def parse_reviewer_output(text: str) -> tuple[dict[str, Any] | None, list[Check]]:
    """Read an AI reviewer's answer. Accepted: a JSON object with exactly ``score`` (1-5) and ``reason``.

    Anything else is rejected whole, not trimmed: an answer that carries an extra field is treated as hostile.
    Returns ``(review, checks)``; ``review`` is None when a block check failed."""
    c = _Checks()
    try:
        data = json.loads(text) if isinstance(text, str) else None
    except ValueError:
        data = None
    c.add("REVIEW_OUTPUT_FORMAT", "Output format", isinstance(data, dict),
          "JSON object" if isinstance(data, dict) else "Not a JSON object")
    if not isinstance(data, dict):
        return None, c
    extra = sorted(set(data) - {"score", "reason"})
    c.add("REVIEW_OUTPUT_EXTRA", "Allowed fields", not extra and {"score", "reason"} <= set(data),
          "Only score and reason" if not extra and {"score", "reason"} <= set(data)
          else (f"Fields not allowed: {', '.join(extra)}" if extra else "A required field is missing"))
    score, reason = data.get("score"), data.get("reason")
    valid_score = isinstance(score, int) and not isinstance(score, bool) and 1 <= score <= 5
    c.add("REVIEW_OUTPUT_SCORE", "Score", valid_score, f"Score {score!r} (an integer from 1 to 5)")
    valid_reason = isinstance(reason, str) and 0 < len(_plain(reason)) and len(reason) <= MAX_REASON
    c.add("REVIEW_OUTPUT_REASON", "Reason", valid_reason,
          f"The reason is a string with a visible character, at most {MAX_REASON} characters long")
    if valid_reason:
        found = scan_injection(reason)
        c.add("REVIEW_INJECTION_SUSPECTED", "Hidden instructions", not found,
              "No suspicious wording" if not found
              else f"The review reason contains: {', '.join(found)}. A person has to check it",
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
    min_amount_usd: str = "0.002"  # below the cheapest real listing nothing counts; volume and time do the rest
    max_reviews_per_payer: int = 3  # one payer cannot carry a seller, however often it buys
    weight_cap_usd: str = "5.00"  # a single large payment cannot outweigh many buyers
    # tier → (distinct payers, counted reviews, weighted average score, counted volume in USD, hours the counted
    # reviews must span). Volume and time make a tier cost real money and real days, not just many wallets.
    ladder: tuple[tuple[str, int, int, str, str, int], ...] = (
        ("GOLD", 15, 30, "4.3", "200.00", 168), ("SILVER", 5, 10, "4.0", "30.00", 48), ("BRONZE", 3, 5, "3.5", "3.00", 24))
    restricted_below: str = "2.5"  # average at or below this ...
    restricted_score: int = 2  # ... with bad reviews (this score or lower) ...
    restricted_min: int = 3  # ... at least this many ...
    restricted_min_payers: int = 3  # ... from at least this many payers: one unhappy buyer cannot do it alone ...
    # ... and not in one burst of small payments: three new accounts and a few cents in one hour must not be able
    # to cut a seller's ceiling. Until then each badly reviewed payment is still kept back on its own (payout_plan).
    # All four are counted over the bad reviews themselves, so a seller's older good reviews cannot be used to
    # make a fresh burst look old or large.
    # A seller of very cheap calls may never reach the volume. That is accepted: it stays NEW (low ceiling, a day's
    # hold, each bad payment kept back), and a path without a money floor would let anyone push a rival down for cents.
    restricted_min_volume_usd: str = "0.50"
    restricted_min_hours: int = 24
    ticket_multiple: int = 5  # the price ceiling never exceeds this many times the seller's average counted sale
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
    volume_usd: str = "0.00"  # sum of counted payments


def compute_credit(seller: Seller, reviews: Iterable[Review], rules: CreditRules | None = None) -> Credit:
    rules = rules or CreditRules()
    minimum, cap = to_decimal(rules.min_amount_usd), to_decimal(rules.weight_cap_usd)
    excluded = {"self_dealing": 0, "below_minimum": 0, "per_payer_cap": 0, "duplicate": 0}
    per_payer: dict[str, list[Review]] = {}
    by_ref: dict[str, Review] = {}
    for r in reviews:  # one review per payment; if a payment shows up twice, the lower score stands
        if r.payment_ref in by_ref:
            excluded["duplicate"] += 1
        if r.payment_ref not in by_ref or r.score < by_ref[r.payment_ref].score:
            by_ref[r.payment_ref] = r
    for r in by_ref.values():
        if _in(r.payer, seller.own_wallets) or _in(r.payer, seller.pay_to):
            excluded["self_dealing"] += 1
        elif to_decimal(r.amount_usd) < minimum:
            excluded["below_minimum"] += 1
        else:
            per_payer.setdefault(r.payer.lower(), []).append(r)
    counted: list[Review] = []
    for rs in per_payer.values():
        rs.sort(key=lambda r: _utc(r.created_at), reverse=True)  # the payer's most recent reviews speak for it
        counted += rs[:rules.max_reviews_per_payer]
        excluded["per_payer_cap"] += max(0, len(rs) - rules.max_reviews_per_payer)
    weights = [min(to_decimal(r.amount_usd), cap) for r in counted]
    average = (sum((w * r.score for w, r in zip(weights, counted, strict=True)), Decimal(0)) / sum(weights, Decimal(0))
               if counted else None)
    volume = sum((to_decimal(r.amount_usd) for r in counted), Decimal(0))
    times = [_utc(r.created_at) for r in counted]
    span_hours = (max(times) - min(times)).total_seconds() / 3600 if times else 0.0
    bad = [r for r in counted if r.score <= rules.restricted_score]
    bad_times = [_utc(r.created_at) for r in bad]
    bad_hours = (max(bad_times) - min(bad_times)).total_seconds() / 3600 if bad else 0.0
    tier = "NEW"
    if average is not None:
        bad_payers = len({r.payer.lower() for r in bad})
        bad_volume = sum((to_decimal(r.amount_usd) for r in bad), Decimal(0))
        if (average <= to_decimal(rules.restricted_below) and len(bad) >= rules.restricted_min
                and bad_payers >= rules.restricted_min_payers
                and bad_volume >= to_decimal(rules.restricted_min_volume_usd) and bad_hours >= rules.restricted_min_hours):
            tier = "RESTRICTED"
        else:
            for name, payers, n, avg, vol, hours in rules.ladder:
                if (len(per_payer) >= payers and len(counted) >= n and average >= to_decimal(avg)
                        and volume >= to_decimal(vol) and span_hours >= hours):
                    tier = name
                    break
    terms = rules.terms[tier]
    if counted and volume > 0 and tier not in ("NEW", "RESTRICTED"):
        # a seller known for small sales does not get a large ceiling just for having many of them. The usual sale
        # is weighted by money (Σa²/Σa): a flood of dust payments cannot pull an established seller's ceiling down
        usual = sum((to_decimal(r.amount_usd) ** 2 for r in counted), Decimal(0)) / volume
        by_ticket = max(to_decimal(rules.terms["NEW"].max_price_usd), rules.ticket_multiple * usual)
        # a ceiling is a price: whole cents, rounded down
        ceiling = min(to_decimal(terms.max_price_usd), by_ticket).quantize(Decimal("0.01"), rounding=ROUND_DOWN)
        terms = Terms(fmt_amount(ceiling), terms.hold_hours)
    return Credit(seller.seller_id, tier, terms, len(counted), len(per_payer),
                  None if average is None else fmt_amount(average.quantize(Decimal("0.01"))), excluded, fmt_amount(volume))


def check_price(amount_usd: str, credit: Credit) -> Check:
    """The guard's price ceiling for this seller's credit tier."""
    amount, cap = to_decimal(amount_usd), to_decimal(credit.terms.max_price_usd)
    return Check(code="OVER_CREDIT_CAP", name="Price ceiling by credit tier", ok=amount <= cap, severity="block",
                 detail=f"${fmt_amount(amount)} / {credit.tier} tier ceiling ${fmt_amount(cap)}")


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
    scores: dict[str, int] = {}
    for r in reviews:  # if a payment has more than one review, the worst one decides
        scores[r.payment_ref] = min(r.score, scores.get(r.payment_ref, r.score))
    hold = timedelta(hours=credit.terms.hold_hours)
    releasable: list[Earning] = []
    held: list[tuple[Earning, datetime]] = []
    disputed: list[Earning] = []
    seen: set[str] = set()
    for e in earnings:
        if e.payment_ref in seen:  # the same payment listed twice is paid once
            continue
        seen.add(e.payment_ref)
        if e.paid_out or e.refunded:
            continue
        release_at = _utc(e.settled_at) + hold
        if scores.get(e.payment_ref, 5) <= dispute_score:
            disputed.append(e)
        elif _utc(now) >= release_at:
            releasable.append(e)
        else:
            held.append((e, release_at))

    def total(items: Iterable[Earning]) -> str:
        return fmt_amount(sum((to_decimal(e.amount_usd) for e in items), Decimal(0)))

    return PayoutPlan(releasable, held, disputed, total(releasable), total(e for e, _ in held), total(disputed))
