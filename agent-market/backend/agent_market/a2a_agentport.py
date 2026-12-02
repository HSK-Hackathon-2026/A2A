"""AgentPort over A2A — every listed agent is an A2A agent with its own Agent Card and JSON-RPC endpoint.

  GET  /.well-known/agent-card.json                    AgentPort's own card (all agents as skills)
  GET  /a2a/agents                                     registry: the Agent Card of every listed agent
  GET  /a2a/agents/{id}/.well-known/agent-card.json    one agent's card
  POST /a2a/agents/{id}                                JSON-RPC 2.0: message/send · tasks/get · tasks/cancel
  POST /a2a                                            shared endpoint (the agent comes from metadata agentport.skillId)

Providers do not need to speak A2A: AgentPort fronts their agents (Python upload or HTTP API), opens the HSP order of
each call on HSP's Agentic Payment MCP server, asks HSP whether it was paid as agreed and runs the agent. A paid task
needs an AgentPort account (``Authorization: Bearer <API token with the pay scope>``, the card's ``security``) and the
paying wallet: message metadata ``org.hsp2026/mandatepay/payer`` for a self-custody payer, else the account's
custodial wallet pays through its Spend Guard. Payments follow the A2A x402 extension (see ``a2a.py``); invocations
made this way are recorded with the ``a2a`` channel. Each card also carries the seller's credit (tier, counted
reviews, average, price ceiling) so buyer agents can choose from the registry.
"""
from __future__ import annotations

import json
import logging
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from hspkit.db import Database, dumps, loads
from hspkit.mandatepay import spec as mp
from hspkit.mandatepay.server import PaidCall, PaidOutcome
from hspkit.util import iso_now, new_id

from . import a2a
from .a2a import RpcError
from .market import Market
from .mcp_bridge import UNAUTHORIZED_MESSAGE, MarketBackend, tool_name

log = logging.getLogger("agent_market.a2a_agentport")

MODE_A2A = "a2a"
PAYMENT_CODES = {mp.Codes.PAYMENT_INVALID, mp.Codes.PAYMENT_EXPIRED, mp.Codes.PAYMENT_REQUIRED, mp.Codes.NOT_COLLECTED}
BEARER = {"bearer": {"type": "http", "scheme": "bearer",
                     "description": "AgentPort account API token with the pay scope: paid tasks are ordered and paid "
                                    "for this account (its custodial wallet, or the wallet named in "
                                    f"message.metadata['{a2a.META_PAYER}'])"}}


class AgentPortA2A:
    def __init__(self, *, db: Database, market: Market, backend: MarketBackend, public_url: str):
        self.db = db
        self.market = market
        self.backend = backend
        self.public = public_url.rstrip("/")

    # ------------------------------------------------------------------ cards
    def credit_brief(self, v: dict[str, Any]) -> dict[str, Any] | None:
        rep = self.market.reputation
        pid = (v.get("provider") or {}).get("id")
        return rep.credit_brief(pid) if rep is not None and pid else None

    def credit(self, v: dict[str, Any]) -> dict[str, Any]:
        """The seller's credit as the market counts it (reviews of paid calls): what a buyer agent can judge by."""
        return self.backend.credit(v)

    def card(self, v: dict[str, Any]) -> dict[str, Any]:
        """A2A Agent Card of one AgentPort agent (``v`` = ``market.view(row, detail=True)``)."""
        url = f"{self.public}/a2a/agents/{v['id']}"
        page = f"{self.public}/agents/{v['id']}"
        sample = v.get("sample_input") or {}
        return {
            "protocolVersion": a2a.PROTOCOL_VERSION,
            "name": v["name"],
            "description": v.get("description") or v.get("summary") or "",
            "url": url,
            "preferredTransport": "JSONRPC",
            "additionalInterfaces": [{"url": url, "transport": "JSONRPC"}],
            "version": str(v.get("version") or "1"),
            "provider": {"organization": (v.get("provider") or {}).get("name") or "AgentPort provider", "url": page},
            "documentationUrl": page,
            "capabilities": {
                "streaming": False, "pushNotifications": False, "stateTransitionHistory": False,
                "extensions": [
                    {"uri": a2a.X402_EXTENSION, "required": True,
                     "description": "x402 payment per call: MandatePay hsp-mandate scheme, an HSP order paid through "
                                    "HSP's Agentic Payment MCP server and settled on chain",
                     "params": {"schemes": [mp.SCHEME], "x402Version": mp.X402_VERSION,
                                "standard": f"{mp.IDENTIFIER} {mp.VERSION}", "spec": f"{self.public}/standards/mandatepay",
                                "payerMetadataKey": a2a.META_PAYER, **self.backend.rail_view()}},
                    {"uri": a2a.PRICING_EXTENSION, "required": False,
                     "description": "AgentPort price list (fee included) and input schema",
                     "params": {"agentId": v["id"], "category": v.get("category"), "icon": v.get("icon"),
                                "provider": (v.get("provider") or {}).get("name"), "merchant": self.backend.merchant_name,
                                "priceSummary": v.get("price_summary"), "priceList": v.get("price_list") or [],
                                "pricing": self.backend.pricing(v), "inputSchema": v.get("input_schema") or {},
                                "sampleInput": sample}},
                    {"uri": a2a.CREDIT_EXTENSION, "required": False,
                     "description": "The seller's credit on AgentPort: tier, counted reviews of paid calls, average "
                                    "score and the price ceiling of its tier",
                     "params": self.credit(v)},
                ],
            },
            "securitySchemes": BEARER,
            "security": [{"bearer": []}],
            "defaultInputModes": ["application/json", "text/plain"],
            "defaultOutputModes": ["application/json", "text/plain"],
            "skills": [{"id": v["id"], "name": v["name"], "description": v.get("summary") or "",
                        "tags": [t for t in [*(v.get("tags") or []), v.get("category")] if t],
                        "examples": [json.dumps(sample, ensure_ascii=False)] if sample else [],
                        "inputModes": ["application/json", "text/plain"],
                        "outputModes": ["application/json", "text/plain"]}],
        }

    def registry(self) -> list[dict[str, Any]]:
        out = []
        for v in self.market.list_agents():
            row = self.market.agent_row(v["id"])
            if not row:
                continue
            d = self.market.view(row, detail=True)
            card = self.card(d)
            out.append({"id": d["id"], "name": d["name"], "category": d["category"], "icon": d["icon"],
                        "url": f"{self.public}/a2a/agents/{d['id']}",
                        "card_url": f"{self.public}/a2a/agents/{d['id']}/.well-known/agent-card.json",
                        # the same short form as GET /api/v1/agents (the card extension keeps its camelCase params)
                        "credit": self.credit_brief(d), "card": card})
        return out

    def gateway_card(self) -> dict[str, Any]:
        """AgentPort's own card: one A2A endpoint whose skills are the listed agents (+ the MCP / API bindings)."""
        agents = self.market.list_agents()
        rail = self.backend.rail_view()
        return {
            "protocolVersion": a2a.PROTOCOL_VERSION,
            "name": "AgentPort",
            "description": "The Gateway to Agent Economy — find agents, delegate to them, and settle every call on HSP",
            "url": f"{self.public}/a2a",
            "preferredTransport": "JSONRPC",
            "version": "1.0.0",
            "provider": {"organization": "AgentPort", "url": self.public},
            "documentationUrl": f"{self.public}/integrations",
            "capabilities": {"streaming": False, "pushNotifications": False,
                             "extensions": [{"uri": a2a.X402_EXTENSION, "required": True,
                                             "description": "x402 payment per call (MandatePay hsp-mandate, HSP MCP rail)",
                                             "params": {"schemes": [mp.SCHEME], "skillMetadataKey": a2a.META_SKILL,
                                                        "payerMetadataKey": a2a.META_PAYER, **rail}}]},
            "securitySchemes": BEARER,
            "security": [{"bearer": []}],
            "defaultInputModes": ["application/json", "text/plain"],
            "defaultOutputModes": ["application/json", "text/plain"],
            "registry": f"{self.public}/a2a/agents",
            "payment": {"protocol": "MandatePay 0.1 (org.hsp2026/mandatepay) · x402 v2 · A2A x402 · HSP Agentic Payment MCP",
                        "a2a": f"{self.public}/a2a/agents", "mcp": f"{self.public}/mcp", "openai": f"{self.public}/v1",
                        "headers": [mp.HEADER_REQUIRED, mp.HEADER_SIGNATURE, mp.HEADER_RESPONSE, mp.HEADER_HSP_PAYMENT,
                                    mp.HEADER_PAYER],
                        "rail": mp.RAIL, "merchant": rail["merchant"], "payTo": rail["payTo"],
                        "network": rail["network"], "chainId": rail["chainId"], "assets": [rail["asset"]],
                        "explorer": rail["explorer"]},
            "skills": [{"id": a["id"], "name": a["name"], "description": a["summary"],
                        "tags": [t for t in [*(a.get("tags") or []), a.get("category")] if t],
                        "price_list": a["price_list"], "a2a": f"{self.public}/a2a/agents/{a['id']}",
                        "invoke": f"{self.public}/api/v1/agents/{a['id']}/invoke"} for a in agents],
        }

    # ------------------------------------------------------------------ task store
    def _load(self, task_id: str) -> dict[str, Any] | None:
        row = self.db.one("SELECT * FROM a2a_tasks WHERE id = ? AND service = 'agentport'", (task_id,))
        if row:
            row["data"] = loads(row["data"], {})
            row["input"] = loads(row["input"], {})
        return row

    def _save(self, task: dict[str, Any], *, agent_id: str, user_id: str | None = None,
              input_: dict[str, Any] | None = None, payment_id: str | None = None,
              invocation_id: str | None = None) -> dict[str, Any]:
        prev = self.db.one("SELECT created_at, input, payment_id, invocation_id, user_id FROM a2a_tasks WHERE id = ?",
                           (task["id"],))
        self.db.insert("a2a_tasks", {
            "id": task["id"], "context_id": task["contextId"], "service": "agentport", "agent_id": agent_id,
            "user_id": user_id or (prev or {}).get("user_id"), "state": task["status"]["state"],
            "input": dumps(input_) if input_ is not None else (prev or {}).get("input"),
            "payment_id": payment_id or (prev or {}).get("payment_id"),
            "invocation_id": invocation_id or (prev or {}).get("invocation_id"),
            "data": dumps(task), "created_at": (prev or {}).get("created_at") or iso_now(), "updated_at": iso_now(),
        }, or_replace=True)
        return task

    # ------------------------------------------------------------------ JSON-RPC
    async def handle(self, body: Any, agent_hint: str | None, user: dict[str, Any] | None = None,
                     reader: dict[str, Any] | None = None) -> dict[str, Any]:
        """``user``: the principal with the pay scope (pays for tasks); ``reader``: with at least the read scope
        (reads its own tasks)."""
        rid = body.get("id") if isinstance(body, dict) else None
        try:
            rid, method, params = a2a.parse_request(body)
            if method == "message/send":
                return a2a.rpc_result(rid, await self.on_send(params, agent_hint, user))
            if method == "tasks/get":
                return a2a.rpc_result(rid, self.on_get(params, agent_hint, reader or user))
            if method == "tasks/cancel":
                return a2a.rpc_result(rid, self.on_cancel(params, agent_hint, user))
            if method in ("message/stream", "tasks/resubscribe") or method.startswith("tasks/pushNotificationConfig/"):
                raise RpcError(a2a.UNSUPPORTED_OPERATION, f"{method} is not supported (no streaming or push)")
            raise RpcError(a2a.METHOD_NOT_FOUND, f"Unknown method: {method}")
        except RpcError as e:
            return a2a.rpc_error(rid, e.code, e.message, e.data)
        except Exception as e:  # noqa: BLE001 - never leak a stack trace over JSON-RPC
            log.exception("a2a request failed")
            return a2a.rpc_error(rid, a2a.INTERNAL_ERROR, f"Internal error: {e}")

    def _agent(self, agent_id: str | None) -> dict[str, Any]:
        a = self.market.agent_row(agent_id or "") if agent_id else None
        if not a or a["status"] != "active":
            raise RpcError(a2a.INVALID_PARAMS, f"Agent '{agent_id}' not found")
        return a

    def _task_for(self, task_id: Any, agent_hint: str | None, user: dict[str, Any] | None) -> dict[str, Any]:
        """A task of this agent that belongs to the caller (anyone else's task does not exist for them)."""
        row = self._load(str(task_id or ""))
        if not row or (agent_hint and row["agent_id"] != agent_hint):
            raise RpcError(a2a.TASK_NOT_FOUND, "Task not found")
        if row.get("user_id") and (not user or row["user_id"] != user["id"]):
            raise RpcError(a2a.TASK_NOT_FOUND, "Task not found")
        return row

    def parse_input(self, a: dict[str, Any], message: dict[str, Any]) -> dict[str, Any]:
        """DataPart → the agent input (``{"input": {...}}`` or the object itself); TextPart → JSON, or the text mapped
        onto the agent's single text field (``text`` / ``query`` / ``prompt``)."""
        data = a2a.message_data(message)
        if data is not None:
            if isinstance(data.get("input"), dict):
                return dict(data["input"])
            return {k: v for k, v in data.items() if k != "skill"}
        text = a2a.message_text(message)
        schema = loads(a["input_schema"], {}) or {}
        if text:
            try:
                v = json.loads(text)
                if isinstance(v, dict):
                    return v
            except ValueError:
                pass
            props = schema.get("properties") or {}
            for k in ("text", "query", "prompt"):
                if k in props:
                    return {k: text}
            req = schema.get("required") or []
            if len(req) == 1 and (props.get(req[0]) or {}).get("type") == "string":
                return {req[0]: text}
        raise RpcError(a2a.INVALID_PARAMS, "Input required: send it as a DataPart (JSON)",
                       {"inputSchema": schema, "sampleInput": loads(a["sample_input"], {})})

    @staticmethod
    def _payer_of(meta: dict[str, Any]) -> str | None:
        v = meta.get(a2a.META_PAYER)
        if v is None or v == "":
            return None
        if not isinstance(v, str):
            raise RpcError(a2a.INVALID_PARAMS, f"{a2a.META_PAYER} must be the paying wallet's address")
        return v

    async def on_send(self, params: dict[str, Any], agent_hint: str | None,
                      user: dict[str, Any] | None = None) -> dict[str, Any]:
        message = params.get("message")
        if not isinstance(message, dict) or not isinstance(message.get("parts"), list):
            raise RpcError(a2a.INVALID_PARAMS, "params.message.parts is required")
        meta = {**(params.get("metadata") or {}), **(message.get("metadata") or {})}
        if message.get("taskId"):
            return await self._continue(message, meta, agent_hint, user)
        data = a2a.message_data(message) or {}
        a = self._agent(agent_hint or meta.get(a2a.META_SKILL) or data.get("skill"))
        input_ = self.parse_input(a, message)
        tid, ctx = new_id("task"), str(message.get("contextId") or new_id("ctx"))
        c = PaidCall(tool=tool_name(a["id"]), arguments=input_, mode=MODE_A2A, principal=user,
                     payer=self._payer_of(meta))
        o = await self.backend.challenge(c, a, input_, client="a2a")
        if o.kind == "payment_required" and o.payment_required:
            req = o.payment_required
            ref = mp.hsp_ref(req)
            msg = a2a.agent_message(
                [a2a.text_part(f"One call to {a['name']} requires a payment of ${ref['amountUsd']} {ref.get('coin') or ''} "
                               f"on {ref.get('network')} to {ref.get('merchant')} (HSP order {ref.get('flowId')}, paid from "
                               f"{ref.get('payer')}). Pay that order through HSP, then send the payment on the same task "
                               "with payment-submitted.")],
                task_id=tid, context_id=ctx, metadata={a2a.X402_STATUS: a2a.PAYMENT_REQUIRED, a2a.X402_REQUIRED: req})
            task = a2a.task_object(tid, ctx, "input-required", message=msg, metadata={"agentport.agentId": a["id"]})
            return self._save(task, agent_id=a["id"], user_id=(user or {}).get("id"), input_=input_,
                              payment_id=ref.get("paymentId"), invocation_id=(o.status or {}).get("invocationId"))
        if o.kind == "result":                                      # nothing to pay: no payment round trip
            return self._save(self._completed(tid, ctx, a, o), agent_id=a["id"], user_id=(user or {}).get("id"),
                              input_=input_)
        if o.code in ("invalid_input", "unknown_skill"):
            raise RpcError(a2a.INVALID_PARAMS, o.message or "Invalid input")
        if o.code == mp.Codes.UNAUTHORIZED:
            raise RpcError(a2a.UNAUTHORIZED, o.message or UNAUTHORIZED_MESSAGE, {"error": mp.Codes.UNAUTHORIZED})
        return self._save(self._failed(tid, ctx, a, o), agent_id=a["id"], user_id=(user or {}).get("id"), input_=input_)

    async def _continue(self, message: dict[str, Any], meta: dict[str, Any], agent_hint: str | None,
                        user: dict[str, Any] | None) -> dict[str, Any]:
        if not user:
            raise RpcError(a2a.UNAUTHORIZED, UNAUTHORIZED_MESSAGE, {"error": mp.Codes.UNAUTHORIZED})
        row = self._task_for(message.get("taskId"), agent_hint, user)
        if row["state"] in a2a.TERMINAL:
            raise RpcError(a2a.UNSUPPORTED_OPERATION, f"This task has already ended ({row['state']}): send a new task")
        a = self._agent(row["agent_id"])
        tid, ctx = row["id"], row["context_id"]
        status = meta.get(a2a.X402_STATUS)
        if status == a2a.PAYMENT_REJECTED:
            if self._submitted(row):
                raise RpcError(a2a.TASK_NOT_CANCELABLE, "A payment was already submitted for this task: send "
                                                        "payment-submitted again to collect the result")
            self._drop_order(row)
            task = a2a.task_object(tid, ctx, "canceled", message=a2a.agent_message(
                [a2a.text_part("The payment was rejected, so the task was closed. The unpaid order is no longer open.")],
                task_id=tid, context_id=ctx,
                metadata={a2a.X402_STATUS: a2a.PAYMENT_REJECTED}), metadata={"agentport.agentId": a["id"]})
            return self._save(task, agent_id=a["id"])
        if status != a2a.PAYMENT_SUBMITTED or not isinstance(meta.get(a2a.X402_PAYLOAD), dict):
            raise RpcError(a2a.INVALID_PARAMS, "metadata must include x402.payment.status=payment-submitted and x402.payment.payload")
        payload = meta[a2a.X402_PAYLOAD]
        try:
            mp.validate_payload(payload)
        except ValueError as e:
            raise RpcError(a2a.INVALID_PARAMS, f"x402.payment.payload: {e}") from e
        if row.get("payment_id") and mp.payment_id_of(payload) not in (row["payment_id"], f"{mp.RAIL}:{self._flow(row)}"):
            raise RpcError(a2a.INVALID_PARAMS, "The payment names another order than this task's")
        c = PaidCall(tool=tool_name(a["id"]), arguments=row["input"], mode=MODE_A2A, payment=payload, principal=user)
        o = await self.backend.redeem(c, a, row["input"], client="a2a")
        if o.kind == "result":
            task = self._completed(tid, ctx, a, o)
        elif o.code == mp.Codes.PAYMENT_PENDING:
            task = self._pending(tid, ctx, a, o)
        else:
            task = self._failed(tid, ctx, a, o)
        return self._save(task, agent_id=a["id"], invocation_id=(o.status or {}).get("invocationId"))

    def _flow(self, row: dict[str, Any]) -> str | None:
        inv = self.market.invocation(row.get("invocation_id") or "") if row.get("invocation_id") else None
        return (inv or {}).get("flow_id")

    @staticmethod
    def _submitted(row: dict[str, Any]) -> bool:
        """A payment was submitted on this task (the result is still to come): it can be neither canceled nor
        rejected, the money may have moved."""
        return a2a.status_metadata(row.get("data") or {}).get(a2a.X402_STATUS) == a2a.PAYMENT_PENDING

    def _drop_order(self, row: dict[str, Any]) -> None:
        """The buyer will not pay this task's order: it stops counting against the account's open orders (the
        order itself stays known to the sweep, so a payment that lands anyway is still refunded or redeemable)."""
        inv_id = row.get("invocation_id") or row.get("payment_id")
        if inv_id:
            self.backend.release_order(inv_id)

    def on_get(self, params: dict[str, Any], agent_hint: str | None, user: dict[str, Any] | None = None) -> dict[str, Any]:
        return self._task_for(params.get("id"), agent_hint, user)["data"]

    def on_cancel(self, params: dict[str, Any], agent_hint: str | None, user: dict[str, Any] | None = None) -> dict[str, Any]:
        row = self._task_for(params.get("id"), agent_hint, user)
        if row["state"] != "input-required" or self._submitted(row):
            raise RpcError(a2a.TASK_NOT_CANCELABLE, f"The task cannot be canceled in this state ({row['state']}"
                                                    + (", payment submitted" if self._submitted(row) else "") + ")")
        self._drop_order(row)
        tid, ctx = row["id"], row["context_id"]
        task = a2a.task_object(tid, ctx, "canceled", message=a2a.agent_message(
            [a2a.text_part("Canceled before payment")], task_id=tid, context_id=ctx), metadata={"agentport.agentId": row["agent_id"]})
        return self._save(task, agent_id=row["agent_id"])

    # ------------------------------------------------------------------ results
    def _completed(self, tid: str, ctx: str, a: dict[str, Any], o: PaidOutcome) -> dict[str, Any]:
        st = o.structured or {}
        result = st.get("result")
        text = next((getattr(c, "text", "") for c in o.content if getattr(c, "type", "") == "text"), "") or "Done"
        parts: list[dict[str, Any]] = [a2a.text_part(text),
                                       a2a.data_part({"agentId": a["id"], "result": result,
                                                      "invocationId": st.get("invocationId"), "durationMs": st.get("durationMs"),
                                                      "quote": st.get("quote")})]
        if isinstance(result, dict):
            url = result.get("png_url") or result.get("image_url")
            if url:
                mime = "image/png" if (result.get("png_url") or str(url).endswith(".png")) else \
                    "image/svg+xml" if str(url).endswith(".svg") else None
                parts.append({"kind": "file", "file": {"uri": url, "name": f"{a['id']}-image", **({"mimeType": mime} if mime else {})}})
        meta: dict[str, Any] = {}
        if o.receipt:
            meta = {a2a.X402_STATUS: a2a.PAYMENT_COMPLETED, a2a.X402_RECEIPTS: [o.settlement] if o.settlement else [],
                    a2a.META_RECEIPT: o.receipt}
        paid = (f" · paid ${o.receipt.get('amountUsd')} {o.receipt.get('asset') or ''} (HSP {o.receipt.get('status') or 'paid'})"
                if o.receipt else "")
        msg = a2a.agent_message([a2a.text_part(f"{a['name']} completed{paid}")], task_id=tid, context_id=ctx, metadata=meta or None)
        artifact = {"artifactId": f"{tid}-result", "name": f"{a['name']} result", "parts": parts}
        return a2a.task_object(tid, ctx, "completed", message=msg, artifacts=[artifact], metadata={"agentport.agentId": a["id"]})

    def _pending(self, tid: str, ctx: str, a: dict[str, Any], o: PaidOutcome) -> dict[str, Any]:
        """Paid (or maybe paid), not confirmed by HSP yet: the task waits for the same payment to be sent again."""
        meta = {a2a.X402_STATUS: a2a.PAYMENT_PENDING, a2a.X402_ERROR: mp.Codes.PAYMENT_PENDING,
                mp.META_STATUS: o.status or {}}
        msg = a2a.agent_message([a2a.text_part(o.message or "HSP has not confirmed the payment yet")], task_id=tid,
                                context_id=ctx, metadata=meta)
        return a2a.task_object(tid, ctx, "input-required", message=msg, metadata={"agentport.agentId": a["id"]})

    def _failed(self, tid: str, ctx: str, a: dict[str, Any], o: PaidOutcome) -> dict[str, Any]:
        meta: dict[str, Any] = {a2a.X402_ERROR: o.code or "error"}
        if o.code in PAYMENT_CODES:
            meta[a2a.X402_STATUS] = a2a.PAYMENT_FAILED
        elif o.receipt:                     # paid, then the agent failed: the refund is in META_REFUND
            meta.update({a2a.X402_STATUS: a2a.PAYMENT_COMPLETED, a2a.META_RECEIPT: o.receipt,
                         a2a.X402_RECEIPTS: [mp.settlement_response({"tx_hash": o.receipt.get("txHash"),
                                                                     "network": o.receipt.get("network"),
                                                                     "token": o.receipt.get("asset"),
                                                                     "payer": o.receipt.get("payer")})]})
        if o.refund:
            meta[a2a.META_REFUND] = o.refund
        if o.status:
            meta[mp.META_STATUS] = o.status
        msg = a2a.agent_message([a2a.text_part(o.message or o.code or "Failed")], task_id=tid, context_id=ctx, metadata=meta)
        return a2a.task_object(tid, ctx, "failed", message=msg, metadata={"agentport.agentId": a["id"]})

    # ------------------------------------------------------------------ routes
    def router(self) -> APIRouter:
        r = APIRouter()

        @r.get("/a2a/agents")
        async def registry() -> dict:
            return {"registry": "AgentPort", "protocolVersion": a2a.PROTOCOL_VERSION, "rail": self.backend.rail_view(),
                    "agents": self.registry()}

        @r.get("/a2a/agents/{agent_id}/.well-known/agent-card.json")
        async def agent_card(agent_id: str) -> JSONResponse:
            row = self.market.agent_row(agent_id)
            if not row or row["status"] != "active":
                return JSONResponse({"detail": f"Agent '{agent_id}' not found"}, status_code=404)
            return JSONResponse(self.card(self.market.view(row, detail=True)))

        @r.post("/a2a/agents/{agent_id}")
        async def agent_rpc(agent_id: str, request: Request) -> JSONResponse:
            return await self._rpc(request, agent_id)

        @r.post("/a2a")
        async def gateway_rpc(request: Request) -> JSONResponse:
            return await self._rpc(request, None)

        return r

    async def _rpc(self, request: Request, agent_hint: str | None) -> JSONResponse:
        try:
            body = await request.json()
        except ValueError:
            return JSONResponse(a2a.rpc_error(None, a2a.PARSE_ERROR, "Could not parse the JSON body"))
        headers = {k.lower(): v for k, v in request.headers.items()}
        user = await self.backend.principal_from_headers(headers, "pay")
        reader = user or await self.backend.principal_from_headers(headers, "read")
        out = await self.handle(body, agent_hint, user, reader)
        out_headers = {}
        if a2a.X402_EXTENSION in (request.headers.get(a2a.EXTENSIONS_HEADER) or ""):
            out_headers[a2a.EXTENSIONS_HEADER] = a2a.X402_EXTENSION        # activated extension echoed back
        status = 200
        if (out.get("error") or {}).get("code") == a2a.UNAUTHORIZED:
            status = 401
            out_headers["WWW-Authenticate"] = "Bearer"
        return JSONResponse(out, status_code=status, headers=out_headers)
