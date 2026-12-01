"""stdio MCP proxy (Claude Desktop) → market /mcp with the user's token (delegated MandatePay mode)."""
import asyncio
import os
import sys

from conftest import login
from hspkit.mandatepay import spec as mp
from mcp import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client


def test_mcp_stdio_proxy_end_to_end(stack):
    c = login(stack["market"].url)
    token = c.post("/api/v1/me/tokens", json={"label": "pytest"}).json()["token"]
    env = {**os.environ, "AGENT_MARKET_URL": stack["market"].url, "AGENT_MARKET_TOKEN": token}
    params = StdioServerParameters(command=sys.executable, args=["-m", "agent_market.mcp_server"], env=env)

    async def run():
        async with stdio_client(params) as (read, write), ClientSession(read, write) as session:
            await session.initialize()
            names = {t.name for t in (await session.list_tools()).tools}
            assert {"market_search", "market_call", "market_install", "wallet_status", "payment_status"} <= names
            assert "skill_translator" not in names                     # delegated hosts see installed skills only
            found = await session.call_tool("market_search", {"query": "translat"})
            assert "skill_translator" in found.content[0].text
            inst = await session.call_tool("market_install", {"agent_id": "translator", "max_price_usd": "0.10"})
            assert "skill_translator" in inst.content[0].text
            tools = {t.name: t for t in (await session.list_tools()).tools}
            assert "skill_translator" in tools and mp.META_PRICING in (tools["skill_translator"].meta or {})
            tr = await session.call_tool("skill_translator", {"text": "Hello", "target_lang": "ko"})
            assert not tr.is_error, tr.content
            assert tr.meta[mp.META_RECEIPT]["txHash"].startswith("0x")
            img = await session.call_tool("market_call", {"agent_id": "image-gen", "input": {"prompt": "a space rocket"}})
            assert not img.is_error and "ImageContent" in {type(x).__name__ for x in img.content}
            blocked = await session.call_tool("market_call", {"agent_id": "image-gen",
                                                              "input": {"prompt": "a poster", "quality": "ultra"}})
            assert blocked.is_error and blocked.structured_content["error"] == mp.Codes.POLICY_BLOCKED
            assert "PER_TX_LIMIT" in blocked.content[0].text
            ws = await session.call_tool("wallet_status", {})
            assert "max_per_tx_usd" in ws.content[0].text

    asyncio.run(run())
