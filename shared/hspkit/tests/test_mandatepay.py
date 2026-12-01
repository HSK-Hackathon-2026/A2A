"""MandatePay unit tests: wire objects, MCP server/client extension negotiation (in-memory), OpenAI transport."""
import asyncio
import base64
import json

import httpx
import mcp_types as mt
import pytest
from hspkit.mandatepay import spec as mp
from hspkit.mandatepay.client import MandatePayClient, PayResult
from hspkit.mandatepay.openai_binding import MandatePayTransport, chunk, completion, error
from hspkit.mandatepay.server import MandatePayServer, PaidOutcome
from mcp import Client
from mcp.server.mcpserver import MCPServer

PAYWALL_BODY = {
    "error": "payment_required", "x402Version": 2, "payment_id": "ap_1", "resource": "/api/v1/agents/x/invoke",
    "description": "x pay-per-call",
    "accepts": [{"scheme": "hsp-cart-mandate", "protocol": "hsp", "network": "hashkey-testnet", "asset": "USDC",
                 "amount": "0.0044", "currency": "USD", "pay_to": "0xa29FA9d1B2cAC0949BF42faC556f3539635A2949",
                 "max_timeout_seconds": 1799,
                 "extra": {"gateway": "http://gw", "merchant_name": "AgentPort", "flow_id": "flow-1",
                           "payment_url": "http://gw/flow/flow-1", "cart_mandate_id": "AP-1", "payment_request_id": "AP-1-PR",
                           "cart_expiry": "2030-01-01T00:00:00Z", "confirmation": "payment-included"}}],
}


def required(call=None):
    return mp.payment_required_from_paywall(PAYWALL_BODY, resource_url="mcp://t/tools/paid_echo", call=call)


def test_payment_required_is_x402_v2_with_hsp_reference():
    r = required(call={"name": "paid_echo", "arguments": {"x": 1}})
    a = r["accepts"][0]
    assert r["x402Version"] == 2 and a["scheme"] == mp.SCHEME
    assert a["network"] == "eip155:133" and a["amount"] == "4400" and a["asset"].startswith("0x")
    assert a["extra"]["name"] == "USD Coin" and a["extra"]["hsp"]["flowId"] == "flow-1"
    assert mp.requirement_amount_usd(r) == "0.0044" and mp.hsp_ref(r)["paymentId"] == "ap_1"
    assert mp.call_of(r) == {"name": "paid_echo", "arguments": {"x": 1}}
    p = mp.hsp_payment_payload(r, payment_id="ap_1", flow_id="flow-1", tx_hash="0xabc", payer="0xpayer")
    assert mp.validate_payload(p)["payload"]["type"] == mp.PAYLOAD_HSP_PAYMENT
    with pytest.raises(ValueError):
        mp.validate_payload({"payload": {"type": "cash"}})
    assert mp.read_payment_meta({mp.X402_META_PAYMENT: p}) == p
    assert mp.read_payment_meta({mp.META_PAYMENT: {"a": 1}, mp.X402_META_PAYMENT: p}) == {"a": 1}
    assert mp.b64decode_json(mp.b64encode_json(r)) == r


class FakeBackend:
    def __init__(self):
        self.calls = []

    def is_paid(self, tool):
        return tool == "paid_echo"

    async def call(self, c):
        self.calls.append(c)
        if c.payment is None:
            return PaidOutcome("payment_required", payment_required=required(call={"name": c.tool, "arguments": c.arguments}))
        return PaidOutcome("result", content=[mt.TextContent(type="text", text=f"echo {c.arguments['x']}")],
                           receipt={"txHash": "0xabc", "amountUsd": "0.0044"},
                           settlement={"success": True, "transaction": "0xabc"})


class FakePayer:
    def __init__(self, ok=True):
        self.ok = ok
        self.seen = []

    async def pay(self, req, *, call, emit):
        self.seen.append((req, call))
        if not self.ok:
            return PayResult(mp.Codes.POLICY_BLOCKED, decision={"result": "deny", "summary": "blocked",
                                                                "violations": [{"code": "PER_TX_LIMIT", "detail": "x"}]},
                             message="blocked")
        return PayResult("paid", payload=mp.hsp_payment_payload(req, payment_id="ap_1", flow_id="flow-1",
                                                                tx_hash="0xabc", payer="0xpayer"))


def make_server(backend):
    s = MCPServer("t", extensions=[MandatePayServer(backend)])

    @s.tool(meta={mp.META_PRICING: mp.pricing_info([{"label": "1 call", "total": "0.0044"}], merchant="t")},
            structured_output=False)
    def paid_echo(x: int) -> str:
        return f"never {x}"

    @s.tool()
    def free(x: int) -> str:
        return f"free {x}"

    return s


def test_native_mode_claim_is_resolved_by_client_extension():
    backend, payer = FakeBackend(), FakePayer()
    events = []

    async def run():
        async with Client(make_server(backend), extensions=[MandatePayClient(payer, on_event=events.append)]) as c:
            assert mp.IDENTIFIER in c.server_capabilities.extensions
            tool = next(t for t in (await c.list_tools()).tools if t.name == "paid_echo")
            assert tool.meta[mp.META_PRICING]["fromUsd"] == "0.0044"
            r = await c.call_tool("paid_echo", {"x": 7})
            assert not r.is_error and r.content[0].text == "echo 7"
            assert r.meta[mp.META_RECEIPT]["txHash"] == "0xabc" and r.meta[mp.X402_META_RESPONSE]["success"]
            free = await c.call_tool("free", {"x": 1})
            assert free.content[0].text == "free 1"

    asyncio.run(run())
    assert [c.mode for c in backend.calls] == [mp.MODE_NATIVE, mp.MODE_NATIVE]
    assert backend.calls[1].payment["payload"]["paymentId"] == "ap_1"          # retried with the credential
    assert payer.seen[0][1] == {"name": "paid_echo", "arguments": {"x": 7}}
    assert ("mandate", "done") in [(e["step"], e["status"]) for e in events]


def test_blocked_payer_returns_error_without_retry():
    backend = FakeBackend()

    async def run():
        async with Client(make_server(backend), extensions=[MandatePayClient(FakePayer(ok=False))]) as c:
            r = await c.call_tool("paid_echo", {"x": 1})
            assert r.is_error and r.structured_content["error"] == mp.Codes.POLICY_BLOCKED
            assert r.meta[mp.META_DECISION]["violations"][0]["code"] == "PER_TX_LIMIT"

    asyncio.run(run())
    assert len(backend.calls) == 1


def test_x402_mode_for_clients_without_the_extension():
    backend = FakeBackend()

    async def run():
        async with Client(make_server(backend)) as c:
            r = await c.call_tool("paid_echo", {"x": 3})
            assert r.is_error and r.structured_content["x402Version"] == 2
            assert json.loads(r.content[0].text) == r.structured_content
            payload = mp.hsp_payment_payload(r.structured_content, payment_id="ap_1", flow_id="flow-1", tx_hash="0x1",
                                             payer="0xp")
            ok = await c.call_tool("paid_echo", {"x": 3}, meta={mp.X402_META_PAYMENT: payload})
            assert not ok.is_error and ok.content[0].text == "echo 3"

    asyncio.run(run())
    assert {c.mode for c in backend.calls} == {mp.MODE_X402}


def test_openai_binding_objects_and_transport():
    st, body, headers = error(mp.Codes.PAYMENT_REQUIRED, "pay", ext={"paymentRequired": required()})
    assert st == 402 and body["error"]["code"] == "payment_required" and mp.HEADER_REQUIRED in headers
    assert completion("skill/x", "hi", ext={"totalUsd": "0.01"})["mandatepay"]["totalUsd"] == "0.01"
    assert chunk("c1", "m", delta={"content": "a"})["object"] == "chat.completion.chunk"
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(dict(request.headers))
        if mp.HEADER_SIGNATURE.lower() not in {k.lower() for k in request.headers}:
            st2, b2, h2 = error(mp.Codes.PAYMENT_REQUIRED, "pay", ext={"paymentRequired": required()})
            return httpx.Response(st2, json=b2, headers=h2)
        payload = json.loads(base64.b64decode(request.headers[mp.HEADER_SIGNATURE]))
        assert payload["payload"]["paymentId"] == "ap_1" and json.loads(request.content)["model"] == "skill/x"
        return httpx.Response(200, json=completion("skill/x", "done"))

    async def run():
        t = MandatePayTransport(FakePayer(), inner=httpx.MockTransport(handler))
        async with httpx.AsyncClient(transport=t) as http:
            return await http.post("http://api/v1/chat/completions", json={"model": "skill/x", "messages": []})

    r = asyncio.run(run())
    assert r.status_code == 200 and r.json()["choices"][0]["message"]["content"] == "done" and len(seen) == 2
