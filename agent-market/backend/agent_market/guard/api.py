"""Internal Spend Guard HTTP API (same wire contract as the former stand-alone guard service).

It is not exposed on any port. ``EmbeddedGuard`` mounts it behind an in-process ``httpx.ASGITransport`` so code that
speaks the guard protocol through ``hspkit.guard_client.GuardClient`` — the x402 ``PayingClient``, the MandatePay
``GuardPayer`` and ``HspRuntime`` (treasury refunds, provider payouts, budgets) — reaches the same engine without a
network hop. Every call is authenticated with the project's ``X-Guard-Key``; there is no console/admin bypass.
"""
from __future__ import annotations

from typing import Any

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from .service import Guard, GuardHttpError


class WalletIn(BaseModel):
    label: str
    kind: str = "agent"
    owner: str | None = None
    policy: dict[str, Any] | None = None
    fund: dict[str, str] | None = None


class FreezeIn(BaseModel):
    frozen: bool = True


class FaucetIn(BaseModel):
    amount: str = "50"
    token: str = "USDC"


class BudgetIn(BaseModel):
    wallet_id: str
    scope_id: str
    limit_usd: str
    label: str | None = None
    ttl_sec: int | None = None


class AuthorizeIn(BaseModel):
    wallet_id: str
    flow_id: str
    method_index: int | None = None
    scope_id: str | None = None
    purpose: str | None = None
    agent: str | None = None
    context: dict[str, Any] = {}
    wait_for: str = "payment-included"
    timeout_sec: float = 30
    simulate: str | None = None  # sandbox only: forwarded to the gateway as X-Sandbox-Simulate


class EvaluateIn(BaseModel):
    wallet_id: str
    flow_id: str
    method_index: int | None = None
    scope_id: str | None = None
    purpose: str | None = None
    agent: str | None = None  # caller label ("chat:demo", "mcp:demo"…) → payment channel for channel rules


class ApprovalIn(BaseModel):
    note: str = ""


class TransferIn(BaseModel):
    wallet_id: str
    to: str
    amount_usd: str
    purpose: str
    reference: dict[str, Any] = {}
    token: str = "USDC"
    network: str = "hashkey-testnet"
    memo: str | None = None
    agent: str | None = None
    wait_for: str = "payment-included"


def build_api(guard: Guard) -> FastAPI:
    app = FastAPI(title="Spend Guard (embedded)", version="2.0.0", docs_url=None, redoc_url=None, openapi_url=None)

    @app.exception_handler(GuardHttpError)
    async def _err(_: Request, e: GuardHttpError) -> JSONResponse:
        return JSONResponse({"detail": e.detail}, status_code=e.status)

    def caller(request: Request) -> dict[str, Any]:
        key = request.headers.get("x-guard-key")
        p = guard.project_by_key(key) if key else None
        if not p:
            raise HTTPException(401, "valid X-Guard-Key required")
        return p

    def scope(p: dict[str, Any]) -> str | None:
        return None if p.get("is_admin") else p["name"]

    # wallets
    @app.post("/v1/wallets", status_code=201)
    async def create_wallet(body: WalletIn, p: dict = Depends(caller)) -> dict:
        w = guard.create_wallet(p["name"], body.label, body.kind, body.owner, body.policy)
        for token, amount in (body.fund or {}).items():
            await guard.faucet(w["id"], amount, token)
        return w

    @app.get("/v1/wallets")
    async def list_wallets(kind: str | None = None, p: dict = Depends(caller)) -> list:
        return guard.list_wallets(scope(p), kind)

    @app.get("/v1/wallets/{wallet_id}")
    async def get_wallet(wallet_id: str, p: dict = Depends(caller)) -> dict:
        w = guard.wallet_for(p, wallet_id)
        view = guard.wallet_view(w)
        view["balances"] = await guard.balances(w["address"])
        return view

    @app.put("/v1/wallets/{wallet_id}/policy")
    async def set_policy(wallet_id: str, policy: dict[str, Any], p: dict = Depends(caller)) -> dict:
        guard.wallet_for(p, wallet_id)
        try:
            return guard.set_policy(wallet_id, policy)
        except ValueError as e:
            raise HTTPException(400, str(e)) from e

    @app.post("/v1/wallets/{wallet_id}/freeze")
    async def freeze(wallet_id: str, body: FreezeIn, p: dict = Depends(caller)) -> dict:
        guard.wallet_for(p, wallet_id)
        return guard.set_frozen(wallet_id, body.frozen)

    @app.post("/v1/wallets/{wallet_id}/faucet")
    async def faucet(wallet_id: str, body: FaucetIn, p: dict = Depends(caller)) -> dict:
        guard.wallet_for(p, wallet_id)
        return await guard.faucet(wallet_id, body.amount, body.token)

    # budgets (one scope per chat session / API run)
    @app.post("/v1/budgets", status_code=201)
    async def create_budget(body: BudgetIn, p: dict = Depends(caller)) -> dict:
        w = guard.wallet_for(p, body.wallet_id)
        return guard.create_budget(w["project"], w["id"], body.scope_id, body.limit_usd, body.label, body.ttl_sec)

    @app.get("/v1/budgets/{scope_id}")
    async def get_budget(scope_id: str, p: dict = Depends(caller)) -> dict:
        b = guard.budget_view(scope_id)
        if not b or (not p.get("is_admin") and b["project"] != p["name"]):
            raise HTTPException(404, "budget not found")
        return b

    # payments
    @app.post("/v1/payments/evaluate")
    async def evaluate(body: EvaluateIn, p: dict = Depends(caller)) -> dict:
        w = guard.wallet_for(p, body.wallet_id)
        d, intent, _flow, idx = await guard.evaluate_payment(w, body.flow_id, body.method_index, body.scope_id,
                                                             body.purpose, body.agent)
        return {"result": d.result, "summary": d.summary, "checks": [c.model_dump() for c in d.checks],
                "violations": [c.model_dump() for c in d.violations], "method_index": idx,
                "amount_usd": intent.amount_usd, "merchant_name": intent.merchant_name, "pay_to": intent.pay_to}

    @app.post("/v1/payments/authorize")
    async def authorize(body: AuthorizeIn, p: dict = Depends(caller)) -> JSONResponse:
        status, out = await guard.authorize_payment(p, body.model_dump())
        return JSONResponse(out, status_code=status)

    @app.get("/v1/decisions")
    async def decisions(wallet_id: str | None = None, result: str | None = None, scope_id: str | None = None,
                        kind: str | None = None, channel: str | None = None, limit: int = 100,
                        p: dict = Depends(caller)) -> list:
        return guard.decisions(scope(p), wallet_id=wallet_id, result=result, scope_id=scope_id, kind=kind,
                               channel=channel, limit=limit)

    @app.get("/v1/decisions/{decision_id}")
    async def decision(decision_id: str, p: dict = Depends(caller)) -> dict:
        d = guard.decision_view(decision_id)
        if not p.get("is_admin") and d["project"] != p["name"]:
            raise HTTPException(404, "decision not found")
        return d

    @app.get("/v1/approvals")
    async def approvals(status: str | None = "pending", wallet_id: str | None = None,
                        p: dict = Depends(caller)) -> list:
        return guard.approvals(scope(p), status if status != "all" else None, wallet_id=wallet_id)

    @app.post("/v1/approvals/{approval_id}/approve")
    async def approve(approval_id: str, body: ApprovalIn, p: dict = Depends(caller)) -> JSONResponse:
        status, out = await guard.decide_approval(p, approval_id, True, body.note, p["name"])
        return JSONResponse(out, status_code=status)

    @app.post("/v1/approvals/{approval_id}/reject")
    async def reject(approval_id: str, body: ApprovalIn, p: dict = Depends(caller)) -> JSONResponse:
        status, out = await guard.decide_approval(p, approval_id, False, body.note, p["name"])
        return JSONResponse(out, status_code=status)

    # treasury transfers (refund / settlement payout)
    @app.post("/v1/transfers/authorize")
    async def transfer(body: TransferIn, p: dict = Depends(caller)) -> JSONResponse:
        status, out = await guard.authorize_transfer(p, body.model_dump())
        return JSONResponse(out, status_code=status)

    @app.get("/v1/merchants")
    async def merchants(p: dict = Depends(caller)) -> list:
        await guard.sync_merchants(force=True)
        return guard.merchants()

    @app.get("/v1/stats")
    async def stats(p: dict = Depends(caller)) -> dict:
        return guard.stats(scope(p))

    @app.get("/healthz")
    async def healthz() -> dict:
        return {"ok": True, "mode": guard.mode, "gateway": guard.gateway_url, "embedded": True}

    return app
