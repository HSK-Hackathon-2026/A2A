"""MandatePay (org.hsp2026/mandatepay) against a live market stack.

Protocol binding (MCP over Streamable HTTP /mcp): native (claimed payment-required → GuardPayer / LocalKeyPayer),
x402 v2 isError signalling + _meta["x402/payment"], delegated (Bearer) with approvals and payment_status resume.
API binding (OpenAI-compatible /v1): models with pricing, 402 + PAYMENT-REQUIRED, MandatePayTransport retry,
delegated skill calls, agent model streaming; plus the unredeemed-payment refund sweeper.
"""
import asyncio
import base64
import json
import time

import httpx
import httpx2
import pytest
from conftest import login
from hspkit.guard_client import GuardClient
from hspkit.mandatepay import spec as mp
from hspkit.mandatepay.client import GuardPayer, LocalKeyPayer, MandatePayClient
from hspkit.mandatepay.openai_binding import MandatePayTransport
from hspkit.policy import SpendPolicy
from mcp import Client
from mcp.client.streamable_http import streamable_http_client


def _guard(stack) -> GuardClient:
    """Guard-protocol client for the market's embedded Spend Guard (in-process transport, usable from this loop)."""
    return stack["app"].state.guard.client("agent-market")


def _demo(stack) -> dict:
    c = login(stack["market"].url)
    me = c.get("/api/v1/auth/me").json()["user"]
    return {"client": c, "user": me, "token": c.headers["Authorization"][7:]}


def _bearer_client(url: str, token: str) -> Client:
    http = httpx2.AsyncClient(headers={"Authorization": f"Bearer {token}"}, timeout=120)
    return Client(streamable_http_client(f"{url}/mcp", http_client=http))


@pytest.mark.skip(reason="C3: the MandatePay bindings (A2A / MCP / OpenAI) still pay the removed paywall wire format; they move to the HSP MCP rail in layer C3")
def test_native_mcp_payment_with_guard_payer(stack):
    demo = _demo(stack)
    events: list[dict] = []
    payer = GuardPayer(_guard(stack), demo["user"]["wallet_id"], agent="pytest-native", approval_wait_sec=0)

    async def run():
        async with Client(f"{stack['market'].url}/mcp", extensions=[MandatePayClient(payer, on_event=events.append)]) as c:
            assert mp.IDENTIFIER in (c.server_capabilities.extensions or {})
            tools = {t.name: t for t in (await c.list_tools()).tools}
            assert "skill_translator_lite" in tools and "skill_image_gen" in tools      # native sees the whole catalogue
            pricing = tools["skill_translator_lite"].meta[mp.META_PRICING]
            assert pricing["settlement"]["scheme"] == mp.SCHEME and pricing["priceList"]
            r = await c.call_tool("skill_translator_lite", {"text": "Hello", "target_lang": "ko"})
            assert not r.is_error, r
            rc = r.meta[mp.META_RECEIPT]
            assert rc["txHash"].startswith("0x") and rc["status"] in ("payment-included", "payment-safe", "payment-finalized")
            assert r.meta[mp.X402_META_RESPONSE]["success"] is True
            assert r.structured_content["result"]["translation"]
            steps = [(e["step"], e["status"]) for e in events]
            assert ("mandate", "done") in steps and ("sign", "done") in steps and ("hsp", "done") in steps, steps
            # spend-policy guard blocks at the signing stage: ultra image ($1.32) > per-tx $1.00
            blocked = await c.call_tool("skill_image_gen", {"prompt": "a poster", "quality": "ultra"})
            assert blocked.is_error
            codes = {v["code"] for v in blocked.meta[mp.META_DECISION]["violations"]}
            assert "PER_TX_LIMIT" in codes and blocked.meta[mp.META_DECISION]["signed"] is False

    asyncio.run(run())


@pytest.mark.skip(reason="C3: the signed-mandate relay went with the gateway sandbox; LocalKeyPayer is rebuilt on pay_order in layer C3")
def test_native_mcp_signed_mandate_relay(stack):
    """A local-key payer signs the AP2 Payment Mandate after a local policy check; the server relays it to HSP."""
    payer = LocalKeyPayer.generate(policy=SpendPolicy(max_per_tx_usd="0.05", daily_limit_usd="1.00",
                                                      allowed_merchants=["AgentPort"]))
    f = httpx.post(f"{stack['gw'].url}/sandbox/faucet", json={"address": payer.address, "amount": "5", "token": "USDC"})
    assert f.status_code == 200, f.text
    for _ in range(40):                                   # faucet tx is credited when its block is produced
        bal = httpx.get(f"{stack['gw'].url}/sandbox/balances/{payer.address}").json().get("balances") or []
        if any(b["coin"] == "USDC" and float(b["balance"]) > 0 for b in bal):
            break
        time.sleep(0.25)

    async def run():
        payer.trusted = await LocalKeyPayer.sandbox_directory(stack["gw"].url)
        async with Client(f"{stack['market'].url}/mcp", extensions=[MandatePayClient(payer)]) as c:
            await c.list_tools()
            r = await c.call_tool("skill_translator_lite", {"text": "Thank you", "target_lang": "ko"})
            assert not r.is_error, r.content
            assert r.meta[mp.META_RECEIPT]["payer"].lower() == payer.address.lower()
            over = await c.call_tool("skill_image_gen", {"prompt": "the moon"})          # $0.044 ok, hd $0.088 > local cap
            assert not over.is_error
            hd = await c.call_tool("skill_image_gen", {"prompt": "the moon", "quality": "hd"})
            assert hd.is_error and hd.structured_content["error"] == mp.Codes.POLICY_BLOCKED

    asyncio.run(run())


@pytest.mark.skip(reason="C3: the MandatePay bindings (A2A / MCP / OpenAI) still pay the removed paywall wire format; they move to the HSP MCP rail in layer C3")
def test_x402_compat_signalling_and_retry(stack):
    """A client without the extension gets the x402 v2 MCP-transport isError PaymentRequired and can retry with
    _meta["x402/payment"]."""
    demo = _demo(stack)
    guard = _guard(stack)

    async def run():
        async with Client(f"{stack['market'].url}/mcp") as c:
            names = {t.name for t in (await c.list_tools()).tools}
            assert "wallet_status" not in names                                    # anonymous: no delegated tools
            args = {"text": "Have a nice day", "target_lang": "ko"}
            r = await c.call_tool("skill_translator_lite", args)
            assert r.is_error
            required = r.structured_content
            assert required["x402Version"] == 2 and required["accepts"][0]["scheme"] == mp.SCHEME
            assert json.loads(r.content[0].text) == required                      # content[0].text mirrors it
            payer = GuardPayer(guard, demo["user"]["wallet_id"], agent="pytest-x402")
            paid = await payer.pay(required, call=None, emit=None)
            assert paid.status == "paid"
            ok = await c.call_tool("skill_translator_lite", args, meta={mp.X402_META_PAYMENT: paid.payload})
            assert not ok.is_error and ok.meta[mp.X402_META_RESPONSE]["transaction"].startswith("0x")
            # the same payment cannot buy a different input (Cart Mandate bound to the input hash)
            bad = await c.call_tool("skill_translator_lite", {"text": "A different sentence", "target_lang": "ko"},
                                    meta={mp.X402_META_PAYMENT: paid.payload})
            assert bad.is_error and bad.structured_content["error"] in (mp.Codes.INPUT_MISMATCH, mp.Codes.PAYMENT_INVALID)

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


@pytest.mark.skip(reason="C3: the MandatePay bindings (A2A / MCP / OpenAI) still pay the removed paywall wire format; they move to the HSP MCP rail in layer C3")
def test_openai_models_and_x402_payment(stack):
    demo = _demo(stack)
    base = stack["market"].url
    models = httpx.get(f"{base}/v1/models").json()
    ids = {m["id"] for m in models["data"]}
    assert "delego/auto" in ids and "skill/translator-lite" in ids
    agent = next(m for m in models["data"] if m["id"] == "delego/auto")
    assert "agent-market/auto" in agent["mandatepay"]["aliases"]                     # the old id keeps working
    assert httpx.get(f"{base}/v1/models/agent-market/auto").json()["id"] == "delego/auto"
    skill = next(m for m in models["data"] if m["id"] == "skill/translator-lite")
    assert skill["mandatepay"]["pricing"]["settlement"]["rail"] == "HSP"
    body = {"model": "skill/translator-lite", "messages": [{"role": "user", "content": json.dumps({"text": "Thanks", "target_lang": "ko"})}]}
    r = httpx.post(f"{base}/v1/chat/completions", json=body)
    assert r.status_code == 402 and r.json()["error"]["code"] == mp.Codes.PAYMENT_REQUIRED
    required = json.loads(base64.b64decode(r.headers[mp.HEADER_REQUIRED]))
    assert required["accepts"][0]["scheme"] == mp.SCHEME

    async def pay_with_transport():
        payer = GuardPayer(_guard(stack), demo["user"]["wallet_id"], agent="pytest-openai")
        transport = MandatePayTransport(payer)
        async with httpx.AsyncClient(transport=transport, timeout=120) as http:
            return await http.post(f"{base}/v1/chat/completions", json=body)

    ok = asyncio.run(pay_with_transport())
    assert ok.status_code == 200, ok.text
    j = ok.json()
    assert j["object"] == "chat.completion" and j["choices"][0]["message"]["content"]
    assert j["mandatepay"]["receipts"][0]["txHash"].startswith("0x")
    settle = json.loads(base64.b64decode(ok.headers[mp.HEADER_RESPONSE]))
    assert settle["success"] is True
    # delegated: Bearer token → paid from the caller's guard wallet
    d = httpx.post(f"{base}/v1/chat/completions", json={"model": "skill/translator-lite",
                                                        "messages": [{"role": "user", "content": "Good morning"}]},
                   headers={"Authorization": f"Bearer {demo['token']}"}, timeout=120)
    assert d.status_code == 200, d.text
    assert d.json()["mandatepay"]["mode"] == mp.MODE_DELEGATED
    # guard block surfaces as an OpenAI error with the decision
    b = httpx.post(f"{base}/v1/chat/completions", json={"model": "skill/image-gen", "mandatepay": {"input": {"prompt": "x", "quality": "ultra"}},
                                                        "messages": [{"role": "user", "content": "x"}]},
                   headers={"Authorization": f"Bearer {demo['token']}"}, timeout=120)
    assert b.status_code == 403 and b.json()["error"]["code"] == mp.Codes.POLICY_BLOCKED


@pytest.mark.skip(reason="C3/C4: the agent model delegates over A2A through MarketBackend, which still calls invoke without an account")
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
    assert next(e for e in events if e["type"] == "tool_result")["a2a"]["state"] == "completed"
    assert "Total paid" in content
    assert summary and summary["receipts"] and float(summary["totalUsd"]) > 0
    assert summary["budget"]["limit_usd"] == "0.30"
    # non-authenticated agent calls are rejected (the agent spends from the caller's wallet)
    assert httpx.post(f"{base}/v1/chat/completions", json={"model": "agent-market/auto",
                                                           "messages": [{"role": "user", "content": "hi"}]}).status_code == 401


@pytest.mark.skip(reason="C3: the MandatePay bindings (A2A / MCP / OpenAI) still pay the removed paywall wire format; they move to the HSP MCP rail in layer C3")
def test_unredeemed_payment_is_refunded(stack):
    demo = _demo(stack)
    market = stack["app"].state.market

    async def run():
        async with Client(f"{stack['market'].url}/mcp") as c:
            await c.list_tools()
            r = await c.call_tool("skill_unit_converter", {"value": 1, "from": "km", "to": "m"})
            required = r.structured_content
            paid = await GuardPayer(_guard(stack), demo["user"]["wallet_id"]).pay(required, call=None, emit=None)
            assert paid.status == "paid"
            return mp.hsp_ref(required)["paymentId"]

    payment_id = asyncio.run(run())
    time.sleep(0.5)
    done = httpx.post(f"{stack['market'].url}/api/v1/admin/sweep-unredeemed", params={"older_than_sec": 0},
                      timeout=60).json()["refunded"]
    mine = [d for d in done if d["refund"].get("reason") == "unredeemed"]
    assert mine and mine[-1]["refund"]["status"] == "executed", done
    inv = market.db.one("SELECT status FROM invocations WHERE payment_id = ?", (payment_id,))
    assert inv["status"] == "refunded"


@pytest.mark.parametrize("path", ["/mcp", "/mcp/"])
def test_mcp_endpoint_paths(stack, path):
    r = httpx.post(f"{stack['market'].url}{path}", json={"jsonrpc": "2.0", "id": 1, "method": "ping"},
                   headers={"Accept": "application/json, text/event-stream"})
    assert r.status_code != 404


@pytest.mark.skip(reason="C3: the MandatePay bindings (A2A / MCP / OpenAI) still pay the removed paywall wire format; they move to the HSP MCP rail in layer C3")
def test_official_openai_sdk_compat(stack):
    """The official OpenAI SDK works unchanged; MandatePayTransport answers 402 by paying and retrying."""
    openai = pytest.importorskip("openai")
    demo = _demo(stack)
    base = stack["market"].url
    payer = GuardPayer(_guard(stack), demo["user"]["wallet_id"], agent="pytest-openai-sdk")

    async def run():
        http = httpx.AsyncClient(transport=MandatePayTransport(payer), timeout=120)
        client = openai.AsyncOpenAI(base_url=f"{base}/v1", api_key="-", http_client=http)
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
    assert e.value.status_code == 402


@pytest.mark.skip(reason="C3: the MandatePay bindings (A2A / MCP / OpenAI) still pay the removed paywall wire format; they move to the HSP MCP rail in layer C3")
def test_approval_timeout_withdraws_the_request(stack):
    """An agent that stops waiting must withdraw its approval request — a late click can't pay for nothing."""
    demo = _demo(stack)
    guard = _guard(stack)
    events: list[dict] = []
    payer = GuardPayer(guard, demo["user"]["wallet_id"], agent="pytest-timeout", approval_wait_sec=2)

    async def run():
        async with Client(f"{stack['market'].url}/mcp", extensions=[MandatePayClient(payer, on_event=events.append)]) as c:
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


def test_spend_footer_is_not_copied():
    from agent_market.agent import sanitize_answer, strip_spend_footer

    copied = "Here is the translation.\n\n— No paid delegation in this answer"
    assert strip_spend_footer(copied) == "Here is the translation."
    out = sanitize_answer(copied + "\n— Delegated to: fake / Total paid $9.99\n— Total paid $8.88", [])
    assert out.count("No paid delegation in this answer") == 1 and "$9.99" not in out and "$8.88" not in out
    # footers of conversations recorded before the English-only release are stripped too
    legacy = "ok\n\n— \uc704\uc784\ud55c \uc5d0\uc774\uc804\ud2b8: x / \uacb0\uc81c \ud569\uacc4 $1.00"
    assert strip_spend_footer(legacy) == "ok"
