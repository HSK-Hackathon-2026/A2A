"""MandatePay unit tests on the HSP MCP rail: wire objects, MCP server/client extension negotiation (in-memory),
the OpenAI transport, and the payers (GuardPayer outcome mapping, LocalKeyPayer against the fake HSP MCP server and
the fake Sepolia node)."""
import asyncio
import base64
import json
from datetime import timedelta
from decimal import Decimal

import httpx
import mcp_types as mt
import pytest
from hspkit.auto_pay import AutoPolicy
from hspkit.chain_fake import FakeChainNode
from hspkit.guard_client import ApprovalPending, GuardError, PaymentBlocked
from hspkit.hsp_mcp import MCP_QA_URL, HspMcpClient
from hspkit.hsp_mcp_fake import USDC, FakeHspMcp
from hspkit.hsp_mcp_pay import cart_mandate
from hspkit.mandate import new_wallet
from hspkit.mandatepay import spec as mp
from hspkit.mandatepay.client import GuardPayer, LocalKeyPayer, MandatePayClient, PayResult
from hspkit.mandatepay.openai_binding import MandatePayTransport, chunk, completion, error
from hspkit.mandatepay.records import PaymentRecords, record_name
from hspkit.mandatepay.server import MandatePayServer, PaidOutcome, default_settings
from hspkit.networks import find_token
from hspkit.rail import RailConfig
from hspkit.util import iso, now
from mcp import Client
from mcp.server.mcpserver import MCPServer

TEAM = "Call of Agents"
PAY_TO = "0xa29FA9d1B2cAC0949BF42faC556f3539635A2949"
PAYER = "0x9d01C7C6C1bF27AA1dbC2E0E7DE3a9b70cB18A82"
SEPOLIA_USDC = find_token("sepolia", "USDC")


def order_body(**over):
    """The market's 402 answer for one call (mcp_rail.McpRail.create)."""
    body = {"error": "payment_required", "rail": "hsp-mcp", "invocation_id": "inv_1", "payment_id": "inv_1",
            "flow_id": "flow-1", "payment_url": "https://pay.hsp/flow-1", "merchant_name": TEAM, "pay_to": PAY_TO,
            "amount_usd": "0.0044", "payer": PAYER, "network": "sepolia", "coin": "USDC", "chain_id": 11155111,
            "token": SEPOLIA_USDC.contract, "expires_at": iso(now() + timedelta(minutes=30)),
            "confirmation": "payment-included", "agent": {"id": "x", "name": "X"}, "quote": {"total": "0.0044"}}
    return {**body, **over}


def required(call=None, **over):
    return mp.payment_required_from_order(order_body(**over), resource_url="mcp://t/tools/paid_echo", call=call)


def test_payment_required_is_the_x402_view_of_the_hsp_order():
    r = required(call={"name": "paid_echo", "arguments": {"x": 1}})
    a = r["accepts"][0]
    assert r["x402Version"] == 2 and a["scheme"] == mp.SCHEME and r["error"] == mp.Codes.PAYMENT_REQUIRED
    assert a["network"] == "eip155:11155111" and a["amount"] == "4400" and a["asset"] == SEPOLIA_USDC.contract
    assert a["payTo"] == PAY_TO and 1700 < a["maxTimeoutSeconds"] <= 1800
    assert a["extra"]["name"] == "USDC" and a["extra"]["version"] == "2" and a["extra"]["protocol"] == "eip3009"
    hsp = a["extra"]["hsp"]
    assert hsp == {"rail": "hsp-mcp", "merchant": TEAM, "paymentId": "inv_1", "flowId": "flow-1",
                   "paymentUrl": "https://pay.hsp/flow-1", "payer": PAYER, "expiresAt": order_body()["expires_at"],
                   "confirmation": "payment-included"}
    assert "gateway" not in json.dumps(r)
    ref = mp.hsp_ref(r)
    assert ref["flowId"] == "flow-1" and ref["paymentId"] == "inv_1" and ref["payTo"] == PAY_TO
    assert ref["chainId"] == 11155111 and ref["token"] == SEPOLIA_USDC.contract and ref["coin"] == "USDC"
    assert ref["network"] == "sepolia" and ref["amountUsd"] == "0.0044" and ref["payer"] == PAYER
    assert mp.expected_terms(r) == {"merchant_name": TEAM, "pay_to": PAY_TO, "amount_usd": "0.0044",
                                    "network": "sepolia", "coin": "USDC"}
    assert mp.requirement_amount_usd(r) == "0.0044"
    assert mp.call_of(r) == {"name": "paid_echo", "arguments": {"x": 1}}
    assert r["extensions"][mp.IDENTIFIER]["agent"] == {"id": "x", "name": "X"}
    p = mp.hsp_payment_payload(r, payment_id="inv_1", flow_id="flow-1", tx_hash="0xabc", payer=PAYER)
    assert mp.validate_payload(p)["payload"]["type"] == mp.PAYLOAD_HSP_PAYMENT and mp.payment_id_of(p) == "inv_1"
    assert mp.payment_id_of({"payload": {"type": "hsp-payment", "flowId": "flow-9"}}) == "hsp-mcp:flow-9"
    with pytest.raises(ValueError):
        mp.validate_payload({"payload": {"type": "cash"}})
    with pytest.raises(ValueError):  # the server relays no client-signed mandate any more
        mp.validate_payload({"payload": {"type": "signed-mandate", "flowId": "f", "paymentMandate": {}}})
    assert mp.read_payment_meta({mp.X402_META_PAYMENT: p}) == p
    assert mp.read_payment_meta({mp.META_PAYMENT: {"a": 1}, mp.X402_META_PAYMENT: p}) == {"a": 1}
    assert mp.b64decode_json(mp.b64encode_json(r)) == r


def test_pricing_receipt_and_decision_views():
    pi = mp.pricing_info([{"label": "1 call", "total": "0.0044"}], merchant=TEAM, network="sepolia", asset="USDC",
                         chain_id=11155111)
    assert pi["settlement"] == {"rail": "hsp-mcp", "scheme": mp.SCHEME, "asset": "USDC", "network": "sepolia",
                                "chainId": 11155111}
    receipt = {"rail": "hsp-mcp", "payment_id": "inv_1", "flow_id": "flow-1", "tx_hash": "0x" + "ab" * 32,
               "chain_id": 11155111, "network": "sepolia", "token": "USDC", "amount": "0.0044", "currency": "USD",
               "payer": PAYER, "pay_to": PAY_TO, "merchant": TEAM, "status": "payment-included", "paid_at": "t",
               "explorer_url": "https://sepolia.etherscan.io/tx/0x" + "ab" * 32}
    rv = mp.receipt_view(receipt)
    assert rv["verifyUrl"] == receipt["explorer_url"] and rv["txHash"] == receipt["tx_hash"] and rv["chainId"] == 11155111
    assert rv["paymentId"] == "inv_1" and rv["amountUsd"] == "0.0044" and rv["asset"] == "USDC"
    no_link = mp.receipt_view({**receipt, "explorer_url": None}, explorer="https://sepolia.etherscan.io/")
    assert no_link["verifyUrl"] == receipt["explorer_url"]
    settle = mp.settlement_response(receipt)
    assert settle == {"success": True, "transaction": receipt["tx_hash"], "network": "eip155:11155111", "payer": PAYER}
    dv = mp.decision_view({"decision_id": "d1", "result": "allow", "execution_status": "unconfirmed",
                           "pay_outcome": "pending", "mandate_hash": "0x1", "tx_hash": None, "violations": []})
    assert dv["signed"] is True and dv["payOutcome"] == "pending" and dv["executionStatus"] == "unconfirmed"
    st = default_settings(network="sepolia", asset="USDC", chain_id=11155111)
    assert st["settlement"] == {"rail": "hsp-mcp", "network": "sepolia", "asset": "USDC", "chainId": 11155111}
    assert st["payer"]["metaKey"] == mp.META_PAYER and st["payloads"] == [mp.PAYLOAD_HSP_PAYMENT]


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
    def __init__(self, status="paid", address=None):
        self.status = status
        self.seen = []
        if address:
            self.address = address

    async def pay(self, req, *, call, emit):
        self.seen.append((req, call))
        if self.status == mp.Codes.POLICY_BLOCKED:
            return PayResult(mp.Codes.POLICY_BLOCKED, decision={"result": "deny", "summary": "blocked",
                                                                "violations": [{"code": "PER_TX_LIMIT", "detail": "x"}]},
                             message="blocked")
        return PayResult(self.status, payload=mp.hsp_payment_payload(req, payment_id="inv_1", flow_id="flow-1",
                                                                     tx_hash="0xabc", payer=PAYER))


def make_server(backend, principal=None):
    s = MCPServer("t", extensions=[MandatePayServer(backend, principal=principal)])

    @s.tool(meta={mp.META_PRICING: mp.pricing_info([{"label": "1 call", "total": "0.0044"}], merchant="t",
                                                   network="sepolia", asset="USDC")},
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
    assert backend.calls[0].payer is None                                       # a GuardPayer names no wallet
    assert backend.calls[1].payment["payload"]["paymentId"] == "inv_1"          # retried with the credential
    assert payer.seen[0][1] == {"name": "paid_echo", "arguments": {"x": 7}}
    mandate = next(e for e in events if e["step"] == "mandate")
    assert mandate["title"] == "HSP order received" and mandate["flow_id"] == "flow-1" and mandate["payer"] == PAYER


def test_a_self_custody_client_advertises_its_wallet_and_unconfirmed_payments_are_redeemed():
    backend = FakeBackend()

    async def run():
        payer = FakePayer(status=mp.Codes.PAYMENT_UNCONFIRMED, address=PAYER)
        async with Client(make_server(backend), extensions=[MandatePayClient(payer)]) as c:
            r = await c.call_tool("paid_echo", {"x": 2})
            assert not r.is_error and r.content[0].text == "echo 2"

    asyncio.run(run())
    assert backend.calls[0].payer == PAYER          # the order is bound to the wallet named at initialize
    assert backend.calls[1].payment is not None     # not confirmed yet is not "failed": the merchant asks HSP


def test_blocked_payer_returns_error_without_retry():
    backend = FakeBackend()

    async def run():
        async with Client(make_server(backend), extensions=[MandatePayClient(FakePayer(mp.Codes.POLICY_BLOCKED))]) as c:
            r = await c.call_tool("paid_echo", {"x": 1})
            assert r.is_error and r.structured_content["error"] == mp.Codes.POLICY_BLOCKED
            assert r.meta[mp.META_DECISION]["violations"][0]["code"] == "PER_TX_LIMIT"

    asyncio.run(run())
    # no retry with a payment: one more call tells the merchant the order will not be paid, so it is closed
    assert len(backend.calls) == 2 and backend.calls[1].payment is None and backend.calls[1].rejected == "inv_1"
    assert backend.calls[0].rejected is None


def test_modes_for_clients_without_the_extension():
    """x402 signalling for a client that names its wallet (or pays); delegated for a principal that names none."""
    backend = FakeBackend()

    async def run():
        async with Client(make_server(backend)) as c:
            r = await c.call_tool("paid_echo", {"x": 3}, meta={mp.META_PAYER: PAYER})
            assert r.is_error and r.structured_content["x402Version"] == 2
            assert json.loads(r.content[0].text) == r.structured_content
            payload = mp.hsp_payment_payload(r.structured_content, payment_id="inv_1", flow_id="flow-1", tx_hash="0x1",
                                             payer=PAYER)
            ok = await c.call_tool("paid_echo", {"x": 3}, meta={mp.X402_META_PAYMENT: payload})
            assert not ok.is_error and ok.content[0].text == "echo 3"

    asyncio.run(run())
    assert [c.mode for c in backend.calls] == [mp.MODE_X402, mp.MODE_X402] and backend.calls[0].payer == PAYER

    delegated = FakeBackend()

    async def run_delegated():
        async with Client(make_server(delegated, principal=lambda ctx: {"id": "u1"})) as c:
            await c.call_tool("paid_echo", {"x": 4})
            await c.call_tool("paid_echo", {"x": 4}, meta={mp.META_PAYER: PAYER})

    asyncio.run(run_delegated())
    assert [c.mode for c in delegated.calls] == [mp.MODE_DELEGATED, mp.MODE_X402]


def test_openai_binding_objects_and_transport():
    st, body, headers = error(mp.Codes.PAYMENT_REQUIRED, "pay", ext={"paymentRequired": required()})
    assert st == 402 and body["error"]["code"] == "payment_required" and mp.HEADER_REQUIRED in headers
    assert error(mp.Codes.UNAUTHORIZED, "x")[0] == 401 and error(mp.Codes.TOO_MANY_OPEN_ORDERS, "x")[0] == 429
    assert completion("skill/x", "hi", ext={"totalUsd": "0.01"})["mandatepay"]["totalUsd"] == "0.01"
    assert chunk("c1", "m", delta={"content": "a"})["object"] == "chat.completion.chunk"
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(dict(request.headers))
        if mp.HEADER_SIGNATURE.lower() not in {k.lower() for k in request.headers}:
            st2, b2, h2 = error(mp.Codes.PAYMENT_REQUIRED, "pay", ext={"paymentRequired": required()})
            return httpx.Response(st2, json=b2, headers=h2)
        payload = json.loads(base64.b64decode(request.headers[mp.HEADER_SIGNATURE]))
        assert payload["payload"]["paymentId"] == "inv_1" and json.loads(request.content)["model"] == "skill/x"
        return httpx.Response(200, json=completion("skill/x", "done"))

    async def run(payer):
        t = MandatePayTransport(payer, inner=httpx.MockTransport(handler))
        async with httpx.AsyncClient(transport=t) as http:
            return await http.post("http://api/v1/chat/completions", json={"model": "skill/x", "messages": []})

    r = asyncio.run(run(FakePayer()))
    assert r.status_code == 200 and r.json()["choices"][0]["message"]["content"] == "done" and len(seen) == 2
    assert all(mp.HEADER_PAYER.lower() not in h for h in seen)      # custodial: no wallet named
    seen.clear()
    r = asyncio.run(run(FakePayer(address=PAYER)))
    assert r.status_code == 200 and all(h.get(mp.HEADER_PAYER.lower()) == PAYER for h in seen)


# ====================================================================== GuardPayer outcome mapping
class FakeGuard:
    def __init__(self, outcome):
        self.outcome = outcome
        self.asked = []

    async def authorize(self, wallet_id, flow_id, **kw):
        self.asked.append((wallet_id, flow_id, kw))
        if isinstance(self.outcome, Exception):
            raise self.outcome
        return self.outcome


def test_guard_payer_maps_the_guard_decision():
    events = []
    settled = {"decision_id": "d1", "result": "allow", "execution_status": "executed", "pay_outcome": "settled",
               "tx_hash": "0x" + "11" * 32, "mandate_hash": "0xmh", "signed_until": 123, "explorer_url": "https://x/tx",
               "payment": {"status": "payment-included", "tx_signature": "0x" + "11" * 32}}
    g = FakeGuard(settled)
    res = asyncio.run(GuardPayer(g, "w1", agent="a2a:demo", scope_id="s1").pay(required(), call=None, emit=events.append))
    assert res.status == "paid" and res.payload["payload"]["txHash"] == "0x" + "11" * 32
    assert res.payload["payload"]["payer"] == PAYER and res.payload["payload"]["paymentId"] == "inv_1"
    wallet, flow, kw = g.asked[0]
    assert (wallet, flow) == ("w1", "flow-1") and kw["expected"] == mp.expected_terms(required())
    assert kw["scope_id"] == "s1" and kw["agent"] == "a2a:demo"
    assert [(e["step"], e["status"]) for e in events] == [("guard", "running"), ("guard", "done"), ("sign", "done"),
                                                          ("hsp", "done")]
    assert events[2]["title"] == "Wallet signed the EIP-3009 authorization" and events[2]["valid_until"] == 123

    events.clear()
    res = asyncio.run(GuardPayer(FakeGuard({**settled, "execution_status": "unconfirmed", "pay_outcome": "pending",
                                            "tx_hash": None, "payment": {"status": "payment-submitted"}}), "w1")
                      .pay(required(), call=None, emit=events.append))
    assert res.status == mp.Codes.PAYMENT_UNCONFIRMED and res.submitted and res.payload["payload"]["status"] == "payment-submitted"
    assert events[-1]["step"] == "hsp" and events[-1]["status"] == "unconfirmed"

    blocked = PaymentBlocked("no", 403, {"decision_id": "d2", "result": "deny", "summary": "over limit",
                                         "violations": [{"code": "PER_TX_LIMIT", "detail": "x"}]})
    res = asyncio.run(GuardPayer(FakeGuard(blocked), "w1").pay(required(), call=None, emit=None))
    assert res.status == mp.Codes.POLICY_BLOCKED and not res.submitted
    pending = ApprovalPending("wait", 202, {"decision_id": "d3", "approval_id": "a3", "result": "approval_required"})
    res = asyncio.run(GuardPayer(FakeGuard(pending), "w1").pay(required(), call=None, emit=None))
    assert res.status == mp.Codes.APPROVAL_REQUIRED
    res = asyncio.run(GuardPayer(FakeGuard(settled), "w1", max_price_usd="0.001").pay(required(), call=None, emit=None))
    assert res.status == mp.Codes.PRICE_EXCEEDED


# ====================================================================== LocalKeyPayer on the fakes
def _world(tmp_path=None):
    fake = FakeHspMcp()
    node = FakeChainNode({"name": "USDC", "version": "2", "chainId": 11155111, "verifyingContract": USDC})
    submit = fake._submit_payment

    def submit_and_settle(payment_mandate_json):
        out = submit(payment_mandate_json)
        msg = fake.signatures[-1]["message"]
        node.spend(msg["from"], msg["nonce"])
        return out

    fake._submit_payment = submit_and_settle
    rail = RailConfig(mcp_url="https://fake.hsp/", merchant=TEAM, pay_to=PAY_TO, rpc_url="https://node.test",
                      chain_transport=node.transport,
                      client_factory=lambda: HspMcpClient("https://fake.hsp/", transport=fake.transport))
    return fake, node, rail


def _order(rail, payer, amount="0.0044", n=1):
    async def go():
        cart = cart_mandate(order_id=f"inv_{n}", payment_request_id=f"pr-{n}", label="X — 1 call", amount_usd=amount,
                            token=SEPOLIA_USDC, cart_expiry=now() + timedelta(minutes=30))
        async with rail.client() as c:
            return (await c.create_order(TEAM, PAY_TO, cart))["flow_id"]

    flow = asyncio.run(go())
    return required(flow_id=flow, invocation_id=f"inv_{n}", payment_id=f"inv_{n}", payer=payer, amount_usd=amount)


def _policy(address, **kw):
    base = {"max_usd": "0.50", "daily_usd": "1.00", "payees": frozenset({PAY_TO.lower()}), "merchants": frozenset({TEAM}),
            "payer": address.lower(), "servers": frozenset({"https://fake.hsp"})}
    base.update(kw)
    return AutoPolicy(**{**base, "max_usd": Decimal(base["max_usd"]), "daily_usd": Decimal(base["daily_usd"])})


def test_local_key_payer_pays_under_its_owners_policy(tmp_path):
    fake, node, rail = _world()
    key, address = new_wallet()
    records = tmp_path / "hsp-mcp-payments"
    payer = LocalKeyPayer(key, address, policy=_policy(address), rail=rail, records_dir=records, poll=0)
    events = []
    req = _order(rail, address)
    res = asyncio.run(payer.pay(req, call=None, emit=events.append))
    assert res.status == "paid", res.message
    p = res.payload["payload"]
    assert p["type"] == "hsp-payment" and p["payer"] == address and p["paymentId"] == "inv_1" and p["txHash"].startswith("0x")
    assert fake.submitted[-1]["from"].lower() == address.lower() and fake.submitted[-1]["to"].lower() == PAY_TO.lower()
    assert [(e["step"], e["status"]) for e in events][-3:] == [("guard", "done"), ("sign", "done"), ("hsp", "done")]
    # the record has the CLI's file name and fields (scripts/a2a-buy.py reads them)
    flow = mp.hsp_ref(req)["flowId"]
    rec = json.loads((records / f"{record_name(flow)}.json").read_text())
    assert rec["outcome"] == "settled" and rec["payer"] == address and rec["signed_until"] and rec["nonce"]
    assert rec["approved_by"] == "policy" and "signing_until" not in rec and rec["signatures"]
    # the chain shows that signature used, so the next order is paid at once (no hour-long wait)
    res2 = asyncio.run(payer.pay(_order(rail, address, n=2), call=None, emit=None))
    assert res2.status == "paid", res2.message
    assert PaymentRecords(records).spent_24h(address, 6) == 2 * Decimal("0.0044")


def test_local_key_payer_refuses_what_the_policy_does_not_allow(tmp_path):
    fake, node, rail = _world()
    key, address = new_wallet()
    payer = LocalKeyPayer(key, address, policy=_policy(address, max_usd="0.01", daily_usd="0.01"), rail=rail, poll=0)
    over = asyncio.run(payer.pay(_order(rail, address, amount="0.05"), call=None, emit=None))
    assert over.status == mp.Codes.POLICY_BLOCKED and "per-payment limit" in over.message and not fake.signatures
    other = asyncio.run(payer.pay(_order(rail, PAYER, n=2), call=None, emit=None))     # an order bound to another wallet
    assert other.status == mp.Codes.POLICY_BLOCKED and "another wallet" in other.message
    stranger = LocalKeyPayer(key, address, policy=_policy(address, payees=frozenset({"0x" + "12" * 20})), rail=rail)
    assert asyncio.run(stranger.pay(_order(rail, address, n=3), call=None, emit=None)).status == mp.Codes.POLICY_BLOCKED
    none = LocalKeyPayer(key, address, policy=None, rail=rail)
    assert asyncio.run(none.pay(_order(rail, address, n=4), call=None, emit=None)).status == mp.Codes.POLICY_BLOCKED
    # the chain says the wallet cannot pay: refused before signing
    node.set_balance(address.lower(), 0)
    poor = asyncio.run(payer.pay(_order(rail, address, n=5), call=None, emit=None))
    assert poor.status == mp.Codes.POLICY_BLOCKED and "balance" in poor.message and not fake.signatures


def test_local_key_payer_keeps_one_live_signature_and_reports_unconfirmed():
    fake, node, rail = _world()
    key, address = new_wallet()
    payer = LocalKeyPayer(key, address, policy=_policy(address), rail=rail, poll=0, timeout=0)
    fake._submit_payment = fake.__class__._submit_payment.__get__(fake)     # HSP takes it; the chain shows nothing yet
    first = asyncio.run(payer.pay(_order(rail, address), call=None, emit=None))
    assert first.status == mp.Codes.PAYMENT_UNCONFIRMED and first.submitted     # submitted, not confirmed yet
    second = asyncio.run(payer.pay(_order(rail, address, n=2), call=None, emit=None))
    assert second.status == mp.Codes.POLICY_BLOCKED and second.decision["violations"][0]["code"] == "SIGNATURE_OUTSTANDING"
    assert len(fake.signatures) == 1                                           # never a second signature


# ====================================================================== review round: challenges, refusals, lost answers
def test_only_a_payment_required_402_is_paid_and_refusals_close_the_order():
    """price_exceeded (and any 402 that is not payment_required) is never paid, carries no PAYMENT-REQUIRED header,
    and a payer's refusal is reported back with X-HSP-Payment-Rejected."""
    st, body, headers = error(mp.Codes.PRICE_EXCEEDED, "cap", ext={"paymentRequired": required()})
    assert st == 402 and mp.HEADER_REQUIRED not in headers                 # not announced as a challenge
    seen = []

    def capped(request: httpx.Request) -> httpx.Response:
        seen.append(dict(request.headers))
        st2, b2, h2 = error(mp.Codes.PRICE_EXCEEDED, "over the cap", ext={"paymentRequired": required()})
        h2[mp.HEADER_REQUIRED] = mp.b64encode_json(required())             # even a server that still sends it
        return httpx.Response(st2, json=b2, headers=h2)

    async def run(handler, payer):
        t = MandatePayTransport(payer, inner=httpx.MockTransport(handler))
        async with httpx.AsyncClient(transport=t) as http:
            return await http.post("http://api/v1/chat/completions", json={"model": "skill/x", "messages": []}), t

    payer = FakePayer()
    r, t = asyncio.run(run(capped, payer))
    assert r.status_code == 402 and r.json()["error"]["code"] == mp.Codes.PRICE_EXCEEDED
    assert payer.seen == [] and t.last_result is None and len(seen) == 1   # nothing paid, no retry

    seen.clear()

    def challenge(request: httpx.Request) -> httpx.Response:
        seen.append(dict(request.headers))
        if mp.HEADER_REJECTED.lower() in request.headers:
            return httpx.Response(409, json=error(mp.Codes.PAYMENT_REJECTED, "closed")[1])
        st2, b2, h2 = error(mp.Codes.PAYMENT_REQUIRED, "pay", ext={"paymentRequired": required()})
        return httpx.Response(st2, json=b2, headers=h2)

    r, t = asyncio.run(run(challenge, FakePayer(mp.Codes.POLICY_BLOCKED)))
    assert r.status_code == 402 and r.json()["error"]["code"] == mp.Codes.PAYMENT_REQUIRED   # the caller sees the 402
    assert t.last_result.status == mp.Codes.POLICY_BLOCKED and len(seen) == 2
    assert seen[1][mp.HEADER_REJECTED.lower()] == "inv_1" and mp.HEADER_SIGNATURE.lower() not in seen[1]


def test_a_lost_answer_after_paying_is_pending_never_an_error():
    """OpenAI transport: the paid retry raises → 402 payment_pending with the payment id (no second payment)."""
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        if mp.HEADER_SIGNATURE.lower() in request.headers:
            raise httpx.ReadTimeout("the agent run took too long", request=request)
        st2, b2, h2 = error(mp.Codes.PAYMENT_REQUIRED, "pay", ext={"paymentRequired": required()})
        return httpx.Response(st2, json=b2, headers=h2)

    async def run():
        t = MandatePayTransport(FakePayer(), inner=httpx.MockTransport(handler))
        async with httpx.AsyncClient(transport=t) as http:
            return await http.post("http://api/v1/chat/completions", json={"model": "skill/x", "messages": []})

    r = asyncio.run(run())
    j = r.json()
    assert r.status_code == 402 and j["error"]["code"] == mp.Codes.PAYMENT_PENDING and len(calls) == 2
    assert j["mandatepay"]["status"]["paymentId"] == "inv_1" and "do not pay again" in j["error"]["message"]

    class FlakyBackend(FakeBackend):
        async def call(self, c):
            if c.payment is not None:
                self.calls.append(c)
                raise RuntimeError("the connection dropped")
            return await super().call(c)

    backend = FlakyBackend()
    events = []

    async def run_mcp():
        async with Client(make_server(backend), extensions=[MandatePayClient(FakePayer(), on_event=events.append)]) as c:
            return await c.call_tool("paid_echo", {"x": 5})

    res = asyncio.run(run_mcp())
    assert res.is_error and res.structured_content["error"] == mp.Codes.PAYMENT_PENDING
    st = res.meta[mp.META_STATUS]
    assert st["paymentId"] == "inv_1" and st["resume"] == "payment_status" and "do not pay again" in res.content[0].text
    assert events[-1]["step"] == "result" and events[-1]["status"] == "unconfirmed"
    assert len([c for c in backend.calls if c.payment is not None]) == 1     # paid once, never again


class LostGuard(FakeGuard):
    def __init__(self, cause, decisions=()):
        super().__init__(None)
        self.cause, self.decisions = cause, list(decisions)

    async def authorize(self, wallet_id, flow_id, **kw):
        self.asked.append((wallet_id, flow_id, kw))
        raise GuardError(f"guard unreachable: {self.cause!r}") from self.cause

    async def list_decisions(self, **params):
        return self.decisions


def test_guard_payer_reports_a_lost_guard_answer_as_unconfirmed():
    req = httpx.Request("POST", "http://guard/v1/authorize")
    # the request reached the guard and the answer was lost: the guard may have paid → unconfirmed, with a payload
    res = asyncio.run(GuardPayer(LostGuard(httpx.ReadTimeout("slow", request=req)), "w1").pay(required(), call=None,
                                                                                                emit=None))
    assert res.status == mp.Codes.PAYMENT_UNCONFIRMED and res.submitted and not res.refused
    assert res.payload["payload"]["paymentId"] == "inv_1" and res.payload["payload"]["flowId"] == "flow-1"
    # … and when the guard's record of that order can be read, it decides
    done = {"id": "d9", "flow_id": "flow-1", "result": "allow", "execution_status": "executed",
            "tx_hash": "0x" + "22" * 32, "payment": {"status": "payment-included"}}
    res = asyncio.run(GuardPayer(LostGuard(httpx.ReadTimeout("slow", request=req), [done]), "w1")
                      .pay(required(), call=None, emit=None))
    assert res.status == "paid" and res.payload["payload"]["txHash"] == "0x" + "22" * 32
    # nothing reached the guard: failed (safe to say, nothing can have been signed)
    res = asyncio.run(GuardPayer(LostGuard(httpx.ConnectError("refused", request=req)), "w1").pay(required(), call=None,
                                                                                                    emit=None))
    assert res.status == "failed" and res.refused
    assert GuardPayer(FakeGuard(None), "w1").timeout_sec < 300           # the guard answers before its HTTP timeout


def test_local_key_payer_is_released_once_hsp_confirms_an_unconfirmed_payment(tmp_path):
    """One slow confirmation must not hold the self-custody wallet: the next payment asks HSP about it first."""
    fake, node, rail = _world()
    key, address = new_wallet()
    payer = LocalKeyPayer(key, address, policy=_policy(address), rail=rail, poll=0, timeout=0)
    fake._submit_payment = fake.__class__._submit_payment.__get__(fake)     # HSP takes it; the chain not yet
    first = asyncio.run(payer.pay(_order(rail, address), call=None, emit=None))
    assert first.status == mp.Codes.PAYMENT_UNCONFIRMED
    flow = first.payload["payload"]["flowId"]
    msg = fake.signatures[-1]["message"]
    node.spend(msg["from"], msg["nonce"])                                  # minutes later it lands on chain …
    for _ in range(2):                                                     # … and HSP moves on (time passes)
        fake._query_payment(TEAM, flow_id=flow)
    second = asyncio.run(payer.pay(_order(rail, address, n=2), call=None, emit=None))
    assert second.status in ("paid", mp.Codes.PAYMENT_UNCONFIRMED), second.message
    assert payer.records.read(flow)["outcome"] == "settled" and not payer.records.paid_but_open(address)
    # track(): the public way (a client calls it once the merchant delivered the result)
    msg = fake.signatures[-1]["message"]
    node.spend(msg["from"], msg["nonce"])
    flow2 = second.payload["payload"]["flowId"]
    for _ in range(4):
        out = asyncio.run(payer.track(flow2))
    assert out.outcome == "settled" and payer.records.read(flow2)["outcome"] == "settled"
    assert asyncio.run(payer.track("flow-unknown")) is None


def test_local_key_payer_applies_its_seller_rules_and_server_policy():
    fake, node, rail = _world()
    key, address = new_wallet()

    def order_with(credit, n):
        r = _order(rail, address, n=n)
        r["extensions"][mp.IDENTIFIER]["credit"] = credit
        return r

    payer = LocalKeyPayer(key, address, policy=_policy(address), rail=rail, poll=0)
    restricted = asyncio.run(payer.pay(order_with({"tier": "RESTRICTED", "exempt": False, "reviews": 9}, 1), call=None,
                                       emit=None))
    assert restricted.status == mp.Codes.POLICY_BLOCKED and "RESTRICTED" in restricted.message and not fake.signatures
    assert restricted.refused
    strict = LocalKeyPayer(key, address, policy=_policy(address, min_tier="SILVER"), rail=rail, poll=0)
    bronze = asyncio.run(strict.pay(order_with({"tier": "BRONZE", "exempt": False, "reviews": 4, "average": "4.5"}, 2),
                                    call=None, emit=None))
    assert bronze.status == mp.Codes.POLICY_BLOCKED and "BRONZE" in bronze.message
    missing = asyncio.run(strict.pay(_order(rail, address, n=3), call=None, emit=None))   # no credit block at all
    assert missing.status == mp.Codes.POLICY_BLOCKED and missing.decision["violations"][0]["code"] == "SELLER_CREDIT"
    capped = LocalKeyPayer(key, address, policy=_policy(address, new_seller_max_usd=Decimal("0.001")), rail=rail, poll=0)
    new = asyncio.run(capped.pay(order_with({"tier": "NEW", "exempt": False, "reviews": 0}, 4), call=None, emit=None))
    assert new.status == mp.Codes.POLICY_BLOCKED and "no reviews" in new.message
    assert not fake.signatures
    # an HSP server the policy does not list is refused before anything is signed
    off = LocalKeyPayer(key, address, policy=_policy(address, servers=frozenset()), rail=rail, poll=0)
    res = asyncio.run(off.pay(order_with({"tier": "PLATFORM", "exempt": True}, 5), call=None, emit=None))
    assert res.status == mp.Codes.POLICY_BLOCKED and res.decision["violations"][0]["code"] == "SERVER"
    # the pinned QA server is checked against its recorded tool definitions (the fake's differ)
    qa = rail.with_(mcp_url=MCP_QA_URL, client_factory=lambda: HspMcpClient(MCP_QA_URL, transport=fake.transport))
    pinned = LocalKeyPayer(key, address, policy=_policy(address, servers=frozenset()), rail=qa, poll=0)
    res = asyncio.run(pinned.pay(order_with({"tier": "PLATFORM", "exempt": True}, 6), call=None, emit=None))
    assert res.status == mp.Codes.POLICY_BLOCKED and res.decision["violations"][0]["code"] == "TOOLS_PINNED"
    assert not fake.signatures
    # a market-run seller (exempt) under the default policy is paid
    ok = asyncio.run(payer.pay(order_with({"tier": "PLATFORM", "exempt": True}, 7), call=None, emit=None))
    assert ok.status == "paid", ok.message
