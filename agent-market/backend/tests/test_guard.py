"""Spend Guard built into the conversational agent.

1. Engine end-to-end (ported from the former stand-alone service): provider paywall (402) → PayingClient →
   embedded guard (policy + signing, in-process transport) → HSP gateway sandbox; blocks, approvals, refunds.
2. HspRuntime on top of the embedded guard (treasury, paywall, refund).
3. The user-facing guard (Delego): overview, decision log, policy / freeze / reset, approvals,
   per-session decisions and the agent's read-only guard answer.
"""
import asyncio
import time
from contextlib import asynccontextmanager
from pathlib import Path

import pytest
from agent_market.guard import EmbeddedGuard
from conftest import login
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from hsp_gateway.app import create_app as gateway_app
from hspkit.bootstrap import ensure_merchant
from hspkit.db import Database
from hspkit.guard_client import ApprovalPending, PaymentBlocked
from hspkit.merchant import HspMerchantClient
from hspkit.runtime import HspRuntime, MerchantSpec
from hspkit.testing import UvicornThread, free_port
from hspkit.x402 import PAYMENT_HEADER, PayingClient, Paywall, request_fingerprint


# ====================================================================== 1. engine end-to-end
def provider_app(state: dict) -> FastAPI:
    app = FastAPI()

    @app.post("/paid")
    async def paid(request: Request):
        pw: Paywall = state["paywall"]
        body = await request.json()
        price = body.get("price", "0.05")
        fp = request_fingerprint("/paid", body)
        pid = request.headers.get(PAYMENT_HEADER)
        if pid:
            order, reason = await pw.verify(pid, request_hash=fp, resource="/paid")
            if reason != "paid":
                return JSONResponse({"error": reason}, status_code=402)
            return {"result": f"echo:{body.get('q')}", "receipt": pw.receipt(order)}
        order = await pw.create(resource="/paid", items=[{"label": "echo call", "amount": price}],
                                fees=[{"label": "fee", "amount": "0.01"}], request_hash=fp,
                                ttl=body.get("ttl", 600))
        return JSONResponse(pw.requirement(order), status_code=402)

    @app.post("/webhook")
    async def webhook(request: Request):
        raw = await request.body()
        pw: Paywall = state["paywall"]
        payload = pw.merchant.verify_webhook(raw, request.headers.get("x-signature"))
        pw.handle_webhook(payload)
        return {"ok": True}

    return app


@pytest.fixture(scope="module")
def engine(tmp_path_factory):
    gport = free_port()
    gw = UvicornThread(gateway_app(tmp_path_factory.mktemp("gw"), f"http://127.0.0.1:{gport}", block_time=0.2),
                       port=gport).start()
    emb = EmbeddedGuard(tmp_path_factory.mktemp("guard"), gw.url)
    state: dict = {}
    prov = UvicornThread(provider_app(state)).start()
    data = Path(tmp_path_factory.mktemp("prov"))

    async def setup():
        pg = emb.client("provider")
        treasury = await pg.create_wallet("provider treasury", "treasury")
        cfg = await ensure_merchant(gateway_url=gw.url, data_dir=data, name="Echo Provider",
                                    webhook_url=f"{prov.url}/webhook", pay_to=treasury["address"])
        state["paywall"] = Paywall(Database(data / "p.db"), HspMerchantClient(cfg), prefix="ECHO")
        state["treasury"] = treasury
        state["provider_guard"] = pg
        cg = emb.client("consumer")
        agent = await cg.create_wallet("research agent", "agent", fund={"USDC": "10"},
                                       policy={"max_per_tx_usd": "0.50", "daily_limit_usd": "1.00",
                                               "allowed_merchants": ["Echo Provider"]})
        state["consumer_guard"] = cg
        state["agent"] = agent
        await asyncio.sleep(0.6)

    asyncio.run(setup())
    yield {"gw": gw, "emb": emb, "prov": prov, **state}
    prov.stop()
    gw.stop()


def test_paid_call_success_and_receipt(engine):
    async def run():
        events = []
        pc = PayingClient(engine["consumer_guard"], engine["agent"]["id"], agent="tester", on_event=events.append)
        res = await pc.request("POST", f"{engine['prov'].url}/paid", json_body={"q": "hello", "price": "0.05"})
        assert res.status_code == 200, res.data
        assert res.data["result"] == "echo:hello"
        assert res.receipt["tx_hash"] and res.receipt["amount"] == "0.06"
        steps = [e["step"] for e in events]
        assert steps[:4] == ["mandate", "guard", "guard", "sign"] and "hsp" in steps and steps[-1] == "result"
        w = await engine["consumer_guard"].get_wallet(engine["agent"]["id"])
        assert w["spent_24h_usd"] == "0.06"
    asyncio.run(run())


def test_policy_blocks_at_signing(engine):
    async def run():
        cg, wid, url = engine["consumer_guard"], engine["agent"]["id"], f"{engine['prov'].url}/paid"
        pc = PayingClient(cg, wid, agent="tester")
        with pytest.raises(PaymentBlocked) as e:  # per-tx limit
            await pc.request("POST", url, json_body={"q": "big", "price": "0.80"})
        codes = {v["code"] for v in e.value.decision["violations"]}
        assert "PER_TX_LIMIT" in codes and e.value.decision["signature"] is None
        await cg.set_policy(wid, {"max_cart_ttl_sec": 300})  # cart TTL too long (expiry policy)
        with pytest.raises(PaymentBlocked) as e:
            await pc.request("POST", url, json_body={"q": "ttl", "price": "0.05", "ttl": 3600})
        assert "CART_TTL_TOO_LONG" in {v["code"] for v in e.value.decision["violations"]}
        await cg.set_policy(wid, {"max_cart_ttl_sec": 10800})
        await cg.set_policy(wid, {"allowed_merchants": []})  # recipient not allowed
        with pytest.raises(PaymentBlocked) as e:
            await pc.request("POST", url, json_body={"q": "x", "price": "0.05"})
        assert "RECIPIENT_NOT_ALLOWED" in {v["code"] for v in e.value.decision["violations"]}
        await cg.set_policy(wid, {"allowed_merchants": ["Echo Provider"]})
        await cg.create_budget(wid, "session-1", "0.10", label="chat")  # scope budget
        pc2 = PayingClient(cg, wid, agent="tester", scope_id="session-1")
        ok = await pc2.request("POST", url, json_body={"q": "a", "price": "0.05"})
        assert ok.status_code == 200
        with pytest.raises(PaymentBlocked) as e:
            await pc2.request("POST", url, json_body={"q": "b", "price": "0.05"})
        assert "SCOPE_BUDGET" in {v["code"] for v in e.value.decision["violations"]}
    asyncio.run(run())


def test_approval_flow_and_refund(engine):
    async def run():
        cg, wid = engine["consumer_guard"], engine["agent"]["id"]
        await cg.set_policy(wid, {"require_approval_over_usd": "0.03", "daily_limit_usd": "5"})
        pc = PayingClient(cg, wid, agent="tester")
        with pytest.raises(ApprovalPending) as e:
            await pc.request("POST", f"{engine['prov'].url}/paid", json_body={"q": "needs-approval", "price": "0.05"})
        d = e.value.decision
        approved = await cg.approve(d["approval_id"], "ok by human")
        assert approved["execution_status"] == "executed" and approved["tx_hash"]
        await cg.set_policy(wid, {"require_approval_over_usd": None})
        # refund from the provider treasury back to the payer (reference verified)
        pg, tid, payer, flow_id = engine["provider_guard"], engine["treasury"]["id"], engine["agent"]["address"], approved["flow_id"]
        with pytest.raises(PaymentBlocked) as e:
            await pg.transfer(tid, payer, "5.00", purpose="refund", reference={"flow_id": flow_id})
        assert "REFERENCE_CHECK" in {v["code"] for v in e.value.decision["violations"]}
        before = (await cg.get_wallet(wid))["spent_24h_usd"]
        r = await pg.transfer(tid, payer, "0.06", purpose="refund", reference={"flow_id": flow_id}, memo="cancel")
        assert r["execution_status"] == "executed" and r["tx_hash"]
        after = (await cg.get_wallet(wid))["spent_24h_usd"]
        assert float(before) - float(after) == pytest.approx(0.06)  # refund credits the payer's daily spend
        orig = await cg.get_decision(approved["decision_id"])
        assert orig["context"]["refunds"][0]["tx_hash"] == r["tx_hash"]
        with pytest.raises(PaymentBlocked):  # second refund exceeds the refundable amount
            await pg.transfer(tid, payer, "0.06", purpose="refund", reference={"flow_id": flow_id})
        with pytest.raises(PaymentBlocked) as e:  # refund to someone else
            await pg.transfer(tid, "0x000000000000000000000000000000000000dEaD", "0.01", purpose="refund",
                              reference={"flow_id": flow_id})
        assert "RECIPIENT_NOT_ALLOWED" in {v["code"] for v in e.value.decision["violations"]}
        with pytest.raises(PaymentBlocked):  # treasury cannot pay for arbitrary purposes
            await pg.transfer(tid, payer, "0.01", purpose="shopping", reference={"id": "x"})
    asyncio.run(run())
    st = engine["emb"].guard.wallet_stats(engine["agent"]["id"])
    assert st["approval_requests"] >= 1 and st["approved"] >= 1 and st["blocked"] >= 1 and st["refunded_usd"] == "0.06"
    assert st["allowed"] + st["approvals"] + st["blocked"] == st["decisions"]  # disjoint buckets
    assert st["channels"][0]["channel"] == "tester"


def test_simulated_onchain_failure_releases_spend(engine):
    from hspkit.x402 import PaymentFailed

    async def run():
        cg = engine["consumer_guard"]
        before = (await cg.get_wallet(engine["agent"]["id"]))["spent_24h_usd"]
        pc = PayingClient(cg, engine["agent"]["id"], agent="tester")
        with pytest.raises(PaymentFailed):
            await pc.request("POST", f"{engine['prov'].url}/paid", json_body={"q": "sim", "price": "0.02"}, simulate="fail")
        after = (await cg.get_wallet(engine["agent"]["id"]))["spent_24h_usd"]
        assert before == after  # a failed on-chain payment does not consume the budget
    asyncio.run(run())


def test_frozen_wallet_blocks_and_keys_stay_sealed(engine):
    async def run():
        cg = engine["consumer_guard"]
        await cg.freeze(engine["agent"]["id"], True)
        pc = PayingClient(cg, engine["agent"]["id"], agent="tester")
        with pytest.raises(PaymentBlocked) as e:
            await pc.request("POST", f"{engine['prov'].url}/paid", json_body={"q": "frozen", "price": "0.02"})
        assert "WALLET_FROZEN" in {v["code"] for v in e.value.decision["violations"]}
        await cg.freeze(engine["agent"]["id"], False)
        # another project's key cannot see this wallet; the stored key is encrypted
        with pytest.raises(Exception):  # noqa: B017 - GuardError 404
            await engine["provider_guard"].get_wallet(engine["agent"]["id"])
    asyncio.run(run())
    row = engine["emb"].guard.wallet_row(engine["agent"]["id"])
    assert row and not row["enc_key"].startswith("0x") and len(row["enc_key"]) > 80


# ====================================================================== 2. HspRuntime on the embedded guard
def test_runtime_end_to_end(tmp_path):
    gport = free_port()
    gw = UvicornThread(gateway_app(tmp_path / "gw", f"http://127.0.0.1:{gport}", block_time=0.2), port=gport).start()
    emb = EmbeddedGuard(tmp_path / "guard", gw.url)
    port = free_port()
    rt = HspRuntime("demo", tmp_path / "app", f"http://127.0.0.1:{port}", guard=emb.client("demo"), gateway_url=gw.url)
    state = {}

    @asynccontextmanager
    async def lifespan(app):
        emb.start()
        await rt.start([MerchantSpec("shop", "Demo Shop", prefix="DS")])
        state["wallet"] = await rt.agent_wallet("agent:a", "Agent A", fund={"USDC": "5"},
                                                policy={"allowed_merchants": ["Demo Shop"]})
        yield
        await rt.stop()
        await emb.stop()

    app = FastAPI(lifespan=lifespan)
    app.include_router(rt.webhook_router())

    @app.post("/thing")
    async def thing(request: Request):
        pw = rt.paywalls["shop"]
        pid = request.headers.get(PAYMENT_HEADER)
        if pid:
            order, reason = await pw.verify(pid, resource="/thing")
            if reason != "paid":
                return JSONResponse({"error": reason}, status_code=402)
            return {"ok": True, "receipt": pw.receipt(order)}
        order = await pw.create(resource="/thing", items=[{"label": "thing", "amount": "0.25"}])
        return JSONResponse(pw.requirement(order), status_code=402)

    srv = UvicornThread(app, port=port).start()
    try:
        async def run():
            await asyncio.sleep(0.5)
            pc = rt.paying_client(state["wallet"]["id"], agent="t")
            res = await pc.request("POST", f"{srv.url}/thing", json_body={})
            assert res.status_code == 200 and res.data["receipt"]["amount"] == "0.25"
            await asyncio.sleep(1.5)
            order = rt.paywalls["shop"].get(res.data["receipt"]["payment_id"])
            assert order["hsp_status"] in ("payment-safe", "payment-finalized", "payment-included")
            refund = await rt.refund("shop", order, memo="test refund")
            assert refund["execution_status"] == "executed"
        asyncio.run(run())
    finally:
        srv.stop()
        gw.stop()


# ====================================================================== 3. user-facing guard (Delego)
def _codes(d: dict) -> set[str]:
    return {v["code"] for v in d.get("violations") or []}


def test_guard_overview_and_human_controls(stack):
    c = login(stack["market"].url)
    ov = c.get("/api/v1/me/guard").json()
    assert ov["embedded"] is True and ov["mode"] == "sandbox"
    pol = ov["wallet"]["policy"]
    assert pol["max_per_tx_usd"] == "1.00" and pol["require_approval_over_usd"] == "0.08"
    assert pol["allowed_merchants"] == ["AgentPort"] and ov["default_policy"]["daily_limit_usd"] == "10.00"
    assert {"PER_TX_LIMIT", "SCOPE_BUDGET", "APPROVAL_THRESHOLD", "WALLET_FROZEN"} <= {r["code"] for r in ov["rules"]}
    assert any(m["name"] == "AgentPort" and m["pay_to"] for m in ov["merchants"])
    assert not any(m["name"] == "Agent Market" for m in ov["merchants"])
    assert {"decisions", "blocked", "spent_24h_usd", "daily_remaining_usd", "channels"} <= set(ov["stats"])
    system = c.get("/api/v1/system").json()
    assert system["hsp"]["guard"]["embedded"] is True and "guard_url" not in system["hsp"]

    # the human tightens the policy → the next paid call is blocked before the signature
    w = c.put("/api/v1/me/policy", json={"max_per_tx_usd": "0.001", "allowed_tokens": ["usdc", "USDC"]}).json()
    assert w["policy"]["max_per_tx_usd"] == "0.001" and w["policy"]["allowed_tokens"] == ["USDC"]
    res = c.post("/api/v1/me/calls", json={"agent_id": "translator-lite",
                                            "input": {"text": "Hello", "target_lang": "ko"}, "wait": True}).json()
    assert res["status"] == "blocked" and "PER_TX_LIMIT" in _codes(res["decision"])
    did = res["decision"]["decision_id"]
    d = c.get(f"/api/v1/me/decisions/{did}").json()
    assert d["result"] == "deny" and d["signature"] is None and d["channel"] == "web" and d["channel_label"] == "Web"
    assert any(x["decision_id"] == did for x in c.get("/api/v1/me/decisions", params={"result": "deny"}).json())
    assert all(x["channel"] == "web" for x in c.get("/api/v1/me/decisions", params={"channel": "web"}).json())

    # kill switch
    c.post("/api/v1/me/guard/policy/reset")
    assert c.post("/api/v1/me/guard/freeze", json={"frozen": True}).json()["frozen"] is True
    res = c.post("/api/v1/me/calls", json={"agent_id": "translator-lite",
                                            "input": {"text": "Frozen", "target_lang": "ko"}, "wait": True}).json()
    assert res["status"] == "blocked" and "WALLET_FROZEN" in _codes(res["decision"])
    assert c.post("/api/v1/me/guard/freeze", json={"frozen": False}).json()["frozen"] is False

    # null clears an optional limit, invalid values are rejected, reset restores the demo default
    assert c.put("/api/v1/me/policy", json={"require_approval_over_usd": None}).json()["policy"]["require_approval_over_usd"] is None
    assert c.put("/api/v1/me/policy", json={"daily_limit_usd": "-1"}).status_code == 400
    assert c.put("/api/v1/me/policy", json={"velocity_max_tx": 0}).status_code == 400
    assert c.put("/api/v1/me/policy", json={}).status_code == 400
    assert c.post("/api/v1/me/guard/policy/reset").json()["policy"] == ov["default_policy"]

    stats = c.get("/api/v1/me/guard").json()["stats"]
    assert stats["blocked"] >= 2 and any(v["code"] == "WALLET_FROZEN" for v in stats["violation_codes"])
    assert any(ch["channel"] == "web" and ch["label"] == "Web" for ch in stats["channels"])

    # another user cannot read this wallet's decisions
    other = login(stack["market"].url, "provider", "provider1234")
    assert other.get(f"/api/v1/me/decisions/{did}").status_code == 404
    assert all(x["wallet_id"] != d["wallet_id"] for x in other.get("/api/v1/me/decisions").json())


def test_chat_session_decisions_and_approval_from_guard(stack):
    c = login(stack["market"].url)
    s = c.post("/api/v1/chat/sessions", json={"budget_usd": "0.50", "title": "Guard approval"}).json()
    run = c.post(f"/api/v1/chat/sessions/{s['id']}/messages", json={"text": "Draw a cat in HD quality"}).json()
    end, appr = time.time() + 40, None
    while time.time() < end and not appr:
        pend = c.get("/api/v1/me/approvals").json()
        appr = next((a for a in pend if a["decision"].get("session_id") == s["id"]), None)
        time.sleep(0.3)
    assert appr, "chat payment should wait for a human approval"
    assert appr["decision"]["channel"] == "chat" and appr["decision"]["session_title"] == "Guard approval"
    ok = c.post(f"/api/v1/me/approvals/{appr['id']}/approve", json={}).json()
    assert ok["execution_status"] == "executed" and ok["tx_hash"]
    end = time.time() + 60
    while time.time() < end:
        r = c.get(f"/api/v1/chat/runs/{run['run_id']}").json()
        if r["status"] != "running":
            break
        time.sleep(0.3)
    st = c.get("/api/v1/me/guard").json()["stats"]
    assert st["approved"] >= 1 and st["allowed"] + st["approvals"] + st["blocked"] == st["decisions"]
    decided = [a for a in c.get("/api/v1/me/approvals", params={"status": "all"}).json() if a["id"] == appr["id"]]
    assert decided and decided[0]["status"] == "approved" and decided[0]["decided_by"] == "demo"
    mine = c.get("/api/v1/me/decisions", params={"session_id": s["id"]}).json()
    assert mine and all(x["scope_id"] == s["scope_id"] and x["session_id"] == s["id"] for x in mine)
    budgets = {b["scope_id"]: b for b in c.get("/api/v1/me/guard").json()["budgets"]}
    b = budgets[s["scope_id"]]
    assert b["kind"] == "chat" and b["session_id"] == s["id"] and b["spent_usd"] == "0.088" and b["decisions"] >= 1
    assert c.get("/api/v1/me/decisions", params={"session_id": "chat_missing"}).status_code == 404


def test_agent_answers_guard_questions_without_paying(stack):
    c = login(stack["market"].url)
    s = c.post("/api/v1/chat/sessions", json={"budget_usd": "0.30"}).json()
    run = c.post(f"/api/v1/chat/sessions/{s['id']}/messages", json={"text": "How much budget is left in this conversation?"}).json()
    end, r = time.time() + 30, {}
    while time.time() < end:
        r = c.get(f"/api/v1/chat/runs/{run['run_id']}").json()
        if r["status"] != "running":
            break
        time.sleep(0.3)
    answer = next(e["content"] for e in r["events"] if e["type"] == "assistant")
    assert "Spend Guard" in answer and "$0.30" in answer and "Only you" in answer
    assert not any(e["type"] == "tool_call" for e in r["events"])


def test_mcp_approval_link_points_to_guard(stack):
    import httpx2
    from hspkit.mandatepay import spec as mp
    from mcp import Client
    from mcp.client.streamable_http import streamable_http_client

    base = stack["market"].url
    c = login(base)
    tok = c.post("/api/v1/me/tokens", json={"label": "mcp-approval"}).json()["token"]

    async def mcp_hd():  # a genuine MCP delegated call (the channel is never taken from a request body)
        http = httpx2.AsyncClient(headers={"Authorization": f"Bearer {tok}"}, timeout=120)
        async with Client(streamable_http_client(f"{base}/mcp", http_client=http)) as m:
            return await m.call_tool("skill_image_gen", {"prompt": "a lighthouse", "quality": "hd"})

    res = asyncio.run(mcp_hd())
    st = (res.meta or {}).get(mp.META_STATUS) or {}
    assert "/delego/guard?approval=" in str(st.get("approvalUrl"))
    end, appr = time.time() + 30, None
    while time.time() < end and not appr:
        appr = next((a for a in c.get("/api/v1/me/approvals").json() if a["decision"]["channel"] == "mcp"), None)
        time.sleep(0.3)
    assert appr and appr["id"] == st.get("approvalId")
    rej = c.post(f"/api/v1/me/approvals/{appr['id']}/reject", json={"note": "no"}).json()
    assert rej["execution_status"] == "rejected"
    from agent_market import mcp_bridge, mcp_server
    for mod in (mcp_bridge, mcp_server):                     # approval links point at the Delego guard console
        src = Path(mod.__file__).read_text(encoding="utf-8")
        assert "/delego/guard?approval=" in src and "/chat/guard?approval=" not in src and "/wallet?approval=" not in src
