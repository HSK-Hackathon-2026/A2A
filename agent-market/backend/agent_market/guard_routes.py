"""User-facing Spend Guard endpoints (Delego › Spend policy · Wallet · Spend Guard console).

Everything here is scoped to the signed-in user's custodied agent wallet. The chat agent itself only *reads* this
state (``spend_guard_status`` tool); changing the policy, freezing the wallet and approving payments are human-only
actions: they need a login session (API tokens given to agents are refused with 403) and, for cookie sessions, the
CSRF token in ``X-CSRF-Token``.
"""
from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request
from hspkit.db import loads
from hspkit.policy import CHANNELS, PaymentIntent, SpendPolicy
from pydantic import BaseModel, Field

from . import policy_nl
from .auth import Auth
from .chat import ChatService
from .guard import RULES, EmbeddedGuard, GuardHttpError

# fields of hspkit.policy.SpendPolicy a user may edit for their own agent wallet
EDITABLE = ("enabled", "max_per_tx_usd", "daily_limit_usd", "monthly_limit_usd", "require_approval_over_usd",
            "allowed_merchants", "allowed_tokens", "max_cart_ttl_sec", "min_remaining_sec", "velocity_max_tx",
            "velocity_window_sec", "block_duplicate_cart", "require_merchant_signature",
            "skill_rules", "default_skill_action", "channel_rules", "time_window")
NULLABLE = ("monthly_limit_usd", "require_approval_over_usd", "time_window")
CHANNEL_HELP = {
    "chat": "When Delego chat (web app or OpenAI-compatible agent model) pays AgentPort agents for delegated work",
    "a2a": "When an external agent calls Delego over A2A and Delego pays on its behalf",
    "mcp": "When an external MCP host such as Claude pays on your behalf with your token",
    "openai": "When you pay for skill/* models on the OpenAI-compatible API (/v1) with your token",
    "web": "When you pay directly from the Call console in the AgentPort web app",
    "api": "When you pay through any other HTTP API call",
}


class PolicyIn(BaseModel):
    enabled: bool | None = None
    max_per_tx_usd: str | None = None
    daily_limit_usd: str | None = None
    monthly_limit_usd: str | None = None
    require_approval_over_usd: str | None = None
    clear_approval: bool = False  # legacy form flag == require_approval_over_usd: null
    allowed_merchants: list[str] | None = None
    allowed_tokens: list[str] | None = None
    max_cart_ttl_sec: int | None = None
    min_remaining_sec: int | None = None
    velocity_max_tx: int | None = None
    velocity_window_sec: int | None = None
    block_duplicate_cart: bool | None = None
    require_merchant_signature: bool | None = None
    skill_rules: list[dict[str, Any]] | None = None
    default_skill_action: str | None = None
    channel_rules: dict[str, str] | None = None
    time_window: dict[str, Any] | None = None


class DraftIn(BaseModel):
    text: str = Field(min_length=1, max_length=2000)
    base: dict[str, Any] | None = None  # the page's unsaved draft; defaults to the saved policy
    use_llm: bool = True


class SimulateIn(BaseModel):
    policy: dict[str, Any] | None = None  # full or partial policy, merged over the saved one


class FreezeIn(BaseModel):
    frozen: bool = True


class NoteIn(BaseModel):
    note: str = ""


def policy_update(body: PolicyIn) -> dict[str, Any]:
    """Only the fields the client sent; ``null`` clears the optional limits."""
    sent = body.model_fields_set
    upd: dict[str, Any] = {}
    for k in EDITABLE:
        if k not in sent:
            continue
        v = getattr(body, k)
        if isinstance(v, str):
            v = v.strip()
        if k in NULLABLE and (v is None or v == ""):
            upd[k] = None
        elif v is not None:
            upd[k] = v
    if body.clear_approval:
        upd["require_approval_over_usd"] = None
    for k in ("allowed_merchants", "allowed_tokens"):
        if k in upd:
            seen: list[str] = []
            for item in upd[k]:
                item = str(item).strip()
                if k == "allowed_tokens":
                    item = item.upper()
                if item and item not in seen:
                    seen.append(item)
            upd[k] = seen
    for k in ("max_cart_ttl_sec", "min_remaining_sec", "velocity_max_tx", "velocity_window_sec"):
        if k in upd and int(upd[k]) < 1:
            raise HTTPException(400, f"{k} must be at least 1")
    return upd


def build_router(*, embedded: EmbeddedGuard, auth: Auth, chat: ChatService,
                 ensure_wallet: Callable[[dict[str, Any]], Awaitable[dict[str, Any]]], user_policy: dict[str, Any],
                 gateway_url: str) -> APIRouter:
    guard = embedded.guard
    router = APIRouter()

    async def current(request: Request) -> dict[str, Any]:      # read: sessions and tokens with the read scope
        return await ensure_wallet(auth.require_scope(request, "read"))

    async def actor(request: Request) -> dict[str, Any]:        # pay: sessions and tokens with the pay scope
        return await ensure_wallet(auth.require_scope(request, "pay"))

    async def human(request: Request) -> dict[str, Any]:        # human-only: login session (+CSRF on cookies)
        return await ensure_wallet(auth.require_human(request))

    # what a payment flow buys, from the market's own records (never from the paying client) → skill scope rules
    def resolve_item(flow_id: str) -> dict[str, Any] | None:
        row = chat.db.one("SELECT a.id, a.name, a.category FROM invocations i JOIN agents a ON a.id = i.agent_id "
                          "WHERE i.flow_id = ?", (flow_id,))
        if not row:
            row = chat.db.one("SELECT a.id, a.name, a.category FROM paywall_orders o JOIN agents a ON a.id = o.sku "
                              "WHERE o.flow_id = ?", (flow_id,))
        return {"agent_id": row["id"], "agent_name": row["name"], "category": row["category"] or "Other"} if row else None

    guard.item_resolver = resolve_item

    def saved_policy(user: dict[str, Any]) -> SpendPolicy:
        w = guard.wallet_row(user["wallet_id"])
        if not w:
            raise HTTPException(404, "Wallet not found")
        return SpendPolicy(**loads(w["policy"]))

    def merged_policy(user: dict[str, Any], partial: dict[str, Any] | None) -> SpendPolicy:
        base = saved_policy(user).model_dump()
        try:
            return SpendPolicy(**{**base, **(partial or {})})
        except ValueError as e:
            raise HTTPException(400, f"Invalid policy value: {e}") from e

    def check_targets(rules: list[dict[str, Any]] | None) -> None:
        if not rules:
            return
        cat = policy_nl.catalog(chat.db)
        ids = {a["id"] for a in cat["agents"]}
        cats = {c["name"] for c in cat["categories"]}
        for r in rules:
            v = str(r.get("value") or "")
            if r.get("match") == "agent" and v not in ids:
                raise HTTPException(400, f"Agent not found in the market: {v}")
            if r.get("match", "category") == "category" and v not in cats:
                raise HTTPException(400, f"Category not found in the market: {v}")

    def sessions_by_scope(user_id: str) -> dict[str, dict[str, Any]]:
        return {s["scope_id"]: s for s in chat.sessions(user_id) if s.get("scope_id")}

    def with_session(d: dict[str, Any], index: dict[str, dict[str, Any]]) -> dict[str, Any]:
        s = index.get(d.get("scope_id") or "")
        d["session_id"] = s["id"] if s else None
        d["session_title"] = s["title"] if s else None
        return d

    def own_decision(user: dict[str, Any], decision_id: str) -> dict[str, Any]:
        try:
            d = guard.decision_view(decision_id)
        except GuardHttpError as e:
            raise HTTPException(404, "Guard decision not found") from e
        if d["wallet_id"] != user["wallet_id"]:
            raise HTTPException(404, "Guard decision not found")
        return d

    async def wallet_view(user: dict[str, Any]) -> dict[str, Any]:
        w = guard.wallet_row(user["wallet_id"])
        if not w:
            raise HTTPException(404, "Wallet not found")
        view = guard.wallet_view(w)
        view["balances"] = await guard.balances(w["address"])
        return view

    # ------------------------------------------------------------ overview
    @router.get("/api/v1/me/guard")
    async def overview(user: dict = Depends(current)) -> dict:
        wallet = await wallet_view(user)
        index = sessions_by_scope(user["id"])
        budgets = []
        for b in guard.budgets(user["wallet_id"]):
            s = index.get(b["scope_id"])
            kind = "chat" if b["scope_id"].startswith("chat:") else "api" if b["scope_id"].startswith("api:") else "other"
            budgets.append({k: b.get(k) for k in ("scope_id", "label", "limit_usd", "spent_usd", "remaining_usd",
                                                    "expires_at", "created_at", "decisions")}
                           | {"kind": kind, "session_id": s["id"] if s else None,
                              "session_title": s["title"] if s else None})
        # the directory is refreshed every few seconds; force it while it is still empty (right after start-up)
        await guard.sync_merchants(force=not guard.merchants())
        merchants = [{"name": m["name"], "pay_to": m.get("pay_to") or [], "source": m.get("source")}
                     for m in guard.merchants()]
        return {"wallet": wallet, "stats": guard.wallet_stats(user["wallet_id"]), "budgets": budgets, "rules": RULES,
                "merchants": merchants, "default_policy": guard.default_policy("agent", user_policy).model_dump(),
                "mode": guard.mode, "gateway_url": gateway_url, "embedded": True}

    # ------------------------------------------------------------ decision log (audit)
    @router.get("/api/v1/me/decisions")
    async def decisions(result: str | None = None, channel: str | None = None, session_id: str | None = None,
                        scope_id: str | None = None, kind: str | None = None, limit: int = 50,
                        user: dict = Depends(current)) -> list:
        if session_id:
            s = chat.session(session_id, user["id"])
            if not s:
                raise HTTPException(404, "Conversation not found")
            scope_id = s["scope_id"]
        index = sessions_by_scope(user["id"])
        rows = guard.decisions(None, wallet_id=user["wallet_id"], result=result or None, scope_id=scope_id or None,
                               kind=kind or None, channel=channel or None, limit=limit)
        return [with_session(d, index) for d in rows]

    @router.get("/api/v1/me/decisions/{decision_id}")
    async def decision(decision_id: str, user: dict = Depends(current)) -> dict:
        return with_session(own_decision(user, decision_id), sessions_by_scope(user["id"]))

    # ------------------------------------------------------------ wallet & policy (human-only controls)
    @router.get("/api/v1/me/wallet")
    async def me_wallet(user: dict = Depends(current)) -> dict:
        return {"wallet": await wallet_view(user),
                "decisions": guard.decisions(None, wallet_id=user["wallet_id"], limit=50), "gateway_url": gateway_url}

    @router.put("/api/v1/me/policy")
    async def me_policy(body: PolicyIn, user: dict = Depends(human)) -> dict:
        upd = policy_update(body)
        if not upd:
            raise HTTPException(400, "No policy fields to change")
        check_targets(upd.get("skill_rules"))
        try:
            guard.set_policy(user["wallet_id"], upd)
        except ValueError as e:  # pydantic ValidationError (bad amount, negative limit…)
            raise HTTPException(400, f"Invalid policy value: {e}") from e
        return await wallet_view(user)

    # ------------------------------------------------------------ policy studio (natural language + preview)
    @router.get("/api/v1/me/policy/studio")
    async def studio(user: dict = Depends(current)) -> dict:
        wallet = await wallet_view(user)
        cat = policy_nl.catalog(chat.db)
        llm = chat.agent.llm
        try:
            llm_ok = await llm.available()
        except Exception:  # noqa: BLE001
            llm_ok = False
        scope_rules = [r for r in RULES if r["group"] in ("Scope", "Method", "Limits", "Approval")]
        return {"wallet": wallet, "policy": wallet["policy"],
                "default_policy": guard.default_policy("agent", user_policy).model_dump(),
                "describe": policy_nl.describe(wallet["policy"], cat), "catalog": cat,
                "channels": [{"id": k, "label": v, "help": CHANNEL_HELP[k]} for k, v in CHANNELS.items()],
                "llm": {"available": llm_ok, "model": llm.model}, "examples": policy_nl.EXAMPLES,
                "rules": scope_rules}

    @router.post("/api/v1/me/policy/draft")
    async def policy_draft(body: DraftIn, user: dict = Depends(human)) -> dict:
        base = merged_policy(user, body.base)
        try:
            return await policy_nl.draft(body.text, base, policy_nl.catalog(chat.db), chat.agent.llm,
                                         use_llm=body.use_llm)
        except policy_nl.DraftError as e:
            raise HTTPException(400, str(e)) from e

    @router.post("/api/v1/me/policy/simulate")
    async def policy_simulate(body: SimulateIn, user: dict = Depends(current)) -> dict:
        policy = merged_policy(user, body.policy)
        w = guard.wallet_row(user["wallet_id"])
        assert w
        await guard.sync_merchants(force=not guard.merchants())
        ours = (user_policy.get("allowed_merchants") or ["AgentPort"])[0]
        m = guard.merchant(ours) or next(iter(guard.merchants()), None)
        merchant = m["name"] if m else ours
        pay_to = (m.get("pay_to") or ["0x" + "0" * 40])[0] if m else "0x" + "0" * 40
        probe = PaymentIntent(kind="payment", payer=w["address"], merchant_name=merchant, pay_to=pay_to,
                              amount_usd="0.01", token="USDC", network="hashkey-testnet")
        ctx = guard.context_for(w, policy, probe)
        return policy_nl.simulate(policy, ctx, policy_nl.catalog(chat.db), merchant=merchant, pay_to=pay_to,
                                  payer=w["address"])

    @router.post("/api/v1/me/guard/policy/reset")
    async def reset_policy(user: dict = Depends(human)) -> dict:
        guard.replace_policy(user["wallet_id"], guard.default_policy("agent", user_policy))
        return await wallet_view(user)

    @router.post("/api/v1/me/guard/freeze")
    async def freeze(body: FreezeIn, user: dict = Depends(human)) -> dict:
        guard.set_frozen(user["wallet_id"], body.frozen)
        return await wallet_view(user)

    @router.post("/api/v1/me/faucet")
    async def me_faucet(user: dict = Depends(actor)) -> dict:
        try:
            return await guard.faucet(user["wallet_id"], "10", "USDC")
        except GuardHttpError as e:
            raise HTTPException(e.status, e.detail) from e

    # ------------------------------------------------------------ human approvals
    @router.get("/api/v1/me/approvals")
    async def me_approvals(status: str = "pending", user: dict = Depends(current)) -> list:
        index = sessions_by_scope(user["id"])
        rows = guard.approvals(None, None if status == "all" else status, wallet_id=user["wallet_id"])
        for a in rows:
            with_session(a["decision"], index)
        return rows

    async def decide(approval_id: str, approve: bool, note: str, user: dict[str, Any]) -> dict[str, Any]:
        a = guard.db.one("SELECT * FROM approvals WHERE id = ?", (approval_id,))
        if not a or a["wallet_id"] != user["wallet_id"]:
            raise HTTPException(404, "Approval request not found")
        if a["status"] != "pending":  # approved / rejected (incl. withdrawn after an agent's wait) / expired
            label = {"approved": "approved", "rejected": "rejected or withdrawn",
                     "expired": "expired"}.get(a["status"], a["status"])
            raise HTTPException(409, f"This approval request was already handled ({label})")
        try:
            _status, out = await guard.decide_approval({"name": a["project"]}, approval_id, approve, note,
                                                       user["username"])
        except GuardHttpError as e:
            raise HTTPException(e.status, e.detail) from e
        return with_session(out, sessions_by_scope(user["id"]))

    @router.post("/api/v1/me/approvals/{approval_id}/approve")
    async def me_approve(approval_id: str, body: NoteIn, user: dict = Depends(human)) -> dict:
        return await decide(approval_id, True, body.note or f"Approved by {user['username']}", user)

    @router.post("/api/v1/me/approvals/{approval_id}/reject")
    async def me_reject(approval_id: str, body: NoteIn, user: dict = Depends(human)) -> dict:
        return await decide(approval_id, False, body.note or f"Rejected by {user['username']}", user)

    return router
