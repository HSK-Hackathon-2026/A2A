"""A2A binding: AgentPort agents as A2A agents (registry, Agent Cards, JSON-RPC, x402 payment round trip) and Delego
as an A2A agent that delegates to them (LLM disabled → deterministic router)."""
import asyncio
import time

import httpx
import pytest
from agent_market import a2a
from conftest import login
from hspkit.mandatepay import spec as mp
from hspkit.mandatepay.client import GuardPayer


def _guard(stack):
    return stack["app"].state.guard.client("agent-market")


def _rpc(url: str, method: str, params: dict, headers: dict | None = None, timeout: float = 200) -> dict:
    return httpx.post(url, json={"jsonrpc": "2.0", "id": "t1", "method": method, "params": params},
                      headers=headers or {}, timeout=timeout).json()


def test_registry_and_agent_cards(stack):
    base = stack["market"].url
    reg = httpx.get(f"{base}/a2a/agents").json()
    assert reg["registry"] == "AgentPort" and reg["protocolVersion"] == a2a.PROTOCOL_VERSION
    by_id = {x["id"]: x for x in reg["agents"]}
    assert {"translator-lite", "web-search", "image-gen", "word-stats", "unit-converter"} <= set(by_id)
    card = httpx.get(by_id["translator-lite"]["card_url"]).json()
    assert card["url"] == f"{base}/a2a/agents/translator-lite" and card["preferredTransport"] == "JSONRPC"
    exts = {e["uri"]: e for e in card["capabilities"]["extensions"]}
    assert exts[a2a.X402_EXTENSION]["required"] is True and mp.SCHEME in exts[a2a.X402_EXTENSION]["params"]["schemes"]
    pricing = exts[a2a.PRICING_EXTENSION]["params"]
    assert pricing["priceList"] and pricing["inputSchema"]["required"] and card["skills"][0]["id"] == "translator-lite"
    assert httpx.get(f"{base}/a2a/agents/nope/.well-known/agent-card.json").status_code == 404
    root = httpx.get(f"{base}/.well-known/agent-card.json").json()
    assert root["name"] == "AgentPort" and root["url"] == f"{base}/a2a" and root["registry"] == f"{base}/a2a/agents"
    # JSON-RPC errors
    assert _rpc(f"{base}/a2a/agents/translator-lite", "tasks/nope", {})["error"]["code"] == a2a.METHOD_NOT_FOUND
    assert _rpc(f"{base}/a2a/agents/translator-lite", "tasks/get", {"id": "task_x"})["error"]["code"] == a2a.TASK_NOT_FOUND
    bad = _rpc(f"{base}/a2a/agents/translator-lite", "message/send",
               {"message": {"kind": "message", "role": "user", "messageId": "m1", "parts": [{"kind": "data", "data": {"text": "x"}}]}})
    assert bad["error"]["code"] == a2a.INVALID_PARAMS and "target_lang" in bad["error"]["message"]


@pytest.mark.skip(reason="C3: the MandatePay bindings (A2A / MCP / OpenAI) still pay the removed paywall wire format; they move to the HSP MCP rail in layer C3")
def test_x402_round_trip_paid_by_the_guard(stack):
    """message/send → input-required (payment-required) → guard pays on HSP → payment-submitted → completed."""
    base = stack["market"].url
    c = login(base)
    me = c.get("/api/v1/auth/me").json()["user"]
    events: list[dict] = []
    payer = GuardPayer(_guard(stack), me["wallet_id"], agent="a2a:demo", approval_wait_sec=0)
    card = httpx.get(f"{base}/a2a/agents/translator-lite/.well-known/agent-card.json").json()
    client = a2a.A2AClient(base)

    out = asyncio.run(client.delegate(card, {"text": "Hello", "target_lang": "ko"}, payer, on_event=events.append))
    task, required = out["task"], out["required"]
    assert required["x402Version"] == mp.X402_VERSION and required["accepts"][0]["scheme"] == mp.SCHEME
    assert required["resource"]["url"] == f"{base}/a2a/agents/translator-lite"
    assert task["status"]["state"] == "completed", task
    meta = a2a.status_metadata(task)
    assert meta[a2a.X402_STATUS] == a2a.PAYMENT_COMPLETED and meta[a2a.X402_RECEIPTS][0]["success"] is True
    assert meta[a2a.META_RECEIPT]["txHash"].startswith("0x")
    assert (a2a.artifact_data(task) or {})["result"]["translation"]
    steps = [(e["step"], e["status"]) for e in events]
    assert ("mandate", "done") in steps and ("sign", "done") in steps and ("hsp", "done") in steps, steps
    # the task is stored: tasks/get returns the final state; a terminal task takes no more messages
    got = _rpc(f"{base}/a2a/agents/translator-lite", "tasks/get", {"id": task["id"]})["result"]
    assert got["status"]["state"] == "completed"
    again = _rpc(f"{base}/a2a/agents/translator-lite", "message/send", {"message": {
        "kind": "message", "role": "user", "messageId": "m2", "taskId": task["id"], "parts": [{"kind": "text", "text": "x"}],
        "metadata": {a2a.X402_STATUS: a2a.PAYMENT_SUBMITTED, a2a.X402_PAYLOAD: {}}}})
    assert again["error"]["code"] == a2a.UNSUPPORTED_OPERATION
    # recorded on the A2A channel of the account history, decided on the a2a payment channel
    inv = next(i for i in c.get("/api/v1/me/invocations").json() if i["agent_id"] == "translator-lite" and i["client"] == "a2a")
    assert inv["status"] == "succeeded"
    assert any(d["channel"] == "a2a" for d in c.get("/api/v1/me/decisions", params={"channel": "a2a"}).json())


@pytest.mark.skip(reason="C3: the MandatePay bindings (A2A / MCP / OpenAI) still pay the removed paywall wire format; they move to the HSP MCP rail in layer C3")
def test_guard_refusal_closes_the_task_unpaid(stack):
    base = stack["market"].url
    c = login(base)
    me = c.get("/api/v1/auth/me").json()["user"]
    payer = GuardPayer(_guard(stack), me["wallet_id"], agent="a2a:demo", approval_wait_sec=0)
    card = httpx.get(f"{base}/a2a/agents/image-gen/.well-known/agent-card.json").json()
    out = asyncio.run(a2a.A2AClient(base).delegate(card, {"prompt": "a poster", "quality": "ultra"}, payer))
    assert out["pay"].status == mp.Codes.POLICY_BLOCKED            # $1.32 > per-tx $1.00: never signed
    tid = out["task"]["id"]
    got = _rpc(f"{base}/a2a/agents/image-gen", "tasks/get", {"id": tid})["result"]
    assert got["status"]["state"] == "canceled"
    assert a2a.status_metadata(got)[a2a.X402_STATUS] == a2a.PAYMENT_REJECTED


@pytest.mark.skip(reason="C3/C4: Delego delegates over A2A through MarketBackend, which still calls invoke without an account")
def test_delego_over_a2a(stack):
    """An external agent calls Delego over A2A; Delego delegates to AgentPort over A2A and pays within its policy."""
    base = stack["market"].url
    card = httpx.get(f"{base}/a2a/delego/.well-known/agent-card.json").json()
    assert card["name"] == "Delego" and card["security"] == [{"bearer": []}] and card["url"] == f"{base}/a2a/delego"
    msg = {"kind": "message", "role": "user", "messageId": "m1", "parts": [{"kind": "text", "text": "Translate 'agent payments' into Korean"}],
           "metadata": {a2a.META_BUDGET: "0.30"}}
    unauth = httpx.post(f"{base}/a2a/delego", json={"jsonrpc": "2.0", "id": 1, "method": "message/send", "params": {"message": msg}})
    assert unauth.status_code == 401 and unauth.json()["error"]["code"] == a2a.UNAUTHORIZED
    c = login(base)
    tok = c.post("/api/v1/me/tokens", json={"label": "a2a-caller"}).json()["token"]
    res = _rpc(f"{base}/a2a/delego", "message/send", {"message": msg}, headers={"Authorization": f"Bearer {tok}"})
    task = res["result"]
    end = time.time() + 120
    while task["status"]["state"] == "working" and time.time() < end:
        time.sleep(1)
        task = _rpc(f"{base}/a2a/delego", "tasks/get", {"id": task["id"]}, headers={"Authorization": f"Bearer {tok}"})["result"]
    assert task["status"]["state"] == "completed", task
    data = a2a.artifact_data(task) or {}
    assert data["delegations"] and data["delegations"][0]["status"] == "succeeded" and float(data["totalUsd"]) > 0
    assert "Total paid" in a2a.artifact_text(task)
    # the request shows up in Delego: a conversation (contextId) with its budget, the history, the a2a channel
    sess = c.get(f"/api/v1/chat/sessions/{task['contextId']}").json()
    assert sess["session"]["budget_usd"] == "0.30" and sess["session"]["title"].startswith("A2A")
    hist = c.get("/api/v1/delego/history").json()
    assert any(i["task_id"] for i in hist["items"]) and hist["inbound"][0]["task_id"] == task["id"]
    assert any(d["channel"] == "a2a" for d in c.get("/api/v1/me/decisions", params={"channel": "a2a"}).json())
    # contextId of someone else's / unknown conversation is refused
    bad = _rpc(f"{base}/a2a/delego", "message/send", {"message": {**msg, "contextId": "chat_nope"}},
               headers={"Authorization": f"Bearer {tok}"})
    assert bad["error"]["code"] == a2a.INVALID_PARAMS
