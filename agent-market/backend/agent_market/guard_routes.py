"""User-facing Spend Guard endpoints (Delego › Spend policy · Wallet · Spend Guard console).

Everything here is scoped to the signed-in user's custodied agent wallet. The chat agent itself only *reads* this
state (``spend_guard_status`` tool); changing the policy, freezing the wallet and approving payments are human-only
actions: they need a login session (API tokens given to agents are refused with 403) and, for cookie sessions, the
CSRF token in ``X-CSRF-Token``.
"""
from __future__ import annotations

import re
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

ADDRESS = re.compile(r"0x[0-9a-fA-F]{40}")
# fields of hspkit.policy.SpendPolicy a user may edit for their own agent wallet
EDITABLE = ("enabled", "max_per_tx_usd", "daily_limit_usd", "monthly_limit_usd", "require_approval_over_usd",
            "allowed_merchants", "allowed_tokens", "max_cart_ttl_sec", "min_remaining_sec", "velocity_max_tx",
            "velocity_window_sec", "block_duplicate_cart", "require_merchant_signature",
            "max_quote_fee_usd",  # how much more than the agreed price HSP's quote may ask the wallet to sign
            "skill_rules", "default_skill_action", "channel_rules", "time_window",
            # rules about the seller (its credit tier, review score and on-chain review record)
            "min_seller_tier", "min_seller_score", "min_seller_reviews", "new_seller_max_usd", "min_onchain_reviews",
            # receiving addresses a payment may go to besides the allowed merchants' registered ones
            "allowed_recipients")
NULLABLE = ("monthly_limit_usd", "require_approval_over_usd", "time_window", "min_seller_tier", "min_seller_score",
            "new_seller_max_usd")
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
    max_quote_fee_usd: str | None = None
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
    min_seller_tier: str | None = None
    min_seller_score: str | None = None
    min_seller_reviews: int | None = None
    new_seller_max_usd: str | None = None
    min_onchain_reviews: int | None = None
    allowed_recipients: list[str] | None = None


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
    if "allowed_recipients" in upd:
        addrs: list[str] = []
        for item in upd["allowed_recipients"] or []:
            a = str(item).strip()
            if not ADDRESS.fullmatch(a):
                raise HTTPException(400, f"allowed_recipients: '{a[:60]}' is not an address (0x and 40 hex characters)")
            if a.lower() not in addrs:
                addrs.append(a.lower())
        upd["allowed_recipients"] = addrs
    for k in ("max_cart_ttl_sec", "min_remaining_sec", "velocity_max_tx", "velocity_window_sec"):
        if k in upd and int(upd[k]) < 1:
            raise HTTPException(400, f"{k} must be at least 1")
    return upd


def build_router(*, embedded: EmbeddedGuard, auth: Auth, chat: ChatService,
                 ensure_wallet: Callable[[dict[str, Any]], Awaitable[dict[str, Any]]], user_policy: dict[str, Any],
                 paying_wallet: Callable[[dict[str, Any]], str | None] | None = None,
                 rail_status: Callable[[], dict[str, Any]] | None = None) -> APIRouter:
    """``paying_wallet(user)``: the wallet the account is bound to pay the rail from (its own custodial one, or a
    self-custody wallet), or None while it has named none. ``rail_status()``: the rail as ``/api/v1/system`` shows it."""
    guard = embedded.guard
    rail = embedded.rail
    router = APIRouter()

    async def current(request: Request) -> dict[str, Any]:      # read: sessions and tokens with the read scope
        return await ensure_wallet(auth.require_scope(request, "read"))

    async def human(request: Request) -> dict[str, Any]:        # human-only: login session (+CSRF on cookies)
        return await ensure_wallet(auth.require_human(request))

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

    def keeps_rail(user: dict[str, Any], upd: dict[str, Any]) -> None:
        """A recipient list must not shut the market's own receiving address out: every paid call goes there."""
        pay_to = (rail.pay_to or "").lower()
        w = guard.wallet_row(user["wallet_id"])
        if not pay_to or not w:
            return
        pol = {**(loads(w.get("policy")) or {}), **upd}
        if pay_to in (pol.get("allowed_recipients") or []) or rail.merchant in (pol.get("allowed_merchants") or []):
            return
        raise HTTPException(400, f"This would refuse every paid call: the market's receiving address {rail.pay_to} must "
                                 f"stay allowed. Add it to allowed_recipients, or keep the merchant '{rail.merchant}' "
                                 "in allowed_merchants")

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
        """The account's custodial wallet: policy, spend, its balance read from the payment chain (no faucet here:
        ``network.faucet_url`` is the public testnet faucet), and the wallet the account pays the rail from."""
        w = guard.wallet_row(user["wallet_id"])
        if not w:
            raise HTTPException(404, "Wallet not found")
        view = guard.wallet_view(w)
        view["balances"], view["balances_error"] = await guard.balances_with_error(w["address"])
        view["faucet_url"] = rail.faucet_url
        # plan §3.6: the rail payer the account is bound to, or null while it has named none (its first order binds
        # it; an order without a payer is paid by this custodial wallet)
        view["paying_wallet"] = paying_wallet(user) if paying_wallet else None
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
        merchants = [{"name": m["name"], "pay_to": m.get("pay_to") or [], "source": m.get("source")}
                     for m in guard.merchants()]
        return {"wallet": wallet, "stats": guard.wallet_stats(user["wallet_id"]), "budgets": budgets, "rules": RULES,
                "merchants": merchants, "default_policy": guard.default_policy("agent", user_policy).model_dump(),
                "rail": rail_status() if rail_status else rail.public(), "network": wallet["network"], "embedded": True}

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
        wallet = await wallet_view(user)
        return {"wallet": wallet, "balances": wallet["balances"], "network": wallet["network"],
                "faucet_url": rail.faucet_url, "paying_wallet": wallet["paying_wallet"],
                "decisions": guard.decisions(None, wallet_id=user["wallet_id"], limit=50)}

    @router.put("/api/v1/me/policy")
    async def me_policy(body: PolicyIn, user: dict = Depends(human)) -> dict:
        upd = policy_update(body)
        if not upd:
            raise HTTPException(400, "No policy fields to change")
        check_targets(upd.get("skill_rules"))
        if "allowed_recipients" in upd:
            keeps_rail(user, upd)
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
        # the probe is a payment of this market's rail: its team name, receiving address and token
        merchant = rail.merchant
        pay_to = rail.pay_to or "0x" + "0" * 40
        probe = PaymentIntent(kind="payment", payer=w["address"], merchant_name=merchant, pay_to=pay_to,
                              amount_usd="0.01", token=rail.token.coin, network=rail.token.network)
        ctx = guard.context_for(w, policy, probe)
        rep = getattr(getattr(chat.agent, "market", None), "reputation", None)
        return policy_nl.simulate(policy, ctx, policy_nl.catalog(chat.db), merchant=merchant, pay_to=pay_to,
                                  payer=w["address"], token=rail.token.coin, network=rail.token.network,
                                  credit=rep.credit_view if rep is not None else None)

    @router.post("/api/v1/me/guard/policy/reset")
    async def reset_policy(user: dict = Depends(human)) -> dict:
        guard.replace_policy(user["wallet_id"], guard.default_policy("agent", user_policy))
        return await wallet_view(user)

    @router.post("/api/v1/me/guard/freeze")
    async def freeze(body: FreezeIn, user: dict = Depends(human)) -> dict:
        guard.set_frozen(user["wallet_id"], body.frozen)
        return await wallet_view(user)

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
