"""MandatePay backend for AgentPort (shared by the MCP, OpenAI and A2A bindings), on the HSP MCP rail.

* challenge   ``Market.invoke`` without a payment id → the market opens the HSP order for this call (for the
              principal's account, bound to the paying wallet the client named, or to the account's custodial
              wallet) → x402 v2 ``PaymentRequired`` (``mandatepay.spec.payment_required_from_order``)
* redeem      ``hsp-payment`` payload → ``Market.invoke`` with its payment id: the market asks HSP whether that order
              was paid as agreed and runs the agent once. While HSP has not confirmed it, the payment is asked about
              again for a testnet-sized while, then answered as ``payment_pending`` (never "failed")
* delegated   authenticated client that names no paying wallet → paid from the account's custodial wallet through
              the Spend Guard (``CallJobs``), with URL elicitation / resumable approvals
* reject      the client's payer will not pay an order (``_meta[…/rejected]``, ``X-HSP-Payment-Rejected``, A2A
              ``payment-rejected``) → the order is closed and stops counting against the account's open orders

Calls go to the market in process with the principal (the account the binding authenticated). There is no
anonymous paid call: a client without an account gets the binding's "unauthorized" answer.
"""
from __future__ import annotations

import asyncio
import base64
import json
import logging
from typing import Any

import httpx
import mcp_types as mt
from fastapi import HTTPException
from hspkit.canonical import fmt_amount, to_decimal
from hspkit.db import Database, loads
from hspkit.mandatepay import spec as mp
from hspkit.mandatepay.server import PaidCall, PaidOutcome, request_headers
from hspkit.runtime import HspRuntime
from hspkit.util import iso_now

from .auth import Auth
from .calls import CallJobs
from .market import MERCHANT_NAME, Market

log = logging.getLogger("agent_market.mcp")

SKILL_PREFIX = "skill_"
UNAUTHORIZED_MESSAGE = "Paid calls need an account: sign in, or send a Bearer API token with the pay scope"
# market answers before anything is paid → MandatePay codes (the market's own codes are stable and passed on)
ORDER_ERRORS = {"account_required": mp.Codes.UNAUTHORIZED, "payer_required": mp.Codes.PAYER_REQUIRED,
                "payer_mismatch": mp.Codes.PAYER_MISMATCH, "own_agent": mp.Codes.OWN_AGENT,
                "too_many_open_orders": mp.Codes.TOO_MANY_OPEN_ORDERS, "over_credit_cap": mp.Codes.OVER_CREDIT_CAP,
                "hsp_unreachable": mp.Codes.HSP_UNREACHABLE, "hsp_order_refused": mp.Codes.HSP_ORDER_REFUSED,
                "hsp_bad_answer": mp.Codes.HSP_ORDER_REFUSED, "rail_not_ready": mp.Codes.RAIL_NOT_READY}
# market answers to a payment → MandatePay codes
PAYMENT_ERRORS = {"payment_not_confirmed": mp.Codes.PAYMENT_PENDING, "unknown_payment": mp.Codes.PAYMENT_INVALID,
                  "unknown_order": mp.Codes.PAYMENT_INVALID, "input_mismatch": mp.Codes.INPUT_MISMATCH,
                  "not_collected": mp.Codes.NOT_COLLECTED, "account_required": mp.Codes.UNAUTHORIZED,
                  "hsp_unreachable": mp.Codes.PAYMENT_PENDING}
# delegated call job status → MandatePay code
JOB_CODES = {"blocked": mp.Codes.POLICY_BLOCKED, "approval_pending": mp.Codes.APPROVAL_REQUIRED,
             "approval_timeout": mp.Codes.APPROVAL_TIMEOUT, "price_exceeded": mp.Codes.PRICE_EXCEEDED,
             "payment_failed": mp.Codes.SETTLEMENT_FAILED, "agent_failed": mp.Codes.EXECUTION_FAILED,
             "payment_unconfirmed": mp.Codes.PAYMENT_PENDING, "over_credit_cap": mp.Codes.OVER_CREDIT_CAP}


def tool_name(agent_id: str) -> str:
    return SKILL_PREFIX + agent_id.replace("-", "_")


def render_text(agent: dict[str, Any], result: Any) -> str:
    """Human/LLM readable rendering of a skill result (images by URL, never inlined base64)."""
    if not isinstance(result, dict):
        return json.dumps(result, ensure_ascii=False)[:6000]
    if result.get("translation"):
        return str(result["translation"])
    if result.get("summary") and not result.get("results"):
        return str(result["summary"])
    if result.get("image_url") or result.get("png_url"):
        url = result.get("png_url") or result.get("image_url")
        return f"Image generated ({result.get('quality') or result.get('size') or ''}) — {url}"
    if isinstance(result.get("results"), list):
        lines = [f"Search results for '{result.get('query', '')}' ({result.get('source', '')})"]
        for it in result["results"][:6]:
            lines.append(f"- {it.get('title')} — {it.get('url')} :: {(it.get('snippet') or it.get('extract') or '')[:160]}")
        return "\n".join(lines)
    return json.dumps(result, ensure_ascii=False, indent=1)[:6000]


class MarketBackend:
    """Implements ``hspkit.mandatepay.server.PaidToolBackend`` for the market."""

    def __init__(self, *, db: Database, market: Market, calls: CallJobs, rt: HspRuntime, auth: Auth, self_url: str,
                 public_url: str, ensure_wallet: Any, merchant_name: str = MERCHANT_NAME):
        self.db = db
        self.market = market
        self.calls = calls
        self.rt = rt
        self.auth = auth
        self.self_url = self_url.rstrip("/")
        self.public_url = public_url.rstrip("/")
        self.ensure_wallet = ensure_wallet
        self.merchant_name = merchant_name
        self.tool_to_agent: dict[str, str] = {}
        # sized for a public testnet: HSP's confirmation of a submitted payment can take minutes
        self.redeem_wait = 120.0     # how long a paid retry keeps asking while HSP has not confirmed the payment
        self.redeem_poll = 2.0
        self.delegated_wait = 300.0  # how long a delegated call is waited for before it is handed back as resumable

    # ------------------------------------------------------------------ rail
    @property
    def rail(self) -> Any:
        """The rail's configuration (``hspkit.rail.RailConfig``): token, merchant, pay-to, explorer."""
        return self.rt.rail

    def rail_view(self) -> dict[str, Any]:
        """What a client needs to know before it pays: where the money goes and in what."""
        r = self.rail
        return {"rail": mp.RAIL, "merchant": r.merchant, "payTo": r.pay_to, "network": r.token.network,
                "chainId": r.token.chain_id, "asset": r.token.coin, "assetContract": r.token.contract,
                "decimals": r.token.decimals, "confirmation": r.confirmation, "explorer": r.explorer,
                "faucet": r.faucet_url, "payerKey": mp.META_PAYER, "payerHeader": mp.HEADER_PAYER}

    def credit(self, v: dict[str, Any]) -> dict[str, Any]:
        """The seller's credit as the market counts it (reviews of paid calls): what a buyer agent judges by. The
        same block on A2A cards, MCP tools (``_meta[…/credit]``) and in every ``PaymentRequired``."""
        rep = self.market.reputation
        provider = v.get("provider") or {}
        if rep is None or not provider.get("id"):
            return {"tier": None, "exempt": None}
        c = rep.credit_view(provider["id"])
        return {"tier": c.get("tier"), "exempt": bool(c.get("exempt")), "reviews": c.get("counted"),
                "average": None if c.get("average") is None else str(c["average"]),
                "distinctPayers": c.get("distinct_payers"), "priceCeilingUsd": c.get("max_price_usd"),
                "holdHours": c.get("hold_hours"), "seeded": c.get("seeded"),
                "payoutAddress": provider.get("payout_address"),
                "reviewsUrl": f"{self.public_url}/api/v1/agents/{v['id']}"}

    # ------------------------------------------------------------------ catalogue
    def refresh_catalog(self) -> list[dict[str, Any]]:
        rows = self.market.list_agents()
        self.tool_to_agent = {tool_name(a["id"]): a["id"] for a in rows}
        return rows

    def pricing(self, view: dict[str, Any]) -> dict[str, Any]:
        model = (view.get("pricing") or {}).get("model", "per_call")
        tok = self.rail.token
        return mp.pricing_info(view.get("price_list") or [], merchant=self.merchant_name, model=model,
                               network=tok.network, asset=tok.coin, chain_id=tok.chain_id, quote_tool="market_quote",
                               description=view.get("price_summary"))

    def is_paid(self, tool: str) -> bool:
        return tool == "market_call" or tool in self.tool_to_agent

    def resolve(self, tool: str, args: dict[str, Any]) -> tuple[str, dict[str, Any]]:
        if tool == "market_call":
            inp = args.get("input") or {}
            if isinstance(inp, str):
                try:
                    inp = json.loads(inp)
                except json.JSONDecodeError:
                    inp = {"text": inp}
            return str(args.get("agent_id") or ""), dict(inp)
        return self.tool_to_agent.get(tool, tool[len(SKILL_PREFIX):].replace("_", "-")), dict(args)

    # ------------------------------------------------------------------ identity
    async def principal_from_headers(self, headers: dict[str, str], scope: str = "pay") -> dict[str, Any] | None:
        """Bearer → user when the token is valid (not expired/revoked) and carries ``scope``.

        Paying needs ``pay``; a read-only token pays nothing (the call answers "unauthorized") and only unlocks
        the read tools."""
        authz = headers.get("authorization", "")
        if not authz.lower().startswith("bearer "):
            return None
        ctx = self.auth.inspect_token(authz[7:].strip())
        if not ctx or not ctx.can(scope):
            return None
        return await self.ensure_wallet(ctx.user)

    async def principal(self, ctx: Any, scope: str = "pay") -> dict[str, Any] | None:
        return await self.principal_from_headers(request_headers(ctx), scope)

    def install_cap(self, user: dict[str, Any] | None, agent_id: str) -> str | None:
        if not user:
            return None
        row = self.db.one("SELECT max_price_usd FROM installs WHERE user_id = ? AND agent_id = ?", (user["id"], agent_id))
        return (row or {}).get("max_price_usd")

    # ------------------------------------------------------------------ PaidToolBackend
    async def call(self, c: PaidCall) -> PaidOutcome:
        if c.rejected:
            return await self.reject(c.principal, c.rejected)
        agent_id, input_ = self.resolve(c.tool, c.arguments)
        a = self.market.agent_row(agent_id)
        if not a or a["status"] != "active":
            return PaidOutcome("error", code="unknown_skill", message=f"Agent '{agent_id}' not found")
        if c.tool == "market_call" and c.arguments.get("max_price_usd") and not c.max_price_usd:
            c.max_price_usd = str(c.arguments["max_price_usd"])
        if c.mode == mp.MODE_DELEGATED:
            o = await self.delegated(c, a, input_)
        elif c.payment is None:
            o = await self.challenge(c, a, input_)
        else:
            o = await self.redeem(c, a, input_)
        if o.kind == "result" and c.mode != mp.MODE_NATIVE and c.ctx is not None:
            img = await png_content((o.structured or {}).get("result"))   # hosts (Claude …) render images inline
            if img is not None:
                o.content.append(img)
        return o

    async def _invoke(self, agent_id: str, input_: dict[str, Any], *, user: dict[str, Any] | None,
                      payment_id: str | None = None, payer: str | None = None, consumer: str | None = None,
                      client: str = "mcp") -> tuple[int, dict[str, Any]]:
        """``Market.invoke`` in process, as the principal. HTTP errors of the market (unknown agent, bad input)
        come back as their status and ``detail``."""
        try:
            status, body, _ = await self.market.invoke(agent_id, input_, payment_id, user=user, payer=payer,
                                                       consumer=consumer, client=client)
        except HTTPException as e:
            return e.status_code, {"detail": e.detail}
        return status, body

    def _consumer(self, c: PaidCall) -> str:
        if (c.principal or {}).get("username"):
            return c.principal["username"]
        return {mp.MODE_NATIVE: "mcp-native", "a2a": "a2a-client"}.get(c.mode, "mcp-x402")

    def resource_url(self, client: str, tool: str, agent_id: str) -> str:
        """What the payment pays for, per binding (MCP tool, A2A agent endpoint, OpenAI skill model)."""
        if client == "mcp":
            return f"mcp://agent-market/tools/{tool}"
        if client == "a2a":
            return f"{self.public_url}/a2a/agents/{agent_id}"
        return f"{self.public_url}/v1/chat/completions#skill/{agent_id}"

    @staticmethod
    def unauthorized() -> PaidOutcome:
        return PaidOutcome("error", code=mp.Codes.UNAUTHORIZED, message=UNAUTHORIZED_MESSAGE)

    async def challenge(self, c: PaidCall, a: dict[str, Any], input_: dict[str, Any],
                        client: str = "mcp") -> PaidOutcome:
        """Open the HSP order of this call for the principal's account and answer with its x402 view."""
        status, body = await self._invoke(a["id"], input_, user=c.principal, payer=c.payer, consumer=self._consumer(c),
                                          client=client)
        if status == 402 and body.get("rail") == mp.RAIL:
            required = mp.payment_required_from_order(
                body, resource_url=self.resource_url(client, c.tool, a["id"]), description=f"{a['name']} — 1 call",
                call={"name": c.tool, "arguments": c.arguments}, quote=body.get("quote"),
                credit=self.credit(self.market.view(a)))
            amount = mp.requirement_amount_usd(required)
            inv_id = body.get("invocation_id")
            if c.max_price_usd and to_decimal(amount) > to_decimal(c.max_price_usd):
                if inv_id:
                    self.release_order(inv_id)   # nobody will pay it: closed, it does not count as an open order
                # no PaymentRequired: this is not a challenge, and a client must not pay the closed order
                return PaidOutcome("error", code=mp.Codes.PRICE_EXCEEDED,
                                   message=f"Price ${amount} exceeds the price cap ${fmt_amount(c.max_price_usd)}",
                                   status={"invocationId": inv_id, "priceUsd": amount,
                                           "maxPriceUsd": fmt_amount(c.max_price_usd)})
            return PaidOutcome("payment_required", payment_required=required, quote=body.get("quote"),
                               status={"invocationId": inv_id, "flowId": body.get("flow_id")})
        if status < 300:          # a call that needs no payment
            return self._result(a, body)
        return self._order_error(status, body)

    def release_order(self, inv_id: str) -> bool:
        """Close an unpaid order nobody will pay: it stops counting against the account's open orders. The order
        stays known to the sweep and to redeem, so a payment that lands anyway is still refunded or redeemable.
        True when the call was still waiting for its payment."""
        if self.market.rail is None:
            return False
        self.market.rail.release(inv_id)
        return bool(self.db.execute("UPDATE invocations SET status = 'expired', completed_at = ? WHERE id = ? "
                                    "AND status = 'payment_required'", (iso_now(), inv_id)))

    async def reject(self, user: dict[str, Any] | None, payment_id: str) -> PaidOutcome:
        """The client's payer will not pay this order (its policy, price cap or seller rules said no): close it.
        Only the account that ordered it can; never touches a paid call."""
        if not user:
            return self.unauthorized()
        inv_id = self.market.rail.find(payment_id) if self.market.rail is not None else None
        inv = self.market.invocation(inv_id) if inv_id else None
        if not inv or inv.get("user_id") != user["id"]:
            return PaidOutcome("error", code=mp.Codes.PAYMENT_INVALID, message="No order of this account has that payment id")
        closed = self.release_order(inv_id)
        return PaidOutcome("error", code=mp.Codes.PAYMENT_REJECTED,
                           message=("Not paid: the order was closed" if closed else
                                    f"Nothing to close: the call is {inv.get('status')}"),
                           status={"invocationId": inv_id, "closed": closed})

    def _order_error(self, status: int, body: dict[str, Any]) -> PaidOutcome:
        err = str(body.get("error") or "")
        detail = body.get("detail")
        message = str(body.get("message") or (detail if isinstance(detail, str) else None) or err or f"HTTP {status}")
        if err in ORDER_ERRORS:
            return PaidOutcome("error", code=ORDER_ERRORS[err], message=message,
                               status={k: v for k, v in (("boundPayer", body.get("bound_payer")),
                                                         ("credit", body.get("credit"))) if v})
        if status in (400, 413, 422):
            return PaidOutcome("error", code="invalid_input", message=message)
        if status == 404:
            return PaidOutcome("error", code="unknown_skill", message=message)
        return PaidOutcome("error", code="upstream_error", message=message)

    async def redeem(self, c: PaidCall, a: dict[str, Any], input_: dict[str, Any], client: str = "mcp") -> PaidOutcome:
        """The paid retry: the market asks HSP whether the order the payload names was paid as agreed."""
        try:
            payload = mp.validate_payload(c.payment)
        except ValueError as e:
            return PaidOutcome("error", code=mp.Codes.PAYMENT_INVALID, message=str(e))
        if not c.principal:
            return self.unauthorized()
        return await self.collect(c.principal, a, input_, mp.payment_id_of(payload), client=client,
                                  consumer=self._consumer(c))

    async def collect(self, user: dict[str, Any], a: dict[str, Any], input_: dict[str, Any], payment_id: str, *,
                      client: str = "mcp", consumer: str | None = None, wait: float | None = None) -> PaidOutcome:
        """Redeem a payment id, asking again while HSP has not confirmed the payment (``payment_pending`` after
        ``wait``: the money may have moved, so the client asks later and never pays again)."""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + (self.redeem_wait if wait is None else wait)
        while True:
            status, body = await self._invoke(a["id"], input_, user=user, payment_id=payment_id, consumer=consumer,
                                              client=client)
            pending = (status == 402 and body.get("error") == "payment_not_confirmed") or (
                status == 502 and body.get("error") == "hsp_unreachable")
            if not pending or loop.time() >= deadline:
                break
            await asyncio.sleep(self.redeem_poll)
        return self._from_invoke(a, status, body, payment_id=payment_id)

    def _from_invoke(self, a: dict[str, Any], status: int, body: dict[str, Any], *,
                     payment_id: str | None = None) -> PaidOutcome:
        if status == 200:
            return self._result(a, body)
        receipt = body.get("receipt")
        rv = mp.receipt_view(receipt, explorer=self.rail.explorer) if isinstance(receipt, dict) else None
        err = str(body.get("error") or "")
        inv = body.get("invocation_id") or payment_id
        if status == 502 and err == "agent_failed":
            refund = body.get("refund") or {}
            how = {"executed": "the payment was refunded automatically",
                   "unconfirmed": "the refund was sent and waits for its confirmation",
                   "approval": "the refund waits for an operator's approval"}.get(
                str(refund.get("status")), "the operator refunds the payment")
            return PaidOutcome("error", code=mp.Codes.EXECUTION_FAILED,
                               message=f"The agent run failed, {how}: {body.get('message')}", receipt=rv,
                               refund=refund or None, status={"invocationId": inv})
        code = PAYMENT_ERRORS.get(err) or ORDER_ERRORS.get(err)
        if code == mp.Codes.PAYMENT_PENDING:
            return PaidOutcome("error", code=code, message=(
                f"HSP has not confirmed this payment yet ({body.get('hsp_status') or body.get('message')}). The money may "
                f"have moved: do not pay again. Ask again with payment_status(payment_id=\"{inv}\")."),
                status={"invocationId": inv, "paymentId": inv, "flowId": body.get("flow_id"),
                        "hspStatus": body.get("hsp_status"), "resume": "payment_status"})
        if code:
            return PaidOutcome("error", code=code, message=str(body.get("message") or err), receipt=rv,
                               refund=body.get("refund"), status={"invocationId": inv})
        detail = body.get("detail")
        if status in (400, 413, 422):
            return PaidOutcome("error", code="invalid_input", message=str(detail or body.get("message") or status))
        return PaidOutcome("error", code="upstream_error", message=str(detail or body.get("message") or status))

    def _result(self, a: dict[str, Any], body: dict[str, Any], image: mt.ImageContent | None = None) -> PaidOutcome:
        result = body.get("result")
        receipt = body.get("receipt")
        content: list[Any] = [mt.TextContent(type="text", text=render_text(a, result))]
        if image is not None:
            content.append(image)
        has_receipt = isinstance(receipt, dict) and bool(receipt)
        return PaidOutcome(
            "result", content=content,
            structured={"agent": {"id": a["id"], "name": a["name"]}, "result": result,
                        "invocationId": body.get("invocation_id"), "durationMs": body.get("duration_ms"),
                        "quote": body.get("quote")},
            receipt=mp.receipt_view(receipt, explorer=self.rail.explorer) if has_receipt else None,
            settlement=mp.settlement_response(receipt) if has_receipt else None,
            status={"invocationId": body.get("invocation_id")})

    # ------------------------------------------------------------------ delegated
    async def delegated(self, c: PaidCall, a: dict[str, Any], input_: dict[str, Any], *,
                        approval_hold_sec: float | None = None, client: str = "mcp") -> PaidOutcome:
        user = c.principal
        if not user:
            return self.unauthorized()
        cap = c.max_price_usd or self.install_cap(user, a["id"])
        job = self.calls.start(user, a["id"], input_, max_price_usd=cap, client=client, approval_wait=600)
        live = self.calls.jobs[job["id"]]
        loop = asyncio.get_running_loop()
        end = loop.time() + self.delegated_wait
        hold = approval_hold_sec if approval_hold_sec is not None else (120 if c.supports_url_elicitation else 0)
        asked = False
        while live["status"] == "running" and loop.time() < end:
            appr = next((e for e in live["events"] if e.get("status") == "approval"), None)
            if appr and not appr.get("amount"):
                appr = {**appr, "amount": next((e.get("amount") for e in live["events"] if e.get("step") == "mandate"), "")}
            if appr and not asked:
                asked = True
                url = f"{self.public_url}/delego/guard?approval={appr.get('approval_id')}"
                if c.supports_url_elicitation and c.ctx is not None:
                    try:
                        from mcp.server.elicitation import elicit_url

                        await elicit_url(session=c.ctx.session, message=(
                            f"The ${appr.get('amount') or ''} call to {a['name']} needs human approval under the spend "
                            "policy. Approve it on the approval page to go ahead with the payment."), url=url,
                            elicitation_id=str(appr.get("approval_id")), related_request_id=c.ctx.request_id)
                    except Exception as e:  # noqa: BLE001 - fall back to resumable approval
                        log.info("url elicitation unavailable: %s", e)
                        hold = 0
                if hold <= 0:
                    return self._approval_outcome(live, appr, url)
                end = loop.time() + hold
            await asyncio.sleep(0.25)
        if live["status"] == "running":
            appr = next((e for e in live["events"] if e.get("status") == "approval"), None)
            if appr:
                return self._approval_outcome(live, appr, f"{self.public_url}/delego/guard?approval={appr.get('approval_id')}")
            return PaidOutcome("error", code=mp.Codes.PAYMENT_PENDING,
                               message=(f"Still processing. Get the result with payment_status(call_id=\"{live['id']}\"); "
                                        "do not call again, that would pay again."),
                               status={"callId": live["id"], "resume": "payment_status"})
        return self.outcome_from_job(live, a)

    def _approval_outcome(self, job: dict[str, Any], appr: dict[str, Any], url: str) -> PaidOutcome:
        return PaidOutcome(
            "error", code=mp.Codes.APPROVAL_REQUIRED,
            message=(f"This payment is over the spend policy's approval threshold. Approve it at {url} to continue with "
                     f"payment and execution, then get the result with payment_status(call_id=\"{job['id']}\"). If the "
                     "result is not collected within 15 minutes, the payment is refunded automatically."),
            decision=mp.decision_view({"decision_id": appr.get("decision_id"), "summary": appr.get("detail"),
                                       "approval_id": appr.get("approval_id"), "result": "approval"}),
            status={"callId": job["id"], "approvalId": appr.get("approval_id"), "approvalUrl": url, "resume": "payment_status"})

    def outcome_from_job(self, job: dict[str, Any], a: dict[str, Any] | None = None) -> PaidOutcome:
        a = a or self.market.agent_row(job.get("agent_id") or "") or {"id": job.get("agent_id"), "name": job.get("agent_id")}
        st = job.get("status")
        dv = mp.decision_view(job.get("decision"))
        receipt = job.get("receipt")
        rv = mp.receipt_view(receipt, explorer=self.rail.explorer) if isinstance(receipt, dict) and receipt else None
        status = {"callId": job.get("id"), "invocationId": job.get("invocation_id")}
        if st in ("succeeded", "free"):
            body = {"result": job.get("result"), "receipt": receipt, "invocation_id": job.get("invocation_id"),
                    "duration_ms": job.get("duration_ms"), "quote": job.get("quote")}
            o = self._result(a, body)
            o.decision = dv
            o.status = status
            return o
        code = JOB_CODES.get(str(st)) or ORDER_ERRORS.get(str(job.get("code") or "")) or "error"
        if code == mp.Codes.PAYMENT_PENDING:
            status["resume"] = "payment_status"
        if job.get("credit"):
            status["credit"] = job["credit"]
        return PaidOutcome("error", code=code, message=str(job.get("error") or st), decision=dv, receipt=rv,
                           refund=job.get("refund"), status=status)

    # ------------------------------------------------------------------ resume / status
    async def payment_status(self, user: dict[str, Any] | None, *, call_id: str | None = None,
                             payment_id: str | None = None) -> PaidOutcome:
        """The result of an earlier paid call: a delegated call (``call_id``), or a payment id (the invocation id)
        whose result was not handed over yet. Never pays."""
        if not user:
            return self.unauthorized()
        if call_id:
            job = self.calls.jobs.get(call_id)
            if not job or job.get("user_id") != user["id"]:
                return PaidOutcome("error", code="not_found", message="Call not found")
            if job["status"] == "running":
                appr = next((e for e in job["events"] if e.get("status") == "approval"), None)
                return PaidOutcome("error", code=mp.Codes.APPROVAL_REQUIRED if appr else mp.Codes.PAYMENT_PENDING,
                                   message=T_APPROVAL if appr else "Processing…",
                                   status={"callId": call_id, "approvalId": (appr or {}).get("approval_id")})
            if job["status"] == "payment_unconfirmed":
                job = await self.calls.collect(call_id, user) or job
            return self.outcome_from_job(job)
        if payment_id:
            inv_id = self.market.rail.find(payment_id) if self.market.rail is not None else None
            inv = self.market.invocation(inv_id) if inv_id else None
            if not inv or inv.get("user_id") != user["id"]:
                return PaidOutcome("error", code="not_found", message="Payment not found")
            a = self.market.agent_row(inv["agent_id"]) or {"id": inv["agent_id"], "name": inv["agent_id"]}
            return await self.collect(user, a, inv["input"] if isinstance(inv["input"], dict) else loads(inv["input"], {}),
                                      inv_id, client=inv.get("client") or "mcp", consumer=inv.get("consumer"), wait=0)
        return PaidOutcome("error", code="invalid_input", message="call_id or payment_id is required")


T_APPROVAL = "Waiting for human approval"


def _json(r: httpx.Response) -> dict[str, Any]:
    try:
        v = r.json()
        return v if isinstance(v, dict) else {"data": v}
    except ValueError:
        return {"detail": r.text[:300]}


async def png_content(result: Any) -> mt.ImageContent | None:
    """Fetch a market media PNG and wrap it as MCP image content (hosts like Claude render it inline)."""
    url = result.get("png_url") if isinstance(result, dict) else None
    if not url:
        return None
    try:
        async with httpx.AsyncClient(timeout=10) as http:
            r = await http.get(url)
        if r.status_code == 200 and r.headers.get("content-type", "").startswith("image/png"):
            return mt.ImageContent(type="image", data=base64.b64encode(r.content).decode(), mime_type="image/png")
    except httpx.HTTPError:
        return None
    return None
