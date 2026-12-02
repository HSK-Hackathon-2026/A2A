"""Signatures the guarded wallets made for HSP orders, and the rules that keep one order from being paid twice.

Ported from the record files of ``scripts/hsp-mcp-pay.py`` (one JSON file per order) to the guard's SQLite file,
one row per signature. The rules are the same:

1. A signature stays usable until its deadline (``validBefore``, HSP QA: one hour) and the server may hold it, so a
   wallet never makes a second one while one may still be used (``live_signature``).
2. The deadline is written down *before* the wallet signs (``note_signing``: ``signing_until``). Only the payment run
   itself clears ``signing_until`` when it ends in order (``finish``); a crash leaves it standing.
3. "HSP says settled" alone does not release the wallet. A signature stops counting when its deadline plus a margin
   for clock differences has passed, or when the chain shows its EIP-3009 nonce used: in a finalized block, or in the
   node's newest view while the payment is over (settled under our team name and the run ended in order). A newest-
   view mark is provisional: asked again on every refresh and dropped when the chain no longer shows it.
4. A nonce spent on chain while the payment is not settled blocks new purchases (``paid_but_open``): money probably
   moved for a result nobody has collected.
"""
from __future__ import annotations

from datetime import timedelta
from decimal import Decimal, InvalidOperation
from typing import Any

from hspkit.auto_pay import ChainView
from hspkit.canonical import to_decimal
from hspkit.db import Database
from hspkit.hsp_mcp_pay import CLOCK_MARGIN_SEC
from hspkit.util import iso, iso_now, now


def _deadline(value: Any) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) else 0


def _over(r: dict[str, Any]) -> bool:
    """The payment is over as far as the guard knows: settled under our team name, and the run that signed ended
    in order (a run that died after signing leaves signing_until)."""
    return r.get("outcome") == "settled" and r.get("attribution_verified") == 1 and not r.get("signing_until")


def _spent(r: dict[str, Any]) -> bool:
    """May this signature be left out of the wait? Yes when the chain showed its nonce spent in a block it will not
    take back; a mark from the newest blocks counts only while the payment is over."""
    seen = r.get("authorization_seen")
    return seen == "finalized" or (seen == "latest" and _over(r))


class SignatureBook:
    def __init__(self, db: Database):
        self.db = db

    def _rows(self, payer: str) -> list[dict[str, Any]]:
        return self.db.query("SELECT * FROM signatures WHERE lower(payer) = lower(?) ORDER BY id", (payer,))

    def for_decision(self, decision_id: str) -> list[dict[str, Any]]:
        return self.db.query("SELECT * FROM signatures WHERE decision_id = ? ORDER BY id", (decision_id,))

    # ------------------------------------------------------------------ writing
    def note_signing(self, *, wallet_id: str, payer: str, flow_id: str, decision_id: str | None, deadline: int,
                     meta: dict[str, Any]) -> int:
        """Written right before the wallet signs. ``meta``: nonce, token (contract), chain_id, protocol,
        amount_token — what a later refresh asks the chain about."""
        return self.db.insert("signatures", {
            "wallet_id": wallet_id, "payer": payer, "flow_id": flow_id, "decision_id": decision_id,
            "nonce": meta.get("nonce"), "token": meta.get("token"), "chain_id": meta.get("chain_id"),
            "protocol": meta.get("protocol"), "amount_token": meta.get("amount_token"), "signing_until": int(deadline),
            "signed_until": None, "outcome": None, "attribution_verified": None, "created_at": iso_now(),
            "updated_at": iso_now()})

    def finish(self, sig_id: int, *, outcome: str, signed_until: int | None, attribution_verified: bool | None) -> None:
        """The payment run ended in order: its result says whether the signature left the wallet, so the note made
        before signing is no longer needed. A deadline already written down is never lowered."""
        r = self.db.one("SELECT signed_until, signing_until FROM signatures WHERE id = ?", (sig_id,))
        if not r:
            return
        until = max(_deadline(r["signed_until"]), _deadline(r["signing_until"]), _deadline(signed_until)) or None
        self.db.update("signatures", "id", sig_id, {
            "outcome": outcome, "signed_until": until, "signing_until": None,
            "attribution_verified": None if attribution_verified is None else int(attribution_verified),
            "updated_at": iso_now()})

    def set_outcome(self, decision_id: str, outcome: str, attribution_verified: bool | None) -> None:
        """A later status query resolved the payment (reconcile). ``signing_until`` is left alone: a query knows
        nothing about whether the signing run ended in order."""
        self.db.execute("UPDATE signatures SET outcome = ?, attribution_verified = ?, updated_at = ? WHERE decision_id = ?",
                        (outcome, None if attribution_verified is None else int(attribution_verified), iso_now(),
                         decision_id))

    def settle_spent(self, decision_id: str) -> None:
        """The chain, not HSP, closed this payment: only the signatures it shows used in a finalized block count as
        settled. Another signature of the same order that is still out stays out (and keeps the wallet waiting)."""
        self.db.execute("UPDATE signatures SET outcome = 'settled', updated_at = ? WHERE decision_id = ? "
                        "AND authorization_seen = 'finalized'", (iso_now(), decision_id))

    # ------------------------------------------------------------------ the rules
    def live_signature(self, payer: str) -> int | None:
        """Latest deadline of a signature this payer may still have out, over all its orders."""
        latest = 0
        for r in self._rows(payer):
            if _spent(r):
                continue
            latest = max(latest, _deadline(r["signed_until"]), _deadline(r["signing_until"]))
        return latest or None

    def seconds_left(self, payer: str) -> int:
        """How long a new signature must wait (0: none may be out)."""
        until = self.live_signature(payer)
        return max(0, (until or 0) + CLOCK_MARGIN_SEC - int(now().timestamp()))

    def dead(self, r: dict[str, Any]) -> bool:
        return max(_deadline(r["signed_until"]), _deadline(r["signing_until"])) + CLOCK_MARGIN_SEC <= int(now().timestamp())

    async def refresh_spent(self, view: ChainView, payer: str, chain_id: int) -> int:
        """Ask the chain about this payer's signatures that may still be out. Returns how many were newly found spent.
        No answer changes nothing."""
        if await view.chain_id() != chain_id:  # another chain's node would answer about another token
            return 0
        found = 0
        for r in self._rows(payer):
            provisional = r["authorization_seen"] == "latest"
            if r["authorization_seen"] == "finalized":
                continue
            if not (r["nonce"] and r["token"] and r["chain_id"] == chain_id and r["protocol"] == "eip3009"):
                continue
            if self.dead(r):
                continue
            final = await view.authorization_used(r["token"], payer, r["nonce"], "finalized")
            if final is True:
                self.mark_seen(r["id"], "finalized")
                found += not provisional
                continue
            newest = await view.authorization_used(r["token"], payer, r["nonce"], "latest") if _over(r) else False
            if newest is True and not provisional:
                self.mark_seen(r["id"], "latest")
                found += 1
            elif provisional and newest is False:
                # the chain no longer shows it spent, or the payment is no longer over: the signature is out again
                self.db.update("signatures", "id", r["id"], {"authorization_seen": None, "authorization_checked_at": None,
                                                             "updated_at": iso_now()})
        return found

    def mark_seen(self, sig_id: int, seen: str) -> None:
        self.db.update("signatures", "id", sig_id, {"authorization_seen": seen, "authorization_checked_at": iso_now(),
                                                    "updated_at": iso_now()})

    def spent_24h(self, payer: str, but_nonce: str = "") -> Decimal:
        """What this wallet signed for in the last 24 hours, whether or not the payment went through: the limit of
        the self-custody payer is on what left the wallet's hands. Shown next to the guard's own spend ledger."""
        since = iso(now() - timedelta(hours=24))
        total = Decimal(0)
        for r in self.db.query("SELECT nonce, amount_token FROM signatures WHERE lower(payer) = lower(?) AND created_at >= ?",
                               (payer, since)):
            if but_nonce and r["nonce"] == but_nonce:
                continue
            try:
                total += to_decimal(r["amount_token"] or 0)
            except (InvalidOperation, ValueError):
                continue
        return total

    def paid_but_open(self, payer: str) -> list[str]:
        """Orders whose signature the chain shows as spent while the payment is not settled."""
        return [r["flow_id"] for r in self._rows(payer)
                if r["authorization_seen"] and r["outcome"] != "settled"]

    def live_payers(self) -> list[str]:
        """Payers with a signature that may still be out (what a periodic refresh asks the chain about)."""
        cutoff = int(now().timestamp()) - CLOCK_MARGIN_SEC
        return [r["payer"] for r in self.db.query(
            "SELECT DISTINCT payer FROM signatures WHERE (authorization_seen IS NULL OR authorization_seen = 'latest') "
            "AND (COALESCE(signed_until, 0) > ? OR COALESCE(signing_until, 0) > ?)", (cutoff, cutoff))]
