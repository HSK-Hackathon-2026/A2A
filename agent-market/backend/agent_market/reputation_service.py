"""Reviews, credit and credit-based terms in the market: storage and wiring for ``hspkit.reputation``.

The seller is the provider. A review is tied to one paid invocation; which provider it counts for is read from
the market's own invocation record, never from the reviewer. Providers the platform runs itself (no owner) are
exempt from the price ceiling and the payout hold. A provider registered by a user starts at NEW and earns
better terms through reviews of calls that were actually paid for.

With an attester configured, a recorded review is also written to EAS on HashKey Chain, naming the settlement
transaction of its payment. That happens after the review is stored, in ``attest_pending``: the market's own
record never waits for the chain, and a review whose payment cannot be found on-chain is not written there.
"""
from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from datetime import datetime
from typing import Any

from hspkit.attester import VOIDED_UID, ZERO_UID, AttestError, AttestPending, AttestStale, ReviewAttester
from hspkit.db import Database, dumps, loads
from hspkit.networks import find_token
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


# one row per review that has a settlement transaction to point at. The buyer writes the on-chain review, so a row
# starts without anything to send:
#   unsigned → (ticket: the market vouches, `data` holds the review with the voucher; the buyer signs it)
#   → waiting (`buyer_sig` is in) → pending (a transaction is out; its hash is written before it is sent) → recorded
#           → failed (refused a few times) | skipped (nothing on-chain to point at) | stuck (sent, never seen)
#           → unsigned again when the signature can no longer be used (its deadline or its turn has passed)
#   recorded → revoke_pending → revoked | revoke_failed | revoke_stuck   when the operator drops the review:
#   the review is voided on the resolver. A dropped review that never reached the chain but has a voucher out
#   takes the same path: its payment is closed so the voucher cannot be used.
# failed, skipped and the stuck ones wait for the operator (retry_attestation) or a new ticket.
ATTESTATIONS_TABLE = """
CREATE TABLE IF NOT EXISTS review_attestations (
  review_id TEXT PRIMARY KEY,
  invocation_id TEXT NOT NULL,
  payment_tx TEXT,
  payment_chain_id INTEGER,
  pay_to TEXT,
  token TEXT,
  status TEXT NOT NULL,
  uid TEXT,
  tx_hash TEXT,
  revoke_tx TEXT,
  error TEXT,
  attempts INTEGER NOT NULL DEFAULT 0,
  looks INTEGER NOT NULL DEFAULT 0,
  updated_at TEXT,
  data TEXT,
  sig_nonce INTEGER,
  sig_deadline INTEGER,
  buyer_sig TEXT
)"""
_SIGNING_COLUMNS = (("data", "TEXT"), ("sig_nonce", "INTEGER"), ("sig_deadline", "INTEGER"), ("buyer_sig", "TEXT"))
ATTEST_ATTEMPTS = 3  # refusals before a row waits for the operator
PENDING_LOOKS = 20  # sweeps a sent transaction is looked for (about ten minutes) before it counts as stuck
LATER_LOOKS = 6  # times a payment that the chain does not show yet is asked for again, spaced out (see later_spacing)
# what the operator decided about a badly reviewed payment that is kept back from the seller.
#   release: the seller is paid after all (status done)
#   refund:  the buyer gets the money back. sending → done | approval (a person must approve the transfer) |
#            unconfirmed (sent, not yet in a block) | blocked (refused: nothing was sent) |
#            unknown (no answer: look before sending again)
# While a refund is anything but blocked, the payment is kept from the seller whatever happens to the review.
DISPUTES_TABLE = """
CREATE TABLE IF NOT EXISTS disputes (
  invocation_id TEXT PRIMARY KEY,
  decision TEXT NOT NULL,
  status TEXT NOT NULL,
  amount TEXT,
  decision_id TEXT,
  tx_hash TEXT,
  error TEXT,
  decided_by TEXT,
  decided_at TEXT,
  updated_at TEXT
)"""
DISPUTE_SCORE = 2  # a review at or below this keeps its payment back (the same line payout_plan draws)
log = logging.getLogger("agent_market.reputation")


def _violations(checks: list[Check]) -> list[dict[str, str]]:
    return [{"code": c.code, "name": c.name, "detail": c.detail, "severity": c.severity} for c in checks if not c.ok]


class Reputation:
    def __init__(self, db: Database, rules: CreditRules | None = None, clock: Callable[[], datetime] = now,
                 attester: ReviewAttester | None = None):
        self.db, self.rules, self.clock, self.attester = db, rules or CreditRules(), clock, attester
        self.later_spacing = 30.0  # seconds between two looks for a payment the chain has not shown yet
        # tells whether the market holds the key of an address (the guard's wallets: accounts, seller treasuries,
        # agents). Set by the app; without it only the accounts' own wallets are known here.
        self.custody: Callable[[str], bool] | None = None
        self._attesting = asyncio.Lock()
        db.execute(REVIEWS_TABLE)
        db.execute(ATTESTATIONS_TABLE)
        have = {c["name"] for c in db.query("PRAGMA table_info(review_attestations)")}
        for name, kind in _SIGNING_COLUMNS:  # a table made before reviews were signed by the buyer
            if name not in have:
                db.execute(f"ALTER TABLE review_attestations ADD COLUMN {name} {kind}")
        db.execute(DISPUTES_TABLE)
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
        seeded = bool(self.db.one("SELECT 1 FROM reviews WHERE provider_id = ? AND source = 'seed' AND status = 'recorded'",
                                  (provider_id,)))
        return {"provider_id": provider_id, "tier": c.tier, "exempt": False, "max_price_usd": c.terms.max_price_usd,
                "seeded": seeded,  # the tier rests (partly) on demo history, not on purchases
                "hold_hours": c.terms.hold_hours, "counted": c.counted, "distinct_payers": c.distinct_payers,
                "average": c.average, "excluded": c.excluded}

    def credit_brief(self, provider_id: str) -> dict[str, Any]:
        """The short form every listing carries (``GET /api/v1/agents``, the A2A registry, Delego's chat events):
        tier, exempt, price ceiling, average, counted reviews and whether the tier rests on seeded history."""
        c = self.credit_view(provider_id)
        return {"tier": c["tier"], "exempt": c["exempt"], "max_price_usd": c.get("max_price_usd"),
                "average": None if c.get("average") is None else str(c["average"]), "counted": c.get("counted", 0),
                "seeded": c.get("seeded", False)}

    def price_check(self, provider_id: str, amount_usd: str) -> Check | None:
        c = self.credit(provider_id)
        return None if c is None else check_price(amount_usd, c)

    # ------------------------------------------------------------------ reviews
    def view(self, r: dict[str, Any]) -> dict[str, Any]:
        return {"id": r["id"], "invocation_id": r["invocation_id"], "agent_id": r["agent_id"],
                "provider_id": r["provider_id"], "score": r["score"], "reason": r["reason"], "status": r["status"],
                "source": r["source"], "flags": loads(r["flags"], []), "created_at": r["created_at"],
                "onchain": self.onchain_view(r["id"])}

    def onchain_view(self, review_id: str, detail: bool = False) -> dict[str, Any] | None:
        """Where a review stands on-chain, or None when reviews are not written to a chain here. The error text is
        for the operator only (``detail``): it can quote the node's answer."""
        if self.attester is None:
            return None
        a = self.db.one("SELECT * FROM review_attestations WHERE review_id = ?", (review_id,))
        if (not a or a["status"] == "unsigned") and self._custodial_review(review_id):
            # paid from a wallet whose key the market holds: no voucher is ever given for it (``ticket`` answers
            # custody_wallet), so it counts for the tier as the market's own record and is never put on-chain
            return {"status": "market_only", "network": self.attester.network,
                    **({"payment_tx": a["payment_tx"], "payment_chain_id": a["payment_chain_id"]} if a else {})}
        if not a:
            return {"status": "none", "network": self.attester.network}
        base = self.attester.explorer
        # recorded without a voucher of ours: written under the earlier contract, where the market's key wrote
        # alone. The contract in use now does not hold it, so it is not shown as a record of this one.
        status = "legacy" if a["status"] == "recorded" and not a["data"] else a["status"]
        return {"status": status, "network": self.attester.network, "uid": a["uid"], "tx_hash": a["tx_hash"],
                "tx_url": f"{base}/tx/{a['tx_hash']}" if base and a["tx_hash"] else None,
                "revoke_tx": a["revoke_tx"], "payment_tx": a["payment_tx"], "payment_chain_id": a["payment_chain_id"],
                **({"error": a["error"], "attempts": a["attempts"], "looks": a["looks"]} if detail else {})}

    def custodial(self, address: str | None) -> bool:
        """The market holds this wallet's key: an account's own wallet, or any wallet the guard keeps."""
        if not address:
            return False
        if self.db.one("SELECT 1 AS x FROM users WHERE lower(wallet_address) = ?", (address.lower(),)):
            return True
        return bool(self.custody is not None and self.custody(address))

    def _custodial_review(self, review_id: str) -> bool:
        r = self.db.one("SELECT payer FROM reviews WHERE id = ?", (review_id,))
        return bool(r) and self.custodial(r["payer"])

    def onchain_records(self, status: str | None = None, limit: int = 200) -> list[dict[str, Any]]:
        """The operator's list of review records with their on-chain state (newest first). ``status``: one state or
        several, comma-separated, or "all"; by default every review whose record is not settled (anything but
        ``recorded`` and ``market_only``), dropped ones in revoke states included. Seeded demo history has nothing
        to put on-chain and is left out. Empty when reviews are not written to a chain here."""
        if self.attester is None:
            return []
        wanted = {x.strip() for x in (status or "").split(",") if x.strip()}
        rows = self.db.query("SELECT r.*, a.name AS agent_name FROM reviews r LEFT JOIN agents a ON a.id = r.agent_id "
                             "WHERE r.source != 'seed' ORDER BY r.created_at DESC LIMIT ?", (max(1, min(limit, 1000)) * 5,))
        out = []
        for r in rows:
            v = {**self.view(r), "agent_name": r.get("agent_name") or r["agent_id"], "payer": r["payer"],
                 "amount": r["amount"], "onchain": self.onchain_view(r["id"], detail=True)}
            state = (v["onchain"] or {}).get("status")
            if ("all" in wanted) or (state in wanted if wanted else state not in ("recorded", "market_only")):
                out.append(v)
            if len(out) >= limit:
                break
        return out

    def brief(self, invocation_ids: list[str]) -> dict[str, dict[str, Any]]:
        """The review of each of these calls (any status), keyed by invocation id: what a purchase list shows."""
        if not invocation_ids:
            return {}
        marks = ",".join("?" * len(invocation_ids))
        rows = self.db.query(f"SELECT * FROM reviews WHERE invocation_id IN ({marks})", invocation_ids)
        return {r["invocation_id"]: {"id": r["id"], "score": r["score"], "reason": r["reason"], "status": r["status"],
                                     "source": r["source"], "onchain": self.onchain_view(r["id"])} for r in rows}

    def by_user(self, user_id: str, limit: int = 100) -> list[dict[str, Any]]:
        """The reviews an account wrote, newest first, with the agent's name."""
        rows = self.db.query("SELECT r.*, a.name AS agent_name FROM reviews r LEFT JOIN agents a ON a.id = r.agent_id "
                             "WHERE r.user_id = ? ORDER BY r.created_at DESC LIMIT ?", (user_id, limit))
        return [{**self.view(r), "agent_name": r.get("agent_name") or r["agent_id"]} for r in rows]

    def list(self, *, agent_id: str | None = None, status: str = "recorded", limit: int = 50) -> list[dict[str, Any]]:
        sql, args = "SELECT * FROM reviews WHERE status = ?", [status]
        if agent_id:
            sql += " AND agent_id = ?"
            args.append(agent_id)
        return [self.view(r) for r in self.db.query(sql + " ORDER BY created_at DESC LIMIT ?", [*args, limit])]

    def of_seller(self, provider_id: str, *, but_agent: str | None = None, limit: int = 5) -> list[dict[str, Any]]:
        """Recent recorded reviews of a seller's other agents. The credit tier counts the whole seller, so a buyer
        looking at one agent with no reviews of its own still sees what the tier rests on."""
        sql, args = "SELECT * FROM reviews WHERE status = 'recorded' AND provider_id = ?", [provider_id]
        if but_agent:
            sql += " AND agent_id != ?"
            args.append(but_agent)
        return [self.view(r) for r in self.db.query(sql + " ORDER BY created_at DESC LIMIT ?", [*args, limit])]

    def submit(self, user: dict[str, Any], invocation_id: str, *, order: dict[str, Any] | None,
               score: Any = None, reason: Any = None, agent_output: str | None = None,
               human: bool = True, paid_by: str | None = None) -> tuple[int, dict[str, Any]]:
        """Record a review of one paid invocation. ``order`` is the market's record of its HSP order
        (``McpRail.paid_order``: None unless HSP reported the payment of exactly that order). With ``agent_output`` the score and reason are read from an AI reviewer's raw answer.
        ``human`` is how the caller authenticated. Who wrote a review is decided by that, not by which fields the
        request used: a program holding an API token is an agent even when it fills in score and reason itself.
        ``paid_by`` is the address HSP reported as the payer, taken from the market's own order record (a
        self-custody wallet, or the account's custodial one). The account that placed that order reviews as that
        wallet; everyone else is, as always, not the payer."""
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
        reviewer = user.get("wallet_address") or ""
        if inv and paid_by:
            payer = {"wallet_address": paid_by}
            reviewer = paid_by if user["id"] == inv.get("user_id") else reviewer
        payment = seller = None
        if inv and provider and payer and payer.get("wallet_address"):
            # paid and delivered: the call succeeded and HSP reported the payment of its order (not refunded)
            paid = inv["status"] == "succeeded" and bool(order) and order.get("status") == "paid"
            status = (order or {}).get("hsp_status") if paid else f"invocation:{inv['status']}"
            payment = PaymentFact(invocation_id, payer["wallet_address"], provider["payout_address"], inv["amount"],
                                  status or "", (order or {}).get("attribution_verified"), parse_iso(inv.get("paid_at")),
                                  source="hsp-mcp")
            seller = self._seller(provider)
            if paid_by and provider.get("owner_user_id") == inv.get("user_id"):
                # the seller's own account ordered this call: whatever wallet paid, it is the seller's
                seller = Seller(seller.seller_id, seller.pay_to, (*seller.own_wallets, paid_by))
        draft = ReviewDraft(invocation_id, reviewer, seller.seller_id if seller else "",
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
               "flags": dumps(list(dict.fromkeys(c.code for c in checks if not c.ok))), "created_at": iso_now()}
        self.db.insert("reviews", row)
        self._note_payment(row, order or {})
        return 201, {**self.view(row), "credit": self.credit_view(provider["id"])}  # type: ignore[index]

    def _note_payment(self, review: dict[str, Any], order: dict[str, Any]) -> None:
        """Keep what an on-chain record of this review would point at: the payment's settlement transaction."""
        token = find_token(order.get("network") or "", order.get("token") or "")
        if not order.get("tx_hash") or token is None:
            return
        self.db.insert("review_attestations", {
            "review_id": review["id"], "invocation_id": review["invocation_id"], "payment_tx": order["tx_hash"],
            "payment_chain_id": token.chain_id, "pay_to": order.get("pay_to"), "token": token.contract,
            "status": "unsigned", "attempts": 0, "looks": 0, "updated_at": iso_now()})

    async def ticket(self, user: dict[str, Any], review_id: str) -> tuple[int, dict[str, Any]]:
        """The market vouches for the payment behind one review and says what its buyer has to sign. Only for the
        account that wrote the review, and only for a review that stands (not one held for a look, not a dropped
        one): a voucher lets the buyer put the review on-chain without the market, so none is given earlier."""
        at = self.attester
        if at is None:
            return 409, {"error": "onchain_off", "message": "On-chain review records are off"}
        async with self._attesting:  # never while a row is being sent
            r = self.db.one("SELECT * FROM reviews WHERE id = ?", (review_id,))
            if not r or r["user_id"] != user["id"]:
                return 404, {"error": "not_found", "message": "This is not your review"}
            if r["status"] != "recorded":
                return 409, {"error": "review_not_recorded", "message": "Only a recorded review can be put on-chain"}
            a = self.db.one("SELECT * FROM review_attestations WHERE review_id = ?", (review_id,))
            if not a:
                return 409, {"error": "no_payment_tx", "message": "This payment has no payment transaction to look up on-chain"}
            if a["status"] not in ("unsigned", "failed", "skipped"):  # waiting: signed, about to be carried
                return 409, {"error": "already_out", "status": a["status"],
                             "message": "This review has already been sent to the chain or recorded on it"}
            if self.custodial(r["payer"]):
                # the market keeps this wallet's key, so it could sign as the buyer too: one party, not two
                return 409, {"error": "custody_wallet", "message": "Reviews of payments made from a wallet whose key the market "
                             "holds are not put on-chain. The market could make that wallet's signature on its own"}
            busy = self._wallet_busy(r["payer"], review_id)
            if busy:
                return 409, busy
            provider = self._provider(r["provider_id"])
            if not provider:
                return 409, {"error": "no_seller", "message": "There is no record of the seller"}
            try:
                state = await at.review_state(r["invocation_id"])
                if state != ZERO_UID:
                    # the chain already has this payment's review (the buyer may have sent the vouched review
                    # itself), or the payment was closed: write down what the chain says, vouch for nothing new
                    self._set(review_id, error=None, looks=0,
                              **({"status": "revoked"} if state == VOIDED_UID else {"status": "recorded", "uid": state}))
                    return 409, {"error": "already_out", "message": "This review is already on-chain", "status": "recorded"
                                 if state != VOIDED_UID else "revoked"}
                ok, why, _later = await at.payment_settled(a["payment_tx"], int(a["payment_chain_id"]), r["payer"],
                                                           a["pay_to"], a["token"])
                if not ok:
                    return 409, {"error": "payment_not_found", "message": why}
                t = await at.ticket(ref=r["invocation_id"], payment_tx=a["payment_tx"],
                                    payment_chain_id=int(a["payment_chain_id"]), seller=provider["payout_address"],
                                    payer=r["payer"], amount_usd=r["amount"], score=int(r["score"]), reason=r["reason"],
                                    now=self.clock().timestamp())
            except AttestError as e:
                return 502, {"error": "ticket_failed", "message": str(e)}
            except ValueError as e:
                return 422, {"error": "ticket_failed", "message": str(e)}
            self._set(review_id, status="unsigned", data=t["data"], sig_nonce=t["nonce"], sig_deadline=t["deadline"],
                      buyer_sig=None, attempts=0, looks=0, error=None)
            return 200, {"review_id": review_id, "invocation_id": r["invocation_id"], "score": r["score"],
                         "reason": r["reason"], "amount": r["amount"], "payment_tx": a["payment_tx"],
                         "payment_chain_id": a["payment_chain_id"], **t}

    def _wallet_busy(self, payer: str, review_id: str) -> dict[str, Any] | None:
        """EAS counts signatures per wallet, one turn at a time. While one review of a wallet is signed and on its
        way, another signature of that wallet would be for the same turn and could not be used."""
        other = self.db.one(
            "SELECT a.review_id FROM review_attestations a JOIN reviews r ON r.id = a.review_id "
            "WHERE lower(r.payer) = ? AND a.review_id != ? AND r.status = 'recorded' AND a.status IN ('waiting', 'pending')",
            (payer.lower(), review_id))
        return {"error": "wallet_busy", "review_id": other["review_id"],
                "message": "Another review from this wallet is on its way to the chain. Ask again once it is "
                           "recorded"} if other else None

    async def sign(self, user: dict[str, Any], review_id: str, signature: Any) -> tuple[int, dict[str, Any]]:
        """Take the buyer's signature over the ticket. It is checked here against the paying wallet, so a wrong
        one never costs a transaction; the sweep then carries the review to the chain."""
        at = self.attester
        if at is None:
            return 409, {"error": "onchain_off", "message": "On-chain review records are off"}
        async with self._attesting:
            r = self.db.one("SELECT * FROM reviews WHERE id = ?", (review_id,))
            if not r or r["user_id"] != user["id"]:
                return 404, {"error": "not_found", "message": "This is not your review"}
            a = self.db.one("SELECT * FROM review_attestations WHERE review_id = ?", (review_id,))
            if r["status"] != "recorded" or not a or not a["data"] or a["status"] != "unsigned":
                return 409, {"error": "no_ticket", "message": "There is no review to sign. Get a ticket first"}
            busy = self._wallet_busy(r["payer"], review_id)
            if busy:  # two tickets were out for this wallet at once: the other one was signed first
                return 409, busy
            try:
                at.signed_by_payer(ref=r["invocation_id"], data=a["data"], signature=signature, payer=r["payer"],
                                   nonce=int(a["sig_nonce"]), deadline=int(a["sig_deadline"]))
            except (ValueError, TypeError) as e:
                return 422, {"error": "bad_signature", "message": str(e)}
            self._set(review_id, status="waiting", buyer_sig=signature, attempts=0, looks=0, error=None)
        return 200, {"review_id": review_id, "onchain": self.onchain_view(review_id)}

    def decide(self, review_id: str, accept: bool) -> dict[str, Any] | None:
        """The operator releases or drops a held review, or withdraws a recorded one (a review that turned out to
        be part of an attack on the seller)."""
        r = self.db.one("SELECT * FROM reviews WHERE id = ?", (review_id,))
        if not r or r["status"] not in (("held",) if accept else ("held", "recorded")):
            return None
        self.db.update("reviews", "id", review_id, {"status": "recorded" if accept else "dropped"})
        return self.view({**r, "status": "recorded" if accept else "dropped"})

    # ------------------------------------------------------------------ on-chain record
    _SWEEP = ("SELECT a.*, r.status AS review_status, r.provider_id, r.payer, r.amount, r.score, r.reason "
              "FROM review_attestations a JOIN reviews r ON r.id = a.review_id WHERE "
              "((a.status = 'waiting' AND r.status = 'recorded') OR a.status IN ('pending', 'revoke_pending') "
              # a dropped review is followed as long as a record of it exists or a transaction for one ever went out
              # a dropped review is followed until the chain is closed to it: whenever a record of it exists, a
              # transaction for one ever went out, or a voucher was given (the buyer could send the review itself)
              "OR (r.status = 'dropped' "
              "AND a.status NOT IN ('revoked', 'revoke_pending', 'revoke_failed', 'revoke_stuck', 'pending') "
              "AND (a.data IS NOT NULL OR (a.status != 'skipped' AND (a.uid IS NOT NULL OR a.tx_hash IS NOT NULL)))))")

    def retry_attestation(self, review_id: str) -> bool:
        """The operator asks for another try at a record that failed, was skipped or got stuck."""
        a = self.db.one("SELECT status FROM review_attestations WHERE review_id = ?", (review_id,))
        back = {"failed": "waiting", "skipped": "waiting", "stuck": "waiting", "revoke_failed": "recorded",
                "revoke_stuck": "recorded"}.get(a["status"]) if a else None
        if back is None:
            return False
        self._set(review_id, status=back, attempts=0, looks=0, error=None)
        return True

    def _set(self, review_id: str, **fields: Any) -> None:
        self.db.update("review_attestations", "review_id", review_id, {**fields, "updated_at": iso_now()})

    async def attest_pending(self, limit: int = 20, only: str | None = None) -> int:
        """Bring the chain in line with the market's reviews: write recorded ones, revoke dropped ones, and look
        again at transactions that are out. ``only`` names one review. Returns how many rows changed. Never
        raises for one review."""
        if self.attester is None:
            return 0
        changed = 0
        async with self._attesting:  # one sweep at a time: a row is never worked on twice at once
            sql, args = self._SWEEP, []
            if only:
                sql, args = sql + " AND a.review_id = ?", [only]
            ids = [r["review_id"] for r in self.db.query(sql + " ORDER BY a.updated_at LIMIT ?", [*args, limit])]
            for rid in ids:
                # read again right before working on it: the operator may have dropped or accepted it meanwhile
                a = self.db.one(self._SWEEP + " AND a.review_id = ?", (rid,))
                if not a:
                    continue
                before = a["status"]
                try:
                    await self._attest_one(a)
                except AttestPending as e:  # out, not seen yet: the hash is already written down
                    self._set(rid, error=str(e), status="revoke_pending" if self._revoking(a) else "pending",
                              **{"revoke_tx" if self._revoking(a) else "tx_hash": e.tx_hash})
                except (AttestError, ValueError) as e:
                    self._fail(a, str(e))
                except Exception as e:  # noqa: BLE001  (a bad row must not stop the others)
                    log.exception("review attestation failed: %s", rid)
                    self._fail(a, repr(e))
                after = self.db.one("SELECT status FROM review_attestations WHERE review_id = ?", (rid,))
                changed += bool(after and after["status"] != before)
        return changed

    @staticmethod
    def _revoking(a: dict[str, Any]) -> bool:
        return a["status"] == "revoke_pending" or a["review_status"] == "dropped"

    def _fail(self, a: dict[str, Any], error: str) -> None:
        """Nothing is out for this row (refused before sending, or by the node). Try again a few times."""
        revoking, attempts = self._revoking(a), int(a["attempts"] or 0) + 1
        again = attempts < ATTEST_ATTEMPTS
        self._set(a["review_id"], attempts=attempts, error=error, looks=0,
                  status=("recorded" if again else "revoke_failed") if revoking else ("waiting" if again else "failed"))

    async def _look(self, a: dict[str, Any]) -> None:
        """A transaction is out for this row. Ask the chain; send nothing. An error while asking changes nothing:
        the transaction may still be on its way."""
        at, rid, revoking = self.attester, a["review_id"], a["status"] == "revoke_pending"
        assert at is not None
        tx = a["revoke_tx"] if revoking else a["tx_hash"]
        try:
            state = await at.review_state(a["invocation_id"])
            done = state == VOIDED_UID if revoking else state not in (ZERO_UID, VOIDED_UID)
            mined = None if done or not tx else await at.receipt_ok(tx)
        except AttestError as e:
            self._set(rid, error=str(e))
            return
        if done:
            self._set(rid, error=None, looks=0, **({"status": "revoked"} if revoking else {"status": "recorded", "uid": state}))
        elif mined is False:  # it was reverted
            self._fail(a, f"The transaction failed: {tx}")
        elif int(a["looks"] or 0) + 1 >= PENDING_LOOKS:
            self._set(rid, status="revoke_stuck" if revoking else "stuck", looks=0,
                      error=f"The transaction that was sent has not gone through: {tx}. Check it, then try again")
        else:
            self._set(rid, looks=int(a["looks"] or 0) + 1)

    async def _attest_one(self, a: dict[str, Any]) -> None:
        at, rid, ref = self.attester, a["review_id"], a["invocation_id"]
        assert at is not None
        if a["status"] in ("pending", "revoke_pending"):
            await self._look(a)
            return
        if a["review_status"] == "dropped":
            state = await at.review_state(ref)
            if state == VOIDED_UID:
                self._set(rid, status="revoked", error=None)
            elif state == ZERO_UID and not a["data"] and (a["uid"] or a["tx_hash"]):
                # written before reviews were signed by the buyer, under the earlier contract: this one cannot void it
                self._set(rid, status="revoke_stuck", looks=0,
                          error="This review was recorded under the earlier contract. The current contract cannot void it")
            elif state == ZERO_UID and not a["data"]:
                # no voucher was ever given for this review, so nothing of it can reach the chain
                self._set(rid, status="skipped", error="This review was dropped. It was not recorded on-chain", looks=0)
            else:
                # the chain has the review, or it may still get it: a voucher is out, and with it perhaps the
                # buyer's signature or a transaction of ours whose fate is not known. Void it, or close the
                # payment before anything lands. Not waited for: whatever arrives afterwards the contract refuses.
                out = await at.void(ref, close=True,
                                    on_sent=lambda h: self._set(rid, status="revoke_pending", revoke_tx=h, looks=0))
                self._set(rid, status="revoked", error=None, **({"revoke_tx": out["tx_hash"]} if out["tx_hash"] else {}))
            return
        provider = self._provider(a["provider_id"])
        if not provider:
            self._set(rid, status="skipped", error="There is no record of the seller")
            return
        ok, why, later = await at.payment_settled(a["payment_tx"], int(a["payment_chain_id"]), a["payer"],
                                                  a["pay_to"], a["token"])
        if not ok:  # not a failure of ours: this payment has nothing on-chain to point at
            if later and int(a["looks"] or 0) + 1 < LATER_LOOKS:  # the node may just be behind: ask again, by the clock
                last = parse_iso(a["updated_at"])
                if int(a["looks"] or 0) == 0 or not last or (self.clock() - last).total_seconds() >= self.later_spacing:
                    self._set(rid, looks=int(a["looks"] or 0) + 1, error=why)
            else:
                self._set(rid, status="skipped", error=why, looks=0)
            return
        if not a["data"] or not a["buyer_sig"]:  # nothing to carry until the buyer has signed
            self._set(rid, status="unsigned", error=None, looks=0)
            return
        try:
            out = await at.attest(ref=ref, data=a["data"], signature=a["buyer_sig"], payer=a["payer"],
                                  nonce=int(a["sig_nonce"]), deadline=int(a["sig_deadline"]), now=self.clock().timestamp(),
                                  on_sent=lambda h: self._set(rid, status="pending", tx_hash=h, looks=0))
        except AttestStale as e:  # nothing was sent: the buyer signs again on a new ticket
            self._set(rid, status="unsigned", buyer_sig=None, error=str(e), looks=0)
            return
        self._set(rid, status="recorded", uid=out["uid"], error=None,
                  **({"tx_hash": out["tx_hash"]} if out["tx_hash"] else {}))

    # ------------------------------------------------------------------ payout hold
    def _refunding(self) -> set[str]:
        """Payments whose money is, or may be, on its way back to the buyer."""
        return {d["invocation_id"] for d in self.db.query(
            "SELECT invocation_id FROM disputes WHERE decision = 'refund' AND status != 'blocked'")}

    def _plan(self, provider_id: str, entries: list[dict[str, Any]]):
        credit = self.credit(provider_id)
        if credit is None:
            return None
        earnings = [Earning(e["invocation_id"], e["net"], parse_iso(e["created_at"]) or self.clock()) for e in entries]
        # a bad review that is held for a human look (a complaint that asks for a refund reads like a payment
        # instruction) keeps its payment back all the same: only credit waits for the operator.
        # A dispute the operator settled for the seller no longer keeps its payment back; the review still counts.
        released = {d["invocation_id"] for d in self.db.query("SELECT invocation_id FROM disputes WHERE decision = 'release'")}
        reviews = [r for r in self._reviews(provider_id, held=True) if r.payment_ref not in released]
        # a refund that is out keeps its payment back even if the review behind it was dropped since
        reviews += [Review(ref, "", "0", 1, self.clock()) for ref in self._refunding()]
        return payout_plan(earnings, credit, reviews, self.clock(), dispute_score=DISPUTE_SCORE)

    def payable(self, provider_id: str, entries: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Of a provider's unsettled ledger entries, those that may be paid out now."""
        plan = self._plan(provider_id, entries)
        if plan is None:
            # the platform's own providers have no hold, but a badly reviewed payment waits for the operator
            # like anyone's, and one that is being refunded is never paid out
            kept = self._refunding() | {
                e["invocation_id"] for e in entries
                if self.bad_review(e["invocation_id"]) and (self.dispute(e["invocation_id"]) or {}).get("decision") != "release"}
            return [e for e in entries if e["invocation_id"] not in kept]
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
                "disputed": [{"invocation_id": e.payment_ref, "amount": e.amount_usd,
                              "refund": (self.dispute(e.payment_ref) or {}).get("status")} for e in plan.disputed]}

    # ------------------------------------------------------------------ disputes (a bad review's payment)
    def dispute(self, invocation_id: str) -> dict[str, Any] | None:
        return self.db.one("SELECT * FROM disputes WHERE invocation_id = ?", (invocation_id,))

    def bad_review(self, invocation_id: str) -> dict[str, Any] | None:
        """The review that keeps this payment back, if there is one (held ones count, dropped ones do not)."""
        return self.db.one("SELECT * FROM reviews WHERE invocation_id = ? AND status IN ('recorded', 'held') "
                           "AND score <= ?", (invocation_id, DISPUTE_SCORE))

    def open_disputes(self) -> list[dict[str, Any]]:
        """Payments the operator has to settle: kept back by a bad review, or with a refund that is not finished."""
        rows = self.db.query(
            "SELECT l.invocation_id, l.provider_id, l.agent_id, l.gross, l.net, l.created_at AS paid_at, "
            "r.id AS review_id, r.score, r.reason, r.status AS review_status, r.created_at AS reviewed_at, "
            "d.decision, d.status AS dispute_status, d.error, d.decision_id "
            "FROM ledger l LEFT JOIN reviews r ON r.invocation_id = l.invocation_id AND r.status IN ('recorded', 'held') "
            "AND r.score <= ? LEFT JOIN disputes d ON d.invocation_id = l.invocation_id "
            "WHERE l.status IN ('unsettled', 'rail') AND ((r.id IS NOT NULL AND (d.decision IS NULL OR d.decision != 'release')) "
            "OR (d.decision = 'refund' AND d.status != 'blocked')) ORDER BY l.created_at", (DISPUTE_SCORE,))
        return [{**r, "refund_usd": r["gross"]} for r in rows]

    def note_dispute(self, invocation_id: str, decision: str, status: str, *, by: str | None = None,
                     **fields: Any) -> dict[str, Any]:
        """Write the operator's decision, or how its refund went. The first write for a payment creates the row."""
        values = {"decision": decision, "status": status, "updated_at": iso_now(), **fields}
        if self.dispute(invocation_id):
            if by:  # a new decision by a person, not the follow-up of an earlier one
                values.update(decided_by=by, decided_at=iso_now())
            self.db.update("disputes", "invocation_id", invocation_id, values)
        else:
            self.db.insert("disputes", {"invocation_id": invocation_id, "decided_by": by, "decided_at": iso_now(), **values})
        return self.dispute(invocation_id)  # type: ignore[return-value]

    def release_dispute(self, invocation_id: str, by: str) -> tuple[int, dict[str, Any]]:
        """The operator finds for the seller: the payment follows the normal hold again. Call it through
        ``Market.release_disputed``, which holds the lock refunds and settlements run under."""
        entry = self.db.one("SELECT status FROM ledger WHERE invocation_id = ?", (invocation_id,))
        if not entry or not self.bad_review(invocation_id):
            return 404, {"error": "no_dispute", "message": "This payment is not held back by a bad review"}
        d = self.dispute(invocation_id)
        if d and d["decision"] == "release":
            return 200, d
        if entry["status"] not in ("unsettled", "rail") or (d and d["status"] != "blocked"):
            # a refund was sent, or may have been: the money cannot go to the seller as well
            return 409, {"error": "refund_in_progress", "dispute": d,
                         "message": "A refund of this payment was sent, or its outcome still has to be checked"}
        return 200, self.note_dispute(invocation_id, "release", "done", by=by, error=None)
