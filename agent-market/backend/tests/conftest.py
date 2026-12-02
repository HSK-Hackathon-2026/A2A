import asyncio
import os
import time
from decimal import Decimal

import httpx
import pytest

os.environ.setdefault("SEARCH_OFFLINE", "1")

TEAM = "Call of Agents"
EXTERNAL_PAY_TO = "0xCDd6c69e04C8FE14877102A201037DCda3AAe092"  # an address whose key the market does not hold


def pytest_configure(config):
    config.addinivalue_line("markers", "llm: tests that call the real local gemma4 model via Ollama")
    config.addinivalue_line("markers", "browser: tests that load the built frontend in headless Chrome")


def fake_rail(pay_to: str | None = None):
    """A RailConfig on the in-process fakes: HSP's MCP server (FakeHspMcp) and a Sepolia node (FakeChainNode).
    The two are wired together: when the fake HSP takes a payment, the node shows the EIP-3009 authorization used
    and moves the USDC, as the real chain would once HSP settles it."""
    from hspkit.chain_fake import FakeChainNode
    from hspkit.hsp_mcp import HspMcpClient
    from hspkit.hsp_mcp_fake import USDC, FakeHspMcp
    from hspkit.rail import RailConfig

    fake = FakeHspMcp()
    node = FakeChainNode({"name": "USDC", "version": "2", "chainId": 11155111, "verifyingContract": USDC})
    submit = fake._submit_payment

    def submit_and_settle(payment_mandate_json):
        out = submit(payment_mandate_json)
        msg, sub = fake.signatures[-1]["message"], fake.submitted[-1]
        node.spend(msg["from"], msg["nonce"])
        frm, to = sub["from"].lower(), sub["to"].lower()
        node.set_balance(frm, node.token_balance(frm) - sub["value"])
        node.set_balance(to, node.token_balance(to) + sub["value"])
        return out

    fake._submit_payment = submit_and_settle
    rail = RailConfig(mcp_url="https://fake.hsp/", merchant=TEAM, pay_to=pay_to, rpc_url="https://node.test",
                      chain_transport=node.transport,
                      client_factory=lambda: HspMcpClient("https://fake.hsp/", transport=fake.transport))
    return rail, fake, node


def fast(app) -> None:
    """Public-testnet waits shrunk for the fakes."""
    g = app.state.guard.guard
    g.hsp_poll, g.receipt_poll, g.receipt_timeout = 0, 0.01, 1.0
    app.state.calls.redeem_wait = 3.0


@pytest.fixture(scope="module")
def stack(tmp_path_factory, request):
    """AgentPort / Delego (Spend Guard embedded) on a free port, paying on the fake HSP MCP server and the fake
    Sepolia node (LLM disabled unless the module opts in). ``PAY_TO = "external"`` in a module: the market's
    receiving address is one whose key it does not hold (refunds and payouts are the operator's)."""
    from hspkit.testing import UvicornThread, free_port

    llm = getattr(request.module, "USE_LLM", False)
    if not llm:
        os.environ["LLM_DISABLED"] = "1"
    else:
        os.environ.pop("LLM_DISABLED", None)
    from agent_market.app import create_app as market_app

    external = getattr(request.module, "PAY_TO", None) == "external"
    rail, fake, node = fake_rail(EXTERNAL_PAY_TO if external else None)
    mport = free_port()
    app = market_app(tmp_path_factory.mktemp("market"), f"http://127.0.0.1:{mport}", rail=rail)
    fast(app)
    market = UvicornThread(app, port=mport).start()
    # wait for demo seed (wallets + uploaded example agents)
    end = time.time() + 30
    while time.time() < end:
        ids = {a["id"] for a in httpx.get(f"{market.url}/api/v1/agents").json()}
        if {"word-stats", "unit-converter"} <= ids:
            break
        time.sleep(0.3)
    yield {"market": market, "app": app, "hsp": fake, "chain": node, "rail": rail}
    market.stop()


def login(base: str, username: str = "demo", password: str = "demo1234") -> httpx.Client:
    c = httpx.Client(base_url=base, timeout=60)
    r = c.post("/api/v1/auth/login", json={"username": username, "password": password})
    assert r.status_code == 200, r.text
    c.headers["Authorization"] = f"Bearer {r.json()['token']}"
    return c


def wait_call(c: httpx.Client, call_id: str, timeout: float = 60) -> dict:
    end = time.time() + timeout
    while time.time() < end:
        j = c.get(f"/api/v1/me/calls/{call_id}").json()
        if j["status"] != "running":
            return j
        time.sleep(0.3)
    raise AssertionError("call did not finish")


def run(coro):
    return asyncio.run(coro)


def usdc(stack, address: str) -> Decimal:
    """The address's USDC on the fake Sepolia node."""
    return Decimal(stack["chain"].token_balance(address)).scaleb(-6)


def self_pay(stack, order: dict, key: str, payer: str) -> str:
    """A self-custody buyer pays an order of the market with the same pay_order the CLI buyer uses (no guard)."""
    from hspkit.hsp_mcp import HspMcpClient
    from hspkit.hsp_mcp_checks import Expected
    from hspkit.hsp_mcp_pay import pay_order
    from hspkit.mandate import sign_typed_data
    from hspkit.networks import find_token

    token = find_token("sepolia", "USDC")
    expected = Expected(merchant_name=order["merchant_name"], pay_to=order["pay_to"], amount_usd=order["amount_usd"],
                        payer=payer, chain_id=token.chain_id, token=token.contract)

    async def go():
        client = HspMcpClient("https://fake.hsp/", transport=stack["hsp"].transport)
        try:
            return await pay_order(client, order["flow_id"], expected, sign=lambda td: sign_typed_data(key, td),
                                   approve=lambda step, facts: True, poll=0)
        finally:
            await client.aclose()

    return asyncio.run(go()).outcome
