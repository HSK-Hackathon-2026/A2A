"""Delego — the A2A AI agent service on top of AgentPort.

Delego works on the user's behalf: it understands the request with its LLM, finds the right AgentPort agents in the
A2A registry, delegates tasks to them over A2A and pays each one from the user's wallet through its built-in
spend-policy guard (``agent.py``). This module opens Delego itself to other agents:

  GET  /a2a/delego/.well-known/agent-card.json   Delego's Agent Card (bearer auth, budget extension)
  POST /a2a/delego                               JSON-RPC 2.0: message/send · tasks/get · tasks/cancel
                                                 (contextId = a Delego conversation, task = one agent run)
  GET  /api/v1/delego/history                    what Delego delegated (per call: agent, status, payment, A2A task)
                                                 and the requests other agents sent to Delego over A2A

Payments made for an A2A caller use the ``a2a`` channel of the spend policy, so the owner can allow, require
approval for, or block them separately from their own conversations. Each delegation is paid on the HSP MCP rail
from the account's custodial wallet (Spend Guard: pre-signature checks, spend policy, EIP-3009 signature, HSP submit);
receipts link the settlement transaction on the payment chain's explorer. A payment HSP has not confirmed yet is
reported as ``payment_unconfirmed`` (never paid again).
"""
from __future__ import annotations

import asyncio
import logging
from decimal import Decimal
from typing import Any

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse
from hspkit.canonical import fmt_amount, to_decimal
from hspkit.db import Database, dumps, loads
from hspkit.util import env_int, iso_now

from . import a2a
from .a2a import RpcError
from .auth import Auth
from .chat import ChatService

log = logging.getLogger("agent_market.delego")

APPROVAL_WAIT_SEC = 180
BLOCKING_SEC = env_int("DELEGO_A2A_BLOCKING_SEC", 150)
DEFAULT_BUDGET = "1.00"


class DelegoService:
    def __init__(self, *, db: Database, chat: ChatService, auth: Auth, ensure_wallet: Any, public_url: str,
                 rail: Any = None, reputation: Any = None):
        self.db = db
        self.chat = chat
        self.auth = auth
        self.ensure_wallet = ensure_wallet
        self.public = public_url.rstrip("/")
        self.rail = rail  # hspkit.rail.RailConfig: what the card says about where and in what Delego pays
        # reputation_service.Reputation: the current state of each purchase's review (a held review may have been
        # accepted since, a person may have reviewed a purchase Delego did not)
        self.reputation = reputation

    # ------------------------------------------------------------------ card
    def card(self) -> dict[str, Any]:
        url = f"{self.public}/a2a/delego"
        return {
            "protocolVersion": a2a.PROTOCOL_VERSION,
            "name": "Delego",
            "description": ("Think, Delegate, and Execute — an AI agent that takes care of work on the user's behalf. It "
                            "understands the request, finds specialist AgentPort agents over A2A and delegates to them, pays on "
                            "HSP within the user's spend policy, and returns the results with receipts."),
            **({"payment": {"rail": "hsp-mcp", "merchant": self.rail.merchant, "network": self.rail.token.network,
                            "chainId": self.rail.token.chain_id, "asset": self.rail.token.coin,
                            "explorer": self.rail.explorer,
                            "payer": "the calling account's custodial wallet, through its Spend Guard"}}
               if self.rail is not None else {}),
            "url": url,
            "preferredTransport": "JSONRPC",
            "additionalInterfaces": [{"url": url, "transport": "JSONRPC"}],
            "version": "1.0.0",
            "provider": {"organization": "Delego", "url": f"{self.public}/delego"},
            "documentationUrl": f"{self.public}/delego/connect",
            "capabilities": {
                "streaming": False, "pushNotifications": False, "stateTransitionHistory": False,
                "extensions": [{"uri": a2a.BUDGET_EXTENSION, "required": False,
                                "description": f"Set a per-request budget (USD) in message.metadata['{a2a.META_BUDGET}'] "
                                               f"(default ${DEFAULT_BUDGET}). Payments over the budget or the spend policy "
                                               "are blocked before signing.",
                                "params": {"metadataKey": a2a.META_BUDGET, "default": DEFAULT_BUDGET}}],
            },
            "securitySchemes": {"bearer": {"type": "http", "scheme": "bearer",
                                           "description": "AgentPort account API token with the pay scope — Delego pays "
                                                          "from this account's wallet"}},
            "security": [{"bearer": []}],
            "defaultInputModes": ["text/plain"],
            "defaultOutputModes": ["text/plain", "application/json"],
            "skills": [{
                "id": "delegate",
                "name": "Delegate a task",
                "description": ("Takes requests such as translation, web search, image generation or summarization, delegates "
                                "them over A2A to the right AgentPort agents, and returns the results, paid within the spend "
                                "policy."),
                "tags": ["delegation", "a2a", "x402", "hsp", "spend-policy"],
                "examples": ["Translate 'Agents now pay each other' into Korean",
                             "Search the latest news on HSP stablecoin payments and summarize it"],
                "inputModes": ["text/plain"], "outputModes": ["text/plain", "application/json"],
            }],
        }

    # ------------------------------------------------------------------ auth
    async def _principal(self, request: Request) -> dict[str, Any] | None:
        authz = request.headers.get("authorization", "")
        if not authz.lower().startswith("bearer "):
            return None
        ctx = self.auth.inspect_token(authz[7:].strip())
        if not ctx or not ctx.can("pay"):
            return None
        return await self.ensure_wallet(ctx.user)

    # ------------------------------------------------------------------ task views
    def _row(self, task_id: str, user_id: str) -> dict[str, Any] | None:
        return self.db.one("SELECT * FROM a2a_tasks WHERE id = ? AND service = 'delego' AND user_id = ?", (task_id, user_id))

    def _view(self, row: dict[str, Any]) -> dict[str, Any]:
        """Task view of a Delego run (live from memory, or the stored final state after a restart)."""
        run = self.chat.runs.get(row["id"])
        if run is None:
            stored = loads(row.get("data"), None)
            if stored:
                return stored
            return a2a.task_object(row["id"], row["context_id"], "failed", message=a2a.agent_message(
                [a2a.text_part("Run details not found (the server restarted)")], task_id=row["id"], context_id=row["context_id"]))
        return self._run_view(run, row["context_id"])

    def _run_view(self, run: dict[str, Any], context_id: str) -> dict[str, Any]:
        tid = run["id"]
        if run["status"] == "running":
            events = run["events"]
            pending = next((e for e in reversed(events) if e.get("type") == "approval_required"), None)
            text = next((e.get("text") for e in reversed(events) if e.get("type") == "status"), None) or "Working…"
            if pending:
                text = (f"This payment (${pending.get('amount_usd')}) needs human approval under the spend policy. It "
                        "continues once the account owner approves it in Delego.")
            return a2a.task_object(tid, context_id, "working",
                                   message=a2a.agent_message([a2a.text_part(text)], task_id=tid, context_id=context_id))
        res = run.get("result") or {}
        if res.get("mode") == "error":
            return a2a.task_object(tid, context_id, "failed", message=a2a.agent_message(
                [a2a.text_part(res.get("answer") or "Delego error")], task_id=tid, context_id=context_id))
        calls = res.get("calls") or []
        delegations = [{"agentId": c.get("agent_id"), "agent": c.get("title"), "status": c.get("status"),
                        "amountUsd": (c.get("receipt") or {}).get("amountUsd"), "txHash": (c.get("receipt") or {}).get("txHash"),
                        "verifyUrl": (c.get("receipt") or {}).get("verifyUrl"),
                        "a2aTaskId": (c.get("a2a") or {}).get("taskId"), "invocationId": c.get("invocation_id"),
                        "decision": (c.get("decision") or {}).get("summary"),
                        "review": _review_view(c.get("review")), "reviewSkipped": c.get("review_skipped")}
                       for c in calls]
        artifact = {"artifactId": f"{tid}-answer", "name": "Delego answer",
                    "parts": [a2a.text_part(res.get("answer") or ""),
                              a2a.data_part({"totalUsd": res.get("total_usd") or "0", "receipts": res.get("receipts") or [],
                                             "delegations": delegations, "model": res.get("mode")})]}
        msg = a2a.agent_message([a2a.text_part(f"Completed · {len(calls)} delegation{'' if len(calls) == 1 else 's'} · "
                                               f"total paid ${res.get('total_usd') or '0'}")],
                                task_id=tid, context_id=context_id)
        return a2a.task_object(tid, context_id, "completed", message=msg, artifacts=[artifact])

    def _store_final(self, run: dict[str, Any], context_id: str) -> None:
        try:
            task = self._run_view(run, context_id)
            self.db.update("a2a_tasks", "id", run["id"], {"state": task["status"]["state"], "data": dumps(task),
                                                         "updated_at": iso_now()})
        except Exception:  # noqa: BLE001
            log.exception("storing the final Delego A2A task failed")

    # ------------------------------------------------------------------ JSON-RPC
    async def handle(self, body: Any, user: dict[str, Any]) -> dict[str, Any]:
        rid = body.get("id") if isinstance(body, dict) else None
        try:
            rid, method, params = a2a.parse_request(body)
            if method == "message/send":
                return a2a.rpc_result(rid, await self.on_send(params, user))
            if method == "tasks/get":
                row = self._row(str(params.get("id") or ""), user["id"])
                if not row:
                    raise RpcError(a2a.TASK_NOT_FOUND, "Task not found")
                return a2a.rpc_result(rid, self._view(row))
            if method == "tasks/cancel":
                row = self._row(str(params.get("id") or ""), user["id"])
                if not row:
                    raise RpcError(a2a.TASK_NOT_FOUND, "Task not found")
                raise RpcError(a2a.TASK_NOT_CANCELABLE, "Delego tasks cannot be canceled: a payment may be in progress")
            if method in ("message/stream", "tasks/resubscribe") or method.startswith("tasks/pushNotificationConfig/"):
                raise RpcError(a2a.UNSUPPORTED_OPERATION, f"{method} is not supported (poll with tasks/get)")
            raise RpcError(a2a.METHOD_NOT_FOUND, f"Unknown method: {method}")
        except RpcError as e:
            return a2a.rpc_error(rid, e.code, e.message, e.data)
        except Exception as e:  # noqa: BLE001
            log.exception("delego a2a request failed")
            return a2a.rpc_error(rid, a2a.INTERNAL_ERROR, f"Internal error: {e}")

    async def on_send(self, params: dict[str, Any], user: dict[str, Any]) -> dict[str, Any]:
        message = params.get("message")
        if not isinstance(message, dict) or not isinstance(message.get("parts"), list):
            raise RpcError(a2a.INVALID_PARAMS, "params.message.parts is required")
        if message.get("taskId"):
            raise RpcError(a2a.UNSUPPORTED_OPERATION, "Delego tasks cannot be continued — send a new message with the same contextId")
        text = a2a.message_text(message)
        if not text:
            data = a2a.message_data(message)
            text = str((data or {}).get("text") or (data or {}).get("request") or "").strip()
        if not text:
            raise RpcError(a2a.INVALID_PARAMS, "Send the task to delegate as text (TextPart)")
        meta = {**(params.get("metadata") or {}), **(message.get("metadata") or {})}
        ctx_id = message.get("contextId")
        session = self.chat.session(str(ctx_id), user["id"]) if ctx_id else None
        if ctx_id and not session:
            raise RpcError(a2a.INVALID_PARAMS, "Unknown contextId (use the id of a Delego conversation)")
        if not session:
            budget = str(meta.get(a2a.META_BUDGET) or DEFAULT_BUDGET)
            try:
                if to_decimal(budget) <= 0:
                    raise ValueError
            except (ValueError, ArithmeticError) as e:
                raise RpcError(a2a.INVALID_PARAMS, f"{a2a.META_BUDGET} must be a USD amount greater than 0") from e
            session = await self.chat.create_session(user, f"A2A · {text[:24]}", budget)
        try:
            run = self.chat.start(user, text=text, session=session, approval_wait=APPROVAL_WAIT_SEC, source="a2a")
        except RuntimeError as e:
            raise RpcError(a2a.UNSUPPORTED_OPERATION, str(e)) from e
        context_id = session["id"]
        self.db.insert("a2a_tasks", {"id": run["id"], "context_id": context_id, "service": "delego", "user_id": user["id"],
                                     "session_id": session["id"], "state": "working", "input": dumps({"text": text}),
                                     "data": None, "created_at": iso_now(), "updated_at": iso_now()})
        run["task"].add_done_callback(lambda _t: self._store_final(run, context_id))
        if (params.get("configuration") or {}).get("blocking", True):
            try:
                await asyncio.wait_for(asyncio.shield(run["task"]), timeout=BLOCKING_SEC)
            except TimeoutError:
                pass
        return self._run_view(run, context_id)

    # ------------------------------------------------------------------ history (Delego UI)
    def history(self, user_id: str, limit: int = 100) -> dict[str, Any]:
        limit = max(1, min(limit, 300))
        rows = self.db.query(
            "SELECT m.id, m.session_id, m.data, m.created_at, s.title FROM chat_messages m "
            "JOIN chat_sessions s ON s.id = m.session_id "
            "WHERE s.user_id = ? AND m.role = 'event' AND m.content = 'tool_result' ORDER BY m.id DESC LIMIT ?",
            (user_id, limit * 3))  # free tool results (seller_info, spend_guard_status) are rows too; they are skipped
        # the reviews Delego wrote in these conversations, by the call they belong to
        written: dict[str, dict[str, Any]] = {}
        for r in self.db.query("SELECT m.data FROM chat_messages m JOIN chat_sessions s ON s.id = m.session_id "
                               "WHERE s.user_id = ? AND m.role = 'event' AND m.content = 'review' ORDER BY m.id",
                               (user_id,)):
            ev = loads(r["data"], {}) or {}
            if ev.get("call_id") and ev.get("status") in ("recorded", "held"):
                written[ev["call_id"]] = ev
        inbound_rows = self.db.query("SELECT * FROM a2a_tasks WHERE service = 'delego' AND user_id = ? "
                                     "ORDER BY created_at DESC LIMIT 50", (user_id,))
        via_a2a = {r["session_id"] for r in inbound_rows}
        items = []
        events = []
        for r in rows:
            ev = loads(r["data"], {}) or {}
            if ev.get("free") or ev.get("paid") is False:
                continue
            events.append((r, ev))
            if len(events) >= limit:
                break
        stored = self.reputation.brief([i for _r, e in events if (i := e.get("invocation_id"))]) \
            if self.reputation is not None else {}
        for r, ev in events:
            rc = ev.get("receipt") or {}
            d = ev.get("decision") or {}
            inv = ev.get("invocation_id")
            items.append({
                "id": ev.get("call_id") or str(r["id"]), "at": ev.get("at") or r["created_at"],
                "session_id": r["session_id"], "session_title": r["title"], "via_a2a": r["session_id"] in via_a2a,
                "agent_id": ev.get("agent_id"), "agent": ev.get("title") or ev.get("tool"),
                "protocol": ev.get("protocol") or ("a2a" if ev.get("a2a") else "mcp"),
                "status": ev.get("status"), "error": ev.get("error"),
                "amount_usd": rc.get("amountUsd"), "tx_hash": rc.get("txHash"), "flow_id": rc.get("flowId"),
                "verify_url": rc.get("verifyUrl"), "refund": ev.get("refund"),
                "refunded": (ev.get("refund") or {}).get("status") == "executed",   # "unconfirmed" carries a tx too
                "decision_id": d.get("decisionId"), "decision": d.get("summary"), "approval_id": ev.get("approval_id"),
                "task_id": (ev.get("a2a") or {}).get("taskId"), "arguments": _brief(ev.get("arguments")),
                "invocation_id": inv, "chain_id": rc.get("chainId"),
                # the market's record of the review (current status), else what Delego wrote in the conversation
                "review": stored.get(inv) if inv in stored else _review_view(written.get(ev.get("call_id") or "")),
            })
        paid = [i for i in items if i["amount_usd"] and i["status"] in ("succeeded", "execution_failed")]
        total = sum((to_decimal(i["amount_usd"]) for i in paid), start=Decimal(0))
        inbound = [{"task_id": r["id"], "context_id": r["context_id"], "session_id": r["session_id"], "state": r["state"],
                    "text": (loads(r["input"], {}) or {}).get("text"), "created_at": r["created_at"],
                    "updated_at": r["updated_at"]} for r in inbound_rows]
        return {
            "items": items, "inbound": inbound,
            "stats": {"delegations": len(items), "succeeded": sum(1 for i in items if i["status"] == "succeeded"),
                      "blocked": sum(1 for i in items if i["status"] not in ("succeeded", "execution_failed", "error",
                                                                              "invalid_input", "payment_unconfirmed")
                                     and not i["amount_usd"]),
                      "unconfirmed": sum(1 for i in items if i["status"] == "payment_unconfirmed"),
                      "paid_usd": fmt_amount(total), "agents": len({i["agent_id"] for i in items if i["agent_id"]}),
                      "inbound": len(inbound)},
            "card_url": f"{self.public}/a2a/delego/.well-known/agent-card.json",
            "endpoint": f"{self.public}/a2a/delego",
            "registry": f"{self.public}/a2a/agents",
        }

    # ------------------------------------------------------------------ routes
    def router(self, current: Any) -> APIRouter:
        r = APIRouter()

        @r.get("/a2a/delego/.well-known/agent-card.json")
        async def card() -> dict:
            return self.card()

        @r.post("/a2a/delego")
        async def rpc(request: Request) -> JSONResponse:
            try:
                body = await request.json()
            except ValueError:
                return JSONResponse(a2a.rpc_error(None, a2a.PARSE_ERROR, "Could not parse the JSON body"))
            user = await self._principal(request)
            if not user:
                rid = body.get("id") if isinstance(body, dict) else None
                return JSONResponse(a2a.rpc_error(rid, a2a.UNAUTHORIZED,
                                                  "Authorization: Bearer <AgentPort API token with the pay scope> is required"),
                                    status_code=401, headers={"WWW-Authenticate": "Bearer"})
            return JSONResponse(await self.handle(body, user))

        @r.get("/api/v1/delego/history")
        async def history(limit: int = 100, user: dict = Depends(current)) -> dict:
            return self.history(user["id"], limit)

        return r


def _review_view(r: dict[str, Any] | None) -> dict[str, Any] | None:
    """A review event or call-record review as the short form purchase lists show (``ReviewBrief``)."""
    if not r:
        return None
    return {"id": r.get("review_id") or r.get("id"), "score": r.get("score"), "reason": r.get("reason"),
            "status": r.get("status"), "source": r.get("source") or "agent", "onchain": r.get("onchain")}


def _brief(args: Any, limit: int = 160) -> str | None:
    if args is None:
        return None
    s = args if isinstance(args, str) else dumps(args)
    return s if len(s) <= limit else s[:limit] + "…"
