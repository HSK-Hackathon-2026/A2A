"""OpenAI-compatible API with MandatePay payments (the *API* binding).

    GET  /v1/models                    agent + every skill as a model; ``mandatepay.pricing`` per skill
    POST /v1/chat/completions          OpenAI Chat Completions (stream / non-stream)

Models
  ``skill/<agent_id>``   one paid skill call. Every paid call needs ``Authorization: Bearer <API token, pay scope>``.
                         * Bearer only               → delegated: paid from the account's custodial wallet through
                           its Spend Guard
                         * Bearer + ``X-Payer: 0x…`` → HTTP 402 + ``PAYMENT-REQUIRED`` (x402 v2 PaymentRequired: the
                           HSP order, bound to that wallet); pay it through HSP, then retry with ``PAYMENT-SIGNATURE``
                           (base64 PaymentPayload) or ``X-HSP-Payment: <payment id>``
                         * no credentials            → 401 ``unauthorized``
                         * Bearer + ``X-HSP-Payment-Rejected: <payment id>`` → the payer will not pay that order:
                           it is closed (409 ``payment_rejected``) and stops counting against the open orders
                         Only ``payment_required`` is a challenge (402 + ``PAYMENT-REQUIRED``); ``price_exceeded``
                         (``mandatepay.max_price_usd`` below the price) closes the order and carries no challenge.
  ``delego/auto``       Delego, the user's AI agent (requires Bearer; ``agent-market/auto`` is an alias). It delegates
                         to AgentPort agents over A2A and pays each task (x402 / MandatePay) within
                         ``mandatepay.budget_usd`` (or the Delego conversation budget), streaming its events.

Request extension: ``"mandatepay": {"input", "max_price_usd", "budget_usd", "session_id", "approval_wait_sec"}``.
Response extension: ``"mandatepay": {"mode", "receipts", "totalUsd", "settlement", "decision", ...}`` and, for
streams, ``chunk.mandatepay.event`` (agent/payment/A2A events) + ``chunk.mandatepay.summary`` on the last chunk.
"""
from __future__ import annotations

import json
import time
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, StreamingResponse
from hspkit.llm import LlmClient
from hspkit.mandatepay import openai_binding as ob
from hspkit.mandatepay import spec as mp
from hspkit.mandatepay.server import PaidCall, PaidOutcome

from .auth import Auth
from .chat import ChatService
from .market import Market
from .mcp_bridge import MarketBackend, render_text, tool_name

AGENT_MODEL = "delego/auto"
AGENT_ALIASES = {AGENT_MODEL, "agent-market/auto"}
SKILL_MODEL = "skill/"
PRIMARY_KEYS = ("text", "query", "prompt", "question", "content")


def _err(code: str, message: str, *, ext: dict[str, Any] | None = None, status: int | None = None) -> JSONResponse:
    st, body, headers = ob.error(code, message, ext=ext, status=status)
    return JSONResponse(body, status_code=st, headers=headers)


def message_text(m: dict[str, Any]) -> str:
    c = m.get("content")
    if isinstance(c, list):
        return "\n".join(p.get("text", "") for p in c if isinstance(p, dict) and p.get("type") in ("text", "input_text"))
    return str(c or "")


def input_from_messages(view: dict[str, Any], messages: list[dict[str, Any]]) -> dict[str, Any]:
    """Map the last user message to skill input: a JSON object is used as-is, plain text fills the primary field;
    other required fields fall back to the skill's sample input."""
    last = next((m for m in reversed(messages) if m.get("role") == "user"), None)
    text = message_text(last or {}).strip()
    try:
        obj = json.loads(text)
        if isinstance(obj, dict):
            return obj
    except (json.JSONDecodeError, ValueError):
        pass
    schema = view.get("input_schema") or {}
    props = schema.get("properties") or {}
    key = next((k for k in PRIMARY_KEYS if k in props), None) or next(
        (k for k in schema.get("required", []) if (props.get(k) or {}).get("type") == "string"), "text")
    out: dict[str, Any] = {key: text}
    sample = view.get("sample_input") or {}
    for k in schema.get("required", []):
        if k not in out and k in sample:
            out[k] = sample[k]
    return out


def build_router(*, market: Market, backend: MarketBackend, chat: ChatService, auth: Auth, ensure_wallet: Any,
                 llm: LlmClient) -> APIRouter:
    r = APIRouter()
    created = int(time.time())

    def model_entry(v: dict[str, Any]) -> dict[str, Any]:
        return {"id": SKILL_MODEL + v["id"], "object": "model", "created": created, "owned_by": v["provider"]["name"],
                mp.OPENAI_FIELD: {"kind": "skill", "agentId": v["id"], "name": v["name"], "summary": v["summary"],
                                  "category": v["category"], "pricing": backend.pricing(v), "mcpTool": tool_name(v["id"])}}

    def agent_entry() -> dict[str, Any]:
        return {"id": AGENT_MODEL, "object": "model", "created": created, "owned_by": "delego",
                mp.OPENAI_FIELD: {"kind": "agent", "llm": llm.model, "llmApi": llm.info().get("api"),
                                  "aliases": sorted(AGENT_ALIASES - {AGENT_MODEL}),
                                  "payment": "delegated (Bearer): delegates to AgentPort agents over A2A, pays each task "
                                             "(x402 / MandatePay on HSP) from the account's wallet within a budget",
                                  "options": ["budget_usd", "session_id", "max_price_usd", "approval_wait_sec"]}}

    @r.get("/v1/models")
    async def models() -> dict:
        return {"object": "list", "data": [agent_entry()] + [model_entry(v) for v in market.list_agents()]}

    @r.get("/v1/models/{model_id:path}")
    async def model(model_id: str) -> Any:
        if model_id in AGENT_ALIASES:
            return agent_entry()
        v = next((x for x in market.list_agents() if SKILL_MODEL + x["id"] == model_id), None)
        return model_entry(v) if v else _err("model_not_found", f"Model '{model_id}' not found", status=404)

    @r.post("/v1/chat/completions")
    async def completions(request: Request) -> Any:
        try:
            body = await request.json()
        except (json.JSONDecodeError, ValueError):
            return _err("invalid_request_error", "The request body is not JSON", status=400)
        model_id = str(body.get("model") or "")
        messages = body.get("messages") or []
        if not isinstance(messages, list) or not messages:
            return _err("invalid_request_error", "messages is required", status=400)
        opts = body.get(mp.OPENAI_FIELD) or {}
        ctx = auth.context(request)  # expired / revoked tokens resolve to nobody
        if ctx and not ctx.can("pay"):
            return _err("insufficient_scope", "This API token does not have payment (pay) permission. Use a token with "
                        "payment permission.", status=403)
        user = await ensure_wallet(ctx.user) if ctx else None
        if model_id in AGENT_ALIASES:
            return await agent_completion(request, body, messages, opts, user)
        if model_id.startswith(SKILL_MODEL):
            return await skill_completion(request, body, model_id, messages, opts, user)
        return _err("model_not_found", f"Model '{model_id}' not found. See GET /v1/models.", status=404)

    # ------------------------------------------------------------------ skill models
    async def skill_completion(request: Request, body: dict[str, Any], model_id: str, messages: list[dict[str, Any]],
                               opts: dict[str, Any], user: dict[str, Any] | None) -> Any:
        agent_id = model_id[len(SKILL_MODEL):]
        a = market.agent_row(agent_id)
        if not a or a["status"] != "active":
            return _err("model_not_found", f"Agent '{agent_id}' not found", status=404)
        view = market.view(a, detail=True)
        input_ = opts.get("input") if isinstance(opts.get("input"), dict) else input_from_messages(view, messages)
        rejected = request.headers.get(mp.HEADER_REJECTED)
        if rejected:      # the client's payer refused this order: close it, nothing runs
            return render_skill(await backend.reject(user, rejected), model_id, view, mp.MODE_X402, False)
        payment = ob.read_payment_header(request.headers)
        if payment and payment.get("_invalid"):
            return _err(mp.Codes.PAYMENT_INVALID, f"Could not parse the {mp.HEADER_SIGNATURE} header (base64 JSON PaymentPayload)")
        if not payment and request.headers.get(mp.HEADER_HSP_PAYMENT):
            payment = {"x402Version": mp.X402_VERSION, "payload": {"type": mp.PAYLOAD_HSP_PAYMENT,
                                                                   "paymentId": request.headers[mp.HEADER_HSP_PAYMENT]}}
        payer = request.headers.get(mp.HEADER_PAYER) or None
        # a client that names its own paying wallet (or brings a payment) pays itself; otherwise the account's
        # custodial wallet pays through the Spend Guard
        mode = mp.MODE_X402 if payment or payer or not user else mp.MODE_DELEGATED
        c = PaidCall(tool=tool_name(agent_id), arguments=input_, mode=mode, payment=payment, principal=user, payer=payer,
                     max_price_usd=str(opts["max_price_usd"]) if opts.get("max_price_usd") else None)
        if mode == mp.MODE_DELEGATED:
            o = await backend.delegated(c, a, input_, approval_hold_sec=float(opts.get("approval_wait_sec") or 0),
                                        client="openai")
        elif payment is None:
            o = await backend.challenge(c, a, input_, client="openai")
        else:
            o = await backend.redeem(c, a, input_, client="openai")
        return render_skill(o, model_id, view, mode, bool(body.get("stream")))

    def render_skill(o: PaidOutcome, model_id: str, view: dict[str, Any], mode: str, stream: bool) -> Any:
        if o.kind == "payment_required":
            amount = mp.requirement_amount_usd(o.payment_required or {})
            ref = mp.hsp_ref(o.payment_required or {})
            return _err(mp.Codes.PAYMENT_REQUIRED, f"One call to {view['name']} requires a payment of ${amount} "
                        f"(HSP order {ref.get('flowId')}): pay it through HSP, then retry with the {mp.HEADER_SIGNATURE} "
                        f"or {mp.HEADER_HSP_PAYMENT} header",
                        ext={"paymentRequired": o.payment_required, "quote": o.quote, "mode": mode,
                             "status": o.status})
        ext = {"mode": mode, "decision": o.decision, "refund": o.refund, "status": o.status}
        if o.kind == "error":
            if o.payment_required:
                ext["paymentRequired"] = o.payment_required
            if o.receipt:
                ext["receipts"] = [o.receipt]
            return _err(o.code or "error", o.message or "", ext={k: v for k, v in ext.items() if v})
        result = (o.structured or {}).get("result")
        content = render_text(view, result)
        if isinstance(result, dict) and (result.get("image_url") or result.get("png_url")):
            content = f"![{result.get('prompt') or view['name']}]({result.get('png_url') or result.get('image_url')})\n\n{content}"
        receipts = [o.receipt] if o.receipt else []
        ext.update({"receipts": receipts, "totalUsd": mp.total_usd(receipts), "settlement": o.settlement,
                    "result": result})
        headers = ob.settlement_header(o.settlement) if o.settlement else {}
        if not stream:
            return JSONResponse(ob.completion(model_id, content, ext={k: v for k, v in ext.items() if v is not None}),
                                headers=headers)
        cid = ob.completion_id()

        async def gen():
            yield ob.sse(ob.chunk(cid, model_id, delta={"role": "assistant", "content": ""}))
            yield ob.sse(ob.chunk(cid, model_id, delta={"content": content}))
            yield ob.sse(ob.chunk(cid, model_id, finish_reason="stop", ext={"summary": {k: v for k, v in ext.items() if v is not None}}))
            yield ob.SSE_DONE

        return StreamingResponse(gen(), media_type="text/event-stream", headers=headers)

    # ------------------------------------------------------------------ agent model
    async def agent_completion(request: Request, body: dict[str, Any], messages: list[dict[str, Any]],
                               opts: dict[str, Any], user: dict[str, Any] | None) -> Any:
        if not user:
            return _err(mp.Codes.UNAUTHORIZED, "delego/auto requires Authorization: Bearer <AgentPort token> "
                        "(Delego pays from the user's wallet, within the budget)")
        last = next((m for m in reversed(messages) if m.get("role") == "user"), None)
        text = message_text(last or {}).strip()
        if not text:
            return _err("invalid_request_error", "The last user message is empty", status=400)
        approval_wait = float(opts.get("approval_wait_sec") or 180)
        session = None
        scope_id = None
        history: list[dict[str, Any]] | None = None
        if opts.get("session_id"):
            session = chat.session(str(opts["session_id"]), user["id"])
            if not session:
                return _err("not_found", "Conversation not found", status=404)
        else:
            history = [{"role": m.get("role"), "content": message_text(m)} for m in messages[:-1]
                       if m.get("role") in ("user", "assistant")]
            scope_id = await chat.ephemeral_scope(user, str(opts.get("budget_usd") or "1.00"), "OpenAI API request budget")
        try:
            run = chat.start(user, text=text, session=session, scope_id=scope_id, history=history,
                             approval_wait=approval_wait, source="openai")
        except RuntimeError as e:
            return _err("conflict", str(e), status=409)
        model_id = str(body.get("model") or AGENT_MODEL)   # echo the id the caller used (alias or not)
        if not body.get("stream"):
            await run["task"]
            res = run["result"] or {}
            return JSONResponse(ob.completion(model_id, res.get("answer") or "", usage=_usage(res),
                                              ext=summary(run)))
        cid = ob.completion_id()

        async def gen():
            yield ob.sse(ob.chunk(cid, model_id, delta={"role": "assistant", "content": ""},
                                  ext={"event": {"type": "run", "run_id": run["id"], "session_id": run["session_id"],
                                                 "protocol": "A2A + x402 (MandatePay)", "llm_api": llm.info().get("api")}}))
            async for ev in chat.follow(run):
                if ev.get("type") == "keepalive":
                    yield ": keepalive\n\n"
                    continue
                if ev.get("type") == "assistant":
                    text_out = ev.get("content") or ""
                    for i in range(0, len(text_out), 48):
                        yield ob.sse(ob.chunk(cid, model_id, delta={"content": text_out[i:i + 48]}))
                    continue
                if ev.get("type") == "done":
                    break
                yield ob.sse(ob.chunk(cid, model_id, ext={"event": ev}))
            res = run["result"] or {}
            yield ob.sse(ob.chunk(cid, model_id, finish_reason="stop", usage=_usage(res), ext={"summary": summary(run)}))
            yield ob.SSE_DONE

        return StreamingResponse(gen(), media_type="text/event-stream",
                                 headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})

    return r


def _usage(res: dict[str, Any]) -> dict[str, int]:
    u = res.get("usage") or {}
    p, c = int(u.get("prompt_tokens") or 0), int(u.get("completion_tokens") or 0)
    return {"prompt_tokens": p, "completion_tokens": c, "total_tokens": p + c}


def summary(run: dict[str, Any]) -> dict[str, Any]:
    res = run.get("result") or {}
    budget = next((e.get("budget") for e in reversed(run["events"]) if e.get("type") == "budget"), None)
    calls = [{"callId": c.get("call_id"), "tool": c.get("tool"), "agentId": c.get("agent_id"), "status": c.get("status"),
              "amountUsd": (c.get("receipt") or {}).get("amountUsd"), "txHash": (c.get("receipt") or {}).get("txHash"),
              "decision": (c.get("decision") or {}).get("summary"), "refund": c.get("refund")} for c in res.get("calls") or []]
    return {"runId": run["id"], "sessionId": run.get("session_id"), "mode": "a2a+x402/mandatepay",
            "llm": res.get("mode"), "receipts": res.get("receipts") or [], "totalUsd": res.get("total_usd") or "0.00",
            "calls": calls, "budget": budget}
