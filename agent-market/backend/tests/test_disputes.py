"""A badly reviewed payment is kept back from the seller until the operator decides: refund the buyer or pay
the seller. The refund is sent once; a transfer whose outcome is not known is looked up, never sent again."""
from decimal import Decimal

import httpx
from conftest import login
from hspkit.guard_client import ApprovalPending, GuardError, PaymentBlocked

CODE = "def run(input):\n    return {'echo': input.get('x')}\n"
STATE: dict = {}


def usdc(stack, address: str) -> Decimal:
    bal = httpx.get(f"{stack['gw'].url}/sandbox/balances/{address}").json()["balances"]
    return next((Decimal(b["balance"]) for b in bal if b["coin"] == "USDC"), Decimal(0))


def bad_call(reason: str = "입력과 다른 값이 왔다") -> dict:
    demo = STATE["demo"]
    res = demo.post("/api/v1/me/calls", json={"agent_id": STATE["echo"], "input": {"x": len(STATE)}, "wait": True}).json()
    assert res["status"] == "succeeded", res
    r = demo.post("/api/v1/me/reviews", json={"invocation_id": res["invocation_id"], "score": 1, "reason": reason})
    assert r.status_code == 201, r.text
    return res


def payouts() -> dict:
    return STATE["provider"].get("/api/v1/provider/payouts").json()[0]


def decide(inv: str, action: str):
    return STATE["admin"].post(f"/api/v1/admin/disputes/{inv}/{action}")


def test_a_bad_review_puts_its_payment_in_front_of_the_operator(stack):
    base = stack["market"].url
    provider, demo, admin = login(base, "provider", "provider1234"), login(base), login(base, "admin", "admin1234")
    STATE.update(provider=provider, demo=demo, admin=admin)
    r = provider.post("/api/v1/agents", json={"kind": "python", "name": "Dispute Echo", "category": "테스트", "code": CODE,
                                              "pricing": {"model": "per_call", "price": "0.05"}, "sample_input": {"x": 1}})
    assert r.status_code == 201, r.text
    STATE["echo"] = r.json()["agent"]["id"]
    STATE["wallet"] = demo.get("/api/v1/auth/me").json()["user"]["wallet_address"]
    good = demo.post("/api/v1/me/calls", json={"agent_id": STATE["echo"], "input": {"x": 0}, "wait": True}).json()
    STATE["good"] = good["invocation_id"]
    first = bad_call()
    STATE["first"] = first["invocation_id"]
    plan = payouts()
    assert [d["invocation_id"] for d in plan["disputed"]] == [first["invocation_id"]] and plan["disputed"][0]["refund"] is None
    listed = admin.get("/api/v1/admin/disputes").json()
    assert [(d["invocation_id"], d["score"], d["dispute_status"]) for d in listed] == [(first["invocation_id"], 1, None)]
    assert Decimal(listed[0]["refund_usd"]) > Decimal(listed[0]["net"]) == Decimal("0.05")  # the buyer paid the fee too
    for outsider in (demo, provider):  # only the operator sees and decides
        assert outsider.get("/api/v1/admin/disputes").status_code in (401, 403)
        assert outsider.post(f"/api/v1/admin/disputes/{first['invocation_id']}/refund").status_code in (401, 403)
    assert decide(STATE["good"], "refund").status_code == 404  # no bad review, no dispute
    assert decide(STATE["good"], "release").status_code == 404
    assert decide(first["invocation_id"], "burn").status_code == 400


def test_refund_returns_the_whole_payment_once_and_voids_the_sellers_entry(stack):
    inv, market = STATE["first"], stack["app"].state.market
    before = usdc(stack, STATE["wallet"])
    gross = Decimal(market.db.one("SELECT gross FROM ledger WHERE invocation_id = ?", (inv,))["gross"])
    r = decide(inv, "refund")
    assert r.status_code == 200, r.text
    assert r.json()["dispute"]["status"] == "done" and r.json()["refund"]["reason"] == "bad_review"
    assert usdc(stack, STATE["wallet"]) == before + gross
    assert market.db.one("SELECT status FROM ledger WHERE invocation_id = ?", (inv,))["status"] == "refunded"
    assert market.invocation(inv)["status"] == "refunded"
    again = decide(inv, "refund")  # asking twice does not pay twice
    assert again.status_code == 200 and usdc(stack, STATE["wallet"]) == before + gross
    assert decide(inv, "release").status_code == 409  # the money is gone: the seller cannot have it too
    assert payouts()["disputed"] == [] and STATE["admin"].get("/api/v1/admin/disputes").json() == []
    STATE["admin"].post("/api/v1/settlements/run")  # a settlement run leaves a refunded entry alone
    assert market.db.one("SELECT status FROM ledger WHERE invocation_id = ?", (inv,))["status"] == "refunded"
    # the review stands: the buyer did pay and the answer was bad
    assert [x["score"] for x in STATE["demo"].get(f"/api/v1/agents/{STATE['echo']}/reviews").json()["reviews"]] == [1]


def test_release_pays_the_seller_under_the_normal_hold_and_the_review_still_counts(stack):
    inv = bad_call()["invocation_id"]
    assert [d["invocation_id"] for d in payouts()["disputed"]] == [inv]
    r = decide(inv, "release")
    assert r.status_code == 200 and (r.json()["decision"], r.json()["status"]) == ("release", "done")
    plan = payouts()
    assert plan["disputed"] == [] and inv in [h["invocation_id"] for h in plan["held"]]  # a NEW seller: a day's hold
    assert decide(inv, "refund").status_code == 409 and decide(inv, "release").status_code == 200
    assert STATE["admin"].get("/api/v1/admin/disputes").json() == []
    assert plan["credit"]["counted"] == 2  # both bad reviews count for credit


def test_a_refund_the_guard_refuses_can_be_tried_again_or_released(stack):
    inv, market = bad_call()["invocation_id"], stack["app"].state.market
    real, before = market.rt.refund, usdc(stack, STATE["wallet"])

    async def blocked(*a, **kw):
        raise PaymentBlocked("policy", 403, {"summary": "일일 한도 초과", "decision_id": "dec_block"})

    market.rt.refund = blocked
    try:
        r = decide(inv, "refund")
        assert r.status_code == 403 and r.json()["dispute"]["status"] == "blocked" and "한도" in r.json()["message"]
        assert payouts()["disputed"][0]["refund"] == "blocked" and usdc(stack, STATE["wallet"]) == before
    finally:
        market.rt.refund = real
    r = decide(inv, "refund")  # nothing was sent the first time, so this one goes out
    assert r.status_code == 200 and usdc(stack, STATE["wallet"]) > before


def test_a_refund_without_an_answer_is_looked_up_not_sent_again(stack):
    inv, market = bad_call()["invocation_id"], stack["app"].state.market
    real_refund, real_get, before = market.rt.refund, market.rt.guard.get_decision, usdc(stack, STATE["wallet"])
    sent: list[int] = []

    async def pending(*a, **kw):
        sent.append(1)
        raise ApprovalPending("approval", 202, {"decision_id": "dec_wait", "approval_id": "apr_1"})

    async def lost(*a, **kw):
        sent.append(1)
        raise GuardError("guard unreachable: timeout")

    state = {"execution_status": "pending", "approval_id": "apr_1", "decision_id": "dec_wait"}

    async def get_decision(decision_id):
        assert decision_id == "dec_wait"
        return dict(state)

    market.rt.refund, market.rt.guard.get_decision = pending, get_decision
    try:
        r = decide(inv, "refund")
        assert r.status_code == 202 and r.json()["dispute"]["status"] == "approval" and sent == [1]
        assert decide(inv, "refund").status_code == 202 and sent == [1]  # still waiting for a person: nothing new sent
        assert decide(inv, "release").status_code == 409  # it may still go out: the seller cannot be paid as well
        state.update(execution_status="executed", tx_hash="0x" + "cd" * 32)
        r = decide(inv, "refund")  # the approval came: the refund is recorded from the guard's record
        assert r.status_code == 200 and r.json()["dispute"]["status"] == "done" and sent == [1]
        assert market.db.one("SELECT status FROM ledger WHERE invocation_id = ?", (inv,))["status"] == "refunded"

        other = bad_call()["invocation_id"]
        market.rt.refund = lost
        r = decide(other, "refund")
        assert r.status_code == 502 and r.json()["dispute"]["status"] == "unknown" and sent == [1, 1]
        again = decide(other, "refund")  # no decision id to look at: a person has to, we do not send blind
        assert again.status_code == 409 and again.json()["error"] == "refund_unknown" and sent == [1, 1]
        assert decide(other, "release").status_code == 409
    finally:
        market.rt.refund, market.rt.guard.get_decision = real_refund, real_get
    assert usdc(stack, STATE["wallet"]) < before  # this test's two paid calls; no refund went out through the fakes


def test_a_payment_already_paid_to_the_seller_is_not_refunded_from_here(stack):
    inv, market = bad_call()["invocation_id"], stack["app"].state.market
    market.db.update("ledger", "invocation_id", inv, {"status": "settled"})
    r = decide(inv, "refund")
    assert r.status_code == 409 and r.json()["error"] == "already_settled"
    assert decide(inv, "release").status_code == 409
