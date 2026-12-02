"""The account's side of the Spend Guard through the market API: overview, human controls, wallet view on the
payment chain, the system endpoint, a payment HSP has not confirmed yet (collected later, never paid twice), and the
MCP approval link."""
import asyncio
import time
from pathlib import Path

from conftest import TEAM, login

STATE: dict = {}


def _codes(decision: dict) -> set[str]:
    return {v["code"] for v in decision.get("violations") or []}


def test_system_endpoint_describes_the_rail_and_no_gateway(stack):
    c = login(stack["market"].url)
    system = c.get("/api/v1/system").json()
    hsp = system["hsp"]
    assert {"rail", "mode", "mcp_url", "proxy", "reachable", "tools_pinned", "merchant", "pay_to", "network", "chain_id",
            "coin", "token", "confirmation", "explorer", "treasury_custodial", "auto_transfers"} <= set(hsp)
    assert hsp["rail"] == "hsp-mcp" and hsp["mode"] == "testnet" and hsp["merchant"] == TEAM
    assert hsp["network"] == "sepolia" and hsp["chain_id"] == 11155111 and hsp["coin"] == "USDC"
    assert hsp["explorer"] == "https://sepolia.etherscan.io" and hsp["proxy"] is False
    assert hsp["reachable"] is True and hsp["tools_pinned"] is None  # not the QA server: no pinned definitions
    assert hsp["guard"]["embedded"] is True and "gateway_url" not in hsp and "gateway_url" not in system
    assert set(system["reviews"]) == {"onchain", "network", "chain_id", "resolver", "schema_uid", "explorer"}
    assert system["reviews"]["onchain"] is False and system["demo_sellers"] is False
    assert {"services", "llm", "stats", "settlement"} <= set(system)
    assert c.get("/healthz").json() == {"ok": True}


def test_wallet_view_reads_the_payment_chain_and_points_to_the_faucet(stack):
    c = login(stack["market"].url)
    me = c.get("/api/v1/auth/me").json()["user"]
    w = c.get("/api/v1/me/wallet").json()
    wallet = w["wallet"]
    assert wallet["address"] == me["wallet_address"] and wallet["paying_wallet"] == me["wallet_address"]
    [bal] = wallet["balances"]
    assert set(bal) == {"network", "chain_id", "token", "contract", "amount", "raw"}
    assert bal["network"] == "sepolia" and bal["token"] == "USDC" and int(bal["raw"]) == stack["chain"].token_balance(
        me["wallet_address"])
    net = w["network"]
    assert net["name"] == "sepolia" and net["chain_id"] == 11155111 and net["faucet_url"] == "https://faucet.circle.com"
    assert net["address_url"] == f"https://sepolia.etherscan.io/address/{me['wallet_address']}"
    assert w["faucet_url"] == "https://faucet.circle.com" and w["balances"] == wallet["balances"]
    assert c.post("/api/v1/me/faucet").status_code in (404, 405)  # no faucet: testnet tokens come from Circle's
    stack["chain"].down = True
    try:  # no answer from the node: the view still renders and says why
        w = c.get("/api/v1/me/wallet").json()["wallet"]
        assert w["balances"] == [] and "did not answer" in w["balances_error"]
    finally:
        stack["chain"].down = False


def test_guard_overview_and_human_controls(stack):
    c = login(stack["market"].url)
    ov = c.get("/api/v1/me/guard").json()
    assert ov["embedded"] is True and ov["rail"]["rail"] == "hsp-mcp" and "mode" not in ov and "gateway_url" not in ov
    pol = ov["wallet"]["policy"]
    assert pol["max_per_tx_usd"] == "1.00" and pol["require_approval_over_usd"] == "0.08"
    assert pol["allowed_merchants"] == [TEAM] and pol["allowed_networks"] == ["sepolia"]
    assert ov["default_policy"]["daily_limit_usd"] == "10.00"
    assert {"PER_TX_LIMIT", "SCOPE_BUDGET", "APPROVAL_THRESHOLD", "WALLET_FROZEN", "SELLER_TIER"} <= {r["code"] for r in ov["rules"]}
    assert any(m["name"] == TEAM and stack["rail"].pay_to in m["pay_to"] for m in ov["merchants"])
    assert not any(m["name"] in ("Agent Market", "AgentPort") for m in ov["merchants"])
    assert {"decisions", "blocked", "spent_24h_usd", "daily_remaining_usd", "channels"} <= set(ov["stats"])

    # the human tightens the policy → the next paid call is blocked before the signature
    w = c.put("/api/v1/me/policy", json={"max_per_tx_usd": "0.001", "allowed_tokens": ["usdc", "USDC"]}).json()
    assert w["policy"]["max_per_tx_usd"] == "0.001" and w["policy"]["allowed_tokens"] == ["USDC"]
    res = c.post("/api/v1/me/calls", json={"agent_id": "translator-lite",
                                            "input": {"text": "Hello", "target_lang": "ko"}, "wait": True}).json()
    assert res["status"] == "blocked" and "PER_TX_LIMIT" in _codes(res["decision"])
    did = res["decision"]["decision_id"]
    d = c.get(f"/api/v1/me/decisions/{did}").json()
    assert d["result"] == "deny" and d["signature"] is None and d["channel"] == "web" and d["channel_label"] == "Web"
    assert d["flow_id"] and d["expected"]["merchant_name"] == TEAM  # the HSP order, checked before anything was signed
    assert any(x["decision_id"] == did for x in c.get("/api/v1/me/decisions", params={"result": "deny"}).json())
    assert all(x["channel"] == "web" for x in c.get("/api/v1/me/decisions", params={"channel": "web"}).json())

    # kill switch
    c.post("/api/v1/me/guard/policy/reset")
    assert c.post("/api/v1/me/guard/freeze", json={"frozen": True}).json()["frozen"] is True
    res = c.post("/api/v1/me/calls", json={"agent_id": "translator-lite",
                                            "input": {"text": "Frozen", "target_lang": "ko"}, "wait": True}).json()
    assert res["status"] == "blocked" and _codes(res["decision"]) == {"WALLET_FROZEN"}
    assert c.post("/api/v1/me/guard/freeze", json={"frozen": False}).json()["frozen"] is False

    # null clears an optional limit, invalid values are rejected, reset restores the demo default
    assert c.put("/api/v1/me/policy", json={"require_approval_over_usd": None}).json()["policy"]["require_approval_over_usd"] is None
    assert c.put("/api/v1/me/policy", json={"daily_limit_usd": "-1"}).status_code == 400
    # how much a quote may add to the price is the owner's setting too ($0.50 unless set)
    assert ov["default_policy"]["max_quote_fee_usd"] == "0.50"
    assert c.put("/api/v1/me/policy", json={"max_quote_fee_usd": "0.02"}).json()["policy"]["max_quote_fee_usd"] == "0.02"
    assert c.put("/api/v1/me/policy", json={"max_quote_fee_usd": "-1"}).status_code == 400
    assert c.put("/api/v1/me/policy", json={"max_quote_fee_usd": "0.50"}).status_code == 200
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

    # a policy preview probes a payment of this rail
    sim = c.post("/api/v1/me/policy/simulate", json={"policy": {"max_per_tx_usd": "0.50"}})
    assert sim.status_code == 200, sim.text


def test_hsp_unreachable_at_order_time_is_an_error_and_nothing_is_paid(stack):
    c, fake = login(stack["market"].url), stack["hsp"]
    fake.forbidden = True
    try:
        res = c.post("/api/v1/me/calls", json={"agent_id": "translator-lite",
                                                "input": {"text": "Down", "target_lang": "ko"}, "wait": True}).json()
    finally:
        fake.forbidden = False
    assert res["status"] == "error" and res["code"] == "hsp_unreachable" and "HSP" in res["error"]
    assert not res.get("receipt") and res["events"] == []


def test_a_payment_hsp_has_not_confirmed_is_collected_later_and_never_paid_twice(stack):
    c, fake, app = login(stack["market"].url), stack["hsp"], stack["app"]
    from hspkit import hsp_mcp_fake

    held = {"on": True}
    orig = fake._query_payment

    def query(expected_merchant_name, flow_id=None, payment_request_id=None):
        if held["on"]:  # HSP keeps saying "submitted": no confirmation within the waits
            for o in fake.orders.values():
                if o["status"] in hsp_mcp_fake._STATUSES:
                    o["queries"] = 0
        return orig(expected_merchant_name, flow_id=flow_id, payment_request_id=payment_request_id)

    calls, guard = app.state.calls, app.state.guard.guard
    old = calls.payment_timeout, calls.redeem_wait
    fake._query_payment = query
    calls.payment_timeout, calls.redeem_wait = 3.0, 2.0
    submitted = len(fake.submitted)
    try:
        res = c.post("/api/v1/me/calls", json={"agent_id": "translator-lite",
                                                "input": {"text": "Later", "target_lang": "ko"}}).json()
        end = time.time() + 30
        while time.time() < end:
            job = c.get(f"/api/v1/me/calls/{res['id']}").json()
            if job["status"] != "running":
                break
            time.sleep(0.3)
        assert job["status"] == "payment_unconfirmed", job
        assert job["invocation_id"] and "Do not pay again" in job["error"]
        assert job["decision"]["execution_status"] == "unconfirmed"
        steps = [(e["step"], e["status"]) for e in job["events"]]
        assert ("hsp", "unconfirmed") in steps and steps[-1] == ("result", "unconfirmed")
        assert len(fake.submitted) == submitted + 1
        still = c.post(f"/api/v1/me/calls/{res['id']}/collect").json()  # HSP still has not confirmed
        assert still["status"] == "payment_unconfirmed"
        held["on"] = False
        end = time.time() + 20
        while time.time() < end:
            job = c.post(f"/api/v1/me/calls/{res['id']}/collect").json()
            if job["status"] != "payment_unconfirmed":
                break
            time.sleep(0.2)
        assert job["status"] == "succeeded" and job["result"] and job["receipt"]["tx_hash"], job
        assert len(fake.submitted) == submitted + 1  # paid once
        assert c.post("/api/v1/me/calls/call_missing/collect").status_code == 404
    finally:
        fake._query_payment = orig
        calls.payment_timeout, calls.redeem_wait = old
    # the guard's own record follows HSP to the end as well (its reconcile runs every few seconds)
    end = time.time() + 20
    while time.time() < end and guard.decision_view(job["decision"]["decision_id"])["execution_status"] != "executed":
        time.sleep(0.3)
    assert guard.decision_view(job["decision"]["decision_id"])["execution_status"] == "executed"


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


def test_chat_session_decisions_and_approval_from_guard(stack):
    c = login(stack["market"].url)
    s = c.post("/api/v1/chat/sessions", json={"budget_usd": "0.50", "title": "Guard approval"}).json()
    c.post(f"/api/v1/chat/sessions/{s['id']}/messages", json={"text": "Draw a cat in HD quality"})
    end, appr = time.time() + 40, None
    while time.time() < end and not appr:
        appr = next((a for a in c.get("/api/v1/me/approvals").json() if a["decision"].get("session_id") == s["id"]), None)
        time.sleep(0.3)
    assert appr and appr["decision"]["channel"] == "chat"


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
