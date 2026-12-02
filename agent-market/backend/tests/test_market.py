"""AgentPort E2E: price lists, x402/HSP paid calls via the Spend Guard, uploads, refunds, settlement, Delego chat."""
import time

import httpx
from conftest import login, wait_call


def test_catalogue_and_price_lists(stack):
    base = stack["market"].url
    agents = httpx.get(f"{base}/api/v1/agents").json()
    ids = {a["id"] for a in agents}
    assert {"web-search", "translator", "translator-lite", "image-gen", "sketch-image", "summarizer", "word-stats",
            "unit-converter"} <= ids
    img = next(a for a in agents if a["id"] == "image-gen")
    assert [r["total"] for r in img["price_list"]] == ["0.044", "0.088", "1.32"]
    q = httpx.post(f"{base}/api/v1/agents/translator/quote", json={"input": {"text": "a" * 2500, "target_lang": "ko"}}).json()
    assert q["base"] == "0.03" and q["total"] == "0.033"
    card = httpx.get(f"{base}/.well-known/agent-card.json").json()
    assert "X-HSP-Payment" in card["payment"]["headers"] and card["payment"]["mcp"].endswith("/mcp")
    assert "MandatePay" in card["payment"]["protocol"] and len(card["skills"]) >= 6


def test_unpaid_invoke_returns_402_with_cart_mandate(stack):
    base = stack["market"].url
    r = httpx.post(f"{base}/api/v1/agents/web-search/invoke", json={"input": {"query": "x402"}})
    assert r.status_code == 402 and "PAYMENT-REQUIRED" in r.headers
    body = r.json()
    acc = body["accepts"][0]
    assert acc["amount"] == "0.011" and acc["extra"]["flow_id"] and body["retry"]["header"] == "X-HSP-Payment"
    flow = httpx.get(f"{stack['gw'].url}/api/v1/payment/flow/{acc['extra']['flow_id']}").json()["data"]
    labels = [i["label"] for i in flow["cart_mandate"]["contents"]["payment_request"]["details"]["display_items"]]
    assert "Web search agent" in labels[0]
    # retry without paying -> still 402 pending
    r2 = httpx.post(f"{base}/api/v1/agents/web-search/invoke", json={"input": {"query": "x402"}},
                    headers={"X-HSP-Payment": body["payment_id"]})
    assert r2.status_code == 402 and r2.json()["error"] == "payment_pending"


def test_paid_call_through_guard(stack):
    c = login(stack["market"].url)
    res = c.post("/api/v1/me/calls", json={"agent_id": "web-search", "input": {"query": "stablecoin payments"}, "wait": True}).json()
    assert res["status"] == "succeeded", res
    assert res["result"]["results"] and res["receipt"]["tx_hash"] and res["receipt"]["amount"] == "0.011"
    steps = [e["step"] for e in res["events"]]
    assert steps[0] == "mandate" and "sign" in steps and "hsp" in steps and steps[-1] == "result"
    # idempotent retry returns cached result
    inv = c.get(f"/api/v1/invocations/{res['invocation_id']}").json()
    assert inv["status"] == "succeeded" and inv["user_id"]
    hist = c.get("/api/v1/me/invocations").json()
    assert any(h["id"] == res["invocation_id"] for h in hist)


def test_guard_blocks_ultra_image_and_requires_approval(stack):
    c = login(stack["market"].url)
    blocked = c.post("/api/v1/me/calls", json={"agent_id": "image-gen", "input": {"prompt": "a poster", "quality": "ultra"},
                                               "wait": True}).json()
    assert blocked["status"] == "blocked"
    assert "PER_TX_LIMIT" in {v["code"] for v in blocked["decision"]["violations"]}
    assert blocked["decision"]["signature"] is None
    # HD image costs $0.088 (incl. fee) > approval threshold $0.08 → human approval required
    job = c.post("/api/v1/me/calls", json={"agent_id": "image-gen", "input": {"prompt": "a city under the night sky", "quality": "hd"}}).json()
    end = time.time() + 30
    approval = None
    while time.time() < end and not approval:
        st = c.get(f"/api/v1/me/calls/{job['id']}").json()
        approval = next((e for e in st["events"] if e.get("status") == "approval"), None)
        time.sleep(0.3)
    assert approval and approval["approval_id"]
    pend = c.get("/api/v1/me/approvals").json()
    assert any(a["id"] == approval["approval_id"] for a in pend)
    ok = c.post(f"/api/v1/me/approvals/{approval['approval_id']}/approve", json={"note": "test"}).json()
    assert ok["execution_status"] == "executed"
    done = wait_call(c, job["id"])
    assert done["status"] == "succeeded", done


def test_python_upload_http_agent_and_refund(stack):
    c = login(stack["market"].url, "provider", "provider1234")
    bad = c.post("/api/v1/agents", json={"kind": "python", "name": "evil", "pricing": {"model": "per_call", "price": "0.01"},
                                         "code": "import os\ndef run(input):\n    return os.listdir('/')", "sample_input": {}})
    assert bad.status_code == 400 and "issues" in bad.json()["detail"]
    code = "def run(input):\n    if input.get('fail'):\n        raise ValueError('boom')\n    return {'echo': input.get('x')}\n"
    r = c.post("/api/v1/agents", json={"kind": "python", "name": "Echo Fail", "pricing": {"model": "per_call", "price": "0.02"},
                                       "code": code, "sample_input": {"x": 1}, "category": "Test"})
    assert r.status_code == 201, r.text
    aid = r.json()["agent"]["id"]
    u = login(stack["market"].url)
    ok = u.post("/api/v1/me/calls", json={"agent_id": aid, "input": {"x": 7}, "wait": True}).json()
    assert ok["status"] == "succeeded" and ok["result"] == {"echo": 7}
    fail = u.post("/api/v1/me/calls", json={"agent_id": aid, "input": {"fail": True}, "wait": True}).json()
    assert fail["status"] == "agent_failed" and fail["refund"]["status"] == "executed" and fail["refund"]["tx_hash"]
    http_ok = u.post("/api/v1/me/calls", json={"agent_id": "unit-converter", "input": {"value": 10, "from": "km", "to": "mi"},
                                               "wait": True}).json()
    assert http_ok["status"] == "succeeded" and abs(http_ok["result"]["result"] - 6.213712) < 1e-3
    py_ok = u.post("/api/v1/me/calls", json={"agent_id": "word-stats", "input": {"text": "a b a"}, "wait": True}).json()
    assert py_ok["status"] == "succeeded" and py_ok["result"]["words"] == 3


def test_settlement_pays_providers_on_chain(stack):
    c = login(stack["market"].url, "admin", "admin1234")  # settlement is an operator action
    before = c.get("/api/v1/ledger").json()["totals"]
    assert float(before["unsettled"]) > 0
    res = c.post("/api/v1/settlements/run").json()
    assert res and all(s["status"] == "executed" and s["tx_hash"] for s in res), res
    after = c.get("/api/v1/ledger").json()["totals"]
    # platform-run providers are paid in full. The user-registered provider from the upload test is new, so its
    # earnings stay held for its credit tier's hold period (see test_reputation_market.py)
    mine = login(stack["market"].url, "provider", "provider1234").get("/api/v1/provider/payouts").json()
    held = sum(float(p["held_usd"]) for p in mine)
    assert held > 0 and abs(float(after["unsettled"]) - held) < 1e-9
    prov = next(s for s in res if s["provider_name"] == "Market Labs")
    payout = c.get("/api/v1/agents/web-search").json()["provider"]["payout_address"]
    bal = httpx.get(f"{stack['gw'].url}/sandbox/balances/{payout}").json()["balances"]
    assert any(b["coin"] == "USDC" and float(b["balance"]) >= float(prov["amount"]) for b in bal)


def test_chat_fallback_buys_skill(stack):
    c = login(stack["market"].url)
    s = c.post("/api/v1/chat/sessions", json={"budget_usd": "0.50"}).json()
    run = c.post(f"/api/v1/chat/sessions/{s['id']}/messages", json={"text": "Translate 'Hello' into Korean"}).json()
    end = time.time() + 60
    events = []
    while time.time() < end:
        r = c.get(f"/api/v1/chat/runs/{run['run_id']}").json()
        events = r["events"]
        if r["status"] == "done":
            break
        time.sleep(0.3)
    types = [e["type"] for e in events]
    assert "tool_result" in types and "assistant" in types and "spend" in types, types
    call = next(e for e in events if e["type"] == "tool_result")
    assert call["status"] == "succeeded" and call["agent_id"] == "translator" and call["mode"] == "a2a"
    assert call["receipt"]["txHash"].startswith("0x") and call["a2a"]["paymentStatus"] == "payment-completed"
    assert any(e["type"] == "a2a" and e.get("method") == "agent-cards" for e in events)    # Delego delegates over A2A
    budget = next(e for e in events if e["type"] == "budget")["budget"]
    assert float(budget["spent_usd"]) > 0
    msgs = c.get(f"/api/v1/chat/sessions/{s['id']}").json()["messages"]
    assert [m["role"] for m in msgs][0] == "user"


def test_session_budget_blocks(stack):
    c = login(stack["market"].url)
    s = c.post("/api/v1/chat/sessions", json={"budget_usd": "0.05"}).json()
    r1 = c.post("/api/v1/me/calls", json={"agent_id": "image-gen", "input": {"prompt": "a cat"}, "scope_id": s["scope_id"],
                                          "wait": True}).json()
    assert r1["status"] == "succeeded"
    r2 = c.post("/api/v1/me/calls", json={"agent_id": "image-gen", "input": {"prompt": "a puppy"}, "scope_id": s["scope_id"],
                                          "wait": True}).json()
    assert r2["status"] == "blocked" and "SCOPE_BUDGET" in {v["code"] for v in r2["decision"]["violations"]}
    img = httpx.get(r1["result"]["image_url"])
    assert img.status_code == 200 and img.text.startswith("<svg")
