"""The market's receiving address is one whose key it does not hold (``HSP_MCP_PAY_TO`` set to the team's own
address). Payments still work the same way; what changes is the money afterwards: a sale waits as "rail" until the
operator has moved its money to the treasury, failed runs and bad reviews are refunded by a person, and nothing is
paid out or sent back by the market itself."""
from conftest import EXTERNAL_PAY_TO, login, self_pay
from hspkit.mandate import new_wallet

PAY_TO = "external"
CODE = "def run(input):\n    if input.get('x') == 13:\n        raise ValueError('unlucky')\n    return {'echo': input.get('x')}\n"
STATE: dict = {}


def order(client, x: int, agent: str | None = None, payer: str | None = None):
    return client.post(f"/api/v1/agents/{agent or STATE['echo']}/hsp-order",
                       json={"input": {"x": x}, **({"payer": payer} if payer else {})})


def paid_call(x: int, agent: str | None = None):
    buyer = STATE["buyer"]
    flow = order(buyer, x, agent, STATE["payer"]).json()
    assert self_pay(STATE["stack"], flow, STATE["key"], STATE["payer"]) == "settled"
    return flow, buyer.post(f"/api/v1/invocations/{flow['invocation_id']}/redeem")


def ledger(inv: str) -> str:
    return STATE["market"].db.one("SELECT status FROM ledger WHERE invocation_id = ?", (inv,))["status"]


def test_the_receiving_address_is_not_custodial(stack):
    base = stack["market"].url
    STATE.update(stack=stack, market=stack["app"].state.market, provider=login(base, "provider", "provider1234"),
                 buyer=login(base, "buyer", "buyer1234"), demo=login(base), admin=login(base, "admin", "admin1234"))
    r = STATE["provider"].post("/api/v1/agents", json={"kind": "python", "name": "Ext Echo", "category": "Test",
                                                       "code": CODE, "pricing": {"model": "per_call", "price": "1.00"},
                                                       "sample_input": {"x": 1}})
    assert r.status_code == 201, r.text
    STATE["echo"] = r.json()["agent"]["id"]
    STATE["key"], STATE["payer"] = new_wallet()
    hsp = STATE["buyer"].get("/api/v1/system").json()["hsp"]
    assert hsp["pay_to"] == EXTERNAL_PAY_TO and hsp["treasury_custodial"] is False and hsp["auto_transfers"] is False
    assert hsp["treasury"] and hsp["treasury"] != EXTERNAL_PAY_TO  # the treasury settlements are paid from


def test_a_custodial_wallet_pays_the_external_address_too(stack):
    res = STATE["demo"].post("/api/v1/me/calls", json={"agent_id": "web-search", "input": {"query": "usdc"},
                                                         "wait": True}).json()
    assert res["status"] == "succeeded", res
    assert res["receipt"]["pay_to"] == EXTERNAL_PAY_TO and ledger(res["invocation_id"]) == "rail"


def test_ceiling_applies_and_refunds_are_left_to_the_operator(stack):
    demo, provider, admin = STATE["buyer"], STATE["provider"], STATE["admin"]
    r = provider.post("/api/v1/agents", json={"kind": "python", "name": "Ext Pricey", "category": "Test", "code": CODE,
                                              "pricing": {"model": "per_call", "price": "2.00"}, "sample_input": {"x": 1}})
    over = order(demo, 1, r.json()["agent"]["id"], STATE["payer"])
    assert over.status_code == 403 and over.json()["code"] == "OVER_CREDIT_CAP"  # no HSP order is opened
    kept, done = paid_call(8)
    assert done.status_code == 200
    flow, done = paid_call(9)
    assert done.status_code == 200
    bad = demo.post("/api/v1/me/reviews", json={"invocation_id": flow["invocation_id"], "score": 1,
                                                "reason": "The value is different"})
    assert bad.status_code == 201
    assert flow["invocation_id"] in [d["invocation_id"] for d in admin.get("/api/v1/admin/disputes").json()]
    inv, market = flow["invocation_id"], STATE["market"]
    assert ledger(inv) == "rail"  # the price is at the team's address, not in the treasury settlements are paid from
    market.db.update("ledger", "invocation_id", inv, {"created_at": "2020-01-01T00:00:00Z"})
    admin.post("/api/v1/settlements/run")
    assert ledger(inv) == "rail"  # so a settlement run does not pay it
    assert inv in [r["invocation_id"] for r in admin.get("/api/v1/admin/rail").json()]
    refund = admin.post(f"/api/v1/admin/disputes/{inv}/refund")
    assert refund.status_code == 409 and refund.json()["error"] == "not_refundable"  # the market cannot send it back
    assert admin.post(f"/api/v1/admin/disputes/{inv}/not-sent").status_code == 409
    sent = admin.post(f"/api/v1/admin/disputes/{inv}/sent")  # the operator refunded the buyer by hand
    assert sent.status_code == 200 and ledger(inv) == "refunded"

    k = kept["invocation_id"]  # a sale nobody complained about: paid out once its money is moved
    assert ledger(k) == "rail"
    assert admin.post(f"/api/v1/admin/rail/{k}/funded").status_code == 200 and ledger(k) == "unsettled"
    assert admin.post(f"/api/v1/admin/rail/{k}/funded").status_code == 409
    assert STATE["demo"].get("/api/v1/admin/rail").status_code in (401, 403)


def test_a_failed_run_is_queued_for_the_operator_not_refunded(stack):
    flow, res = paid_call(13)
    assert res.status_code == 502 and res.json()["refund"]["status"] == "manual"
    inv = STATE["market"].invocation(flow["invocation_id"])
    assert inv["status"] == "failed" and inv["refund"]["reason"] == "agent_failed"
    queue = {r["invocation_id"]: r for r in STATE["admin"].get("/api/v1/admin/rail").json()}
    assert queue[flow["invocation_id"]]["call_status"] == "failed" and queue[flow["invocation_id"]]["refund"]["status"] == "manual"
    # the operator sends the refund by hand from the receiving address, then says so: once, and the call leaves the queue
    admin, inv_id, tx = STATE["admin"], flow["invocation_id"], "0x" + "ab" * 32
    assert STATE["demo"].post(f"/api/v1/admin/rail/{inv_id}/refunded", json={"tx_hash": tx}).status_code in (401, 403)
    assert admin.post(f"/api/v1/admin/rail/{inv_id}/refunded", json={"tx_hash": "0x12"}).status_code == 400
    done = admin.post(f"/api/v1/admin/rail/{inv_id}/refunded", json={"tx_hash": tx})
    assert done.status_code == 200, done.text
    refund = done.json()["refund"]
    assert refund["status"] == "executed" and refund["manual"] is True and refund["tx_hash"] == tx
    assert refund["explorer_url"] == f"https://sepolia.etherscan.io/tx/{tx}" and refund["reason"] == "agent_failed"
    inv = STATE["market"].invocation(inv_id)
    assert inv["status"] == "refunded" and inv["refund"]["manual"] is True
    assert inv_id not in [r["invocation_id"] for r in admin.get("/api/v1/admin/rail").json()]
    again = admin.post(f"/api/v1/admin/rail/{inv_id}/refunded", json={})
    assert again.status_code == 409 and again.json()["error"] == "already_refunded"
    assert admin.post("/api/v1/admin/rail/inv_nope/refunded").status_code == 404


def test_a_refund_on_its_way_cannot_be_marked_as_sent_by_hand(stack):
    """While an automatic refund is being sent the call says "failed" and its refund "sending". Marking it as sent by
    hand then would refund twice, so that is refused until no automatic transfer for it can still arrive."""
    from hspkit.db import dumps
    from hspkit.util import iso, now

    flow, res = paid_call(13)
    assert res.status_code == 502
    market, admin, inv = STATE["market"], STATE["admin"], flow["invocation_id"]
    mark = f"/api/v1/admin/rail/{inv}/refunded"
    for state in ({"status": "sending", "amount": "0.01", "reason": "agent_failed"}, None):  # None: never written
        market.db.update("invocations", "id", inv, {"refund": dumps(state) if state else None, "completed_at": iso(now())})
        early = admin.post(mark, json={"tx_hash": "0x" + "cd" * 32})
        assert early.status_code == 409 and early.json()["error"] == "not_a_manual_refund"
    from datetime import timedelta
    market.db.update("invocations", "id", inv, {"completed_at": iso(now() - timedelta(minutes=21))})
    late = admin.post(mark, json={"tx_hash": "0x" + "cd" * 32})  # the sender is long gone: the operator's now
    assert late.status_code == 200 and late.json()["refund"]["manual"] is True


def test_a_funded_sale_with_a_bad_review_is_refunded_by_hand(stack):
    """The operator moved a sale's money to the treasury ("funded"), then the buyer complains. The market still
    cannot send it back (the guard's refund must come from the receiving address), so the operator refunds by hand
    and records it."""
    admin, buyer = STATE["admin"], STATE["buyer"]
    flow, done = paid_call(21)
    inv = flow["invocation_id"]
    assert done.status_code == 200 and ledger(inv) == "rail"
    assert admin.post(f"/api/v1/admin/rail/{inv}/funded").status_code == 200 and ledger(inv) == "unsettled"
    assert buyer.post("/api/v1/me/reviews", json={"invocation_id": inv, "score": 1,
                                                  "reason": "Wrong answer"}).status_code == 201
    refund = admin.post(f"/api/v1/admin/disputes/{inv}/refund")
    assert refund.status_code == 409 and refund.json()["error"] == "not_refundable"
    assert admin.post(f"/api/v1/admin/disputes/{inv}/refund").status_code == 409  # asking again changes nothing
    sent = admin.post(f"/api/v1/admin/disputes/{inv}/sent")
    assert sent.status_code == 200, sent.text
    assert ledger(inv) == "refunded" and STATE["market"].invocation(inv)["status"] == "refunded"
    assert admin.post(f"/api/v1/admin/disputes/{inv}/sent").status_code == 409  # resolved once
