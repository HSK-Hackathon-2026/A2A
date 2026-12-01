"""A2A (Agent2Agent, JSON-RPC 2.0 binding, protocol 0.3) — shared protocol pieces and the client Delego uses.

Payment rides on the A2A x402 extension's metadata keys and payment states:

1. ``message/send`` without payment → the server answers a Task in ``input-required`` whose status message carries
   ``x402.payment.status = payment-required`` and ``x402.payment.required`` (the MandatePay x402 v2
   ``PaymentRequired``: ``hsp-mandate`` scheme, HSP Cart Mandate signed by the merchant).
2. The client pays (Delego: the spend-policy guard checks the policy, signs the EIP-712 Payment Mandate and the HSP
   Gateway executes it on chain) and sends ``message/send`` on the same task with
   ``x402.payment.status = payment-submitted`` and ``x402.payment.payload``.
3. The server verifies the payment with the HSP Gateway, runs the agent and completes the task: the result is an
   artifact, the status message carries ``x402.payment.status = payment-completed`` and ``x402.payment.receipts``.
"""
from __future__ import annotations

import json
import logging
from collections.abc import Awaitable, Callable
from typing import Any

import httpx
from hspkit.mandatepay import spec as mp
from hspkit.mandatepay.client import Payer
from hspkit.util import iso_now, new_id

log = logging.getLogger("agent_market.a2a")

PROTOCOL_VERSION = "0.3.0"
X402_EXTENSION = "https://github.com/google-agentic-commerce/a2a-x402/blob/main/spec/v0.1"
PRICING_EXTENSION = "urn:agentport:pricing:v1"           # AgentPort: price list, input schema, merchant
BUDGET_EXTENSION = "urn:delego:budget:v1"                # Delego: per-request budget (USD)
EXTENSIONS_HEADER = "X-A2A-Extensions"

# x402 extension metadata keys and payment states
X402_STATUS = "x402.payment.status"
X402_REQUIRED = "x402.payment.required"
X402_PAYLOAD = "x402.payment.payload"
X402_RECEIPTS = "x402.payment.receipts"
X402_ERROR = "x402.payment.error"
PAYMENT_REQUIRED = "payment-required"
PAYMENT_SUBMITTED = "payment-submitted"
PAYMENT_REJECTED = "payment-rejected"
PAYMENT_COMPLETED = "payment-completed"
PAYMENT_FAILED = "payment-failed"

# MandatePay details carried next to the x402 keys (same objects as the MCP / OpenAI bindings)
META_RECEIPT = mp.META_RECEIPT
META_REFUND = mp.META_REFUND
META_SKILL = "agentport.skillId"                         # gateway endpoint: which agent to run
META_BUDGET = "delego.budgetUsd"

TERMINAL = {"completed", "canceled", "failed", "rejected"}

# JSON-RPC / A2A error codes
PARSE_ERROR = -32700
INVALID_REQUEST = -32600
METHOD_NOT_FOUND = -32601
INVALID_PARAMS = -32602
INTERNAL_ERROR = -32603
UNAUTHORIZED = -32000
TASK_NOT_FOUND = -32001
TASK_NOT_CANCELABLE = -32002
UNSUPPORTED_OPERATION = -32004

MessageFn = Callable[[dict[str, Any]], Awaitable[None] | None]


# ============================================================================ JSON-RPC envelopes
def rpc_result(rid: Any, result: Any) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": rid, "result": result}


def rpc_error(rid: Any, code: int, message: str, data: Any = None) -> dict[str, Any]:
    err: dict[str, Any] = {"code": code, "message": message}
    if data is not None:
        err["data"] = data
    return {"jsonrpc": "2.0", "id": rid, "error": err}


class RpcError(Exception):
    def __init__(self, code: int, message: str, data: Any = None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.data = data


def parse_request(body: Any) -> tuple[Any, str, dict[str, Any]]:
    if not isinstance(body, dict) or body.get("jsonrpc") != "2.0" or not isinstance(body.get("method"), str):
        raise RpcError(INVALID_REQUEST, "Not a JSON-RPC 2.0 request")
    params = body.get("params") or {}
    if not isinstance(params, dict):
        raise RpcError(INVALID_PARAMS, "params must be an object")
    return body.get("id"), body["method"], params


# ============================================================================ messages and tasks
def text_part(text: str) -> dict[str, Any]:
    return {"kind": "text", "text": text}


def data_part(data: Any) -> dict[str, Any]:
    return {"kind": "data", "data": data}


def agent_message(parts: list[dict[str, Any]], *, task_id: str | None = None, context_id: str | None = None,
                  metadata: dict[str, Any] | None = None) -> dict[str, Any]:
    m: dict[str, Any] = {"kind": "message", "role": "agent", "messageId": new_id("msg"), "parts": parts}
    if task_id:
        m["taskId"] = task_id
    if context_id:
        m["contextId"] = context_id
    if metadata:
        m["metadata"] = metadata
    return m


def user_message(parts: list[dict[str, Any]], *, task_id: str | None = None, context_id: str | None = None,
                 metadata: dict[str, Any] | None = None) -> dict[str, Any]:
    m = agent_message(parts, task_id=task_id, context_id=context_id, metadata=metadata)
    m["role"] = "user"
    return m


def task_object(task_id: str, context_id: str, state: str, *, message: dict[str, Any] | None = None,
                artifacts: list[dict[str, Any]] | None = None, metadata: dict[str, Any] | None = None,
                timestamp: str | None = None) -> dict[str, Any]:
    status: dict[str, Any] = {"state": state, "timestamp": timestamp or iso_now()}
    if message:
        status["message"] = message
    t: dict[str, Any] = {"kind": "task", "id": task_id, "contextId": context_id, "status": status}
    if artifacts:
        t["artifacts"] = artifacts
    if metadata:
        t["metadata"] = metadata
    return t


def message_text(message: dict[str, Any]) -> str:
    return "\n".join(str(p.get("text") or "") for p in message.get("parts") or []
                     if isinstance(p, dict) and p.get("kind") == "text").strip()


def message_data(message: dict[str, Any]) -> dict[str, Any] | None:
    for p in message.get("parts") or []:
        if isinstance(p, dict) and p.get("kind") == "data" and isinstance(p.get("data"), dict):
            return p["data"]
    return None


def status_metadata(task: dict[str, Any]) -> dict[str, Any]:
    return ((task.get("status") or {}).get("message") or {}).get("metadata") or {}


def status_text(task: dict[str, Any]) -> str:
    return message_text((task.get("status") or {}).get("message") or {})


def artifact_data(task: dict[str, Any]) -> dict[str, Any] | None:
    for a in task.get("artifacts") or []:
        d = message_data(a)
        if d is not None:
            return d
    return None


def artifact_text(task: dict[str, Any]) -> str:
    return "\n".join(message_text(a) for a in task.get("artifacts") or []).strip()


def card_extension(card: dict[str, Any], uri: str) -> dict[str, Any]:
    for e in (card.get("capabilities") or {}).get("extensions") or []:
        if e.get("uri") == uri:
            return e.get("params") or {}
    return {}


def _clip(obj: Any, limit: int = 4000) -> Any:
    s = json.dumps(obj, ensure_ascii=False, default=str)
    return obj if len(s) <= limit else {"_truncated": s[:limit] + "…"}


# ============================================================================ client
class A2AClient:
    """A2A JSON-RPC client with the x402 payment round trip (the payer is Delego's spend-policy guard)."""

    def __init__(self, registry_url: str, *, on_message: MessageFn | None = None, timeout: float = 240):
        self.registry_url = registry_url.rstrip("/")
        self.on_message = on_message
        self.timeout = timeout

    async def _log(self, direction: str, method: str, summary: str, payload: Any) -> None:
        if self.on_message:
            r = self.on_message({"direction": direction, "method": method, "summary": summary, "payload": _clip(payload)})
            if hasattr(r, "__await__"):
                await r  # type: ignore[misc]

    async def discover(self) -> list[dict[str, Any]]:
        """Agent Cards of every agent listed in the AgentPort registry."""
        url = f"{self.registry_url}/a2a/agents"
        await self._log("out", "agent-cards", f"→ GET {url}", {"url": url})
        async with httpx.AsyncClient(timeout=20) as http:
            r = await http.get(url)
        r.raise_for_status()
        cards = [x["card"] for x in r.json().get("agents") or [] if isinstance(x, dict) and x.get("card")]
        await self._log("in", "agent-cards", f"← {len(cards)} Agent Card{'' if len(cards) == 1 else 's'} (AgentPort A2A registry)",
                        [{"name": c.get("name"), "url": c.get("url"),
                          "price": (card_extension(c, PRICING_EXTENSION).get("priceList"))} for c in cards])
        return cards

    async def send(self, url: str, message: dict[str, Any], *, summary: str) -> dict[str, Any]:
        body = {"jsonrpc": "2.0", "id": new_id("rpc"), "method": "message/send",
                "params": {"message": message, "configuration": {"blocking": True,
                                                                  "acceptedOutputModes": ["application/json", "text/plain"]}}}
        await self._log("out", "message/send", summary, body)
        async with httpx.AsyncClient(timeout=self.timeout) as http:
            r = await http.post(url, json=body, headers={EXTENSIONS_HEADER: X402_EXTENSION})
        try:
            out = r.json()
        except ValueError as e:
            raise RpcError(INTERNAL_ERROR, f"HTTP {r.status_code}: {r.text[:200]}") from e
        if out.get("error"):
            err = out["error"]
            await self._log("in", "message/send", f"← error {err.get('code')} {err.get('message')}", out)
            raise RpcError(int(err.get("code") or INTERNAL_ERROR), str(err.get("message")), err.get("data"))
        task = out.get("result") or {}
        meta = status_metadata(task)
        pay = meta.get(X402_STATUS)
        state = (task.get("status") or {}).get("state")
        await self._log("in", "message/send", f"← Task {state}" + (f" · {pay}" if pay else ""), out)
        return task

    async def delegate(self, card: dict[str, Any], input_: dict[str, Any], payer: Payer, *,
                       on_event: Callable[[dict[str, Any]], Any] | None = None,
                       context_id: str | None = None) -> dict[str, Any]:
        """One delegated task: send → (payment-required → pay → payment-submitted) → completed.

        Returns ``{"task": final task, "required": PaymentRequired | None, "pay": PayResult | None}``."""
        url = card["url"]
        skill = ((card.get("skills") or [{}])[0]).get("id") or card.get("name")
        first = user_message([data_part(input_)], context_id=context_id)
        task = await self.send(url, first, summary=f"→ message/send {skill} (no payment)")
        meta = status_metadata(task)
        state = (task.get("status") or {}).get("state")
        if state != "input-required" or meta.get(X402_STATUS) != PAYMENT_REQUIRED:
            return {"task": task, "required": None, "pay": None}
        required = meta.get(X402_REQUIRED) or {}
        ref = mp.hsp_ref(required)
        amount = mp.requirement_amount_usd(required)
        if on_event:
            on_event({"step": "mandate", "status": "done", "title": "Cart Mandate received (A2A payment-required)",
                      "merchant": ref.get("merchant"), "amount": amount, "flow_id": ref.get("flowId"),
                      "cart_mandate_id": ref.get("cartMandateId"), "cart_expiry": ref.get("cartExpiry"),
                      "items": ref.get("items"), "tool": skill, "task_id": task.get("id")})
        res = await payer.pay(required, call={"name": skill, "arguments": input_}, emit=on_event)
        if res.status != "paid" or not res.payload:
            # tell the agent we will not pay: it closes the task (and its open HSP order expires unpaid)
            try:
                await self.send(url, user_message([text_part(f"Not paying: {res.message}")], task_id=task["id"],
                                                  context_id=task.get("contextId"),
                                                  metadata={X402_STATUS: PAYMENT_REJECTED}),
                                summary=f"→ message/send · {PAYMENT_REJECTED} ({res.status})")
            except (RpcError, httpx.HTTPError) as e:
                log.info("payment-rejected notice failed: %s", e)
            return {"task": task, "required": required, "pay": res}
        if on_event:
            on_event({"step": "result", "status": "running", "title": "Payment proof submitted (payment-submitted)", "tool": skill})
        final = await self.send(url, user_message([text_part("Sending the payment proof")], task_id=task["id"],
                                                  context_id=task.get("contextId"),
                                                  metadata={X402_STATUS: PAYMENT_SUBMITTED, X402_PAYLOAD: res.payload}),
                                summary=f"→ message/send · {PAYMENT_SUBMITTED} ({res.payload['payload']['type']})")
        fm = status_metadata(final)
        ok = (final.get("status") or {}).get("state") == "completed"
        rc = fm.get(META_RECEIPT) or {}
        if on_event:
            on_event({"step": "result", "status": "done" if ok else "failed", "title": "Result received" if ok else "Result failed",
                      "tx_hash": rc.get("txHash"), "hsp_status": rc.get("status")})
        return {"task": final, "required": required, "pay": res}
