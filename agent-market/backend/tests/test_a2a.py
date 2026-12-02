"""A2A binding on the HSP MCP rail: AgentPort agents as A2A agents (registry, Agent Cards with the rail and the
seller's credit, JSON-RPC, x402 payment round trip for an account), an external self-custody client paying with
its own key, and Delego as an A2A agent that delegates to them (LLM disabled → deterministic router)."""
import asyncio
import json
import time
from decimal import Decimal

import httpx
from agent_market import a2a
from agent_market.agent import record_from_task
from conftest import TEAM, login
from hspkit.auto_pay import AutoPolicy
from hspkit.mandate import new_wallet
from hspkit.mandatepay import spec as mp
from hspkit.mandatepay.client import GuardPayer, LocalKeyPayer


def _guard(stack):
    return stack["app"].state.guard.client("agent-market")


def _rpc(url: str, method: str, params: dict, headers: dict | None = None, timeout: float = 200) -> dict:
    return httpx.post(url, json={"jsonrpc": "2.0", "id": "t1", "method": method, "params": params},
                      headers=headers or {}, timeout=timeout).json()


def _demo(stack) -> tuple[httpx.Client, dict, dict]:
    c = login(stack["market"].url)
    me = c.get("/api/v1/auth/me").json()["user"]
    return c, me, {"Authorization": c.headers["Authorization"]}


def _card(base: str, agent_id: str) -> dict:
    return httpx.get(f"{base}/a2a/agents/{agent_id}/.well-known/agent-card.json").json()


def _open_orders(stack, user_id: str) -> int:
    return stack["app"].state.mcp_rail.open_orders(user_id)


def credit_of(entry: dict) -> dict:
    return {e["uri"]: e for e in entry["card"]["capabilities"]["extensions"]}[a2a.CREDIT_EXTENSION]["params"]


def test_registry_and_agent_cards(stack):
    base = stack["market"].url
    rail = stack["rail"]
    reg = httpx.get(f"{base}/a2a/agents").json()
    assert reg["registry"] == "AgentPort" and reg["protocolVersion"] == a2a.PROTOCOL_VERSION
    assert reg["rail"]["rail"] == "hsp-mcp" and reg["rail"]["network"] == "sepolia" and reg["rail"]["merchant"] == TEAM
    by_id = {x["id"]: x for x in reg["agents"]}
    assert {"translator-lite", "web-search", "image-gen", "word-stats", "unit-converter"} <= set(by_id)
    card = httpx.get(by_id["translator-lite"]["card_url"]).json()
    assert card["url"] == f"{base}/a2a/agents/translator-lite" and card["preferredTransport"] == "JSONRPC"
    # paid tasks need an AgentPort account: the card says how to authenticate
    assert card["security"] == [{"bearer": []}] and card["securitySchemes"]["bearer"]["scheme"] == "bearer"
    exts = {e["uri"]: e for e in card["capabilities"]["extensions"]}
    x402 = exts[a2a.X402_EXTENSION]
    assert x402["required"] is True and mp.SCHEME in x402["params"]["schemes"]
    p = x402["params"]
    assert p["rail"] == "hsp-mcp" and p["network"] == "sepolia" and p["chainId"] == 11155111 and p["asset"] == "USDC"
    assert p["assetContract"] == rail.token.contract and p["payTo"] == rail.pay_to and p["merchant"] == TEAM
    assert p["payerMetadataKey"] == a2a.META_PAYER == mp.META_PAYER and "gateway" not in str(card).lower().replace(
        "the gateway to agent economy", "")
    pricing = exts[a2a.PRICING_EXTENSION]["params"]
    assert pricing["priceList"] and pricing["inputSchema"]["required"] and card["skills"][0]["id"] == "translator-lite"
    assert pricing["pricing"]["settlement"]["rail"] == "hsp-mcp" and pricing["pricing"]["settlement"]["network"] == "sepolia"
    # the seller's credit, so a buyer agent can choose from the registry
    credit = exts[a2a.CREDIT_EXTENSION]["params"]
    assert credit["tier"] and "reviews" in credit and "average" in credit and "priceCeilingUsd" in credit
    # the registry entry carries the market's short form, the same as GET /api/v1/agents (snake_case)
    listed = {a["id"]: a["credit"] for a in httpx.get(f"{base}/api/v1/agents").json()}
    assert by_id["translator-lite"]["credit"] == listed["translator-lite"] and by_id["word-stats"]["credit"] == listed["word-stats"]
    assert set(listed["word-stats"]) == {"tier", "exempt", "max_price_usd", "average", "counted", "seeded"}
    assert by_id["word-stats"]["credit"]["counted"] == credit_of(by_id["word-stats"])["reviews"]
    uploaded = {e["uri"]: e for e in by_id["word-stats"]["card"]["capabilities"]["extensions"]}[a2a.CREDIT_EXTENSION]
    assert uploaded["params"]["tier"] in ("RESTRICTED", "NEW", "BRONZE", "SILVER", "GOLD", "PLATFORM")
    assert httpx.get(f"{base}/a2a/agents/nope/.well-known/agent-card.json").status_code == 404
    root = httpx.get(f"{base}/.well-known/agent-card.json").json()
    assert root["name"] == "AgentPort" and root["url"] == f"{base}/a2a" and root["registry"] == f"{base}/a2a/agents"
    assert root["payment"]["network"] == "sepolia" and root["payment"]["assets"] == ["USDC"]
    assert mp.HEADER_PAYER in root["payment"]["headers"]
    # JSON-RPC errors
    assert _rpc(f"{base}/a2a/agents/translator-lite", "tasks/nope", {})["error"]["code"] == a2a.METHOD_NOT_FOUND
    assert _rpc(f"{base}/a2a/agents/translator-lite", "tasks/get", {"id": "task_x"})["error"]["code"] == a2a.TASK_NOT_FOUND
    bad = _rpc(f"{base}/a2a/agents/translator-lite", "message/send",
               {"message": {"kind": "message", "role": "user", "messageId": "m1", "parts": [{"kind": "data", "data": {"text": "x"}}]}})
    assert bad["error"]["code"] == a2a.INVALID_PARAMS and "target_lang" in bad["error"]["message"]


def test_unauthenticated_paid_task_is_unauthorized(stack):
    base = stack["market"].url
    orders = len(stack["hsp"].orders)
    msg = {"kind": "message", "role": "user", "messageId": "m1",
           "parts": [{"kind": "data", "data": {"text": "Hello", "target_lang": "ko"}}]}
    r = httpx.post(f"{base}/a2a/agents/translator-lite",
                   json={"jsonrpc": "2.0", "id": 1, "method": "message/send", "params": {"message": msg}}, timeout=60)
    assert r.status_code == 401 and r.headers.get("www-authenticate") == "Bearer"
    err = r.json()["error"]
    assert err["code"] == a2a.UNAUTHORIZED and "Bearer API token" in err["message"]
    assert len(stack["hsp"].orders) == orders                    # no HSP order was opened
    # a read-only token pays nothing either
    c, _, _ = _demo(stack)
    ro = c.post("/api/v1/me/tokens", json={"label": "a2a-ro", "scopes": ["read"]}).json()["token"]
    r2 = _rpc(f"{base}/a2a/agents/translator-lite", "message/send", {"message": msg},
              headers={"Authorization": f"Bearer {ro}"})
    assert r2["error"]["code"] == a2a.UNAUTHORIZED and len(stack["hsp"].orders) == orders


def test_x402_round_trip_paid_by_the_guard(stack):
    """message/send → input-required (payment-required: the HSP order) → the Spend Guard pays it on HSP →
    payment-submitted → completed, with a receipt that links the settlement transaction."""
    base = stack["market"].url
    c, me, auth = _demo(stack)
    events: list[dict] = []
    payer = GuardPayer(_guard(stack), me["wallet_id"], agent="a2a:demo", approval_wait_sec=0)
    client = a2a.A2AClient(base, headers=auth)

    out = asyncio.run(client.delegate(_card(base, "translator-lite"), {"text": "Hello", "target_lang": "ko"}, payer,
                                      on_event=events.append))
    task, required = out["task"], out["required"]
    assert required["x402Version"] == mp.X402_VERSION and required["accepts"][0]["scheme"] == mp.SCHEME
    assert required["resource"]["url"] == f"{base}/a2a/agents/translator-lite"
    ref = mp.hsp_ref(required)
    assert ref["merchant"] == TEAM and ref["payer"].lower() == me["wallet_address"].lower() and ref["flowId"]
    assert ref["network"] == "sepolia" and ref["paymentId"].startswith("inv_")
    assert task["status"]["state"] == "completed", task
    meta = a2a.status_metadata(task)
    assert meta[a2a.X402_STATUS] == a2a.PAYMENT_COMPLETED and meta[a2a.X402_RECEIPTS][0]["success"] is True
    rc = meta[a2a.META_RECEIPT]
    assert rc["txHash"].startswith("0x") and rc["verifyUrl"] == f"https://sepolia.etherscan.io/tx/{rc['txHash']}"
    assert rc["paymentId"] == ref["paymentId"] and rc["payer"].lower() == me["wallet_address"].lower()
    assert (a2a.artifact_data(task) or {})["result"]["translation"]
    steps = [(e["step"], e["status"]) for e in events]
    assert steps == [("mandate", "done"), ("guard", "running"), ("guard", "done"), ("sign", "done"), ("hsp", "done"),
                     ("result", "running"), ("result", "done")], steps
    # the task is stored for its account: tasks/get returns the final state, to the owner only
    got = _rpc(f"{base}/a2a/agents/translator-lite", "tasks/get", {"id": task["id"]}, headers=auth)["result"]
    assert got["status"]["state"] == "completed"
    assert _rpc(f"{base}/a2a/agents/translator-lite", "tasks/get", {"id": task["id"]})["error"]["code"] == a2a.TASK_NOT_FOUND
    again = _rpc(f"{base}/a2a/agents/translator-lite", "message/send", {"message": {
        "kind": "message", "role": "user", "messageId": "m2", "taskId": task["id"], "parts": [{"kind": "text", "text": "x"}],
        "metadata": {a2a.X402_STATUS: a2a.PAYMENT_SUBMITTED, a2a.X402_PAYLOAD: {}}}}, headers=auth)
    assert again["error"]["code"] == a2a.UNSUPPORTED_OPERATION
    # recorded on the A2A channel of the account history, decided on the a2a payment channel
    inv = next(i for i in c.get("/api/v1/me/invocations").json() if i["agent_id"] == "translator-lite" and i["client"] == "a2a")
    assert inv["status"] == "succeeded"
    assert any(d["channel"] == "a2a" for d in c.get("/api/v1/me/decisions", params={"channel": "a2a"}).json())


def test_guard_refusal_closes_the_task_unpaid(stack):
    base = stack["market"].url
    _, me, auth = _demo(stack)
    payer = GuardPayer(_guard(stack), me["wallet_id"], agent="a2a:demo", approval_wait_sec=0)
    before = _open_orders(stack, me["id"])
    out = asyncio.run(a2a.A2AClient(base, headers=auth).delegate(
        _card(base, "image-gen"), {"prompt": "a poster", "quality": "ultra"}, payer))
    assert out["pay"].status == mp.Codes.POLICY_BLOCKED            # $1.32 > per-tx $1.00: never signed
    assert "PER_TX_LIMIT" in {v["code"] for v in out["pay"].decision["violations"]}
    tid = out["task"]["id"]
    got = _rpc(f"{base}/a2a/agents/image-gen", "tasks/get", {"id": tid}, headers=auth)["result"]
    assert got["status"]["state"] == "canceled"
    assert a2a.status_metadata(got)[a2a.X402_STATUS] == a2a.PAYMENT_REJECTED
    assert _open_orders(stack, me["id"]) == before                  # the refused order is not left open


def test_cancel_before_payment_closes_the_order(stack):
    base = stack["market"].url
    _, me, auth = _demo(stack)
    before = _open_orders(stack, me["id"])
    msg = {"kind": "message", "role": "user", "messageId": "m1",
           "parts": [{"kind": "data", "data": {"text": "Cancel me", "target_lang": "ko"}}]}
    task = _rpc(f"{base}/a2a/agents/translator-lite", "message/send", {"message": msg}, headers=auth)["result"]
    assert task["status"]["state"] == "input-required"
    assert _open_orders(stack, me["id"]) == before + 1
    # another account cannot see or cancel it
    other = login(base, "provider", "provider1234")
    other_auth = {"Authorization": other.headers["Authorization"]}
    assert _rpc(f"{base}/a2a/agents/translator-lite", "tasks/cancel", {"id": task["id"]},
                headers=other_auth)["error"]["code"] == a2a.TASK_NOT_FOUND
    done = _rpc(f"{base}/a2a/agents/translator-lite", "tasks/cancel", {"id": task["id"]}, headers=auth)["result"]
    assert done["status"]["state"] == "canceled"
    assert _open_orders(stack, me["id"]) == before                  # the account's open-order count is not stuck
    inv_id = mp.hsp_ref(a2a.status_metadata(task)[a2a.X402_REQUIRED])["paymentId"]
    assert stack["app"].state.market.invocation(inv_id)["status"] == "expired"
    assert _rpc(f"{base}/a2a/agents/translator-lite", "tasks/cancel", {"id": task["id"]},
                headers=auth)["error"]["code"] == a2a.TASK_NOT_CANCELABLE


def test_market_pending_keeps_the_task_open_until_hsp_confirms(stack):
    """Market side: the payer paid (``paid``), but HSP does not yet report the payment under the team name, so
    the market answers payment_not_confirmed: the agent does not run, the task stays input-required /
    payment-pending, and the same payment is accepted once HSP confirms it."""
    base = stack["market"].url
    backend = stack["app"].state.backend
    _, me, auth = _demo(stack)
    events: list[dict] = []
    payer = GuardPayer(_guard(stack), me["wallet_id"], agent="a2a:demo", approval_wait_sec=0)
    wait, poll = backend.redeem_wait, backend.redeem_poll
    stack["hsp"].tamper["attribution"] = False
    backend.redeem_wait, backend.redeem_poll = 0.5, 0.1
    try:
        out = asyncio.run(a2a.A2AClient(base, headers=auth).delegate(
            _card(base, "translator-lite"), {"text": "Not confirmed yet", "target_lang": "ko"}, payer,
            on_event=events.append))
    finally:
        stack["hsp"].tamper.pop("attribution", None)
        backend.redeem_wait, backend.redeem_poll = wait, poll
    task = out["task"]
    meta = a2a.status_metadata(task)
    assert out["pay"].status == "paid"
    assert task["status"]["state"] == "input-required" and meta[a2a.X402_STATUS] == a2a.PAYMENT_PENDING
    assert meta[a2a.X402_ERROR] == mp.Codes.PAYMENT_PENDING and "do not pay again" in a2a.status_text(task)
    assert events[-1]["step"] == "result" and events[-1]["status"] == "unconfirmed"
    # the payment was submitted: the task can be neither canceled nor rejected now
    assert _rpc(f"{base}/a2a/agents/translator-lite", "tasks/cancel", {"id": task["id"]},
                headers=auth)["error"]["code"] == a2a.TASK_NOT_CANCELABLE
    # HSP confirms: the same payment is presented again and the agent runs once
    again = _rpc(f"{base}/a2a/agents/translator-lite", "message/send", {"message": {
        "kind": "message", "role": "user", "messageId": "m3", "taskId": task["id"], "parts": [{"kind": "text", "text": "again"}],
        "metadata": {a2a.X402_STATUS: a2a.PAYMENT_SUBMITTED, a2a.X402_PAYLOAD: out["pay"].payload}}}, headers=auth)["result"]
    assert again["status"]["state"] == "completed", again
    assert a2a.status_metadata(again)[a2a.META_RECEIPT]["txHash"].startswith("0x")


def test_external_self_custody_client_pays_with_its_own_key(stack):
    """An external agent with its own key and its owner's policy (account ``buyer``): the order is bound to its
    wallet, it pays through HSP itself under the policy, and the market runs the agent after HSP confirms."""
    base = stack["market"].url
    rail = stack["rail"]
    c = login(base, "buyer", "buyer1234")
    auth = {"Authorization": c.headers["Authorization"]}
    key, address = new_wallet()
    policy = AutoPolicy(max_usd=Decimal("0.10"), daily_usd=Decimal("1.00"), payees=frozenset({rail.pay_to.lower()}),
                        merchants=frozenset({TEAM}), payer=address.lower(),
                        servers=frozenset({rail.mcp_url.rstrip("/")}))
    payer = LocalKeyPayer(key, address, policy=policy, rail=rail, poll=0)
    events: list[dict] = []
    orders_before = len(stack["hsp"].orders)
    client = a2a.A2AClient(base, headers=auth)
    out = asyncio.run(client.delegate(_card(base, "translator-lite"), {"text": "Own key", "target_lang": "ko"}, payer,
                                      on_event=events.append))
    task = out["task"]
    assert mp.hsp_ref(out["required"])["payer"] == address                  # bound to the client's own wallet
    assert out["pay"].status == "paid", out["pay"].message
    assert task["status"]["state"] == "completed", task
    rc = a2a.status_metadata(task)[a2a.META_RECEIPT]
    assert rc["payer"].lower() == address.lower() and rc["txHash"].startswith("0x")
    assert stack["hsp"].submitted[-1]["from"].lower() == address.lower()
    assert ("sign", "done") in [(e["step"], e["status"]) for e in events]
    # the guard never saw it: a self-custody payment decides under its owner's policy only
    assert len(stack["hsp"].orders) == orders_before + 1
    # its policy refuses what is over its limit: the task is closed unpaid
    over = asyncio.run(client.delegate(_card(base, "image-gen"), {"prompt": "a poster", "quality": "ultra"}, payer))
    assert over["pay"].status == mp.Codes.POLICY_BLOCKED and "per-payment limit" in over["pay"].message
    assert over["task"]["status"]["state"] == "input-required"
    st = _rpc(f"{base}/a2a/agents/image-gen", "tasks/get", {"id": over["task"]["id"]}, headers=auth)["result"]
    assert st["status"]["state"] == "canceled"
    # the account is now bound to that wallet: another wallet's order is refused before HSP is asked
    msg = {"kind": "message", "role": "user", "messageId": "m9", "metadata": {a2a.META_PAYER: new_wallet()[1]},
           "parts": [{"kind": "data", "data": {"text": "x", "target_lang": "ko"}}]}
    wrong = _rpc(f"{base}/a2a/agents/translator-lite", "message/send", {"message": msg}, headers=auth)["result"]
    assert wrong["status"]["state"] == "failed"
    assert a2a.status_metadata(wrong)[a2a.X402_ERROR] == mp.Codes.PAYER_MISMATCH


def test_delego_over_a2a(stack):
    """An external agent calls Delego over A2A; Delego delegates to AgentPort over A2A and pays within its policy."""
    base = stack["market"].url
    card = httpx.get(f"{base}/a2a/delego/.well-known/agent-card.json").json()
    assert card["name"] == "Delego" and card["security"] == [{"bearer": []}] and card["url"] == f"{base}/a2a/delego"
    assert card["payment"]["rail"] == "hsp-mcp" and card["payment"]["network"] == "sepolia"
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
    assert data["delegations"][0]["verifyUrl"].startswith("https://sepolia.etherscan.io/tx/0x")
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


# ====================================================================== review round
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


def test_payer_side_payment_unconfirmed_is_redeemed_later(stack):
    """Payer side: the Spend Guard submitted the payment but HSP has not confirmed it within the guard's wait
    (execution_status unconfirmed → PayResult payment_unconfirmed). The client still presents the payment; the task
    stays payment-pending (Delego records payment_unconfirmed with the invocation id), and the same payment completes
    it once HSP confirms. Nothing is signed twice."""
    base = stack["market"].url
    backend = stack["app"].state.backend
    _, me, auth = _demo(stack)
    payer = GuardPayer(_guard(stack), me["wallet_id"], agent="a2a:demo", approval_wait_sec=0, timeout_sec=1)
    held, restore = _held_hsp(stack)
    wait, poll = backend.redeem_wait, backend.redeem_poll
    backend.redeem_wait, backend.redeem_poll = 0.5, 0.1
    signatures = len(stack["hsp"].signatures)
    try:
        out = asyncio.run(a2a.A2AClient(base, headers=auth).delegate(
            _card(base, "translator-lite"), {"text": "Slow testnet", "target_lang": "ko"}, payer))
        assert out["pay"].status == mp.Codes.PAYMENT_UNCONFIRMED and out["pay"].submitted
        assert out["pay"].decision["execution_status"] == "unconfirmed"
        task = out["task"]
        assert task["status"]["state"] == "input-required"
        assert a2a.status_metadata(task)[a2a.X402_STATUS] == a2a.PAYMENT_PENDING
        rec = record_from_task({"call_id": "c1"}, out)
        assert rec["status"] == "payment_unconfirmed" and rec["invocation_id"] == mp.hsp_ref(out["required"])["paymentId"]
        held["on"] = False
        again = None
        for i in range(10):
            again = _rpc(f"{base}/a2a/agents/translator-lite", "message/send", {"message": {
                "kind": "message", "role": "user", "messageId": f"m{i}", "taskId": task["id"],
                "parts": [{"kind": "text", "text": "again"}],
                "metadata": {a2a.X402_STATUS: a2a.PAYMENT_SUBMITTED, a2a.X402_PAYLOAD: out["pay"].payload}}},
                headers=auth)["result"]
            if again["status"]["state"] != "input-required":
                break
        assert again["status"]["state"] == "completed", again
    finally:
        restore()
        backend.redeem_wait, backend.redeem_poll = wait, poll
    assert len(stack["hsp"].signatures) == signatures + 1
    # the guard's own record follows HSP (its reconcile), which frees the wallet for the next payment
    guard, did = stack["app"].state.guard.guard, out["pay"].decision["decision_id"]
    end = time.time() + 20
    while time.time() < end and guard.decision_view(did)["execution_status"] != "executed":
        time.sleep(0.2)
    assert guard.decision_view(did)["execution_status"] == "executed"


class LostAnswerClient(a2a.A2AClient):
    """The payment-submitted request reaches the agent, but its answer is lost on the way back."""

    async def send(self, url, message, *, summary):
        out = await super().send(url, message, summary=summary)
        if (message.get("metadata") or {}).get(a2a.X402_STATUS) == a2a.PAYMENT_SUBMITTED:
            raise httpx.ReadTimeout("the answer was lost")
        return out


def test_a_lost_answer_after_paying_is_payment_unconfirmed_not_an_error(stack):
    base = stack["market"].url
    _, me, auth = _demo(stack)
    payer = GuardPayer(_guard(stack), me["wallet_id"], agent="a2a:demo", approval_wait_sec=0)
    events: list[dict] = []
    signatures = len(stack["hsp"].signatures)
    out = asyncio.run(LostAnswerClient(base, headers=auth).delegate(
        _card(base, "translator-lite"), {"text": "Lost on the way back", "target_lang": "ko"}, payer,
        on_event=events.append))
    assert out["pay"].status == "paid"
    task = out["task"]
    assert task["status"]["state"] == "input-required"
    assert a2a.status_metadata(task)[a2a.X402_STATUS] == a2a.PAYMENT_PENDING and "do not pay again" in a2a.status_text(task)
    assert events[-1]["step"] == "result" and events[-1]["status"] == "unconfirmed"
    rec = record_from_task({"call_id": "c2"}, out)
    inv = mp.hsp_ref(out["required"])["paymentId"]
    assert rec["status"] == "payment_unconfirmed" and rec["invocation_id"] == inv      # never a plain "error"
    # the agent did finish: the result is on the task
    got = _rpc(f"{base}/a2a/agents/translator-lite", "tasks/get", {"id": task["id"]}, headers=auth)["result"]
    assert got["status"]["state"] == "completed"
    assert len(stack["hsp"].signatures) == signatures + 1


def test_delego_history_counts_only_executed_refunds_as_refunded(stack):
    c, me, _ = _demo(stack)
    db = stack["app"].state.market.db
    sid = "chat_refund_view"
    db.insert("chat_sessions", {"id": sid, "user_id": me["id"], "title": "Refund view", "created_at": "2026-12-02T00:00:00Z",
                                "updated_at": "2026-12-02T00:00:00Z"})
    for call_id, refund in (("c_ref_sent", {"status": "unconfirmed", "tx_hash": "0x" + "33" * 32, "decision_id": "d1"}),
                            ("c_ref_done", {"status": "executed", "tx_hash": "0x" + "44" * 32, "decision_id": "d2"})):
        db.insert("chat_messages", {"session_id": sid, "role": "event", "content": "tool_result",
                                    "created_at": "2026-12-02T00:00:00Z",
                                    "data": json.dumps({"call_id": call_id, "status": "execution_failed", "refund": refund})})
    items = {i["id"]: i for i in c.get("/api/v1/delego/history").json()["items"]}
    assert items["c_ref_sent"]["refunded"] is False and items["c_ref_sent"]["refund"]["status"] == "unconfirmed"
    assert items["c_ref_done"]["refunded"] is True


def test_an_order_waiting_for_approval_stays_open(stack):
    """approval_required is not a refusal (a person may still approve and the guard then pays): the client does not
    send payment-rejected, the task stays input-required."""
    base = stack["market"].url
    c, me, auth = _demo(stack)
    payer = GuardPayer(_guard(stack), me["wallet_id"], agent="a2a:demo", approval_wait_sec=0)
    out = asyncio.run(a2a.A2AClient(base, headers=auth).delegate(
        _card(base, "image-gen"), {"prompt": "a lighthouse", "quality": "hd"}, payer))   # $0.088 > approval $0.08
    assert out["pay"].status == mp.Codes.APPROVAL_REQUIRED and not out["pay"].refused
    tid = out["task"]["id"]
    got = _rpc(f"{base}/a2a/agents/image-gen", "tasks/get", {"id": tid}, headers=auth)["result"]
    assert got["status"]["state"] == "input-required"
    assert a2a.status_metadata(got)[a2a.X402_STATUS] == a2a.PAYMENT_REQUIRED
    # clean up: the person says no, the client cancels the task
    assert c.post(f"/api/v1/me/approvals/{out['pay'].decision['approval_id']}/reject", json={"note": "t"}).status_code == 200
    assert _rpc(f"{base}/a2a/agents/image-gen", "tasks/cancel", {"id": tid}, headers=auth)["result"]["status"]["state"] == "canceled"
