"""Paying a market call through HSP's Agentic Payment MCP server.

The market is the merchant. For one call it creates the HSP order, and it runs the seller's agent only after HSP
itself reports the payment of that order: from the wallet the buyer named, to our address, in the token and on
the chain we asked for, for the amount we quoted, credited to our team. The buyer pays from its own wallet with
``scripts/hsp-mcp-pay.py --flow <flow_id>`` (pre-signature checks, one live signature per wallet); the market
never sees a key.

    POST /api/v1/agents/{id}/hsp-order      {input, payer}  → the order to pay
    POST /api/v1/invocations/{id}/redeem                    → the result, once HSP has the payment

Off unless HSP_MCP_MERCHANT and HSP_MCP_PAY_TO are set. What this rail does not do: refunds (the money sits at
our address on the payment chain, outside the guard's treasury), so a failed call or a refund decision is left
for the operator, and says so.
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
from hspkit.db import Database, dumps
from hspkit.hsp_mcp import HspMcpClient, HspMcpError
from hspkit.hsp_mcp_pay import cart_mandate
from hspkit.merchant import meets_confirmation
from hspkit.networks import Token
from hspkit.util import iso_now, new_id, now

from .agents.builtin import AgentInputError
from .http_agent import HttpAgentError
from .market import AgentRunError, Market

log = logging.getLogger("agent_market.mcp_rail")
RAIL = "hsp-mcp"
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


def _same(a: Any, b: Any) -> bool:
    return isinstance(a, str) and isinstance(b, str) and a != "" and a.lower() == b.lower()


class McpRail:
    def __init__(self, db: Database, market: Market, client: Callable[[], HspMcpClient], *, merchant: str,
                 pay_to: str, token: Token, confirmation: str = "payment-included", ttl_min: int = 30):
        if not ADDRESS.fullmatch(pay_to):
            raise ValueError("HSP_MCP_PAY_TO 는 0x 로 시작하는 주소여야 합니다")
        self.db, self.market, self._client = db, market, client
        self.merchant, self.pay_to, self.token = merchant, pay_to, token
        self.confirmation, self.ttl_min = confirmation, ttl_min
        db.execute(ORDERS_TABLE)

    # ------------------------------------------------------------------ order
    async def create(self, user: dict[str, Any], agent_id: str, input_: Any, payer: Any) -> tuple[int, dict[str, Any]]:
        """Quote one call and open its HSP order. Nothing is run and nothing is paid yet."""
        m = self.market
        a = m.agent(agent_id)
        if a["status"] != "active":
            raise HTTPException(409, "비활성화된 에이전트입니다")
        if not isinstance(payer, str) or not ADDRESS.fullmatch(payer):
            raise HTTPException(400, "payer 는 결제할 지갑 주소(0x…40자)입니다")
        input_ = m.validate_input(a, input_)
        q = m.quote(a, input_)
        if m.reputation:  # the same ceiling as the gateway rail: on the seller's listed price
            cap = m.reputation.price_check(a["provider_id"], q["base"])
            if cap is not None and not cap.ok:
                return 403, {"error": "over_credit_cap", "code": cap.code,
                             "message": f"판매자 신용 등급의 가격 상한을 넘는 가격입니다 ({cap.detail})",
                             "credit": m.reputation.credit_view(a["provider_id"])}
        amount = fmt_amount(to_decimal(q["base"]) + to_decimal(q.get("fee", "0")))
        inv_id = new_id("inv")
        cart = cart_mandate(order_id=inv_id, payment_request_id=f"pr-{inv_id}", label=f"{a['name']} 1회 호출",
                            amount_usd=amount, token=self.token, cart_expiry=now() + timedelta(minutes=self.ttl_min))
        client = self._client()
        try:
            created = await client.create_order(self.merchant, self.pay_to, cart)
        except HspMcpError as e:
            return 502, {"error": "hsp_unreachable", "message": f"HSP 에 주문을 만들지 못했습니다: {e}"}
        finally:
            await client.aclose()
        flow_id = created.get("flow_id")
        if not isinstance(flow_id, str) or not flow_id:
            return 502, {"error": "hsp_bad_answer", "message": "HSP 가 주문 번호를 주지 않았습니다"}
        self.db.insert("invocations", {
            "id": inv_id, "agent_id": agent_id, "consumer": user.get("username"), "client": RAIL,
            "input": dumps(input_), "input_hash": "", "quote": dumps(q), "amount": amount,
            "payment_id": f"{RAIL}:{flow_id}", "flow_id": flow_id, "status": "payment_required",
            "user_id": user["id"], "created_at": iso_now()})
        self.db.insert("mcp_orders", {
            "flow_id": flow_id, "invocation_id": inv_id, "user_id": user["id"], "payer": payer, "amount_usd": amount,
            "pay_to": self.pay_to, "merchant": self.merchant, "network": self.token.network, "coin": self.token.coin,
            "chain_id": self.token.chain_id, "token": self.token.contract, "status": "open",
            "created_at": iso_now(), "updated_at": iso_now()})
        return 402, {"rail": RAIL, "invocation_id": inv_id, "flow_id": flow_id, "payment_url": created.get("payment_url"),
                     "merchant_name": self.merchant, "pay_to": self.pay_to, "amount_usd": amount, "payer": payer,
                     "network": self.token.network, "coin": self.token.coin, "chain_id": self.token.chain_id,
                     "token": self.token.contract, "agent": {"id": agent_id, "name": a["name"]}, "quote": q,
                     "pay_with": (f'scripts/hsp-mcp-pay.py --flow {flow_id} --merchant "{self.merchant}" '
                                  f"--pay-to {self.pay_to} --amount {amount} --network {self.token.network} "
                                  f"--coin {self.token.coin}")}

    def order(self, invocation_id: str) -> dict[str, Any] | None:
        return self.db.one("SELECT * FROM mcp_orders WHERE invocation_id = ?", (invocation_id,))

    # ------------------------------------------------------------------ payment
    def _why_not_paid(self, o: dict[str, Any], answer: dict[str, Any]) -> str | None:
        """None when HSP's answer is the payment of exactly this order. Every field is compared with what we
        wrote down when the order was made, never with what the buyer sends now."""
        pay = answer.get("payment") if isinstance(answer.get("payment"), dict) else {}
        status = answer.get("status")
        if answer.get("flow_id") != o["flow_id"]:
            return "다른 주문의 답입니다"
        if answer.get("attribution_verified") is not True or answer.get("merchant_name") != o["merchant"]:
            return "이 결제는 우리 팀 이름으로 기록되지 않았습니다"
        if not meets_confirmation(status, self.confirmation):
            return f"아직 결제가 확인되지 않았습니다 ({status})"
        if not _same(pay.get("payer_address"), o["payer"]):
            return "주문할 때 밝힌 지갑이 낸 결제가 아닙니다"
        if not _same(pay.get("to_pay_address"), o["pay_to"]):
            return "받는 주소가 다릅니다"
        if not _same(pay.get("token_address"), o["token"]) or pay.get("chain") != f"eip155:{o['chain_id']}":
            return "약속한 토큰·체인이 아닙니다"
        try:
            paid = to_decimal(pay.get("usd_amount"))
        except (ValueError, TypeError, ArithmeticError):
            return "결제 금액을 읽을 수 없습니다"
        if paid < to_decimal(o["amount_usd"]):
            return f"결제 금액이 모자랍니다 (${fmt_amount(paid)} / ${o['amount_usd']})"
        if not isinstance(pay.get("tx_signature"), str) or not TX_HASH.fullmatch(pay["tx_signature"]):
            return "결제 거래 해시가 없습니다"
        return None

    async def redeem(self, user: dict[str, Any], invocation_id: str) -> tuple[int, dict[str, Any]]:
        """Hand over the result of a call paid through HSP. Run once: a second ask gets the stored result."""
        m, o = self.market, self.order(invocation_id)
        if not o or o["user_id"] != user["id"]:
            return 404, {"error": "unknown_order", "message": "이 계정이 만든 HSP 주문이 아닙니다"}
        lock = m._locks.setdefault(invocation_id, asyncio.Lock())
        async with lock:
            inv = m.invocation(invocation_id)
            assert inv
            a = m.agent(inv["agent_id"])
            if inv["status"] == "succeeded":
                return 200, m._result_body(a, inv)
            # "running" with the payment already checked: the process stopped in the middle of the run. The lock
            # is ours again, so the run is simply done again; the payment is not asked for twice.
            resumed = inv["status"] == "running" and o["status"] == "paid"
            if inv["status"] != "payment_required" and not resumed:
                return 502, {"error": "agent_failed", "message": inv.get("error"), "invocation_id": invocation_id,
                             "refund": inv.get("refund"), "receipt": inv.get("receipt")}
            client = self._client()
            try:
                answer = await client.query_payment(self.merchant, flow_id=o["flow_id"])
            except HspMcpError as e:
                return 502, {"error": "hsp_unreachable", "message": f"HSP 에 결제를 확인하지 못했습니다: {e}"}
            finally:
                await client.aclose()
            answer = answer if isinstance(answer, dict) else {}
            why = self._why_not_paid(o, answer)
            self.db.update("mcp_orders", "flow_id", o["flow_id"], {"hsp_status": answer.get("status"), "updated_at": iso_now()})
            if why:
                return 402, {"error": "payment_not_confirmed", "message": why, "invocation_id": invocation_id,
                             "flow_id": o["flow_id"], "hsp_status": answer.get("status")}
            tx = answer["payment"]["tx_signature"]
            self.db.update("mcp_orders", "flow_id", o["flow_id"], {"status": "paid", "tx_hash": tx, "updated_at": iso_now()})
            receipt = {"rail": RAIL, "flow_id": o["flow_id"], "tx_hash": tx, "chain_id": o["chain_id"],
                       "network": o["network"], "token": o["coin"], "amount": o["amount_usd"], "payer": o["payer"],
                       "pay_to": o["pay_to"], "status": answer.get("status")}
            self.db.update("invocations", "id", invocation_id, {"status": "running", "paid_at": iso_now()})
            t0 = time.time()
            try:
                result = await m._execute(a, invocation_id, inv["input"])
            except (AgentRunError, AgentInputError, HttpAgentError) as e:
                return self._failed(a, invocation_id, receipt, str(e), t0)
            except Exception:  # noqa: BLE001  (what went wrong inside is for our log, not for the caller)
                log.exception("agent %s crashed", a["id"])
                return self._failed(a, invocation_id, receipt, "에이전트 실행 중 내부 오류가 났습니다", t0)
            ms, q = int((time.time() - t0) * 1000), inv["quote"] or {}
            self.db.update("invocations", "id", invocation_id, {
                "status": "succeeded", "result": dumps(result), "duration_ms": ms, "receipt": dumps(receipt),
                "completed_at": iso_now()})
            self.db.execute("UPDATE agents SET calls = calls + 1, successes = successes + 1, total_ms = total_ms + ?, "
                            "revenue_usd = ? WHERE id = ?",
                            (ms, fmt_amount(to_decimal(a["revenue_usd"] or 0) + to_decimal(q.get("base", "0"))), a["id"]))
            self.db.insert("ledger", {"invocation_id": invocation_id, "provider_id": a["provider_id"], "agent_id": a["id"],
                                      "gross": o["amount_usd"], "fee": q.get("fee", "0"), "net": q.get("base", o["amount_usd"]),
                                      "status": "unsettled", "created_at": iso_now()})
            return 200, m._result_body(a, m.invocation(invocation_id))  # type: ignore[arg-type]

    def _failed(self, a: dict[str, Any], invocation_id: str, receipt: dict[str, Any], error: str,
                t0: float) -> tuple[int, dict[str, Any]]:
        ms = int((time.time() - t0) * 1000)
        refund = {"status": "manual", "amount": receipt["amount"], "reason": "agent_failed",
                  "note": "HSP 경로로 받은 결제는 운영자가 직접 환불합니다"}
        self.db.update("invocations", "id", invocation_id, {
            "status": "failed", "error": error, "duration_ms": ms, "receipt": dumps(receipt), "refund": dumps(refund),
            "completed_at": iso_now()})
        self.db.execute("UPDATE agents SET calls = calls + 1, failures = failures + 1, total_ms = total_ms + ? WHERE id = ?",
                        (ms, a["id"]))
        return 502, {"error": "agent_failed", "message": error, "invocation_id": invocation_id, "refund": refund,
                     "receipt": receipt}

    # ------------------------------------------------------------------ for reviews
    def paid_order(self, invocation_id: str) -> dict[str, Any] | None:
        """What a review of this call may rest on, in the shape the paywall's order has. None unless paid."""
        o = self.order(invocation_id)
        if not o or o["status"] != "paid":
            return None
        return {"status": "paid", "hsp_status": o["hsp_status"], "tx_hash": o["tx_hash"], "network": o["network"],
                "token": o["coin"], "pay_to": o["pay_to"], "payer": o["payer"], "flow_id": o["flow_id"]}
