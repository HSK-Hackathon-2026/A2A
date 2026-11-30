"""Reviews, credit and credit-based terms in the market: storage and wiring for ``hspkit.reputation``.

The seller is the provider. A review is tied to one paid invocation; which provider it counts for is read from
the market's own invocation record, never from the reviewer. Providers the platform runs itself (no owner) are
exempt from the price ceiling and the payout hold. A provider registered by a user starts at NEW and earns
better terms through reviews of calls that were actually paid for.
"""
from __future__ import annotations

from collections.abc import Callable
from datetime import datetime
from typing import Any

from hspkit.db import Database, dumps, loads
from hspkit.policy import Check
from hspkit.reputation import (
    Credit,
    CreditRules,
    Earning,
    PaymentFact,
    Review,
    ReviewDraft,
    Seller,
    check_price,
    check_review,
    compute_credit,
    parse_reviewer_output,
    payout_plan,
)
from hspkit.util import iso, iso_now, new_id, now, parse_iso

REVIEWS_TABLE = """
CREATE TABLE IF NOT EXISTS reviews (
  id TEXT PRIMARY KEY,
  invocation_id TEXT NOT NULL UNIQUE,
  agent_id TEXT NOT NULL,
  provider_id TEXT NOT NULL,
  user_id TEXT NOT NULL,
  payer TEXT NOT NULL,
  amount TEXT NOT NULL,
  score INTEGER NOT NULL,
  reason TEXT NOT NULL,
  status TEXT NOT NULL,
  source TEXT NOT NULL,
  flags TEXT,
  created_at TEXT
)"""


def _violations(checks: list[Check]) -> list[dict[str, str]]:
    return [{"code": c.code, "name": c.name, "detail": c.detail, "severity": c.severity} for c in checks if not c.ok]


class Reputation:
    def __init__(self, db: Database, rules: CreditRules | None = None, clock: Callable[[], datetime] = now):
        self.db, self.rules, self.clock = db, rules or CreditRules(), clock
        db.execute(REVIEWS_TABLE)
        db.execute("CREATE INDEX IF NOT EXISTS idx_reviews_provider ON reviews(provider_id, status)")

    # ------------------------------------------------------------------ sellers and credit
    def _provider(self, provider_id: str) -> dict[str, Any] | None:
        return self.db.one("SELECT * FROM providers WHERE id = ?", (provider_id,))

    def _seller(self, provider: dict[str, Any]) -> Seller:
        owner = self.db.one("SELECT wallet_address FROM users WHERE id = ?", (provider.get("owner_user_id") or "",))
        own = (owner["wallet_address"],) if owner and owner.get("wallet_address") else ()
        return Seller(provider["id"], (provider["payout_address"],), own)

    def _reviews(self, provider_id: str, held: bool = False) -> list[Review]:
        """Reviews that count for credit: recorded ones. A held review waits for the operator; with ``held`` those
        are included too, for the payout decision."""
        rows = self.db.query("SELECT * FROM reviews WHERE provider_id = ? AND status IN ('recorded', ?)",
                             (provider_id, "held" if held else "recorded"))
        return [Review(r["invocation_id"], r["payer"], r["amount"], int(r["score"]),
                       parse_iso(r["created_at"]) or self.clock()) for r in rows]

    def credit(self, provider_id: str) -> Credit | None:
        """None for a provider the platform runs itself: no ceiling, no hold."""
        p = self._provider(provider_id)
        if not p or not p.get("owner_user_id"):
            return None
        return compute_credit(self._seller(p), self._reviews(provider_id), self.rules)

    def credit_view(self, provider_id: str) -> dict[str, Any]:
        c = self.credit(provider_id)
        if c is None:
            return {"provider_id": provider_id, "tier": "PLATFORM", "exempt": True}
        return {"provider_id": provider_id, "tier": c.tier, "exempt": False, "max_price_usd": c.terms.max_price_usd,
                "hold_hours": c.terms.hold_hours, "counted": c.counted, "distinct_payers": c.distinct_payers,
                "average": c.average, "excluded": c.excluded}

    def price_check(self, provider_id: str, amount_usd: str) -> Check | None:
        c = self.credit(provider_id)
        return None if c is None else check_price(amount_usd, c)

    # ------------------------------------------------------------------ reviews
    def view(self, r: dict[str, Any]) -> dict[str, Any]:
        return {"id": r["id"], "invocation_id": r["invocation_id"], "agent_id": r["agent_id"],
                "provider_id": r["provider_id"], "score": r["score"], "reason": r["reason"], "status": r["status"],
                "source": r["source"], "flags": loads(r["flags"], []), "created_at": r["created_at"]}

    def list(self, *, agent_id: str | None = None, status: str = "recorded", limit: int = 50) -> list[dict[str, Any]]:
        sql, args = "SELECT * FROM reviews WHERE status = ?", [status]
        if agent_id:
            sql += " AND agent_id = ?"
            args.append(agent_id)
        return [self.view(r) for r in self.db.query(sql + " ORDER BY created_at DESC LIMIT ?", [*args, limit])]

    def submit(self, user: dict[str, Any], invocation_id: str, *, order: dict[str, Any] | None,
               score: Any = None, reason: Any = None, agent_output: str | None = None,
               human: bool = True) -> tuple[int, dict[str, Any]]:
        """Record a review of one paid invocation. ``order`` is the paywall's order for it, freshly refreshed by
        the caller. With ``agent_output`` the score and reason are read from an AI reviewer's raw answer.
        ``human`` is how the caller authenticated. Who wrote a review is decided by that, not by which fields the
        request used: a program holding an API token is an agent even when it fills in score and reason itself."""
        checks: list[Check] = []
        source = "human" if human and agent_output is None else "agent"
        if agent_output is not None:
            parsed, checks = parse_reviewer_output(agent_output)
            if parsed is None:
                return 422, {"error": "review_output_rejected", "violations": _violations(checks)}
            score, reason = parsed["score"], parsed["reason"]
        inv = self.db.one("SELECT * FROM invocations WHERE id = ?", (invocation_id,))
        agent = self.db.one("SELECT id, provider_id FROM agents WHERE id = ?", (inv["agent_id"],)) if inv else None
        provider = self._provider(agent["provider_id"]) if agent else None
        payer = self.db.one("SELECT wallet_address FROM users WHERE id = ?", (inv.get("user_id") or "",)) if inv else None
        payment = seller = None
        if inv and provider and payer and payer.get("wallet_address"):
            # paid and delivered: the call succeeded and the paywall still holds the payment (not refunded)
            paid = inv["status"] == "succeeded" and bool(order) and order.get("status") == "paid"
            status = (order or {}).get("hsp_status") if paid else f"invocation:{inv['status']}"
            payment = PaymentFact(invocation_id, payer["wallet_address"], provider["payout_address"], inv["amount"],
                                  status or "", None, parse_iso(inv.get("paid_at")))
            seller = self._seller(provider)
        draft = ReviewDraft(invocation_id, user.get("wallet_address") or "", seller.seller_id if seller else "",
                            score, reason if isinstance(reason, str) else "")
        seen = [r["invocation_id"] for r in self.db.query("SELECT invocation_id FROM reviews WHERE invocation_id = ?",
                                                          (invocation_id,))]
        checks = checks + check_review(draft, payment, seller, seen)
        if any(not c.ok and c.severity == "block" for c in checks):
            return 403, {"error": "review_rejected", "violations": _violations(checks)}
        held = any(not c.ok and c.severity == "approval" for c in checks)
        row = {"id": new_id("rev"), "invocation_id": invocation_id, "agent_id": agent["id"],  # type: ignore[index]
               "provider_id": provider["id"], "user_id": user["id"], "payer": payment.payer,  # type: ignore[index,union-attr]
               "amount": inv["amount"], "score": score, "reason": reason.strip(),  # type: ignore[index]
               "status": "held" if held else "recorded", "source": source,
               "flags": dumps([c.code for c in checks if not c.ok]), "created_at": iso_now()}
        self.db.insert("reviews", row)
        return 201, {**self.view(row), "credit": self.credit_view(provider["id"])}  # type: ignore[index]

    def decide(self, review_id: str, accept: bool) -> dict[str, Any] | None:
        """The operator releases or drops a held review, or withdraws a recorded one (a review that turned out to
        be part of an attack on the seller)."""
        r = self.db.one("SELECT * FROM reviews WHERE id = ?", (review_id,))
        if not r or r["status"] not in (("held",) if accept else ("held", "recorded")):
            return None
        self.db.update("reviews", "id", review_id, {"status": "recorded" if accept else "dropped"})
        return self.view({**r, "status": "recorded" if accept else "dropped"})

    # ------------------------------------------------------------------ payout hold
    def _plan(self, provider_id: str, entries: list[dict[str, Any]]):
        credit = self.credit(provider_id)
        if credit is None:
            return None
        earnings = [Earning(e["invocation_id"], e["net"], parse_iso(e["created_at"]) or self.clock()) for e in entries]
        # a bad review that is held for a human look (a complaint that asks for a refund reads like a payment
        # instruction) keeps its payment back all the same: only credit waits for the operator
        return payout_plan(earnings, credit, self._reviews(provider_id, held=True), self.clock())

    def payable(self, provider_id: str, entries: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Of a provider's unsettled ledger entries, those that may be paid out now."""
        plan = self._plan(provider_id, entries)
        if plan is None:
            return entries
        ok = {e.payment_ref for e in plan.releasable}
        return [e for e in entries if e["invocation_id"] in ok]

    def payout_view(self, provider_id: str) -> dict[str, Any]:
        entries = self.db.query("SELECT id, net, invocation_id, created_at FROM ledger WHERE provider_id = ? "
                                "AND status = 'unsettled'", (provider_id,))
        plan = self._plan(provider_id, entries)
        if plan is None:
            return {"provider_id": provider_id, "exempt": True}
        return {"provider_id": provider_id, "exempt": False, "releasable_usd": plan.releasable_usd,
                "held_usd": plan.held_usd, "disputed_usd": plan.disputed_usd,
                "held": [{"invocation_id": e.payment_ref, "amount": e.amount_usd, "release_at": iso(at)} for e, at in plan.held],
                "disputed": [{"invocation_id": e.payment_ref, "amount": e.amount_usd} for e in plan.disputed]}
