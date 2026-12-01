"""MandatePay backend for AgentPort (shared by the MCP, OpenAI and A2A bindings).

Bridges priced MCP tool calls (and OpenAI-binding skill calls) to the market's x402 HTTP paywall:

* challenge   POST /api/v1/agents/{id}/invoke without payment → 402 Cart Mandate → x402 v2 ``PaymentRequired``
* redeem      ``hsp-payment`` → retry invoke with ``X-HSP-Payment``; ``signed-mandate`` → relay to the HSP
              Gateway first, then retry
* delegated   authenticated client without the extension → pay from the user's custodied wallet through
              the spend-policy guard (CallJobs), with URL elicitation / resumable approvals
"""
from __future__ import annotations

import asyncio
import base64
import json
import logging
from typing import Any

import httpx
import mcp_types as mt
from hspkit.canonical import fmt_amount, to_decimal
from hspkit.db import Database, loads
from hspkit.mandatepay import spec as mp
from hspkit.mandatepay.server import PaidCall, PaidOutcome, request_headers
from hspkit.mandatepay.settle import RelayError, relay_signed_mandate
from hspkit.runtime import HspRuntime

from .auth import Auth
from .calls import CallJobs
from .market import MERCHANT_NAME, Market

log = logging.getLogger("agent_market.mcp")

SKILL_PREFIX = "skill_"
PAYMENT_ERRORS = {"payment_pending": mp.Codes.PAYMENT_PENDING, "payment_expired": mp.Codes.PAYMENT_EXPIRED,
                  "payment_failed": mp.Codes.PAYMENT_INVALID, "unknown_payment": mp.Codes.PAYMENT_INVALID,
                  "missing_payment": mp.Codes.PAYMENT_REQUIRED, "payment_resource_mismatch": mp.Codes.PAYMENT_INVALID}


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

    # ------------------------------------------------------------------ catalogue
    @property
    def gateway_public(self) -> str:
        return (self.rt.gateway_url or "http://localhost:4000").rstrip("/")

    def refresh_catalog(self) -> list[dict[str, Any]]:
        rows = self.market.list_agents()
        self.tool_to_agent = {tool_name(a["id"]): a["id"] for a in rows}
        return rows

    def pricing(self, view: dict[str, Any]) -> dict[str, Any]:
        model = (view.get("pricing") or {}).get("model", "per_call")
        return mp.pricing_info(view.get("price_list") or [], merchant=self.merchant_name, model=model,
                               quote_tool="market_quote",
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

        Delegated payment needs ``pay``; a read-only token is treated like an anonymous client for payments
        (x402 PaymentRequired) and only unlocks the read tools."""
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

    async def _invoke(self, agent_id: str, input_: dict[str, Any], *, payment_id: str | None = None,
                      consumer: str = "mcp-client", client: str = "mcp") -> httpx.Response:
        headers = {mp.HEADER_HSP_PAYMENT: payment_id} if payment_id else {}
        async with httpx.AsyncClient(timeout=180) as http:
            return await http.post(f"{self.self_url}/api/v1/agents/{agent_id}/invoke", headers=headers,
                                   json={"input": input_, "consumer": consumer, "client": client})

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

    async def challenge(self, c: PaidCall, a: dict[str, Any], input_: dict[str, Any],
                        client: str = "mcp") -> PaidOutcome:
        r = await self._invoke(a["id"], input_, consumer=self._consumer(c), client=client)
        body = _json(r)
        if r.status_code == 402:
            required = mp.payment_required_from_paywall(
                body, resource_url=self.resource_url(client, c.tool, a["id"]),
                description=f"{a['name']} — 1 call", call={"name": c.tool, "arguments": c.arguments}, quote=body.get("quote"))
            amount = mp.requirement_amount_usd(required)
            if c.max_price_usd and to_decimal(amount) > to_decimal(c.max_price_usd):
                return PaidOutcome("error", code=mp.Codes.PRICE_EXCEEDED, payment_required=required,
                                   message=f"Price ${amount} exceeds the price cap ${fmt_amount(c.max_price_usd)}")
            return PaidOutcome("payment_required", payment_required=required, quote=body.get("quote"),
                               status={"invocationId": body.get("invocation_id")})
        if r.status_code < 300:          # free skill
            return self._result(a, body)
        return PaidOutcome("error", code="invalid_input" if r.status_code in (400, 413, 422) else "upstream_error",
                           message=str(body.get("detail") or body.get("message") or f"HTTP {r.status_code}"))

    async def redeem(self, c: PaidCall, a: dict[str, Any], input_: dict[str, Any], client: str = "mcp") -> PaidOutcome:
        try:
            payload = mp.validate_payload(c.payment)
        except ValueError as e:
            return PaidOutcome("error", code=mp.Codes.PAYMENT_INVALID, message=str(e))
        p = payload["payload"]
        if p["type"] == mp.PAYLOAD_SIGNED_MANDATE:
            try:
                await relay_signed_mandate(self.rt.gateway_url or "", p["flowId"], p["paymentMandate"])
            except RelayError as e:
                return PaidOutcome("error", code=mp.Codes.PAYMENT_INVALID, message=f"The HSP Gateway rejected the signed mandate: {e}")
        payment_id = p.get("paymentId") or ""
        deadline = asyncio.get_running_loop().time() + 25
        while True:
            r = await self._invoke(a["id"], input_, payment_id=payment_id, consumer=self._consumer(c), client=client)
            body = _json(r)
            if r.status_code == 402 and body.get("error") == "payment_pending" and asyncio.get_running_loop().time() < deadline:
                await asyncio.sleep(0.5)
                continue
            break
        return self._from_invoke(a, r.status_code, body)

    def _from_invoke(self, a: dict[str, Any], status: int, body: dict[str, Any]) -> PaidOutcome:
        if status == 200:
            return self._result(a, body)
        receipt = body.get("receipt")
        if status == 402:
            code = PAYMENT_ERRORS.get(str(body.get("error")), mp.Codes.PAYMENT_INVALID)
            return PaidOutcome("error", code=code, message=str(body.get("message") or body.get("error")),
                               status={"hspStatus": body.get("hsp_status"), "invocationId": body.get("invocation_id")})
        if status == 409:
            return PaidOutcome("error", code=mp.Codes.INPUT_MISMATCH, message=str(body.get("message")))
        if status == 502:
            return PaidOutcome("error", code=mp.Codes.EXECUTION_FAILED,
                               message=f"Agent run failed — refunded automatically: {body.get('message')}",
                               receipt=mp.receipt_view(receipt, explorer=self.gateway_public) if receipt else None,
                               refund=body.get("refund"), status={"invocationId": body.get("invocation_id")})
        return PaidOutcome("error", code="upstream_error", message=str(body.get("detail") or body.get("message") or status))

    def _result(self, a: dict[str, Any], body: dict[str, Any], image: mt.ImageContent | None = None) -> PaidOutcome:
        result = body.get("result")
        receipt = body.get("receipt")
        content: list[Any] = [mt.TextContent(type="text", text=render_text(a, result))]
        if image is not None:
            content.append(image)
        return PaidOutcome(
            "result", content=content,
            structured={"agent": {"id": a["id"], "name": a["name"]}, "result": result,
                        "invocationId": body.get("invocation_id"), "durationMs": body.get("duration_ms"),
                        "quote": body.get("quote")},
            receipt=mp.receipt_view(receipt, explorer=self.gateway_public) if receipt else None,
            settlement=mp.settlement_response(receipt) if receipt else None,
            status={"invocationId": body.get("invocation_id")})

    # ------------------------------------------------------------------ delegated
    async def delegated(self, c: PaidCall, a: dict[str, Any], input_: dict[str, Any], *,
                        approval_hold_sec: float | None = None, client: str = "mcp") -> PaidOutcome:
        user = c.principal
        cap = c.max_price_usd or self.install_cap(user, a["id"])
        job = self.calls.start(user, a["id"], input_, max_price_usd=cap, client=client, approval_wait=600)
        live = self.calls.jobs[job["id"]]
        loop = asyncio.get_running_loop()
        end = loop.time() + 150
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
            return PaidOutcome("error", code=mp.Codes.PAYMENT_PENDING, message="Still processing. Check with payment_status.",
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
        rv = mp.receipt_view(receipt, explorer=self.gateway_public) if receipt else None
        status = {"callId": job.get("id"), "invocationId": job.get("invocation_id")}
        if st == "succeeded":
            o = self._result(a, {"result": job.get("result"), "receipt": receipt, "invocation_id": job.get("invocation_id"),
                                 "duration_ms": job.get("duration_ms"), "quote": job.get("quote")})
            o.decision = dv
            o.status = status
            return o
        code = {"blocked": mp.Codes.POLICY_BLOCKED, "approval_pending": mp.Codes.APPROVAL_REQUIRED,
                "approval_timeout": mp.Codes.APPROVAL_TIMEOUT,
                "price_exceeded": mp.Codes.PRICE_EXCEEDED, "payment_failed": mp.Codes.SETTLEMENT_FAILED,
                "agent_failed": mp.Codes.EXECUTION_FAILED}.get(str(st), "error")
        return PaidOutcome("error", code=code, message=str(job.get("error") or st), decision=dv, receipt=rv,
                           refund=job.get("refund"), status=status)

    # ------------------------------------------------------------------ resume / status
    async def payment_status(self, user: dict[str, Any] | None, *, call_id: str | None = None,
                             payment_id: str | None = None) -> PaidOutcome:
        if call_id:
            job = self.calls.jobs.get(call_id)
            if not job or (user and job.get("user_id") != user["id"]):
                return PaidOutcome("error", code="not_found", message="Call not found")
            if job["status"] == "running":
                appr = next((e for e in job["events"] if e.get("status") == "approval"), None)
                return PaidOutcome("error", code=mp.Codes.APPROVAL_REQUIRED if appr else mp.Codes.PAYMENT_PENDING,
                                   message="Waiting for human approval" if appr else "Processing…",
                                   status={"callId": call_id, "approvalId": (appr or {}).get("approval_id")})
            return self.outcome_from_job(job)
        if payment_id:
            inv = self.db.one("SELECT * FROM invocations WHERE payment_id = ?", (payment_id,))
            if not inv:
                return PaidOutcome("error", code="not_found", message="Payment not found")
            a = self.market.agent_row(inv["agent_id"]) or {"id": inv["agent_id"], "name": inv["agent_id"]}
            r = await self._invoke(inv["agent_id"], loads(inv["input"], {}), payment_id=payment_id, consumer=inv["consumer"] or "mcp")
            return self._from_invoke(a, r.status_code, _json(r))
        return PaidOutcome("error", code="invalid_input", message="call_id or payment_id is required")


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
