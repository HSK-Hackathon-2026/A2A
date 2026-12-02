"""Paying a market call through HSP's Agentic Payment MCP server — the market's only payment rail.

The market is the merchant. For one call it creates the HSP order, and it runs the seller's agent only after HSP
itself reports the payment of that order: from the wallet the order names, to our address, in the token and on the
chain we asked for, for the amount we quoted, credited to our team. Who pays does not matter here: an account's
custodial wallet through the Spend Guard, or a self-custody wallet with ``scripts/hsp-mcp-pay.py --flow <flow_id>``
(pre-signature checks, one live signature per wallet). The market never sees a buyer's key.

    POST /api/v1/agents/{id}/invoke          {input, payer?}            → 402 + the order to pay
    POST /api/v1/agents/{id}/invoke          X-HSP-Payment: <inv id>    → the result, once HSP has the payment
    POST /api/v1/agents/{id}/hsp-order       {input, payer?}            → the same order (alias)
    POST /api/v1/invocations/{id}/redeem                                → the same result (alias)

Rules: a paid call needs an account; one account pays from one wallet (the first it names, kept once it has paid);
a seller cannot buy its own agent; an account can have only a few unpaid orders open.

Where the money goes: to ``rail.pay_to``. When the guard holds that address's key (the default: the market's own
treasury), a failed run is refunded and sellers are paid out automatically. Otherwise a sale's ledger entry waits
as "rail" until the operator has moved the money and says so, and a failed run is listed for the operator
(``attention``).
"""
from __future__ import annotations

import asyncio
import logging
import re
import time
from collections.abc import Callable
from datetime import timedelta
from typing import Any

from fastapi import HTTPException
from hspkit.canonical import fmt_amount, to_decimal
from hspkit.db import Database, dumps, loads
from hspkit.hsp_mcp import HspMcpError
from hspkit.hsp_mcp_checks import HSP_QA_TOOL_PINS, check_tools
from hspkit.hsp_mcp_pay import cart_mandate
from hspkit.hsp_status import meets_confirmation
from hspkit.rail import RailConfig
from hspkit.util import iso, iso_now, new_id, now
from hspkit.x402 import request_fingerprint

from .agents.builtin import AgentInputError
from .http_agent import HttpAgentError
from .market import AgentRunError, Market

log = logging.getLogger("agent_market.mcp_rail")
RAIL = "hsp-mcp"
MAX_OPEN_ORDERS = 5  # unpaid orders one account may have open: each one is an order at HSP
# after an order's own expiry, how long a payment of it can still land: a signature made just before the expiry stays
# valid for up to an hour (the guard's longest signature validity), plus a margin for HSP's confirmation
LATE_PAYMENT_SEC = 3600 + 600
SWEEP_BATCH = 50  # orders asked at HSP per sweep round (least recently asked first)
PAYERS_TABLE = """
CREATE TABLE IF NOT EXISTS mcp_payers (
  user_id TEXT PRIMARY KEY,
  payer TEXT NOT NULL UNIQUE,
  created_at TEXT
)"""
CLAIMS_TABLE = """
CREATE TABLE IF NOT EXISTS mcp_claims (
  user_id TEXT PRIMARY KEY,
  payer TEXT NOT NULL,
  created_at TEXT
)"""
ADDRESS = re.compile(r"0x[0-9a-fA-F]{40}")
TX_HASH = re.compile(r"0x[0-9a-fA-F]{64}")
ORDERS_TABLE = """
CREATE TABLE IF NOT EXISTS mcp_orders (
  flow_id TEXT PRIMARY KEY,
  invocation_id TEXT NOT NULL UNIQUE,
  user_id TEXT NOT NULL,
  payer TEXT NOT NULL,
  amount_usd TEXT NOT NULL,
  pay_to TEXT NOT NULL,
  merchant TEXT NOT NULL,
  network TEXT NOT NULL,
  coin TEXT NOT NULL,
  chain_id INTEGER NOT NULL,
  token TEXT NOT NULL,
  status TEXT NOT NULL,
  hsp_status TEXT,
  tx_hash TEXT,
  created_at TEXT,
  updated_at TEXT
)"""
# columns added after the first release of the rail (old data directories get them on start)
ORDER_COLUMNS = (("attribution_verified", "INTEGER"), ("expires_at", "TEXT"), ("payment_url", "TEXT"),
                 ("paid_at", "TEXT"), ("released_at", "TEXT"), ("checked_at", "REAL"))
# mcp_orders.status: open → paid (HSP reported the payment of this order), or closed for good: expired (nobody paid
# it within its time and a signature's lifetime), failed (HSP reported payment-failed), mismatch (HSP reports a
# payment that is not this order's, e.g. from another wallet: the operator's, see attention()), unanswered (HSP
# stopped answering about it before it said "not paid" or "failed": also the operator's, see _unanswered())
ACCOUNT_REQUIRED = {"error": "account_required",
                    "message": "Paid calls need an account: sign in, or send a Bearer API token with the pay scope"}


def _same(a: Any, b: Any) -> bool:
    return isinstance(a, str) and isinstance(b, str) and a != "" and a.lower() == b.lower()


class McpRail:
    def __init__(self, db: Database, market: Market, rail: RailConfig, *, ttl_min: int = 30):
        self.db, self.market, self.cfg, self.ttl_min = db, market, rail, ttl_min
        # what the start-up probe saw (None: not asked yet). An unreachable HSP only fails paid calls.
        self.reachable: bool | None = None
        self.tools_pinned: bool | None = None
        # flow_id → what the Spend Guard did with that order: "signed" (a signature for it exists), "refused" (every
        # payment decision for it ended blocked, rejected, failed or unapproved, with no signature), "pending", or
        # None (the guard was never asked). Set by the host; used only by the open-order cap.
        self.guard_state: Callable[[str], str | None] | None = None
        db.execute(ORDERS_TABLE)
        db.execute(PAYERS_TABLE)
        db.execute(CLAIMS_TABLE)
        have = {c["name"] for c in db.query("PRAGMA table_info(mcp_orders)")}
        for name, kind in ORDER_COLUMNS:
            if name not in have:
                db.execute(f"ALTER TABLE mcp_orders ADD COLUMN {name} {kind}")
        db.execute("CREATE INDEX IF NOT EXISTS idx_mcp_orders_user ON mcp_orders(user_id, status)")
        # unpaid calls of the gateway sandbox's paywall (earlier releases) can never be paid now: close them
        db.execute("UPDATE invocations SET status = 'expired', completed_at = ? WHERE status = 'payment_required' "
                   "AND id NOT IN (SELECT invocation_id FROM mcp_orders)", (iso_now(),))

    @property
    def merchant(self) -> str:
        return self.cfg.merchant

    @property
    def pay_to(self) -> str | None:
        return self.cfg.pay_to

    @property
    def token(self):  # noqa: ANN201 - hspkit.networks.Token
        return self.cfg.token

    @property
    def confirmation(self) -> str:
        return self.cfg.confirmation

    async def probe(self) -> None:
        """Ask HSP for its tools (at start-up in the background, and again from housekeeping while it is not
        reachable): ``reachable`` and, on the QA server, whether the tool definitions are still the reviewed
        ones. Nothing depends on the answer to start."""
        was = self.reachable
        try:
            async with self.cfg.client() as c:
                tools = await c.list_tools()
        except Exception as e:  # noqa: BLE001 - HspMcpError, or a proxy or TLS problem: "not reachable" all the same
            self.reachable = False
            if was is not False:  # said once, not on every retry
                log.warning("HSP MCP server not reachable (%s): paid calls answer hsp_unreachable until it is", e)
            return
        self.reachable = True
        if was is False:
            log.info("HSP MCP server reachable again")
        if self.cfg.is_qa:
            (pinned,) = check_tools(tools, HSP_QA_TOOL_PINS)
            self.tools_pinned = pinned.ok
            if not pinned.ok:
                log.warning("HSP MCP tool definitions changed: %s", pinned.detail)

    def _unreachable(self, e: Exception, what: str) -> tuple[int, dict[str, Any]]:
        if not isinstance(e, HspMcpError) or e.kind != "tool":
            self.reachable = False
        return 502, {"error": "hsp_unreachable", "message": f"{what}: {e}"}

    # ------------------------------------------------------------------ order
    def bound_payer(self, user_id: str) -> str | None:
        """The paying wallet this account is tied to: the one it named first (or has paid from)."""
        row = (self.db.one("SELECT payer FROM mcp_claims WHERE user_id = ?", (user_id,))
               or self.db.one("SELECT payer FROM mcp_payers WHERE user_id = ?", (user_id,))
               or self.db.one("SELECT payer FROM mcp_orders WHERE user_id = ? ORDER BY created_at, rowid LIMIT 1",
                              (user_id,)))
        return row["payer"] if row else None

    async def create(self, user: dict[str, Any] | None, agent_id: str, input_: Any, payer: Any = None, *,
                     client: str = "api", consumer: str | None = None) -> tuple[int, dict[str, Any]]:
        """Quote one call and open its HSP order. Nothing is run and nothing is paid yet. ``payer`` omitted: the
        account's custodial wallet (the Spend Guard pays)."""
        m = self.market
        a = m.agent(agent_id)
        if a["status"] != "active":
            raise HTTPException(409, "This agent is disabled")
        if not user:
            return 401, dict(ACCOUNT_REQUIRED)
        if payer is None or payer == "":
            payer = user.get("wallet_address")
            if not payer:
                return 400, {"error": "payer_required", "message": "Name the paying wallet (payer): this account has no wallet"}
        if not isinstance(payer, str) or not ADDRESS.fullmatch(payer):
            raise HTTPException(400, "payer must be the address of the paying wallet (0x and 40 hex characters)")
        if not self.pay_to:
            return 503, {"error": "rail_not_ready", "message": "The market's receiving address is not set up yet"}
        if a.get("owner_user_id") == user["id"]:
            # a seller paying itself would make its own sales, reviews and credit
            return 403, {"error": "own_agent", "message": "You cannot buy your own agent"}
        # one account, one paying wallet: reviews and credit count payers, and a wallet per order would be a crowd
        # of one. The account stays with the wallet it names first (mcp_claims, written below before anything is
        # awaited, so two orders sent at once cannot name two wallets). A wallet becomes an account's only when
        # it has paid for one of that account's orders (redeem writes mcp_payers): an address is public, and
        # naming someone else's in an unpaid order must not lock its owner out.
        bound = self.bound_payer(user["id"])
        taken = self.db.one("SELECT user_id FROM mcp_payers WHERE lower(payer) = lower(?)", (payer,))
        if bound and not _same(bound, payer):
            return 409, {"error": "payer_mismatch", "bound_payer": bound,
                         "message": "This account can order only with the paying wallet it used first"}
        if taken and taken["user_id"] != user["id"]:
            return 409, {"error": "payer_mismatch", "message": "Another account has already paid from this wallet"}
        self.expire_stale()
        if self.open_orders(user["id"]) >= MAX_OPEN_ORDERS:
            return 429, {"error": "too_many_open_orders",
                         "message": f"This account has {MAX_OPEN_ORDERS} unpaid orders. Pay them or wait for them to expire"}
        input_ = m.validate_input(a, input_)
        q = m.quote(a, input_)
        if m.reputation:  # a seller cannot ask more per call than its credit tier allows (its listed price)
            cap = m.reputation.price_check(a["provider_id"], q["base"])
            if cap is not None and not cap.ok:
                return 403, {"error": "over_credit_cap", "code": cap.code,
                             "message": f"The price is over the ceiling for the seller's credit tier ({cap.detail})",
                             "credit": m.reputation.credit_view(a["provider_id"])}
        amount = fmt_amount(to_decimal(q["base"]) + to_decimal(q.get("fee", "0")))
        inv_id = new_id("inv")
        expires = now() + timedelta(minutes=self.ttl_min)
        cart = cart_mandate(order_id=inv_id, payment_request_id=f"pr-{inv_id}", label=f"{a['name']} — 1 call",
                            amount_usd=amount, token=self.token, cart_expiry=expires)
        self.db.execute("INSERT OR IGNORE INTO mcp_claims (user_id, payer, created_at) VALUES (?, ?, ?)",
                        (user["id"], payer, iso_now()))
        try:
            async with self.cfg.client() as c:
                created = await c.create_order(self.merchant, self.pay_to, cart)
        except HspMcpError as e:
            if e.kind == "tool":
                return 502, {"error": "hsp_order_refused", "message": f"HSP refused the order: {e}"}
            return self._unreachable(e, "Could not create the order at HSP")
        except Exception as e:  # noqa: BLE001 - proxy / TLS failures: nothing was ordered
            return self._unreachable(e, "Could not create the order at HSP")
        self.reachable = True
        flow_id = created.get("flow_id") if isinstance(created, dict) else None
        if not isinstance(flow_id, str) or not flow_id:
            return 502, {"error": "hsp_bad_answer", "message": "HSP returned no order ID"}
        self.db.insert("invocations", {
            "id": inv_id, "agent_id": agent_id, "consumer": consumer or user.get("username"), "client": client,
            "input": dumps(input_), "input_hash": request_fingerprint(agent_id, input_), "quote": dumps(q),
            "amount": amount, "payment_id": inv_id, "flow_id": flow_id, "status": "payment_required",
            "user_id": user["id"], "created_at": iso_now()})
        self.db.insert("mcp_orders", {
            "flow_id": flow_id, "invocation_id": inv_id, "user_id": user["id"], "payer": payer, "amount_usd": amount,
            "pay_to": self.pay_to, "merchant": self.merchant, "network": self.token.network, "coin": self.token.coin,
            "chain_id": self.token.chain_id, "token": self.token.contract, "status": "open",
            "expires_at": iso(expires), "payment_url": created.get("payment_url"),
            "created_at": iso_now(), "updated_at": iso_now()})
        return 402, {"error": "payment_required", "rail": RAIL, "invocation_id": inv_id, "payment_id": inv_id,
                     "flow_id": flow_id, "payment_url": created.get("payment_url"), "merchant_name": self.merchant,
                     "pay_to": self.pay_to, "amount_usd": amount, "payer": payer, "network": self.token.network,
                     "coin": self.token.coin, "chain_id": self.token.chain_id, "token": self.token.contract,
                     "expires_at": iso(expires), "confirmation": self.confirmation,
                     "agent": {"id": agent_id, "name": a["name"]}, "quote": q,
                     "pay_with": (f'scripts/hsp-mcp-pay.py --flow {flow_id} --merchant "{self.merchant}" '
                                  f"--pay-to {self.pay_to} --amount {amount} --network {self.token.network} "
                                  f"--coin {self.token.coin} --payer {payer}")}

    def order(self, invocation_id: str) -> dict[str, Any] | None:
        return self.db.one("SELECT * FROM mcp_orders WHERE invocation_id = ?", (invocation_id,))

    def find(self, payment_id: str) -> str | None:
        """The invocation a payment id names: the invocation id itself, or ``hsp-mcp:<flow_id>``."""
        if payment_id.startswith(f"{RAIL}:"):
            row = self.db.one("SELECT invocation_id FROM mcp_orders WHERE flow_id = ?", (payment_id[len(RAIL) + 1:],))
            return row["invocation_id"] if row else None
        row = self.db.one("SELECT invocation_id FROM mcp_orders WHERE invocation_id = ?", (payment_id,))
        if row:
            return row["invocation_id"]
        row = self.db.one("SELECT id FROM invocations WHERE payment_id = ?", (payment_id,))
        return row["id"] if row and self.order(row["id"]) else None

    def open_orders(self, user_id: str) -> int:
        """Unpaid orders of this account that someone may still pay. Not counted: orders the Spend Guard refused
        before any signature (policy, seller rules, chain checks, an approval that never came), and orders the
        client walked away from before asking the guard at all (``release``) — nothing can pay those any more
        unless the guard is asked again, which then counts them again. The orders themselves stay open (the sweep
        still asks HSP about them until their time is over)."""
        rows = self.db.query(
            "SELECT o.flow_id, o.released_at FROM mcp_orders o JOIN invocations i ON i.id = o.invocation_id "
            "WHERE o.user_id = ? AND o.status = 'open' AND i.status = 'payment_required'", (user_id,))
        n = 0
        for r in rows:
            state = self.guard_state(r["flow_id"]) if self.guard_state else None
            if state == "refused" or (state is None and r.get("released_at")):
                continue
            n += 1
        return n

    def release(self, invocation_id: str) -> None:
        """The paying client gave up on this order before asking the guard (e.g. its price cap): it stops counting
        against the open-order cap. Nothing else changes; a payment of it would still be honoured."""
        self.db.execute("UPDATE mcp_orders SET released_at = ? WHERE invocation_id = ? AND status = 'open'",
                        (iso_now(), invocation_id))

    def expire_stale(self) -> int:
        """Unpaid orders past their time stop counting as open. A late payment can still be redeemed (redeem
        asks HSP whatever the invocation says) until the sweep refunds it."""
        cutoff = iso(now() - timedelta(minutes=self.ttl_min + 60))  # the order's time plus a signature's lifetime
        return self.db.execute(
            "UPDATE invocations SET status = 'expired', completed_at = ? WHERE status = 'payment_required' "
            "AND created_at <= ? AND id IN (SELECT invocation_id FROM mcp_orders WHERE status = 'open')",
            (iso_now(), cutoff))

    def attention(self) -> list[dict[str, Any]]:
        """What the operator has to look at: paid calls that failed or were never collected and whose refund did
        not go out by itself, runs that were cut off, orders closed without knowing whether money moved for them
        (mismatch, unanswered), and sales whose money has not been moved to the treasury."""
        rows = self.db.query(
            "SELECT o.flow_id, o.invocation_id, o.payer, o.amount_usd, o.network, o.coin, o.tx_hash, "
            "o.status AS order_status, o.hsp_status, i.status AS call_status, i.error, i.refund, i.agent_id, "
            "i.created_at, l.status AS ledger_status FROM mcp_orders o JOIN invocations i ON i.id = o.invocation_id "
            "LEFT JOIN ledger l ON l.invocation_id = i.id "
            "WHERE (o.status = 'paid' AND i.status IN ('failed', 'running', 'unredeemed', 'refund_failed')) "
            "OR o.status IN ('mismatch', 'unanswered') OR l.status = 'rail' ORDER BY i.created_at")
        return [{**r, "refund": loads(r.get("refund"), None)} for r in rows]

    # ------------------------------------------------------------------ payment
    def _why_not_paid(self, o: dict[str, Any], answer: dict[str, Any]) -> str | None:
        """None when HSP's answer is the payment of exactly this order. Every field is compared with what we
        wrote down when the order was made, never with what the buyer sends now."""
        pay = answer.get("payment") if isinstance(answer.get("payment"), dict) else {}
        status = answer.get("status")
        if answer.get("flow_id") != o["flow_id"]:
            return "The answer is for another order"
        if answer.get("attribution_verified") is not True or answer.get("merchant_name") != o["merchant"]:
            return "This payment is not recorded under our team name"
        if not meets_confirmation(status, self.confirmation):
            return f"The payment is not confirmed yet ({status})"
        if not _same(pay.get("payer_address"), o["payer"]):
            return "The payment did not come from the wallet named in the order"
        if not _same(pay.get("to_pay_address"), o["pay_to"]):
            return "The recipient address differs"
        if not _same(pay.get("token_address"), o["token"]) or pay.get("chain") != f"eip155:{o['chain_id']}":
            return "The token or chain is not the agreed one"
        # usd_amount is the order's own total: it says what was asked for, not what moved. What moved is "amount",
        # the on-chain authorized token amount (already scaled by the token's decimals). Both are checked; the
        # token is a dollar stablecoin, so its amount is compared with the quote in dollars.
        try:
            asked, moved = to_decimal(pay.get("usd_amount")), to_decimal(pay.get("amount"))
        except (ValueError, TypeError, ArithmeticError):
            return "The payment amount cannot be read"
        if asked < to_decimal(o["amount_usd"]) or moved < to_decimal(o["amount_usd"]):
            return f"The payment amount is too low (${fmt_amount(min(asked, moved))} / ${o['amount_usd']})"
        if not isinstance(pay.get("tx_signature"), str) or not TX_HASH.fullmatch(pay["tx_signature"]):
            return "The payment has no transaction hash"
        return None

    async def _query(self, o: dict[str, Any]) -> dict[str, Any]:
        async with self.cfg.client() as c:
            answer = await c.query_payment(self.merchant, flow_id=o["flow_id"])
        self.reachable = True
        return answer if isinstance(answer, dict) else {}

    def receipt(self, o: dict[str, Any], status: str | None = None) -> dict[str, Any]:
        """The call's receipt: the HSP payment of its order, with the explorer link of the settlement transaction."""
        return {"rail": RAIL, "payment_id": o["invocation_id"], "flow_id": o["flow_id"], "tx_hash": o.get("tx_hash"),
                "chain_id": o["chain_id"], "network": o["network"], "token": o["coin"], "amount": o["amount_usd"],
                "currency": "USD", "payer": o["payer"], "pay_to": o["pay_to"], "merchant": o["merchant"],
                "status": status or o.get("hsp_status"), "paid_at": o.get("paid_at"),
                "explorer_url": self.cfg.tx_url(o.get("tx_hash"))}

    def _mark_paid(self, o: dict[str, Any], answer: dict[str, Any]) -> dict[str, Any]:
        tx = answer["payment"]["tx_signature"]
        self.db.update("mcp_orders", "flow_id", o["flow_id"], {
            "status": "paid", "tx_hash": tx, "hsp_status": answer.get("status"), "attribution_verified": 1,
            "paid_at": o.get("paid_at") or iso_now(), "updated_at": iso_now()})
        # the wallet has paid for this account's order: it is this account's from now on (the first to pay keeps it)
        self.db.execute("INSERT OR IGNORE INTO mcp_payers (user_id, payer, created_at) VALUES (?, ?, ?)",
                        (o["user_id"], o["payer"].lower(), iso_now()))  # one spelling: the column is unique by text
        return self.order(o["invocation_id"])  # type: ignore[return-value]

    async def redeem(self, user: dict[str, Any] | None, invocation_id: str, *,
                     input_hash: str | None = None) -> tuple[int, dict[str, Any]]:
        """Hand over the result of a call paid through HSP. Run once: a second ask gets the stored result.
        ``input_hash``: the fingerprint of the request repeated with the payment id (it must be the paid one)."""
        if not user:
            return 401, dict(ACCOUNT_REQUIRED)
        m, o = self.market, self.order(invocation_id)
        if not o or o["user_id"] != user["id"]:
            return 404, {"error": "unknown_order", "message": "This is not an HSP order this account created"}
        lock = m._locks.setdefault(invocation_id, asyncio.Lock())
        async with lock:
            inv = m.invocation(invocation_id)
            assert inv
            if input_hash is not None and inv.get("input_hash") and inv["input_hash"] != input_hash:
                return 409, {"error": "input_mismatch", "invocation_id": invocation_id,
                             "message": "The input differs from the input fixed at payment"}
            a = m.agent(inv["agent_id"])
            if inv["status"] == "succeeded":
                return 200, m._result_body(a, inv)
            refund = inv.get("refund") or {}
            if inv["status"] in ("unredeemed", "refunded") and refund.get("reason") == "unredeemed":
                return 409, {"error": "not_collected", "invocation_id": invocation_id, "refund": refund,
                             "receipt": inv.get("receipt"),
                             "message": "The result was not collected in time after payment; the payment is refunded"}
            # "running" with the payment already checked: the process stopped in the middle of the run. The lock
            # is ours again, so the run is simply done again; the payment is not asked for twice.
            resumed = inv["status"] == "running" and o["status"] == "paid"
            if inv["status"] not in ("payment_required", "expired") and not resumed:
                return 502, {"error": "agent_failed", "message": inv.get("error"), "invocation_id": invocation_id,
                             "refund": inv.get("refund"), "receipt": inv.get("receipt")}
            if not resumed:
                try:
                    answer = await self._query(o)
                except Exception as e:  # noqa: BLE001 - HspMcpError, or a proxy failure: not known, not refused
                    return self._unreachable(e, "Could not check the payment with HSP")
                why = self._why_not_paid(o, answer)
                self.db.update("mcp_orders", "flow_id", o["flow_id"], {"hsp_status": answer.get("status"),
                                                                       "updated_at": iso_now()})
                if why:
                    return 402, {"error": "payment_not_confirmed", "message": why, "invocation_id": invocation_id,
                                 "flow_id": o["flow_id"], "hsp_status": answer.get("status")}
                o = self._mark_paid(o, answer)
            receipt = self.receipt(o)
            self.db.update("invocations", "id", invocation_id, {"status": "running", "paid_at": o.get("paid_at") or iso_now(),
                                                                "receipt": dumps(receipt)})
            t0 = time.time()
            try:
                result = await m._execute(a, invocation_id, inv["input"])
            except (AgentRunError, AgentInputError, HttpAgentError) as e:
                return await self._failed(a, o, receipt, str(e), t0)
            except Exception:  # noqa: BLE001  (what went wrong inside is for our log, not for the caller)
                log.exception("agent %s crashed", a["id"])
                return await self._failed(a, o, receipt, "Internal error while running the agent", t0)
            ms, q = int((time.time() - t0) * 1000), inv["quote"] or {}
            self.db.update("invocations", "id", invocation_id, {
                "status": "succeeded", "result": dumps(result), "duration_ms": ms, "receipt": dumps(receipt),
                "completed_at": iso_now()})
            self.db.execute("UPDATE agents SET calls = calls + 1, successes = successes + 1, total_ms = total_ms + ?, "
                            "revenue_usd = ? WHERE id = ?",
                            (ms, fmt_amount(to_decimal(a["revenue_usd"] or 0) + to_decimal(q.get("base", "0"))), a["id"]))
            # the money is at our address: paid out by settlement when the guard holds that address's key, else
            # it waits as "rail" until the operator has moved it to the treasury settlements are paid from
            self.db.insert("ledger", {"invocation_id": invocation_id, "provider_id": a["provider_id"], "agent_id": a["id"],
                                      "gross": o["amount_usd"], "fee": q.get("fee", "0"), "net": q.get("base", o["amount_usd"]),
                                      "status": "unsettled" if m.custodial else "rail", "created_at": iso_now()},
                           or_replace=True)
            return 200, m._result_body(a, m.invocation(invocation_id))  # type: ignore[arg-type]

    async def _failed(self, a: dict[str, Any], o: dict[str, Any], receipt: dict[str, Any], error: str,
                      t0: float) -> tuple[int, dict[str, Any]]:
        ms, inv_id = int((time.time() - t0) * 1000), o["invocation_id"]
        # the refund is marked as on its way in the same write that says "failed": while it is being sent the call
        # is not one the operator may mark as refunded by hand (Market.mark_refund_sent)
        self.db.update("invocations", "id", inv_id, {
            "status": "failed", "error": error, "duration_ms": ms, "receipt": dumps(receipt), "completed_at": iso_now(),
            "refund": dumps({"status": "sending", "amount": o["amount_usd"], "reason": "agent_failed"})})
        self.db.execute("UPDATE agents SET calls = calls + 1, failures = failures + 1, total_ms = total_ms + ? WHERE id = ?",
                        (ms, a["id"]))
        status, refund = await self.market.refund_call(o, reason="agent_failed",
                                                       memo=f"Automatic refund, agent failed {inv_id}")
        self.db.update("invocations", "id", inv_id, {"status": status or "failed", "refund": dumps(refund)})
        return 502, {"error": "agent_failed", "message": error, "invocation_id": inv_id, "refund": refund,
                     "receipt": receipt}

    # ------------------------------------------------------------------ never collected
    async def sweep(self, older_than_sec: int = 900) -> list[dict[str, Any]]:
        """Orders HSP reports as paid whose result nobody collected (a person approved after the client gave up,
        a client that crashed): refunded when the guard holds the receiving key, else put in the operator's queue.
        Asks HSP, never the buyer. Unpaid orders past their time expire (the call), and once no signature can land
        any more they are closed (the order) and never asked about again. Each round asks the orders asked least
        recently, so old unpaid orders cannot keep newer ones from being looked at. An order HSP refuses to answer
        about counts as asked too and the round goes on (see ``_unanswered``); only no answer at all ends a round."""
        cutoff = iso(now() - timedelta(seconds=older_than_sec))
        out: list[dict[str, Any]] = []
        rows = self.db.query(
            "SELECT o.* FROM mcp_orders o JOIN invocations i ON i.id = o.invocation_id WHERE o.status = 'open' "
            "AND i.status IN ('payment_required', 'expired') AND i.created_at <= ? "
            "ORDER BY COALESCE(o.checked_at, 0), o.created_at LIMIT ?", (cutoff, SWEEP_BATCH))
        for o in rows:
            lock = self.market._locks.setdefault(o["invocation_id"], asyncio.Lock())
            async with lock:
                o = self.order(o["invocation_id"]) or o
                inv = self.market.invocation(o["invocation_id"])
                if o["status"] != "open" or not inv or inv["status"] not in ("payment_required", "expired"):
                    continue  # redeemed meanwhile
                try:
                    answer = await self._query(o)
                except Exception as e:  # noqa: BLE001 - not known now: asked again on the next sweep
                    if isinstance(e, HspMcpError) and e.kind == "tool":
                        self._unanswered(o, inv, e)  # HSP is there and says nothing about this one order
                        continue
                    log.info("sweep: HSP not reachable for %s (%s)", o["flow_id"], e)
                    break  # no answer at all: the same for every order
                hsp_status = answer.get("status")
                self.db.update("mcp_orders", "flow_id", o["flow_id"], {"hsp_status": hsp_status, "updated_at": iso_now(),
                                                                       "checked_at": time.time()})
                if self._why_not_paid(o, answer) is None:
                    o = self._mark_paid(o, answer)
                    status, refund = await self.market.refund_call(
                        o, reason="unredeemed", memo=f"Automatic refund, result not collected {o['invocation_id']}")
                    self.db.update("invocations", "id", o["invocation_id"], {
                        "status": status or "unredeemed", "refund": dumps(refund), "receipt": dumps(self.receipt(o)),
                        "paid_at": o.get("paid_at"), "completed_at": iso_now(),
                        "error": "The result was not collected after payment"})
                    out.append({"invocation_id": o["invocation_id"], "refund": refund})
                    continue
                expires = o.get("expires_at") or ""
                past_expiry = bool(expires) and expires < iso(now())
                past_late = bool(expires) and expires < iso(now() - timedelta(seconds=LATE_PAYMENT_SEC))
                unpaid = hsp_status in (None, "payment-required")
                if hsp_status == "payment-failed" and past_expiry:
                    self._close(o, inv, "failed")  # a self-custody buyer may try again until the order's time is over
                elif hsp_status == "payment-failed" and inv["status"] == "payment_required":
                    self.db.update("invocations", "id", o["invocation_id"], {"status": "expired", "completed_at": iso_now()})
                elif unpaid and past_late:
                    self._close(o, inv, "expired")
                elif unpaid and past_expiry and inv["status"] == "payment_required":
                    self.db.update("invocations", "id", o["invocation_id"], {"status": "expired", "completed_at": iso_now()})
                elif not unpaid and past_late and meets_confirmation(hsp_status, self.confirmation):
                    # HSP reports a confirmed payment, but not of this order as made (another wallet, another
                    # amount…): no rule here can decide what to do with that money. Closed, and listed for the operator
                    self.db.update("mcp_orders", "flow_id", o["flow_id"], {"status": "mismatch", "updated_at": iso_now()})
                    if inv["status"] == "payment_required":
                        self.db.update("invocations", "id", o["invocation_id"], {"status": "expired",
                                                                                "completed_at": iso_now()})
        return out

    def _unanswered(self, o: dict[str, Any], inv: dict[str, Any], e: Exception) -> None:
        """HSP answered the sweep's question about this order with a refusal. HSP QA does that for every order whose
        time is over, paid or not ("gateway code 10003: payment timeout"), so it is no sign that HSP is down and
        nothing a later round will get a better answer to. The order counts as asked (it goes to the back of the
        queue instead of ending every round at the head of it) and, once no signature can land any more, is closed
        on what HSP last said while it still answered: nothing paid → expired, payment failed → failed. If HSP's
        last word was anything else (a payment under way, or it never answered at all), nobody here can tell
        whether money moved: the order is closed as "unanswered", which puts it in the operator's list."""
        self.db.update("mcp_orders", "flow_id", o["flow_id"], {"checked_at": time.time()})
        last, expires = o.get("hsp_status"), o.get("expires_at") or ""
        past_expiry = bool(expires) and expires < iso(now())
        past_late = bool(expires) and expires < iso(now() - timedelta(seconds=LATE_PAYMENT_SEC))
        unpaid = last in ("payment-required", "payment-failed")
        if not past_late:
            if past_expiry and (unpaid or last is None) and inv["status"] == "payment_required":
                self.db.update("invocations", "id", o["invocation_id"], {"status": "expired", "completed_at": iso_now()})
            log.debug("sweep: HSP does not answer about %s (%s); last status %s", o["flow_id"], e, last)
            return
        if unpaid:
            self._close(o, inv, "failed" if last == "payment-failed" else "expired")
        else:
            self.db.update("mcp_orders", "flow_id", o["flow_id"], {"status": "unanswered", "updated_at": iso_now()})
            self.db.update("invocations", "id", o["invocation_id"], {
                **({"status": "expired", "completed_at": iso_now()} if inv["status"] == "payment_required" else {}),
                "error": f"HSP no longer answers about this order ({e}) and its last answer was "
                         f"{last or 'none at all'}: whether it was paid is not known. Look for a transfer from the "
                         "payer on the payment chain, and refund it by hand if there is one"})
        log.info("sweep: order %s closed (HSP no longer answers about it: %s; last status %s)", o["flow_id"], e, last)

    def _close(self, o: dict[str, Any], inv: dict[str, Any], status: str) -> None:
        """Nothing was paid and nothing can be any more: the order is closed and the sweep stops asking about it."""
        self.db.update("mcp_orders", "flow_id", o["flow_id"], {"status": status, "updated_at": iso_now()})
        if inv["status"] == "payment_required":
            self.db.update("invocations", "id", o["invocation_id"], {"status": "expired", "completed_at": iso_now()})

    # ------------------------------------------------------------------ for reviews
    def paid_order(self, invocation_id: str) -> dict[str, Any] | None:
        """What a review of this call may rest on. None unless HSP reported the payment of this order."""
        o = self.order(invocation_id)
        if not o or o["status"] != "paid":
            return None
        return {"status": "paid", "hsp_status": o["hsp_status"], "tx_hash": o["tx_hash"], "network": o["network"],
                "token": o["coin"], "pay_to": o["pay_to"], "payer": o["payer"], "flow_id": o["flow_id"],
                "amount": o["amount_usd"],
                # a paid order passed _why_not_paid, which requires HSP's attribution to our team name
                "attribution_verified": True}
