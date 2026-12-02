"""MandatePay (org.hsp2026/mandatepay) against a live market stack on the HSP MCP rail (fake HSP + fake Sepolia node).

Protocol binding (MCP over Streamable HTTP /mcp; every paid call needs an account): native (claimed payment-required
→ GuardPayer for the account's custodial wallet, LocalKeyPayer for an own key), x402 v2 isError signalling for a
client that names its paying wallet in _meta, retry with _meta["x402/payment"], delegated (Bearer) with approvals
and payment_status resume. API binding (OpenAI-compatible /v1): models with pricing, 401 without an account,
402 + PAYMENT-REQUIRED for a client that names its wallet (X-Payer), MandatePayTransport retry, delegated skill
calls, agent model streaming; plus the unredeemed-payment refund sweeper.
"""
import asyncio
import base64
import json
import time
from decimal import Decimal

import httpx
import httpx2
import pytest
from conftest import TEAM, login
from hspkit.auto_pay import AutoPolicy
from hspkit.guard_client import GuardClient
from hspkit.mandate import new_wallet
from hspkit.mandatepay import spec as mp
from hspkit.mandatepay.client import GuardPayer, LocalKeyPayer, MandatePayClient
from hspkit.mandatepay.openai_binding import MandatePayTransport
from mcp import Client
from mcp.client.streamable_http import streamable_http_client

BUYER_KEY, BUYER_WALLET = new_wallet()   # the ``buyer`` account binds to one paying wallet: every test here uses it


def _guard(stack) -> GuardClient:
    """Guard-protocol client for the market's embedded Spend Guard (in-process transport, usable from this loop)."""
    return stack["app"].state.guard.client("agent-market")


def _demo(stack) -> dict:
    c = login(stack["market"].url)
    me = c.get("/api/v1/auth/me").json()["user"]
    return {"client": c, "user": me, "token": c.headers["Authorization"][7:]}


def _bearer_client(url: str, token: str, extensions: list | None = None) -> Client:
    http = httpx2.AsyncClient(headers={"Authorization": f"Bearer {token}"}, timeout=120)
    return Client(streamable_http_client(f"{url}/mcp", http_client=http), extensions=extensions or [])


def test_native_mcp_payment_with_guard_payer(stack):
    demo = _demo(stack)
    events: list[dict] = []
    payer = GuardPayer(_guard(stack), demo["user"]["wallet_id"], agent="mcp:demo", approval_wait_sec=0)

    async def run():
        async with _bearer_client(stack["market"].url, demo["token"], [MandatePayClient(payer, on_event=events.append)]) as c:
            assert mp.IDENTIFIER in (c.server_capabilities.extensions or {})
            settings = c.server_capabilities.extensions[mp.IDENTIFIER]
            assert settings["settlement"]["rail"] == "hsp-mcp" and settings["settlement"]["network"] == "sepolia"
            assert settings["settlement"]["payTo"] == stack["rail"].pay_to and "gateway" not in json.dumps(settings)
            tools = {t.name: t for t in (await c.list_tools()).tools}
            assert "skill_translator_lite" in tools and "skill_image_gen" in tools      # native sees the whole catalogue
            pricing = tools["skill_translator_lite"].meta[mp.META_PRICING]
            assert pricing["settlement"]["scheme"] == mp.SCHEME and pricing["priceList"]
            assert pricing["settlement"]["network"] == "sepolia" and pricing["settlement"]["asset"] == "USDC"
            assert tools["skill_translator_lite"].meta[mp.IDENTIFIER + "/credit"]["tier"]
            r = await c.call_tool("skill_translator_lite", {"text": "Hello", "target_lang": "ko"})
            assert not r.is_error, r
            rc = r.meta[mp.META_RECEIPT]
            assert rc["txHash"].startswith("0x") and rc["status"] in ("payment-included", "payment-safe", "payment-finalized")
            assert rc["verifyUrl"] == f"https://sepolia.etherscan.io/tx/{rc['txHash']}"
            assert rc["payer"].lower() == demo["user"]["wallet_address"].lower()
            assert r.meta[mp.X402_META_RESPONSE]["success"] is True
            assert r.structured_content["result"]["translation"]
            steps = [(e["step"], e["status"]) for e in events]
            assert ("mandate", "done") in steps and ("sign", "done") in steps and ("hsp", "done") in steps, steps
            # the Spend Guard blocks before signing: ultra image ($1.32) > per-tx $1.00
            blocked = await c.call_tool("skill_image_gen", {"prompt": "a poster", "quality": "ultra"})
            assert blocked.is_error
            codes = {v["code"] for v in blocked.meta[mp.META_DECISION]["violations"]}
            assert "PER_TX_LIMIT" in codes and blocked.meta[mp.META_DECISION]["signed"] is False

    asyncio.run(run())


def test_native_mcp_without_an_account_is_unauthorized(stack):
    demo = _demo(stack)
    payer = GuardPayer(_guard(stack), demo["user"]["wallet_id"], agent="mcp:anon")
    orders = len(stack["hsp"].orders)

    async def run():
        async with Client(f"{stack['market'].url}/mcp", extensions=[MandatePayClient(payer)]) as c:
            return await c.call_tool("skill_translator_lite", {"text": "Hello", "target_lang": "ko"})

    r = asyncio.run(run())
    assert r.is_error and r.structured_content["error"] == mp.Codes.UNAUTHORIZED
    assert "Bearer API token" in r.content[0].text and len(stack["hsp"].orders) == orders


def test_native_mcp_self_custody_payer(stack):
    """An external MCP client with its own key (account ``buyer``): it names its wallet at initialize, pays the HSP
    order itself under its owner's policy, and the market runs the tool once HSP reports the payment."""
    rail = stack["rail"]
    c = login(stack["market"].url, "buyer", "buyer1234")
    key, address = BUYER_KEY, BUYER_WALLET
    policy = AutoPolicy(max_usd=Decimal("0.05"), daily_usd=Decimal("1.00"), payees=frozenset({rail.pay_to.lower()}),
                        merchants=frozenset({TEAM}), payer=address.lower(),
                        servers=frozenset({rail.mcp_url.rstrip("/")}))
    payer = LocalKeyPayer(key, address, policy=policy, rail=rail, poll=0)

    async def run():
        async with _bearer_client(stack["market"].url, c.headers["Authorization"][7:], [MandatePayClient(payer)]) as m:
            await m.list_tools()
            r = await m.call_tool("skill_translator_lite", {"text": "Thank you", "target_lang": "ko"})
            assert not r.is_error, r.content
            assert r.meta[mp.META_RECEIPT]["payer"].lower() == address.lower()
            hd = await m.call_tool("skill_image_gen", {"prompt": "the moon", "quality": "hd"})     # $0.088 > local cap
            assert hd.is_error and hd.structured_content["error"] == mp.Codes.POLICY_BLOCKED

    asyncio.run(run())
    assert stack["app"].state.mcp_rail.bound_payer(c.get("/api/v1/auth/me").json()["user"]["id"]).lower() == address.lower()


def test_x402_compat_signalling_and_retry(stack):
    """A client without the extension that names its paying wallet gets the x402 v2 MCP-transport isError
    PaymentRequired (the HSP order) and can retry with _meta["x402/payment"]."""
    demo = _demo(stack)
    guard = _guard(stack)
    wallet = demo["user"]["wallet_address"]

    async def run():
        async with Client(f"{stack['market'].url}/mcp") as anon:
            names = {t.name for t in (await anon.list_tools()).tools}
            assert "wallet_status" not in names                                    # anonymous: no delegated tools
        async with _bearer_client(stack["market"].url, demo["token"]) as c:
            args = {"text": "Have a nice day", "target_lang": "ko"}
            r = await c.call_tool("skill_translator_lite", args, meta={mp.META_PAYER: wallet})
            assert r.is_error
            required = r.structured_content
            assert required["x402Version"] == 2 and required["accepts"][0]["scheme"] == mp.SCHEME
            assert json.loads(r.content[0].text) == required                      # content[0].text mirrors it
            assert mp.hsp_ref(required)["payer"].lower() == wallet.lower()
            payer = GuardPayer(guard, demo["user"]["wallet_id"], agent="mcp:demo")
            paid = await payer.pay(required, call=None, emit=None)
            assert paid.status == "paid"
            ok = await c.call_tool("skill_translator_lite", args, meta={mp.X402_META_PAYMENT: paid.payload})
            assert not ok.is_error and ok.meta[mp.X402_META_RESPONSE]["transaction"].startswith("0x")
            # the same payment cannot buy a different input (the order is bound to the input)
            bad = await c.call_tool("skill_translator_lite", {"text": "A different sentence", "target_lang": "ko"},
                                    meta={mp.X402_META_PAYMENT: paid.payload})
            assert bad.is_error and bad.structured_content["error"] == mp.Codes.INPUT_MISMATCH
            # a payment of nothing this account ordered is not taken
            forged = {**paid.payload, "payload": {**paid.payload["payload"], "paymentId": "inv_forged"}}
            nope = await c.call_tool("skill_translator_lite", args, meta={mp.X402_META_PAYMENT: forged})
            assert nope.is_error and nope.structured_content["error"] == mp.Codes.PAYMENT_INVALID

    asyncio.run(run())


def test_delegated_mode_install_approval_and_resume(stack):
    demo = _demo(stack)
    c = demo["client"]

    async def run():
        async with _bearer_client(stack["market"].url, demo["token"]) as mcp:
            names = {t.name for t in (await mcp.list_tools()).tools}
            assert {"wallet_status", "market_install", "payment_status", "market_call"} <= names
            assert "skill_summarizer" not in names                                  # delegated hosts see installed skills
            inst = await mcp.call_tool("market_install", {"agent_id": "summarizer", "max_price_usd": "0.10"})
            assert "skill_summarizer" in inst.content[0].text
            assert "skill_summarizer" in {t.name for t in (await mcp.list_tools()).tools}
            tr = await mcp.call_tool("market_call", {"agent_id": "translator", "input": {"text": "Nice to meet you", "target_lang": "ko"}})
            assert not tr.is_error and tr.meta[mp.META_RECEIPT]["txHash"].startswith("0x")
            assert tr.meta[mp.META_STATUS]["mode"] == mp.MODE_DELEGATED
            # HD image $0.088 > approval threshold $0.08 → approval_required with a resumable call id
            hd = await mcp.call_tool("market_call", {"agent_id": "image-gen", "input": {"prompt": "a cat", "quality": "hd"}})
            assert hd.is_error and hd.structured_content["error"] == mp.Codes.APPROVAL_REQUIRED
            st = hd.meta[mp.META_STATUS]
            assert st["approvalUrl"].endswith(st["approvalId"])
            r = c.post(f"/api/v1/me/approvals/{st['approvalId']}/approve", json={"note": "pytest"})
            assert r.status_code == 200, r.text
            res = None
            for _ in range(60):
                res = await mcp.call_tool("payment_status", {"call_id": st["callId"]})
                if not res.is_error or res.structured_content.get("error") not in (mp.Codes.APPROVAL_REQUIRED, mp.Codes.PAYMENT_PENDING):
                    break
                await asyncio.sleep(0.5)
            assert res is not None and not res.is_error, res.content
            assert res.meta[mp.META_RECEIPT]["amountUsd"] == "0.088"
            types = {type(x).__name__ for x in res.content}
            assert "ImageContent" in types                                          # hosts get the PNG inline

    asyncio.run(run())


def test_openai_models_and_x402_payment(stack):
    demo = _demo(stack)
    base = stack["market"].url
    bearer = {"Authorization": f"Bearer {demo['token']}"}
    models = httpx.get(f"{base}/v1/models").json()
    ids = {m["id"] for m in models["data"]}
    assert "delego/auto" in ids and "skill/translator-lite" in ids
    agent = next(m for m in models["data"] if m["id"] == "delego/auto")
    assert "agent-market/auto" in agent["mandatepay"]["aliases"]                     # the old id keeps working
    assert httpx.get(f"{base}/v1/models/agent-market/auto").json()["id"] == "delego/auto"
    skill = next(m for m in models["data"] if m["id"] == "skill/translator-lite")
    assert skill["mandatepay"]["pricing"]["settlement"]["rail"] == "hsp-mcp"
    assert skill["mandatepay"]["pricing"]["settlement"]["network"] == "sepolia"
    body = {"model": "skill/translator-lite", "messages": [{"role": "user", "content": json.dumps({"text": "Thanks", "target_lang": "ko"})}]}
    anon = httpx.post(f"{base}/v1/chat/completions", json=body)
    assert anon.status_code == 401 and anon.json()["error"]["code"] == mp.Codes.UNAUTHORIZED
    named = {**bearer, mp.HEADER_PAYER: demo["user"]["wallet_address"]}
    r = httpx.post(f"{base}/v1/chat/completions", json=body, headers=named, timeout=60)
    assert r.status_code == 402 and r.json()["error"]["code"] == mp.Codes.PAYMENT_REQUIRED
    required = json.loads(base64.b64decode(r.headers[mp.HEADER_REQUIRED]))
    assert required["accepts"][0]["scheme"] == mp.SCHEME and mp.hsp_ref(required)["flowId"]

    async def pay_with_transport():
        payer = GuardPayer(_guard(stack), demo["user"]["wallet_id"], agent="openai:demo")
        transport = MandatePayTransport(payer, payer_address=demo["user"]["wallet_address"])
        async with httpx.AsyncClient(transport=transport, timeout=120, headers=bearer) as http:
            return await http.post(f"{base}/v1/chat/completions", json=body)

    ok = asyncio.run(pay_with_transport())
    assert ok.status_code == 200, ok.text
    j = ok.json()
    assert j["object"] == "chat.completion" and j["choices"][0]["message"]["content"]
    assert j["mandatepay"]["receipts"][0]["txHash"].startswith("0x") and j["mandatepay"]["mode"] == mp.MODE_X402
    settle = json.loads(base64.b64decode(ok.headers[mp.HEADER_RESPONSE]))
    assert settle["success"] is True and settle["network"] == "eip155:11155111"
    # X-HSP-Payment with someone else's credentials collects nothing
    inv = j["mandatepay"]["receipts"][0]["paymentId"]
    other = login(base, "provider", "provider1234")
    stolen = httpx.post(f"{base}/v1/chat/completions", json=body, timeout=60,
                        headers={"Authorization": other.headers["Authorization"], mp.HEADER_HSP_PAYMENT: inv})
    assert stolen.status_code == 402 and stolen.json()["error"]["code"] == mp.Codes.PAYMENT_INVALID
    # delegated: Bearer token, no wallet named → paid from the caller's custodial wallet through the guard
    d = httpx.post(f"{base}/v1/chat/completions", json={"model": "skill/translator-lite",
                                                        "messages": [{"role": "user", "content": "Good morning"}]},
                   headers=bearer, timeout=120)
    assert d.status_code == 200, d.text
    assert d.json()["mandatepay"]["mode"] == mp.MODE_DELEGATED
    # guard block surfaces as an OpenAI error with the decision
    b = httpx.post(f"{base}/v1/chat/completions", json={"model": "skill/image-gen", "mandatepay": {"input": {"prompt": "x", "quality": "ultra"}},
                                                        "messages": [{"role": "user", "content": "x"}]},
                   headers=bearer, timeout=120)
    assert b.status_code == 403 and b.json()["error"]["code"] == mp.Codes.POLICY_BLOCKED


def test_openai_agent_model_stream_fallback(stack):
    """delego/auto (old id agent-market/auto) streams agent + A2A/payment events (LLM disabled → deterministic router)."""
    demo = _demo(stack)
    base = stack["market"].url
    events, content, summary = [], "", None
    with httpx.stream("POST", f"{base}/v1/chat/completions", timeout=180,
                      headers={"Authorization": f"Bearer {demo['token']}"},
                      json={"model": "agent-market/auto", "stream": True, "mandatepay": {"budget_usd": "0.30"},
                            "messages": [{"role": "user", "content": "Translate 'agent payments' into Korean"}]}) as r:
        assert r.status_code == 200
        for line in r.iter_lines():
            if not line.startswith("data: ") or line == "data: [DONE]":
                continue
            ch = json.loads(line[6:])
            delta = ch["choices"][0]["delta"]
            content += delta.get("content") or ""
            ext = ch.get("mandatepay") or {}
            if ext.get("event"):
                events.append(ext["event"])
            if ext.get("summary"):
                summary = ext["summary"]
    types = [e["type"] for e in events]
    assert "tool_call" in types and "tool_result" in types and "payment" in types, types
    assert any(e["type"] == "a2a" and e.get("method") == "agent-cards" for e in events)       # Delego discovers over A2A
    assert any(e["type"] == "a2a" and e.get("method") == "message/send" for e in events)
    # the free seller_info look comes first; the purchase's result is the one that is not free
    assert next(e for e in events if e["type"] == "tool_result" and not e.get("free"))["a2a"]["state"] == "completed"
    assert "Total paid" in content
    assert summary and summary["receipts"] and float(summary["totalUsd"]) > 0
    assert summary["budget"]["limit_usd"] == "0.30"
    # non-authenticated agent calls are rejected (the agent spends from the caller's wallet)
    assert httpx.post(f"{base}/v1/chat/completions", json={"model": "agent-market/auto",
                                                           "messages": [{"role": "user", "content": "hi"}]}).status_code == 401


def test_unredeemed_payment_is_refunded(stack):
    demo = _demo(stack)
    market = stack["app"].state.market

    async def run():
        async with _bearer_client(stack["market"].url, demo["token"]) as c:
            await c.list_tools()
            r = await c.call_tool("skill_unit_converter", {"value": 1, "from": "km", "to": "m"},
                                  meta={mp.META_PAYER: demo["user"]["wallet_address"]})
            required = r.structured_content
            paid = await GuardPayer(_guard(stack), demo["user"]["wallet_id"]).pay(required, call=None, emit=None)
            assert paid.status == "paid"
            return mp.hsp_ref(required)["paymentId"]

    payment_id = asyncio.run(run())
    time.sleep(0.5)
    done = httpx.post(f"{stack['market'].url}/api/v1/admin/sweep-unredeemed", params={"older_than_sec": 0},
                      timeout=60).json()["refunded"]
    mine = [d for d in done if d["invocation_id"] == payment_id]
    assert mine and mine[-1]["refund"]["status"] == "executed", done
    inv = market.db.one("SELECT status FROM invocations WHERE id = ?", (payment_id,))
    assert inv["status"] == "refunded"


@pytest.mark.parametrize("path", ["/mcp", "/mcp/"])
def test_mcp_endpoint_paths(stack, path):
    r = httpx.post(f"{stack['market'].url}{path}", json={"jsonrpc": "2.0", "id": 1, "method": "ping"},
                   headers={"Accept": "application/json, text/event-stream"})
    assert r.status_code != 404


def test_official_openai_sdk_compat(stack):
    """The official OpenAI SDK works unchanged; MandatePayTransport answers 402 by paying the order and retrying."""
    openai = pytest.importorskip("openai")
    demo = _demo(stack)
    base = stack["market"].url
    payer = GuardPayer(_guard(stack), demo["user"]["wallet_id"], agent="openai:demo")

    async def run():
        http = httpx.AsyncClient(transport=MandatePayTransport(payer, payer_address=demo["user"]["wallet_address"]),
                                 timeout=120)
        client = openai.AsyncOpenAI(base_url=f"{base}/v1", api_key=demo["token"], http_client=http)
        models = await client.models.list()
        r = await client.chat.completions.create(
            model="skill/translator-lite",
            messages=[{"role": "user", "content": json.dumps({"text": "Standard SDK", "target_lang": "ko"}, ensure_ascii=False)}])
        await http.aclose()
        return models, r

    models, r = asyncio.run(run())
    assert any(m.id == "delego/auto" for m in models.data)
    assert r.choices[0].message.content
    assert r.model_extra["mandatepay"]["receipts"][0]["txHash"].startswith("0x")
    anon = openai.OpenAI(base_url=f"{base}/v1", api_key="-")
    with pytest.raises(openai.APIStatusError) as e:
        anon.chat.completions.create(model="skill/translator-lite", messages=[{"role": "user", "content": "hi"}])
    assert e.value.status_code == 401


def test_approval_timeout_withdraws_the_request(stack):
    """An agent that stops waiting must withdraw its approval request — a late click can't pay for nothing."""
    demo = _demo(stack)
    guard = _guard(stack)
    events: list[dict] = []
    payer = GuardPayer(guard, demo["user"]["wallet_id"], agent="mcp:demo", approval_wait_sec=2)

    async def run():
        async with _bearer_client(stack["market"].url, demo["token"], [MandatePayClient(payer, on_event=events.append)]) as c:
            await c.list_tools()
            return await c.call_tool("skill_image_gen", {"prompt": "a cat that times out", "quality": "hd"})

    r = asyncio.run(run())
    assert r.is_error and r.structured_content["error"] == mp.Codes.APPROVAL_TIMEOUT
    approval_id = r.meta[mp.META_STATUS]["approvalId"]
    assert approval_id
    pending = demo["client"].get("/api/v1/me/approvals").json()
    assert approval_id not in {a["id"] for a in pending}                        # withdrawn, not left pending
    late = demo["client"].post(f"/api/v1/me/approvals/{approval_id}/approve", json={"note": "late approval"})
    assert late.status_code == 409 and "already handled" in late.json()["detail"]    # withdrawn: nothing left to approve
    assert any(e["status"] == "blocked" and "timed out" in e["title"] for e in events)


def test_payment_pending_answer_and_payment_status_resume(stack):
    """HSP has the payment but not under the team name yet: the paid retry ends as payment_pending (never
    "failed"), and payment_status collects the result once HSP confirms it, without paying again."""
    demo = _demo(stack)
    backend = stack["app"].state.backend
    wallet = demo["user"]["wallet_address"]

    async def run():
        async with _bearer_client(stack["market"].url, demo["token"]) as c:
            args = {"text": "Pending first", "target_lang": "ko"}
            r = await c.call_tool("skill_translator_lite", args, meta={mp.META_PAYER: wallet})
            paid = await GuardPayer(_guard(stack), demo["user"]["wallet_id"]).pay(r.structured_content, call=None, emit=None)
            assert paid.status == "paid"
            signatures = len(stack["hsp"].signatures)
            stack["hsp"].tamper["attribution"] = False
            wait, poll = backend.redeem_wait, backend.redeem_poll
            backend.redeem_wait, backend.redeem_poll = 0.5, 0.1
            try:
                pending = await c.call_tool("skill_translator_lite", args, meta={mp.X402_META_PAYMENT: paid.payload})
            finally:
                stack["hsp"].tamper.pop("attribution", None)
                backend.redeem_wait, backend.redeem_poll = wait, poll
            assert pending.is_error and pending.structured_content["error"] == mp.Codes.PAYMENT_PENDING
            st = pending.meta[mp.META_STATUS]
            assert st["resume"] == "payment_status" and "do not pay again" in pending.content[0].text
            done = await c.call_tool("payment_status", {"payment_id": st["paymentId"]})
            assert not done.is_error, done.content
            assert done.meta[mp.META_RECEIPT]["txHash"].startswith("0x")
            assert len(stack["hsp"].signatures) == signatures                      # nothing was paid twice

    asyncio.run(run())


def test_spend_footer_is_not_copied():
    from agent_market.agent import sanitize_answer, strip_spend_footer

    copied = "Here is the translation.\n\n— No paid delegation in this answer"
    assert strip_spend_footer(copied) == "Here is the translation."
    out = sanitize_answer(copied + "\n— Delegated to: fake / Total paid $9.99\n— Total paid $8.88", [])
    assert out.count("No paid delegation in this answer") == 1 and "$9.99" not in out and "$8.88" not in out
    # footers of conversations recorded before the English-only release are stripped too
    legacy = "ok\n\n— \uc704\uc784\ud55c \uc5d0\uc774\uc804\ud2b8: x / \uacb0\uc81c \ud569\uacc4 $1.00"
    assert strip_spend_footer(legacy) == "ok"


# ====================================================================== review round
def _open_orders(stack, user_id: str) -> int:
    return stack["app"].state.mcp_rail.open_orders(user_id)


def _held_hsp(stack):
    """HSP keeps saying "payment-submitted" while ``held["on"]``: no confirmation within any wait."""
    from hspkit import hsp_mcp_fake

    fake = stack["hsp"]
    held = {"on": True}
    orig = fake._query_payment

    def query(expected_merchant_name, flow_id=None, payment_request_id=None):
        if held["on"]:
            for o in fake.orders.values():
                if o["status"] in hsp_mcp_fake._STATUSES:
                    o["queries"] = 0
        return orig(expected_merchant_name, flow_id=flow_id, payment_request_id=payment_request_id)

    fake._query_payment = query
    return held, lambda: setattr(fake, "_query_payment", orig)


def test_client_price_cap_closes_the_order_and_is_never_paid(stack):
    """A cap below the price: price_exceeded, no PaymentRequired (no PAYMENT-REQUIRED header), the order closed (the
    open-order count does not move), and MandatePayTransport does not pay it."""
    demo = _demo(stack)
    base, me = stack["market"].url, demo["user"]
    bearer = {"Authorization": f"Bearer {demo['token']}"}
    guard = _guard(stack)
    before, signatures = _open_orders(stack, me["id"]), len(stack["hsp"].signatures)

    async def mcp():
        async with _bearer_client(base, demo["token"]) as c:
            return await c.call_tool("skill_translator_lite", {"text": "Capped", "target_lang": "ko"},
                                     meta={mp.META_PAYER: me["wallet_address"], mp.META_MAX_PRICE: "0.0001"})

    r = asyncio.run(mcp())
    assert r.is_error and r.structured_content["error"] == mp.Codes.PRICE_EXCEEDED
    assert "paymentRequired" not in r.structured_content and "x402Version" not in r.structured_content
    inv = r.structured_content["status"]["invocationId"]
    assert stack["app"].state.market.invocation(inv)["status"] == "expired"
    body = {"model": "skill/translator-lite", "mandatepay": {"max_price_usd": "0.0001"},
            "messages": [{"role": "user", "content": json.dumps({"text": "Thanks", "target_lang": "ko"})}]}
    plain = httpx.post(f"{base}/v1/chat/completions", json=body, headers={**bearer, mp.HEADER_PAYER: me["wallet_address"]},
                       timeout=60)
    assert plain.status_code == 402 and plain.json()["error"]["code"] == mp.Codes.PRICE_EXCEEDED
    assert mp.HEADER_REQUIRED.lower() not in {k.lower() for k in plain.headers}
    assert "paymentRequired" not in plain.json()["mandatepay"]

    async def transport():
        payer = GuardPayer(guard, me["wallet_id"], agent="openai:demo")
        t = MandatePayTransport(payer, payer_address=me["wallet_address"])
        async with httpx.AsyncClient(transport=t, timeout=120, headers=bearer) as http:
            return await http.post(f"{base}/v1/chat/completions", json=body), t

    out, t = asyncio.run(transport())
    assert out.status_code == 402 and out.json()["error"]["code"] == mp.Codes.PRICE_EXCEEDED and t.last_result is None
    assert len(stack["hsp"].signatures) == signatures                  # nothing was signed or paid
    assert _open_orders(stack, me["id"]) == before                     # nor left open


def test_self_custody_refusals_close_their_orders(stack):
    """A self-custody payer refuses (its own policy): the client tells the market, which closes the order, so the
    account never runs into too_many_open_orders (MCP native and OpenAI transport)."""
    rail, base = stack["rail"], stack["market"].url
    c = login(base, "buyer", "buyer1234")
    me = c.get("/api/v1/auth/me").json()["user"]
    policy = AutoPolicy(max_usd=Decimal("0.0001"), daily_usd=Decimal("1.00"), payees=frozenset({rail.pay_to.lower()}),
                        merchants=frozenset({TEAM}), payer=BUYER_WALLET.lower(), servers=frozenset({rail.mcp_url.rstrip("/")}))
    payer = LocalKeyPayer(BUYER_KEY, BUYER_WALLET, policy=policy, rail=rail, poll=0)
    before = _open_orders(stack, me["id"])

    async def run():
        codes = []
        async with _bearer_client(base, c.headers["Authorization"][7:], [MandatePayClient(payer)]) as m:
            for i in range(7):                                         # more than the five open orders allowed
                r = await m.call_tool("skill_translator_lite", {"text": f"hi {i}", "target_lang": "ko"})
                codes.append(r.structured_content["error"])
        t = MandatePayTransport(payer)
        async with httpx.AsyncClient(transport=t, timeout=120, headers={"Authorization": c.headers["Authorization"]}) as h:
            r = await h.post(f"{base}/v1/chat/completions", json={"model": "skill/translator-lite", "messages": [
                {"role": "user", "content": json.dumps({"text": "x", "target_lang": "ko"})}]})
            assert r.status_code == 402 and r.json()["error"]["code"] == mp.Codes.PAYMENT_REQUIRED   # the challenge…
            codes.append(t.last_result.status)                                                    # …refused
        return codes

    assert asyncio.run(run()) == [mp.Codes.POLICY_BLOCKED] * 8
    assert _open_orders(stack, me["id"]) == before
    # only the account that ordered can close an order
    demo = _demo(stack)
    inv = stack["app"].state.backend.db.one("SELECT id FROM invocations WHERE user_id = ? AND status = 'expired' "
                                            "ORDER BY created_at DESC LIMIT 1", (me["id"],))["id"]
    other = httpx.post(f"{base}/v1/chat/completions", headers={"Authorization": f"Bearer {demo['token']}",
                                                               mp.HEADER_REJECTED: inv},
                       json={"model": "skill/translator-lite", "messages": [{"role": "user", "content": "x"}]})
    assert other.status_code == 402 and other.json()["error"]["code"] == mp.Codes.PAYMENT_INVALID


def test_delegated_job_left_unconfirmed_is_collected_with_payment_status(stack):
    """A delegated call whose payment HSP has not confirmed ends payment_pending with its call id; payment_status
    collects it once HSP confirms, without paying again."""
    demo = _demo(stack)
    app = stack["app"]
    calls, backend = app.state.calls, app.state.backend
    held, restore = _held_hsp(stack)
    old = calls.payment_timeout, calls.redeem_wait
    calls.payment_timeout, calls.redeem_wait = 2.0, 1.0
    submitted = len(stack["hsp"].submitted)

    async def run():
        async with _bearer_client(stack["market"].url, demo["token"]) as mcp:
            r = await mcp.call_tool("market_call", {"agent_id": "translator-lite",
                                                    "input": {"text": "Slow chain", "target_lang": "ko"}})
            assert r.is_error and r.structured_content["error"] == mp.Codes.PAYMENT_PENDING, r.content
            st = r.meta[mp.META_STATUS]
            assert st["resume"] == "payment_status" and st["callId"] and st["invocationId"]
            assert calls.jobs[st["callId"]]["status"] == "payment_unconfirmed"
            still = await mcp.call_tool("payment_status", {"call_id": st["callId"]})
            assert still.is_error and still.structured_content["error"] == mp.Codes.PAYMENT_PENDING
            held["on"] = False
            done = None
            for _ in range(40):
                done = await mcp.call_tool("payment_status", {"call_id": st["callId"]})
                if not done.is_error:
                    break
                await asyncio.sleep(0.25)
            assert done is not None and not done.is_error, done.content
            assert done.meta[mp.META_RECEIPT]["txHash"].startswith("0x")

    try:
        asyncio.run(run())
    finally:
        restore()
        calls.payment_timeout, calls.redeem_wait = old
    assert len(stack["hsp"].submitted) == submitted + 1                 # paid once
    assert backend.delegated_wait >= 120
