"""A badly reviewed payment is kept back from the seller until the operator decides: refund the buyer or pay
the seller. The refund is sent once; a transfer whose outcome is not known is looked up, never sent again."""
from decimal import Decimal

from conftest import login, usdc
from hspkit.guard_client import ApprovalPending, GuardError, PaymentBlocked

CODE = "def run(input):\n    return {'echo': input.get('x')}\n"
STATE: dict = {}


def bad_call(reason: str = "A different value came back") -> dict:
    demo = STATE["demo"]
    res = demo.post("/api/v1/me/calls", json={"agent_id": STATE["echo"], "input": {"x": len(STATE)}, "wait": True}).json()
    assert res["status"] == "succeeded", res
    r = demo.post("/api/v1/me/reviews", json={"invocation_id": res["invocation_id"], "score": 1, "reason": reason})
    assert r.status_code == 201, r.text
    return {**res, "review_id": r.json()["id"]}


def payouts() -> dict:
    return STATE["provider"].get("/api/v1/provider/payouts").json()[0]


def decide(inv: str, action: str):
    return STATE["admin"].post(f"/api/v1/admin/disputes/{inv}/{action}")


def test_a_bad_review_puts_its_payment_in_front_of_the_operator(stack):
    base = stack["market"].url
    provider, demo, admin = login(base, "provider", "provider1234"), login(base), login(base, "admin", "admin1234")
    STATE.update(provider=provider, demo=demo, admin=admin)
    r = provider.post("/api/v1/agents", json={"kind": "python", "name": "Dispute Echo", "category": "Test", "code": CODE,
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
        raise PaymentBlocked("policy", 403, {"summary": "Daily limit exceeded", "decision_id": "dec_block"})

    market.rt.refund = blocked
    try:
        r = decide(inv, "refund")
        assert r.status_code == 403 and r.json()["dispute"]["status"] == "blocked" and "Daily limit" in r.json()["message"]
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
        r = decide(inv, "refund")  # broadcast, not yet in a block: not done until the chain shows it
        assert r.status_code == 202 and r.json()["dispute"]["status"] == "unconfirmed" and sent == [1]
        assert payouts()["disputed"] and decide(inv, "release").status_code == 409
        late = decide(inv, "not-sent")  # a transaction exists: nobody may declare it unsent and refund again
        assert late.status_code == 409 and late.json()["error"] == "refund_has_transaction"
        state.update(payment={"receipt": "included"})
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


def ledger(stack, inv: str) -> str:
    return stack["app"].state.market.db.one("SELECT status FROM ledger WHERE invocation_id = ?", (inv,))["status"]


def test_dropping_the_review_does_not_free_a_payment_whose_refund_is_out(stack):
    call, market = bad_call(), stack["app"].state.market
    inv, real_refund, real_get = call["invocation_id"], market.rt.refund, market.rt.guard.get_decision
    state = {"execution_status": "pending", "approval_id": "apr_2", "decision_id": "dec_drop"}

    async def pending(*a, **kw):
        raise ApprovalPending("approval", 202, {"decision_id": "dec_drop", "approval_id": "apr_2"})

    async def get_decision(decision_id):
        return dict(state)

    market.rt.refund, market.rt.guard.get_decision = pending, get_decision
    try:
        assert decide(inv, "refund").status_code == 202
        # the operator drops the review while a person still has to approve the refund in the guard
        assert STATE["admin"].post(f"/api/v1/admin/reviews/{call['review_id']}/drop").status_code == 200
        entries = market.db.query("SELECT id, net, invocation_id, created_at FROM ledger WHERE invocation_id = ?", (inv,))
        market.db.update("ledger", "invocation_id", inv, {"created_at": "2020-01-01T00:00:00Z"})  # long past any hold
        assert market.reputation.payable(payouts()["provider_id"], entries) == []  # the seller is still not paid
        assert inv in [d["invocation_id"] for d in payouts()["disputed"]]
        assert inv in [d["invocation_id"] for d in STATE["admin"].get("/api/v1/admin/disputes").json()]
        state.update(execution_status="executed", tx_hash="0x" + "ab" * 32, payment={"receipt": "included"})
        r = decide(inv, "refund")  # the approval came: the refund is followed to its end without the review
        assert r.status_code == 200 and r.json()["dispute"]["status"] == "done" and ledger(stack, inv) == "refunded"
    finally:
        market.rt.refund, market.rt.guard.get_decision = real_refund, real_get


def test_a_refund_the_guard_reports_as_failed_is_not_stuck(stack):
    inv, market = bad_call()["invocation_id"], stack["app"].state.market
    real, before = market.rt.refund, usdc(stack, STATE["wallet"])

    async def failed(*a, **kw):  # the guard answers 502 with its decision: the transfer failed, nothing went out
        raise GuardError("guard HTTP 502", 502, {"decision_id": "dec_fail", "execution_status": "failed", "error": "the sender has no gas"})

    market.rt.refund = failed
    try:
        r = decide(inv, "refund")
        assert r.status_code == 403 and r.json()["dispute"]["status"] == "blocked" and "gas" in r.json()["message"]
        assert r.json()["dispute"]["decision_id"] == "dec_fail"
    finally:
        market.rt.refund = real
    assert decide(inv, "refund").status_code == 200 and usdc(stack, STATE["wallet"]) > before  # tried again, it goes out


def test_the_operator_settles_a_refund_the_market_could_not_follow(stack):
    market = stack["app"].state.market
    real = market.rt.refund

    async def lost(*a, **kw):
        raise GuardError("guard unreachable: timeout")

    market.rt.refund = lost
    try:
        a, b = bad_call()["invocation_id"], bad_call()["invocation_id"]
        assert decide(a, "refund").status_code == 502 and decide(b, "refund").status_code == 502
    finally:
        market.rt.refund = real
    assert decide(a, "refund").status_code == 409 and decide(a, "release").status_code == 409  # nobody guesses
    r = decide(a, "not-sent")  # the operator looked: nothing went out, so both ways are open again
    assert r.status_code == 200 and r.json()["dispute"]["status"] == "blocked"
    assert decide(a, "refund").status_code == 200 and ledger(stack, a) == "refunded"
    r = decide(b, "sent")  # the operator looked: the buyer has the money
    assert r.status_code == 200 and r.json()["dispute"]["status"] == "done" and ledger(stack, b) == "refunded"
    assert market.invocation(b)["status"] == "refunded" and decide(b, "release").status_code == 409
    plain = bad_call()["invocation_id"]  # nothing is out for this one: there is nothing to assert about it
    assert decide(plain, "sent").status_code == 409 and decide(plain, "not-sent").status_code == 409
    assert decide(plain, "release").status_code == 200


def test_a_settlement_that_may_still_go_out_is_neither_sent_again_nor_refunded(stack):
    market, admin = stack["app"].state.market, STATE["admin"]
    inv = bad_call()["invocation_id"]
    assert decide(inv, "release").status_code == 200  # the seller is to be paid for this one
    market.db.update("ledger", "invocation_id", inv, {"created_at": "2020-01-01T00:00:00Z"})  # past the hold
    real_transfer, real_get, sent = market.rt.guard.transfer, market.rt.guard.get_decision, []
    state = {"execution_status": "pending", "approval_id": "apr_3", "decision_id": "dec_settle"}

    async def pending(*a, **kw):
        sent.append(kw.get("purpose"))
        raise ApprovalPending("approval", 202, {"decision_id": "dec_settle", "approval_id": "apr_3"})

    async def get_decision(decision_id):
        return dict(state)

    market.rt.guard.transfer, market.rt.guard.get_decision = pending, get_decision
    try:
        done = admin.post("/api/v1/settlements/run").json()
        mine = [s for s in done if s["provider_id"] == payouts()["provider_id"]]
        assert [s["status"] for s in mine] == ["approval"] and ledger(stack, inv) == "settling"
        n = len(sent)
        admin.post("/api/v1/settlements/run")  # still waiting for a person: not asked for a second time
        assert len(sent) == n and ledger(stack, inv) == "settling"
        state.update(execution_status="rejected")  # the person said no: the money is owed again
        admin.post("/api/v1/settlements/run")
        assert ledger(stack, inv) == "settling" and len(sent) == n + 1  # reconciled to unsettled, then asked for anew
        state.update(execution_status="executed", tx_hash="0x" + "ee" * 32)
        admin.post("/api/v1/settlements/run")
        assert ledger(stack, inv) == "settling"  # out, not yet in a block: "executed" alone is not "paid"
        state.update(payment={"receipt": "included"})
        admin.post("/api/v1/settlements/run")
        assert ledger(stack, inv) == "settled" and len(sent) == n + 1
    finally:
        market.rt.guard.transfer, market.rt.guard.get_decision = real_transfer, real_get
        market.db.execute("UPDATE ledger SET status = 'unsettled', settlement_id = NULL WHERE status = 'settling'")
        market.db.execute("UPDATE settlements SET status = 'rejected' WHERE status IN ('approval', 'unknown')")


def test_a_badly_reviewed_payment_waits_even_at_a_seller_without_a_hold(stack):
    rep, db = stack["app"].state.reputation, stack["app"].state.market.db
    platform = db.one("SELECT id FROM providers WHERE owner_user_id IS NULL")["id"]
    entries = [{"id": 1, "net": "0.01", "invocation_id": "inv_plat_ok", "created_at": "2020-01-01T00:00:00Z"},
               {"id": 2, "net": "0.01", "invocation_id": "inv_plat_bad", "created_at": "2020-01-01T00:00:00Z"}]
    assert rep.payable(platform, entries) == entries  # no hold for the platform's own providers
    db.insert("reviews", {"id": "rev_plat_bad", "invocation_id": "inv_plat_bad", "agent_id": "web-search",
                          "provider_id": platform, "user_id": "u", "payer": "0x" + "42" * 20, "amount": "0.01", "score": 1,
                          "reason": "It was wrong", "status": "recorded", "source": "human", "flags": "[]",
                          "created_at": "2020-01-02T00:00:00Z"})
    assert rep.payable(platform, entries) == entries[:1]  # ...but a bad review still puts its payment before the operator
    rep.note_dispute("inv_plat_bad", "release", "done", by="admin")
    assert rep.payable(platform, entries) == entries


def test_a_settlement_nobody_can_ask_about_is_settled_by_the_operator(stack):
    market, admin = stack["app"].state.market, STATE["admin"]
    real_transfer = market.rt.guard.transfer

    async def lost(*a, **kw):
        raise GuardError("guard unreachable: timeout")  # no decision id: there is nothing to look up later

    for action, final in (("not-sent", "unsettled"), ("sent", "settled")):
        inv = bad_call()["invocation_id"]
        assert decide(inv, "release").status_code == 200
        market.db.update("ledger", "invocation_id", inv, {"created_at": "2020-01-01T00:00:00Z"})
        market.rt.guard.transfer = lost
        try:
            done = [s for s in admin.post("/api/v1/settlements/run").json() if s["provider_id"] == payouts()["provider_id"]]
        finally:
            market.rt.guard.transfer = real_transfer
        assert [s["status"] for s in done] == ["unknown"] and ledger(stack, inv) == "settling"
        assert admin.post(f"/api/v1/admin/settlements/{done[0]['id']}/maybe").status_code == 400
        r = admin.post(f"/api/v1/admin/settlements/{done[0]['id']}/{action}")
        assert r.status_code == 200 and ledger(stack, inv) == final
        assert admin.post(f"/api/v1/admin/settlements/{done[0]['id']}/{action}").status_code == 409  # settled once
        market.db.update("ledger", "invocation_id", inv, {"status": "settled"})  # keep later tests' settlements clean


def test_a_settlement_whose_transaction_is_out_cannot_be_called_not_sent(stack):
    market, admin = stack["app"].state.market, STATE["admin"]
    inv = bad_call()["invocation_id"]
    assert decide(inv, "release").status_code == 200
    market.db.update("ledger", "invocation_id", inv, {"created_at": "2020-01-01T00:00:00Z"})
    real_transfer, real_get = market.rt.guard.transfer, market.rt.guard.get_decision
    out = {"execution_status": "executed", "tx_hash": "0x" + "dd" * 32, "decision_id": "dec_out",
           "payment": {"receipt": None}}  # the guard sent it; no block has it yet

    async def transfer(*a, **kw):
        return dict(out)

    async def get_decision(decision_id):
        return dict(out)

    market.rt.guard.transfer, market.rt.guard.get_decision = transfer, get_decision
    try:
        done = [s for s in admin.post("/api/v1/settlements/run").json() if s["provider_id"] == payouts()["provider_id"]]
        assert [s["status"] for s in done] == ["unconfirmed"] and ledger(stack, inv) == "settling"
        r = admin.post(f"/api/v1/admin/settlements/{done[0]['id']}/not-sent")  # it would be owed, and paid, again
        assert r.status_code == 409 and r.json()["error"] == "settlement_has_transaction"
        assert ledger(stack, inv) == "settling"
        assert admin.post(f"/api/v1/admin/settlements/{done[0]['id']}/sent").status_code == 200
        assert ledger(stack, inv) == "settled"
    finally:
        market.rt.guard.transfer, market.rt.guard.get_decision = real_transfer, real_get


def test_not_sent_is_the_guards_to_say_when_the_guard_has_a_record(stack):
    market, admin = stack["app"].state.market, STATE["admin"]
    inv = bad_call()["invocation_id"]
    assert decide(inv, "release").status_code == 200
    market.db.update("ledger", "invocation_id", inv, {"created_at": "2020-01-01T00:00:00Z"})
    real_transfer, real_get = market.rt.guard.transfer, market.rt.guard.get_decision
    state = {"execution_status": "executed", "tx_hash": "0x" + "cc" * 32, "decision_id": "dec_q"}

    async def silent(*a, **kw):  # the guard took the request, then its answer was lost
        raise GuardError("guard: no answer", 502, {"execution_status": "unknown", "decision_id": "dec_q"})

    async def get_decision(decision_id):
        return dict(state)

    market.rt.guard.transfer = silent
    try:
        done = [s for s in admin.post("/api/v1/settlements/run").json() if s["provider_id"] == payouts()["provider_id"]]
        assert [s["status"] for s in done] == ["unknown"] and ledger(stack, inv) == "settling"
        market.rt.guard.get_decision = get_decision
        url = f"/api/v1/admin/settlements/{done[0]['id']}/not-sent"
        r = admin.post(url)  # the operator thinks nothing went out; the guard's record says it did
        assert r.status_code == 409 and r.json()["error"] == "settlement_not_refused" and ledger(stack, inv) == "settling"
        state.update(execution_status="failed", tx_hash=None)  # the guard itself says it never went out
        assert admin.post(url).status_code == 200 and ledger(stack, inv) == "unsettled"
    finally:
        market.rt.guard.transfer, market.rt.guard.get_decision = real_transfer, real_get
        market.db.update("ledger", "invocation_id", inv, {"status": "settled"})  # keep later tests' settlements clean


def test_no_answer_from_the_guard_is_unknown_not_failed(stack):
    inv, market = bad_call()["invocation_id"], stack["app"].state.market
    real_refund, real_get = market.rt.refund, market.rt.guard.get_decision
    state = {"decision_id": "dec_silent", "execution_status": "unknown", "error": "No answer from the payment chain"}

    async def silent(*a, **kw):  # what the guard answers when the chain did not answer it
        raise GuardError("guard HTTP 502", 502, dict(state))

    async def get_decision(decision_id):
        return dict(state)

    market.rt.refund, market.rt.guard.get_decision = silent, get_decision
    try:
        r = decide(inv, "refund")
        assert r.status_code == 202 and r.json()["dispute"]["status"] == "unknown"
        assert decide(inv, "refund").status_code == 202 and decide(inv, "release").status_code == 409  # still unknown
        state.update(execution_status="executed", tx_hash="0x" + "bc" * 32, payment={"receipt": "included"})
        assert decide(inv, "refund").status_code == 200 and ledger(stack, inv) == "refunded"  # it had gone out after all
    finally:
        market.rt.refund, market.rt.guard.get_decision = real_refund, real_get



def test_a_refund_decided_after_the_orders_time_is_checked_on_the_chain(stack):
    """HSP stops answering about an order once its time is over, and a bad review usually comes later than that. The
    refund is then checked against the payment transaction on the payment chain, and still goes out once."""
    market, node, hsp = stack["app"].state.market, stack["chain"], stack["hsp"]
    late = bad_call("The answer was wrong, noticed a day later")
    inv = late["invocation_id"]
    order = market.rail.order(inv)
    hsp.timed_out.add(order["flow_id"])
    before = usdc(stack, STATE["wallet"])
    blocked = decide(inv, "refund")  # the chain does not show the payment (yet): nothing is sent
    assert blocked.status_code == 403 and "not a successful transaction" in blocked.json()["message"]
    assert usdc(stack, STATE["wallet"]) == before
    gross = Decimal(market.db.one("SELECT gross FROM ledger WHERE invocation_id = ?", (inv,))["gross"])
    treasury = STATE["demo"].get("/api/v1/system").json()["hsp"]["treasury"]
    node.record_transfer(order["tx_hash"], STATE["wallet"], treasury, int(gross * 1_000_000))  # HSP's settlement
    r = decide(inv, "refund")
    assert r.status_code == 200, r.text
    assert r.json()["dispute"]["status"] == "done" and usdc(stack, STATE["wallet"]) == before + gross
    again = decide(inv, "refund")  # asking twice does not pay twice
    assert again.status_code == 200 and usdc(stack, STATE["wallet"]) == before + gross
