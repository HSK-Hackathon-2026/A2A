"""Per-service HSP runtime: treasury wallets, merchants, paywalls, webhooks — on top of a Spend Guard client.

Usage (inside a FastAPI lifespan)::

    guard = EmbeddedGuard(DATA / "guard", gateway_url)          # AgentPort embeds the guard in-process
    rt = HspRuntime("agent-market", DATA, "http://localhost:4100", guard=guard.client("agent-market"))
    await rt.start([MerchantSpec("market", "AgentPort", prefix="AP")])
    app.include_router(rt.webhook_router())          # POST /webhooks/hsp/{key}
    pw = rt.paywalls["market"]                        # Paywall for 402 flows
    wallet = await rt.agent_wallet("user:u1", "User agent wallet", policy={...}, fund={"USDC": "20"})
    payer = rt.paying_client(wallet["id"], agent="web:demo", scope_id=..., on_event=...)

Environment: HSP_MODE (sandbox|live), HSP_GATEWAY_URL (default http://localhost:4000).
"""
from __future__ import annotations

import asyncio
import logging
import os
from dataclasses import dataclass, field
from datetime import timedelta
from pathlib import Path
from typing import Any

from fastapi import APIRouter, HTTPException, Request

from .bootstrap import ensure_merchant, ensure_wallet
from .db import Database
from .guard_client import GuardClient
from .hmac_auth import WebhookSignatureError
from .merchant import HspMerchantClient
from .util import iso, now
from .x402 import EventCb, PayingClient, Paywall

log = logging.getLogger("hspkit.runtime")


@dataclass
class MerchantSpec:
    key: str                 # short id used in URLs / wallets (e.g. "news")
    name: str                # merchant display name (must be unique on the gateway)
    prefix: str = "PW"       # cart id prefix
    confirmation: str = "payment-included"
    default_ttl: int = 1800
    treasury_policy: dict[str, Any] = field(default_factory=dict)
    previous_names: tuple[str, ...] = ()   # earlier display names: the gateway record is renamed, not duplicated


class HspRuntime:
    def __init__(self, project: str, data_dir: Path, public_url: str, *, guard: GuardClient,
                 gateway_url: str | None = None, mode: str | None = None):
        self.project = project
        self.data_dir = Path(data_dir)
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.public_url = public_url.rstrip("/")
        self.gateway_url = (gateway_url or os.environ.get("HSP_GATEWAY_URL") or "http://localhost:4000").rstrip("/")
        self.mode = mode or os.environ.get("HSP_MODE", "sandbox")
        self.db = Database(self.data_dir / "paywall.db")
        self.guard: GuardClient = guard
        self.paywalls: dict[str, Paywall] = {}
        self.treasuries: dict[str, dict[str, Any]] = {}
        self.specs: dict[str, MerchantSpec] = {}
        self._task: asyncio.Task | None = None

    async def start(self, merchants: list[MerchantSpec], *, retries: int = 30) -> None:
        last: Exception | None = None
        for _ in range(retries):
            try:
                await self._start(merchants)
                self._task = asyncio.create_task(self._poll_loop())
                return
            except Exception as e:  # noqa: BLE001 - services may still be starting
                last = e
                log.warning("HSP runtime bootstrap retry (%s): %s", self.project, e)
                await asyncio.sleep(1)
        raise RuntimeError(f"HSP runtime bootstrap failed: {last}")

    async def _start(self, merchants: list[MerchantSpec]) -> None:
        for spec in merchants:
            self.specs[spec.key] = spec
            policy = {"allowed_purposes": ["refund", "settlement", "payout"], **spec.treasury_policy}
            treasury = await ensure_wallet(self.guard, self.data_dir, f"treasury:{spec.key}",
                                           f"{spec.name} treasury", "treasury", policy=policy)
            self.treasuries[spec.key] = treasury
            cfg = await ensure_merchant(gateway_url=self.gateway_url, data_dir=self.data_dir, name=spec.name,
                                        webhook_url=f"{self.public_url}/webhooks/hsp/{spec.key}",
                                        pay_to=treasury["address"], mode=self.mode,
                                        previous_names=spec.previous_names)
            self.paywalls[spec.key] = Paywall(self.db, HspMerchantClient(cfg), prefix=spec.prefix,
                                              confirmation=spec.confirmation, default_ttl=spec.default_ttl)

    async def stop(self) -> None:
        if self._task:
            self._task.cancel()
        for pw in self.paywalls.values():
            await pw.merchant.aclose()

    # ---------------------------------------------------------------- wallets
    async def agent_wallet(self, key: str, label: str, *, kind: str = "agent", policy: dict | None = None,
                           fund: dict[str, str] | None = None, owner: str | None = None) -> dict[str, Any]:
        assert self.guard, "runtime not started"
        fund = fund if self.mode == "sandbox" else None
        return await ensure_wallet(self.guard, self.data_dir, key, label, kind, policy=policy, fund=fund, owner=owner)

    def merchant_names(self, *keys: str) -> list[str]:
        return [self.specs[k].name for k in (keys or self.specs.keys())]

    def paying_client(self, wallet_id: str, *, agent: str, scope_id: str | None = None, purpose: str | None = None,
                      on_event: EventCb | None = None, wait_for: str = "payment-included", timeout: float = 120.0,
                      default_headers: dict[str, str] | None = None, guard: GuardClient | None = None) -> PayingClient:
        """PayingClient bound to this runtime's guard (or another project's ``guard`` client)."""
        g = guard or self.guard
        assert g, "runtime not started"
        return PayingClient(g, wallet_id, agent=agent, scope_id=scope_id, purpose=purpose, on_event=on_event,
                            wait_for=wait_for, timeout=timeout, default_headers=default_headers)

    async def refund(self, merchant_key: str, order: dict[str, Any], *, amount: str | None = None,
                     memo: str = "refund") -> dict[str, Any]:
        """Refund a paid paywall order from the merchant treasury back to the payer (guard-checked)."""
        assert self.guard
        treasury = self.treasuries[merchant_key]
        if not order.get("payer"):
            raise ValueError("order has no payer")
        return await self.guard.transfer(treasury["id"], order["payer"], amount or order["amount"], purpose="refund",
                                         reference={"flow_id": order["flow_id"]}, token=order.get("token") or "USDC",
                                         network=order.get("network") or "hashkey-testnet", memo=memo)

    # ---------------------------------------------------------------- webhooks
    def webhook_router(self) -> APIRouter:
        router = APIRouter()

        @router.post("/webhooks/hsp/{key}", include_in_schema=False)
        async def hsp_webhook(key: str, request: Request) -> dict:
            pw = self.paywalls.get(key)
            if pw is None:
                raise HTTPException(404, "unknown merchant")
            raw = await request.body()
            try:
                payload = pw.merchant.verify_webhook(raw, request.headers.get("x-signature"))
            except WebhookSignatureError as e:
                raise HTTPException(401, f"invalid webhook signature: {e}") from e
            order = pw.handle_webhook(payload)
            return {"ok": True, "matched": bool(order)}

        return router

    async def _poll_loop(self) -> None:
        """Safety net when webhooks cannot reach us: refresh recent pending orders."""
        while True:
            await asyncio.sleep(3)
            try:
                since = iso(now() - timedelta(minutes=10))
                rows = self.db.query("SELECT id, merchant FROM paywall_orders WHERE status = 'pending' AND "
                                     "created_at >= ? ORDER BY created_at DESC LIMIT 30", (since,))
                by_name = {pw.name: pw for pw in self.paywalls.values()}
                for r in rows:
                    pw = by_name.get(r["merchant"])
                    if pw:
                        await pw.refresh(r["id"])
            except Exception:  # noqa: BLE001
                log.exception("paywall poll failed")
