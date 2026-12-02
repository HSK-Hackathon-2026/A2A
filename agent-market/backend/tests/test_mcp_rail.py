"""A market call paid through HSP's Agentic Payment MCP server (here: the in-process fake of it) by a self-custody
buyer: the market creates the order, the buyer pays it from its own wallet with the real payment code, and the
seller's agent runs only after HSP reports the payment of exactly that order. The review then names that payment.
The market's receiving address is its own custodial treasury (the default), so refunds go out by themselves."""
import asyncio
from decimal import Decimal

from conftest import TEAM, login, self_pay, usdc
from hspkit.mandate import new_wallet

CODE = "def run(input):\n    return {'echo': input.get('x')}\n"
FAIL = "def run(input):\n    raise ValueError('boom')\n"
STATE: dict = {}


def order(client, payer: str | None, x: int = 1, agent: str | None = None):
    body = {"input": {"x": x}}
    if payer is not None:
        body["payer"] = payer
    return client.post(f"/api/v1/agents/{agent or STATE['echo']}/hsp-order", json=body)


def redeem(client, invocation_id: str):
    return client.post(f"/api/v1/invocations/{invocation_id}/redeem")


def calls() -> int:
    return STATE["market"].agent_row(STATE["echo"])["calls"]


def test_the_rail_is_always_on_and_described_by_the_system_endpoint(stack):
    base = stack["market"].url
    provider, buyer = login(base, "provider", "provider1234"), login(base, "buyer", "buyer1234")
    market = stack["app"].state.market
    STATE.update(provider=provider, buyer=buyer, demo=login(base), admin=login(base, "admin", "admin1234"),
                 market=market)
    r = provider.post("/api/v1/agents", json={"kind": "python", "name": "Rail Echo", "category": "Test", "code": CODE,
                                              "pricing": {"model": "per_call", "price": "1.00"}, "sample_input": {"x": 1}})
    assert r.status_code == 201, r.text
    STATE["echo"] = r.json()["agent"]["id"]
    STATE["key"], STATE["payer"] = new_wallet()
    hsp = stack["app"].state.mcp_rail
    assert hsp.merchant == TEAM and hsp.pay_to == stack["rail"].pay_to
    system = buyer.get("/api/v1/system").json()["hsp"]
    assert system["rail"] == "hsp-mcp" and system["mode"] == "testnet" and system["treasury_custodial"] is True
    assert system["pay_to"] == system["treasury"] and system["auto_transfers"] is True


def test_the_market_opens_the_order_and_serves_only_after_hsp_has_the_payment(stack):
    buyer = STATE["buyer"]
    assert order(buyer, "0x1234").status_code == 400
    r = order(buyer, STATE["payer"])
    flow = r.json()
    assert r.status_code == 402 and flow["rail"] == "hsp-mcp" and flow["merchant_name"] == TEAM
    assert flow["pay_to"] == stack["rail"].pay_to and flow["payer"] == STATE["payer"]
    assert flow["amount_usd"] == "1.10" and flow["chain_id"] == 11155111 and flow["flow_id"] in flow["pay_with"]
    assert f"--payer {STATE['payer']}" in flow["pay_with"]  # the printed command pays from the wallet the order names
    before = calls()
    early = redeem(buyer, flow["invocation_id"])
    assert early.status_code == 402 and early.json()["error"] == "payment_not_confirmed" and calls() == before
    assert redeem(STATE["provider"], flow["invocation_id"]).status_code == 404  # not this account's order
    assert self_pay(stack, flow, STATE["key"], STATE["payer"]) == "settled"
    done = redeem(buyer, flow["invocation_id"])
    assert done.status_code == 200, done.text
    body = done.json()
    assert body["result"] == {"echo": 1} and body["receipt"]["rail"] == "hsp-mcp" and body["receipt"]["payer"] == STATE["payer"]
    assert body["receipt"]["tx_hash"].startswith("0x") and len(body["receipt"]["tx_hash"]) == 66
    assert body["receipt"]["explorer_url"].startswith("https://sepolia.etherscan.io/tx/")
    assert calls() == before + 1
    again = redeem(buyer, flow["invocation_id"])  # asked twice: the stored result, the agent is not run again
    assert again.status_code == 200 and again.json()["result"] == {"echo": 1} and calls() == before + 1
    entry = STATE["market"].db.one("SELECT status FROM ledger WHERE invocation_id = ?", (flow["invocation_id"],))
    assert entry["status"] == "unsettled"  # the money is in the custodial treasury: normal settlement pays it out
    STATE["paid"] = body


def test_invoke_takes_the_payer_from_the_header_and_redeems_with_the_payment_id(stack):
    buyer, eid = STATE["buyer"], STATE["echo"]
    r = buyer.post(f"/api/v1/agents/{eid}/invoke", json={"input": {"x": 42}}, headers={"X-Payer": STATE["payer"]})
    assert r.status_code == 402 and r.json()["payer"] == STATE["payer"]
    flow = r.json()
    assert self_pay(stack, flow, STATE["key"], STATE["payer"]) == "settled"
    res = buyer.post(f"/api/v1/agents/{eid}/invoke", json={"input": {"x": 42}}, headers={"X-HSP-Payment": flow["invocation_id"]})
    assert res.status_code == 200 and res.json()["result"] == {"echo": 42}
    inv = STATE["market"].invocation(flow["invocation_id"])
    assert inv["client"] == "api" and inv["user_id"]  # the channel is kept, not overwritten with the rail's name


def test_an_order_says_which_channel_it_came_from_for_history_only(stack):
    buyer = STATE["buyer"]
    web = buyer.post(f"/api/v1/agents/{STATE['echo']}/hsp-order",
                     json={"input": {"x": 7}, "payer": STATE["payer"], "client": "web"}).json()
    other = buyer.post(f"/api/v1/agents/{STATE['echo']}/hsp-order",
                       json={"input": {"x": 8}, "payer": STATE["payer"], "client": "<script>"}).json()
    plain = order(buyer, STATE["payer"], x=9).json()
    clients = {r["id"]: r["client"] for r in STATE["market"].db.query(
        "SELECT id, client FROM invocations WHERE id IN (?, ?, ?)",
        (web["invocation_id"], other["invocation_id"], plain["invocation_id"]))}
    assert clients == {web["invocation_id"]: "web", other["invocation_id"]: "api", plain["invocation_id"]: "api"}
    # unpaid: closed here so they do not count against the account's open-order cap in the tests that follow
    STATE["market"].db.execute("UPDATE invocations SET status = 'expired' WHERE id IN (?, ?, ?)",
                               (web["invocation_id"], other["invocation_id"], plain["invocation_id"]))


def test_a_payment_that_is_not_exactly_this_order_does_not_run_the_agent(stack):
    buyer, fake = STATE["buyer"], stack["hsp"]
    other_key, other = new_wallet()
    flow = order(buyer, STATE["payer"], 2).json()
    assert self_pay(stack, flow, other_key, other) == "settled"  # someone else's wallet paid it, not the one named
    before = calls()
    r = redeem(buyer, flow["invocation_id"])
    assert r.status_code == 402 and "wallet named in the order" in r.json()["message"] and calls() == before

    flow = order(buyer, STATE["payer"], 3).json()
    assert self_pay(stack, flow, STATE["key"], STATE["payer"]) == "settled"
    lies = [({"attribution": False}, "team name"), ({"payment": {"to_pay_address": "0x" + "99" * 20}}, "recipient address"),
            ({"payment": {"token_address": "0x" + "77" * 20}}, "token or chain"), ({"payment": {"chain": "eip155:1"}}, "token or chain"),
            ({"payment": {"usd_amount": "0.50"}}, "too low"), ({"payment": {"usd_amount": "abc"}}, "cannot be read"),
            ({"payment": {"amount": "0.50"}}, "too low"), ({"payment": {"amount": ""}}, "cannot be read"),  # what really moved
            ({"payment": {"tx_signature": ""}}, "transaction hash")]
    for tamper, word in lies:
        fake.tamper.update(tamper)
        try:
            r = redeem(buyer, flow["invocation_id"])
        finally:
            fake.tamper.clear()
        assert r.status_code == 402 and word in r.json()["message"] and calls() == before, (tamper, r.text)
    fake.orders[flow["flow_id"]]["status"] = "payment-timeout"  # not a status we know as settled
    assert redeem(buyer, flow["invocation_id"]).status_code == 402 and calls() == before
    fake.orders[flow["flow_id"]]["status"] = "payment-finalized"
    assert redeem(buyer, flow["invocation_id"]).status_code == 200 and calls() == before + 1


def test_hsp_unreachable_answers_502_and_changes_nothing(stack):
    buyer, fake = STATE["buyer"], stack["hsp"]
    fake.forbidden = True  # what HSP QA answers to an IP that is not allow-listed
    try:
        r = order(buyer, STATE["payer"], 7)
        assert r.status_code == 502 and r.json()["error"] == "hsp_unreachable"
        assert stack["app"].state.mcp_rail.reachable is False
        assert buyer.get("/api/v1/system").json()["hsp"]["reachable"] is False
    finally:
        fake.forbidden = False
    flow = order(buyer, STATE["payer"], 8).json()
    assert self_pay(stack, flow, STATE["key"], STATE["payer"]) == "settled"
    fake.forbidden = True
    try:  # paid, but HSP cannot be asked: not known, not refused, the agent does not run
        before = calls()
        r = redeem(buyer, flow["invocation_id"])
        assert r.status_code == 502 and r.json()["error"] == "hsp_unreachable" and calls() == before
    finally:
        fake.forbidden = False
    assert redeem(buyer, flow["invocation_id"]).status_code == 200


def test_the_review_is_the_paying_wallets_and_names_that_payment(stack):
    buyer, provider, rep = STATE["buyer"], STATE["provider"], stack["app"].state.reputation
    inv = STATE["paid"]["invocation_id"]
    stranger = provider.post("/api/v1/me/reviews", json={"invocation_id": inv, "score": 5, "reason": "Good"})
    assert stranger.status_code == 403 and "REVIEW_NOT_PAYER" in {v["code"] for v in stranger.json()["violations"]}
    r = buyer.post("/api/v1/me/reviews", json={"invocation_id": inv, "score": 5, "reason": "It returned the input as it was"})
    assert r.status_code == 201 and r.json()["status"] == "recorded", r.text
    row = rep.db.one("SELECT payer, source FROM reviews WHERE invocation_id = ?", (inv,))
    assert row["payer"].lower() == STATE["payer"].lower()  # the wallet that paid, not the account's market wallet
    noted = rep.db.one("SELECT * FROM review_attestations WHERE invocation_id = ?", (inv,))
    assert noted["payment_tx"] == STATE["paid"]["receipt"]["tx_hash"] and noted["payment_chain_id"] == 11155111
    assert noted["pay_to"] == stack["rail"].pay_to and noted["status"] == "unsigned"
    mine = buyer.get("/api/v1/me/reviews").json()
    assert [x["invocation_id"] for x in mine] == [inv] and mine[0]["agent_name"] == "Rail Echo"
    rows = {x["id"]: x for x in buyer.get("/api/v1/me/invocations").json()}
    assert rows[inv]["review"]["score"] == 5 and rows[inv]["review"]["status"] == "recorded"


def test_a_seller_cannot_buy_from_itself_and_an_account_pays_from_one_wallet(stack):
    provider, buyer = STATE["provider"], STATE["buyer"]
    _key, wallet = new_wallet()
    own = order(provider, wallet, 5)  # a seller paying itself would make its own sales and reviews
    assert own.status_code == 403 and own.json()["error"] == "own_agent"
    other = order(buyer, wallet, 6)  # a second wallet for the same account would count as a second buyer
    assert other.status_code == 409 and other.json()["error"] == "payer_mismatch"
    assert order(STATE["admin"], STATE["payer"], 6).status_code == 409  # nor one wallet for two accounts
    assert order(buyer, STATE["payer"].upper().replace("0X", "0x"), 6).status_code == 402  # the same wallet, any spelling
    no_payer = order(buyer, None, 6)  # without a payer the account's custodial wallet would pay: not its wallet
    assert no_payer.status_code == 409 and no_payer.json()["bound_payer"].lower() == STATE["payer"].lower()
    demo = order(STATE["demo"], wallet, 6)  # the web demo account is bound to its custodial wallet from the start
    assert demo.status_code == 409 and demo.json()["error"] == "payer_mismatch"


def test_unpaid_orders_are_limited_and_a_late_payment_is_still_honoured(stack):
    buyer, market, rail = STATE["buyer"], STATE["market"], stack["app"].state.mcp_rail
    fake_calls = len([c for c in stack["hsp"].calls if c == "create_order"])
    made = []
    while True:
        r = order(buyer, STATE["payer"], 100 + len(made))
        if r.status_code != 402:
            break
        made.append(r.json()["invocation_id"])
        assert len(made) < 20
    assert r.status_code == 429 and r.json()["error"] == "too_many_open_orders"
    assert len([c for c in stack["hsp"].calls if c == "create_order"]) == fake_calls + len(made)  # the refused one opened nothing
    market.db.execute("UPDATE invocations SET created_at = '2020-01-01T00:00:00Z' WHERE status = 'payment_required' "
                      "AND id IN (SELECT invocation_id FROM mcp_orders)")
    assert rail.expire_stale() >= len(made)  # past their time they stop counting as open
    assert order(buyer, STATE["payer"], 999).status_code == 402
    flow_of = market.db.one("SELECT flow_id FROM mcp_orders WHERE invocation_id = ?", (made[0],))["flow_id"]
    late = {"flow_id": flow_of, "merchant_name": TEAM, "pay_to": stack["rail"].pay_to, "amount_usd": "1.10"}
    assert self_pay(stack, late, STATE["key"], STATE["payer"]) == "settled"
    assert redeem(buyer, made[0]).status_code == 200  # a payment that came after all is still honoured


def test_a_paid_order_nobody_collects_is_refunded_by_the_sweep(stack):
    buyer, market = STATE["buyer"], STATE["market"]
    flow = order(buyer, STATE["payer"], 31).json()
    unpaid = order(buyer, STATE["payer"], 32).json()
    assert self_pay(stack, flow, STATE["key"], STATE["payer"]) == "settled"
    before = usdc(stack, STATE["payer"])
    market.db.execute("UPDATE invocations SET created_at = '2020-01-01T00:00:00Z' WHERE id IN (?, ?)",
                      (flow["invocation_id"], unpaid["invocation_id"]))
    market.db.execute("UPDATE mcp_orders SET expires_at = '2020-01-01T00:30:00Z' WHERE invocation_id = ?",
                      (unpaid["invocation_id"],))
    done = asyncio.run(market.sweep_unredeemed(0))
    mine = [d for d in done if d["invocation_id"] == flow["invocation_id"]]
    assert mine and mine[0]["refund"]["status"] == "executed" and mine[0]["refund"]["reason"] == "unredeemed"
    assert usdc(stack, STATE["payer"]) == before + Decimal("1.10")  # the whole payment, fee included
    inv = market.invocation(flow["invocation_id"])
    assert inv["status"] == "refunded" and inv["receipt"]["tx_hash"]
    late = redeem(buyer, flow["invocation_id"])  # too late now: refunded, the agent does not run
    assert late.status_code == 409 and late.json()["error"] == "not_collected"
    assert market.invocation(unpaid["invocation_id"])["status"] == "expired"
    assert asyncio.run(market.sweep_unredeemed(0)) == []  # nothing is refunded twice


def test_a_failed_run_is_refunded_to_the_self_custody_payer(stack):
    buyer, provider, market = STATE["buyer"], STATE["provider"], STATE["market"]
    r = provider.post("/api/v1/agents", json={"kind": "python", "name": "Rail Boom", "category": "Test", "code": FAIL,
                                              "pricing": {"model": "per_call", "price": "0.50"}, "sample_input": {"x": 1},
                                              "id": "rail-boom"})
    assert r.status_code == 400  # the sample run fails: such an agent cannot be listed
    ok = provider.post("/api/v1/agents", json={
        "kind": "python", "name": "Rail Flaky", "category": "Test", "pricing": {"model": "per_call", "price": "0.50"},
        "code": "def run(input):\n    if input.get('x') == 13:\n        raise ValueError('unlucky')\n    return {}\n",
        "sample_input": {"x": 1}})
    aid = ok.json()["agent"]["id"]
    flow = order(buyer, STATE["payer"], 13, aid).json()
    assert self_pay(stack, flow, STATE["key"], STATE["payer"]) == "settled"
    before = usdc(stack, STATE["payer"])
    res = redeem(buyer, flow["invocation_id"])
    assert res.status_code == 502 and res.json()["error"] == "agent_failed"
    refund = res.json()["refund"]
    assert refund["status"] == "executed" and refund["tx_hash"] and refund["amount"] == "0.55"
    assert usdc(stack, STATE["payer"]) == before + Decimal("0.55")
    assert market.invocation(flow["invocation_id"])["status"] == "refunded"
    assert flow["invocation_id"] not in [x["invocation_id"] for x in STATE["admin"].get("/api/v1/admin/rail").json()]


def test_naming_a_wallet_in_an_unpaid_order_does_not_take_it_from_its_owner(stack):
    rail, (key, wallet) = stack["app"].state.mcp_rail, new_wallet()
    squatter, owner = {"id": "u_squatter", "username": "squatter"}, {"id": "u_owner", "username": "owner"}

    def open_order(user, x, payer=wallet):
        return asyncio.run(rail.create(user, STATE["echo"], {"x": x}, payer))

    assert open_order(squatter, 1)[0] == 402  # an address is public: anyone can name it, and never pay
    status, flow = open_order(owner, 2)
    assert status == 402  # the owner is not locked out by that
    assert self_pay(stack, flow, key, wallet) == "settled"
    assert asyncio.run(rail.redeem(owner, flow["invocation_id"]))[0] == 200
    assert open_order(squatter, 3)[0] == 409  # it has paid for the owner's order: the wallet is the owner's now
    assert open_order(owner, 4)[0] == 402
    assert open_order(squatter, 5, new_wallet()[1])[0] == 409  # and an account stays with the wallet it named first


def test_two_orders_sent_at_once_cannot_name_two_wallets(stack):
    rail, racer = stack["app"].state.mcp_rail, {"id": "u_racer", "username": "racer"}

    async def both():
        return await asyncio.gather(rail.create(racer, STATE["echo"], {"x": 1}, new_wallet()[1]),
                                    rail.create(racer, STATE["echo"], {"x": 2}, new_wallet()[1]))

    assert sorted(status for status, _ in asyncio.run(both())) == [402, 409]  # the first to be read wins, at once
