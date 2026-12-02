"""Per-service HSP runtime: the Spend Guard client, the service's treasury wallet, the rail configuration and refunds.

Usage (inside a FastAPI lifespan)::

    rail = RailConfig.from_env()
    guard = EmbeddedGuard(DATA / "guard", rail)                  # AgentPort embeds the guard in-process
    rt = HspRuntime("agent-market", DATA, "http://localhost:4100", guard=guard.client("agent-market"), rail=rail)
    await rt.start()                                             # treasury wallet; pay-to defaults to it
    wallet = await rt.agent_wallet("user:u1", "User agent wallet", policy={...})
    payer = rt.paying_client(wallet["id"], agent="web:demo", scope_id=..., on_event=...)

Nothing here talks to HSP or a chain itself: orders and payments go through the HSP MCP rail
(``agent_market.mcp_rail``, ``hspkit.hsp_mcp_pay``), transfers through the guard.
"""
from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

from .bootstrap import ensure_wallet
from .guard_client import GuardClient
from .rail import RailConfig
from .x402 import EventCb, PayingClient

log = logging.getLogger("hspkit.runtime")

TREASURY_KEY = "treasury:market"
TREASURY_POLICY: dict[str, Any] = {"allowed_purposes": ["refund", "settlement", "payout"]}


class HspRuntime:
    def __init__(self, project: str, data_dir: Path, public_url: str, *, guard: GuardClient, rail: RailConfig,
                 treasury_label: str = "Market treasury"):
        self.project = project
        self.data_dir = Path(data_dir)
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.public_url = public_url.rstrip("/")
        self.guard: GuardClient = guard
        self.rail = rail
        self.treasury_label = treasury_label
        self.treasury: dict[str, Any] | None = None   # the service's own treasury wallet (guard-custodied)
        self.payee: dict[str, Any] | None = None      # the guard wallet that receives the rail's payments, if any

    async def start(self, *, treasury_policy: dict[str, Any] | None = None) -> dict[str, Any]:
        """Create (or find) the treasury wallet. Without ``HSP_MCP_PAY_TO`` it is where HSP pays the market."""
        self.treasury = await ensure_wallet(self.guard, self.data_dir, TREASURY_KEY, self.treasury_label, "treasury",
                                            policy={**TREASURY_POLICY, **(treasury_policy or {})})
        if not self.rail.pay_to:
            self.rail.pay_to = self.treasury["address"]
        await self.refresh_payee()
        return self.treasury

    async def refresh_payee(self) -> dict[str, Any] | None:
        """Find the guard wallet whose address is the rail's pay-to. When there is one, the market holds the key of
        the money it receives: refunds and seller payouts can be sent from it automatically."""
        pay_to = (self.rail.pay_to or "").lower()
        self.payee = None
        if self.treasury and self.treasury["address"].lower() == pay_to:
            self.payee = self.treasury
        else:
            for w in await self.guard.list_wallets("treasury"):
                if w["address"].lower() == pay_to:
                    self.payee = w
                    break
        return self.payee

    @property
    def custodial(self) -> bool:
        """The guard holds the key of the rail's pay-to address."""
        return self.payee is not None

    @property
    def auto_transfers(self) -> bool:
        """Refunds and payouts go out by themselves: the key is held and a node of the payment chain is configured."""
        return self.custodial and bool(self.rail.rpc_url)

    async def stop(self) -> None:
        return None

    # ---------------------------------------------------------------- wallets
    async def agent_wallet(self, key: str, label: str, *, kind: str = "agent", policy: dict | None = None,
                           owner: str | None = None) -> dict[str, Any]:
        """A custodied wallet under a stable key. It starts empty (testnet tokens come from a faucet)."""
        return await ensure_wallet(self.guard, self.data_dir, key, label, kind, policy=policy, owner=owner)

    def paying_client(self, wallet_id: str, *, agent: str, scope_id: str | None = None, purpose: str | None = None,
                      on_event: EventCb | None = None, wait_for: str | None = None, timeout: float = 180.0,
                      redeem_wait: float = 120.0, default_headers: dict[str, str] | None = None,
                      guard: GuardClient | None = None) -> PayingClient:
        """PayingClient bound to this runtime's guard (or another project's ``guard`` client)."""
        return PayingClient(guard or self.guard, wallet_id, agent=agent, scope_id=scope_id, purpose=purpose,
                            on_event=on_event, wait_for=wait_for, timeout=timeout, redeem_wait=redeem_wait,
                            default_headers=default_headers)

    async def refund(self, order: dict[str, Any], *, amount: str | None = None, memo: str = "refund") -> dict[str, Any]:
        """Send a paid order's money back to its payer from the pay-to wallet (guard-checked transfer on the payment
        chain). ``order``: ``{payer, amount, flow_id}`` and, when known, ``tx_hash`` (the payment transaction: what
        the guard checks once HSP no longer answers about the order). Raises ``ValueError`` when nothing can be sent
        from here."""
        if self.payee is None:
            raise ValueError("The market does not hold the key of the receiving address: an operator refunds by hand")
        if not order.get("payer") or not order.get("flow_id"):
            raise ValueError("The order names no payer or no HSP flow")
        return await self.guard.transfer(self.payee["id"], order["payer"], amount or order["amount"], purpose="refund",
                                         reference={"flow_id": order["flow_id"],
                                                    **({"tx_hash": order["tx_hash"]} if order.get("tx_hash") else {})},
                                         memo=memo)
