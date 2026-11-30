"""HTTP client for the Spend Policy Guard Agent service.

Agents never hold private keys. They ask the guard to authorise a payment for an
HSP flow; the guard evaluates policy, signs the Payment Mandate with the custodied
wallet only when the policy allows it, submits it to the HSP gateway and reports
the on-chain status.
"""
from __future__ import annotations

from typing import Any

import httpx


class GuardError(RuntimeError):
    def __init__(self, message: str, status: int = 0, body: Any = None):
        super().__init__(message)
        self.status = status
        self.body = body


class PaymentBlocked(GuardError):
    """Policy denied the signature (HTTP 403)."""

    @property
    def decision(self) -> dict[str, Any]:
        return self.body or {}


class ApprovalPending(GuardError):
    """Policy requires a human approval (HTTP 202)."""

    @property
    def decision(self) -> dict[str, Any]:
        return self.body or {}


class GuardClient:
    def __init__(self, base_url: str, api_key: str, *, timeout: float = 60.0,
                 transport: httpx.AsyncBaseTransport | None = None):
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self._timeout = timeout
        self._transport = transport

    async def _req(self, method: str, path: str, *, json: Any = None, params: dict | None = None,
                   ok: tuple[int, ...] = (200, 201)) -> Any:
        async with httpx.AsyncClient(timeout=self._timeout, transport=self._transport) as c:
            try:
                r = await c.request(method, f"{self.base_url}{path}", json=json, params=params,
                                    headers={"X-Guard-Key": self.api_key})
            except httpx.HTTPError as e:
                raise GuardError(f"guard unreachable: {e}") from e
        try:
            body = r.json()
        except ValueError:
            body = {"detail": r.text}
        if r.status_code == 403 and isinstance(body, dict) and body.get("result") == "deny":
            raise PaymentBlocked(body.get("summary", "blocked by spend policy"), 403, body)
        if r.status_code == 202 and isinstance(body, dict) and body.get("result") == "approval_required":
            raise ApprovalPending(body.get("summary", "approval required"), 202, body)
        if r.status_code not in ok:
            detail = body.get("detail") if isinstance(body, dict) else body
            raise GuardError(f"guard HTTP {r.status_code}: {detail}", r.status_code, body)
        return body

    # wallets ----------------------------------------------------------------
    async def create_wallet(self, label: str, kind: str = "agent", *, policy: dict | None = None,
                            fund: dict[str, str] | None = None, owner: str | None = None) -> dict:
        return await self._req("POST", "/v1/wallets", json={"label": label, "kind": kind, "policy": policy,
                                                             "fund": fund, "owner": owner})

    async def get_wallet(self, wallet_id: str) -> dict:
        return await self._req("GET", f"/v1/wallets/{wallet_id}")

    async def list_wallets(self, kind: str | None = None) -> list[dict]:
        return await self._req("GET", "/v1/wallets", params={"kind": kind} if kind else None)

    async def set_policy(self, wallet_id: str, policy: dict) -> dict:
        return await self._req("PUT", f"/v1/wallets/{wallet_id}/policy", json=policy)

    async def freeze(self, wallet_id: str, frozen: bool = True) -> dict:
        return await self._req("POST", f"/v1/wallets/{wallet_id}/freeze", json={"frozen": frozen})

    async def faucet(self, wallet_id: str, amount: str = "50", token: str = "USDC") -> dict:
        return await self._req("POST", f"/v1/wallets/{wallet_id}/faucet", json={"amount": amount, "token": token})

    # budgets ----------------------------------------------------------------
    async def create_budget(self, wallet_id: str, scope_id: str, limit_usd: str, *, label: str | None = None,
                            ttl_sec: int | None = None) -> dict:
        return await self._req("POST", "/v1/budgets", json={"wallet_id": wallet_id, "scope_id": scope_id,
                                                             "limit_usd": limit_usd, "label": label, "ttl_sec": ttl_sec})

    async def get_budget(self, scope_id: str) -> dict:
        return await self._req("GET", f"/v1/budgets/{scope_id}")

    # payments ---------------------------------------------------------------
    async def evaluate(self, wallet_id: str, flow_id: str, **kw: Any) -> dict:
        return await self._req("POST", "/v1/payments/evaluate", json={"wallet_id": wallet_id, "flow_id": flow_id, **kw})

    async def authorize(self, wallet_id: str, flow_id: str, *, method_index: int | None = None,
                        scope_id: str | None = None, purpose: str | None = None, agent: str | None = None,
                        context: dict | None = None, wait_for: str = "payment-included",
                        timeout_sec: float = 30, simulate: str | None = None) -> dict:
        """Evaluate → sign → submit → wait. Raises PaymentBlocked / ApprovalPending.

        ``simulate`` (sandbox only) is forwarded to the gateway as ``X-Sandbox-Simulate`` (e.g. "fail")."""
        return await self._req("POST", "/v1/payments/authorize", json={
            "wallet_id": wallet_id, "flow_id": flow_id, "method_index": method_index, "scope_id": scope_id,
            "purpose": purpose, "agent": agent, "context": context or {}, "wait_for": wait_for,
            "timeout_sec": timeout_sec, "simulate": simulate,
        })

    async def get_decision(self, decision_id: str) -> dict:
        return await self._req("GET", f"/v1/decisions/{decision_id}")

    async def list_decisions(self, **params: Any) -> list[dict]:
        return await self._req("GET", "/v1/decisions", params={k: v for k, v in params.items() if v is not None})

    async def approve(self, approval_id: str, note: str = "") -> dict:
        return await self._req("POST", f"/v1/approvals/{approval_id}/approve", json={"note": note})

    async def reject(self, approval_id: str, note: str = "") -> dict:
        return await self._req("POST", f"/v1/approvals/{approval_id}/reject", json={"note": note})

    # transfers (refund / settlement) ---------------------------------------
    async def transfer(self, wallet_id: str, to: str, amount_usd: str, *, purpose: str,
                       reference: dict | None = None, token: str = "USDC", network: str = "hashkey-testnet",
                       memo: str | None = None, wait_for: str = "payment-included") -> dict:
        return await self._req("POST", "/v1/transfers/authorize", json={
            "wallet_id": wallet_id, "to": to, "amount_usd": amount_usd, "purpose": purpose,
            "reference": reference or {}, "token": token, "network": network, "memo": memo, "wait_for": wait_for,
        })

    async def stats(self) -> dict:
        return await self._req("GET", "/v1/stats")
