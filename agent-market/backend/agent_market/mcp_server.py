"""AgentPort MCP server — MandatePay (``org.hsp2026/mandatepay``) over Streamable HTTP at ``/mcp``.

Every market skill is an MCP tool ``skill_<id>`` whose ``_meta["org.hsp2026/mandatepay/pricing"]`` publishes
the price list. Calls are paid per call on the HSP MCP rail through the MandatePay extension. Every paid call needs
an AgentPort account (``Authorization: Bearer <API token with the pay scope>``):

* MandatePay clients receive a claimed ``payment-required`` result (the HSP order of the call), pay that order
  through HSP themselves (a ``GuardPayer`` for the account's custodial wallet, a ``LocalKeyPayer`` for an own key,
  whose address the client advertises at initialize) and retry with ``_meta[".../payment"]``.
* x402 v2 MCP clients that name their paying wallet in ``_meta[".../payer"]`` receive the ``isError``
  PaymentRequired and retry with ``_meta["x402/payment"]``.
* Authenticated hosts without the extension that name no wallet (Claude Desktop / Code with a market token) use
  delegated payment from the account's custodial wallet: the Spend Guard still decides before any signature.

Run modes
  mounted   ``/mcp`` inside the AgentPort app (``create_app``)                     (streamable HTTP)
  stdio     ``python -m agent_market.mcp_server``  → proxies to ``$AGENT_MARKET_URL/mcp`` with
            ``$AGENT_MARKET_TOKEN`` (for Claude Desktop, which launches stdio servers)
"""
from __future__ import annotations

import json
import os
from typing import Any

import mcp_types as mt
from hspkit.mandatepay import spec as mp
from hspkit.mandatepay.server import MandatePayServer, client_extension_settings, default_settings
from mcp.server.mcpserver import Context, MCPServer

from .mcp_bridge import SKILL_PREFIX, MarketBackend, tool_name

INSTRUCTIONS = """AgentPort (The Gateway to Agent Economy): pay-per-call AI agents (search, translation, image generation, summarisation, uploaded agents)
paid through HSP (HashKey Settlement Platform) with the MandatePay extension (org.hsp2026/mandatepay), in testnet USDC.
- skill_* tools are PAID per call; the price list is in each tool's _meta and description. Use market_quote for an exact quote.
- Each paid call: HSP order (payment-required) → pre-signature checks and the spend policy → EIP-3009 wallet signature →
  HSP settles it on chain → result with a receipt (_meta) that links the settlement transaction.
- If HSP has not confirmed a payment yet, do not call again (that would pay again): use payment_status later.
- If the guard blocks a call, explain the reason (violations) to the user instead of retrying. If human approval is required,
  give the approval link and use payment_status(call_id) afterwards.
- Never invent results, prices or transaction hashes."""

DELEGATED_ONLY = {"wallet_status", "spending_report", "pending_approvals", "market_install", "market_uninstall"}


def _set_schema(server: MCPServer, name: str, schema: dict[str, Any]) -> None:
    tool = server._tool_manager._tools.get(name)  # noqa: SLF001 - dynamic per-skill JSON schema
    if tool is not None:
        tool.parameters = schema or {"type": "object", "properties": {}}


def build_server(backend: MarketBackend) -> MCPServer:
    def settings() -> dict[str, Any]:
        # read when a client initializes: the receiving address is known only once the treasury exists
        tok = backend.rail.token
        out = {**default_settings(network=tok.network, asset=tok.coin, chain_id=tok.chain_id),
               "merchant": backend.merchant_name, "spec": f"{backend.public_url}/standards/mandatepay"}
        out["settlement"] = {**out["settlement"], "payTo": backend.rail.pay_to, "explorer": backend.rail.explorer,
                             "confirmation": backend.rail.confirmation}
        return out

    ext = MandatePayServer(backend, settings=settings, principal=backend.principal)
    server = MCPServer(name="agent-market", title="AgentPort (MandatePay · HSP pay-per-call)", version="2.0.0",
                       instructions=INSTRUCTIONS, website_url=backend.public_url,
                       extensions=[ext], middleware=[ToolListFilter(backend)])
    _EXTENSIONS[id(server)] = ext

    async def principal(ctx: Context, scope: str = "pay") -> dict[str, Any] | None:
        return await backend.principal_from_headers({k.lower(): v for k, v in (ctx.headers or {}).items()}, scope)

    @server.tool(description="Search AgentPort agents (skills). Returns tool names, summaries and price lists (USD, incl. 10% fee).")
    async def market_search(query: str = "", category: str | None = None) -> str:
        rows = backend.market.list_agents(query or None, category)
        return json.dumps([{"tool": tool_name(a["id"]), "agent_id": a["id"], "name": a["name"], "category": a["category"],
                            "summary": a["summary"], "price_list": a["price_list"], "provider": a["provider"]["name"]}
                           for a in rows], ensure_ascii=False, indent=1)

    @server.tool(description="Get a skill's description, input schema, sample input and price list (free).")
    async def market_agent_info(agent_id: str) -> str:
        a = backend.market.agent_row(agent_id)
        if not a:
            return json.dumps({"error": "not_found"})
        v = backend.market.view(a, detail=True)
        keep = ("id", "name", "summary", "description", "input_schema", "sample_input", "price_list", "provider", "kind")
        return json.dumps({**{k: v.get(k) for k in keep}, "tool": tool_name(agent_id)}, ensure_ascii=False, indent=1)

    @server.tool(description="Exact price quote for calling a skill with the given input (free, nothing is paid).")
    async def market_quote(agent_id: str, input: dict[str, Any]) -> str:
        a = backend.market.agent_row(agent_id)
        if not a:
            return json.dumps({"error": "not_found"})
        return json.dumps(backend.market.quote(a, input or {}), ensure_ascii=False)

    @server.tool(description="Status / result of a paid call, never pays: pass call_id (a delegated call waiting for "
                             "approval or for HSP's confirmation) or payment_id (a paid order whose result was not "
                             "received yet).",
                 structured_output=False)
    async def payment_status(ctx: Context, call_id: str | None = None, payment_id: str | None = None) -> mt.CallToolResult:
        from hspkit.mandatepay.server import PaidCall, render_outcome

        from .mcp_bridge import png_content

        user = await principal(ctx, "read")
        o = await backend.payment_status(user, call_id=call_id, payment_id=payment_id)
        if o.kind == "result":
            img = await png_content((o.structured or {}).get("result"))
            if img is not None:
                o.content.append(img)
        return render_outcome(o, PaidCall(tool="payment_status", arguments={}, mode=mp.MODE_DELEGATED if user else mp.MODE_X402))

    @server.tool(description="(delegated) Wallet balance, 24h spend and the spend policy enforced by the guard.")
    async def wallet_status(ctx: Context) -> str:
        user = await principal(ctx, "read")
        if not user or not backend.rt.guard:
            return json.dumps({"error": "unauthorized", "message": "Authorization: Bearer <market token> is required"})
        w = await backend.rt.guard.get_wallet(user["wallet_id"])
        return json.dumps({"address": w["address"], "balances": w.get("balances"), "spent_24h_usd": w.get("spent_24h_usd"),
                           "frozen": w.get("frozen"), "network": backend.rail.network_view(w["address"]),
                           "policy": {k: (w.get("policy") or {}).get(k) for k in (
                               "max_per_tx_usd", "daily_limit_usd", "require_approval_over_usd", "allowed_merchants")}},
                          ensure_ascii=False, indent=1)

    @server.tool(description="(delegated) Recent paid calls with amounts and on-chain tx hashes, plus guard blocks.")
    async def spending_report(ctx: Context, limit: int = 10) -> str:
        user = await principal(ctx, "read")
        if not user or not backend.rt.guard:
            return json.dumps({"error": "unauthorized"})
        inv = backend.market.invocations(user_id=user["id"], limit=limit)
        decisions = await backend.rt.guard.list_decisions(wallet_id=user["wallet_id"], limit=50)
        return json.dumps({"calls": [{"agent": i.get("agent_name"), "status": i["status"], "amount": i["amount"],
                                      "tx": (i.get("receipt") or {}).get("tx_hash"), "at": i["created_at"]} for i in inv],
                           "blocked": [{"amount": d["amount_usd"], "summary": d["summary"], "at": d["created_at"]}
                                       for d in decisions if d["result"] == "deny"][:limit]}, ensure_ascii=False, indent=1)

    @server.tool(description="(delegated) Payments waiting for human approval (over the approval threshold).")
    async def pending_approvals(ctx: Context) -> str:
        user = await principal(ctx, "read")
        if not user or not backend.rt.guard:
            return json.dumps({"error": "unauthorized"})
        rows = await backend.rt.guard._req("GET", "/v1/approvals",  # noqa: SLF001
                                           params={"status": "pending", "wallet_id": user["wallet_id"]})
        return json.dumps([{"approval_id": a["id"], "amount": a["decision"]["amount_usd"], "summary": a["decision"]["summary"],
                            "approve_url": f"{backend.public_url}/delego/guard?approval={a['id']}"}
                           for a in rows if a["wallet_id"] == user["wallet_id"]], ensure_ascii=False, indent=1)

    @server.tool(description="(delegated) Install (link) a skill into this MCP toolset as a `skill_<id>` tool, "
                             "optionally with a per-call price cap. Installing is free; each call is paid.")
    async def market_install(agent_id: str, ctx: Context, max_price_usd: str | None = None) -> str:
        user = await principal(ctx)
        if not user:
            return "A market token with payment (pay) permission is required (Authorization: Bearer <token>)"
        a = backend.market.agent_row(agent_id)
        if not a:
            return f"Agent '{agent_id}' not found"
        from hspkit.util import iso_now

        backend.db.insert("installs", {"user_id": user["id"], "agent_id": agent_id, "max_price_usd": max_price_usd,
                                       "created_at": iso_now()}, or_replace=True)
        await ctx.notify_tools_changed()
        v = backend.market.view(a)
        cap = f"price cap ${max_price_usd}" if max_price_usd else "no price cap"
        return f"Installed: {a['name']} → tool `{tool_name(agent_id)}` (price {v['price_summary']}, {cap})"

    @server.tool(description="(delegated) Uninstall a skill tool from this MCP toolset.")
    async def market_uninstall(agent_id: str, ctx: Context) -> str:
        user = await principal(ctx)
        if not user:
            return "A market token with payment (pay) permission is required (Authorization: Bearer <token>)"
        backend.db.execute("DELETE FROM installs WHERE user_id = ? AND agent_id = ?", (user["id"], agent_id))
        await ctx.notify_tools_changed()
        return f"Uninstalled: {agent_id}"

    async def market_call(agent_id: str, input: dict[str, Any], max_price_usd: str | None = None) -> str:
        return "handled by the MandatePay extension"

    server.add_tool(market_call, name="market_call", title="Buy & call any skill",
                    description="Buy and call any skill once by agent_id (pay-per-call on HSP; price depends on the skill "
                                "— see market_search / market_quote). max_price_usd caps the price incl. fees.",
                    meta={mp.META_PRICING: {"version": mp.VERSION, "model": "dynamic", "quoteTool": "market_quote",
                                            "merchant": backend.merchant_name, "currency": "USD"}},
                    structured_output=False)
    sync_skills(server, backend)
    return server


_SKILL_SIGNATURES: dict[int, dict[str, str]] = {}
_EXTENSIONS: dict[int, MandatePayServer] = {}


def sync_skills(server: MCPServer, backend: MarketBackend) -> int:
    """Register one priced tool per active market skill; only tools whose definition changed are replaced."""
    rows = backend.refresh_catalog()
    ext = _EXTENSIONS.get(id(server))
    if ext is not None:
        ext.refresh_settings()   # the receiving address is known only after start-up: advertise the current one
    sigs = _SKILL_SIGNATURES.setdefault(id(server), {})
    current = {n for n in server._tool_manager._tools if n.startswith(SKILL_PREFIX)}  # noqa: SLF001
    wanted = set()
    for v in rows:
        a = backend.market.agent_row(v["id"])
        if not a:
            continue
        name = tool_name(v["id"])
        wanted.add(name)
        schema = loads_schema(a)
        description = (f"[Paid · {v['price_summary']} · provider {v['provider']['name']}] {v['summary']} "
                       "Paid per call on HSP (MandatePay); the spend policy may block over-limit calls.")
        meta = {mp.META_PRICING: backend.pricing(v), mp.IDENTIFIER + "/skill": {
            "agentId": v["id"], "category": v["category"], "provider": v["provider"]["name"], "icon": v.get("icon")},
            mp.IDENTIFIER + "/credit": credit_of(backend, v)}
        sig = json.dumps([v["name"], description, meta, schema], ensure_ascii=False, sort_keys=True, default=str)
        if name in current and sigs.get(name) == sig:
            continue

        async def placeholder() -> str:   # never invoked: the MandatePay interceptor answers priced calls
            return "handled by the MandatePay extension"

        if name in current:
            server.remove_tool(name)
        server.add_tool(placeholder, name=name, title=v["name"], structured_output=False, description=description,
                        meta=meta)
        _set_schema(server, name, schema)
        sigs[name] = sig
    for stale in current - wanted:
        server.remove_tool(stale)
        sigs.pop(stale, None)
    return len(wanted)


def credit_of(backend: MarketBackend, v: dict[str, Any]) -> dict[str, Any] | None:
    """The seller's credit tier and reviews (the same block as the A2A cards' credit extension)."""
    rep = backend.market.reputation
    pid = (v.get("provider") or {}).get("id")
    if rep is None or not pid:
        return None
    c = rep.credit_view(pid)
    return {"tier": c.get("tier"), "exempt": bool(c.get("exempt")), "reviews": c.get("counted"),
            "average": None if c.get("average") is None else str(c["average"]), "priceCeilingUsd": c.get("max_price_usd")}


def loads_schema(a: dict[str, Any]) -> dict[str, Any]:
    try:
        s = json.loads(a.get("input_schema") or "{}") or {}
    except (TypeError, json.JSONDecodeError):
        s = {}
    s.setdefault("type", "object")
    s.setdefault("properties", {})
    return s


class ToolListFilter:
    """Session-aware ``tools/list``: MandatePay/x402 clients see the whole priced catalogue; authenticated hosts
    without the extension (delegated payment) see only the skills they installed, plus wallet tools."""

    def __init__(self, backend: MarketBackend):
        self.backend = backend

    async def __call__(self, ctx: Any, call_next: Any) -> Any:
        res = await call_next(ctx)
        if getattr(ctx, "method", None) != "tools/list" or res is None:
            return res
        tools = res.get("tools") if isinstance(res, dict) else getattr(res, "tools", None)   # wire dict at this tier
        if tools is None:
            return res
        native = client_extension_settings(ctx) is not None
        user = await self.backend.principal(ctx, "read")
        installed: set[str] | None = None
        if user and not native:
            rows = self.backend.db.query("SELECT agent_id FROM installs WHERE user_id = ?", (user["id"],))
            installed = {tool_name(r["agent_id"]) for r in rows}
        kept = []
        for t in tools:
            name = t.get("name", "") if isinstance(t, dict) else t.name
            if name in DELEGATED_ONLY and not user:
                continue
            if name.startswith(SKILL_PREFIX) and installed is not None and name not in installed:
                continue
            kept.append(t)
        if isinstance(res, dict):
            return {**res, "tools": kept}
        res.tools = kept
        return res


# ====================================================================== stdio proxy (Claude Desktop)
class ProxyServer(MCPServer):
    """stdio MCP server whose tools are the upstream ``/mcp`` tools (listed and called through one client)."""

    def __init__(self, upstream: Any, **kw: Any):
        super().__init__(**kw)
        self._upstream = upstream

    async def list_tools(self) -> list[mt.Tool]:
        c = await self._upstream()
        return list((await c.list_tools()).tools)

    async def call_tool(self, name: str, arguments: dict[str, Any], context: Context | None = None) -> Any:
        c = await self._upstream()
        r = await c.call_tool(name, arguments)
        if name in ("market_install", "market_uninstall") and context is not None:
            await context.notify_tools_changed()
        return r


def main() -> None:
    """stdio MCP server that proxies to the market's ``/mcp`` endpoint with the user's token (delegated mode)."""
    from contextlib import asynccontextmanager

    import anyio
    import httpx2
    from mcp import Client
    from mcp.client.streamable_http import streamable_http_client

    base = os.environ.get("AGENT_MARKET_URL", "http://localhost:4100").rstrip("/")
    token = os.environ.get("AGENT_MARKET_TOKEN", "")
    state: dict[str, Any] = {}

    @asynccontextmanager
    async def lifespan(_server: MCPServer):
        # the upstream session lives as long as the stdio server (entered in the server's own task)
        http = httpx2.AsyncClient(headers={"Authorization": f"Bearer {token}"} if token else {}, timeout=300)
        async with Client(streamable_http_client(f"{base}/mcp", http_client=http)) as c:
            state["client"] = c
            yield {}

    async def upstream() -> Client:
        return state["client"]

    proxy = ProxyServer(upstream, name="agent-market", title="AgentPort (MandatePay proxy)", version="2.0.0",
                        instructions=INSTRUCTIONS, lifespan=lifespan)
    anyio.run(proxy.run_stdio_async)


if __name__ == "__main__":
    main()
