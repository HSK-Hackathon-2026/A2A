"""A market call paid through HSP's Agentic Payment MCP server (here: the in-process fake of it).

The market creates the order, the buyer pays it from its own wallet with the real payment code, and the seller's
agent runs only after HSP reports the payment of exactly that order. The review then names that payment.
"""
import asyncio

from agent_market.mcp_rail import McpRail
from conftest import login
from hspkit.hsp_mcp import HspMcpClient
from hspkit.hsp_mcp_checks import Expected
from hspkit.hsp_mcp_fake import FakeHspMcp
from hspkit.hsp_mcp_pay import pay_order
from hspkit.mandate import new_wallet, sign_typed_data
from hspkit.networks import find_token

CODE = "def run(input):\n    return {'echo': input.get('x')}\n"
TEAM, TREASURY = "Call of Agents", "0xCDd6c69e04C8FE14877102A201037DCda3AAe092"
STATE: dict = {}


def pay(flow: dict, key: str, payer: str) -> str:
    """The buyer's side: the same pay_order the runner script uses, against the fake server."""
    token = find_token("sepolia", "USDC")
    expected = Expected(merchant_name=flow["merchant_name"], pay_to=flow["pay_to"], amount_usd=flow["amount_usd"],
                        payer=payer, chain_id=token.chain_id, token=token.contract)

    async def run():
        client = HspMcpClient("https://fake.hsp/", transport=STATE["fake"].transport)
        try:
            return await pay_order(client, flow["flow_id"], expected, sign=lambda td: sign_typed_data(key, td),
                                   approve=lambda step, facts: True, poll=0)
        finally:
            await client.aclose()

    return asyncio.run(run()).outcome


def order(client, payer: str, x: int = 1, agent: str | None = None):
    return client.post(f"/api/v1/agents/{agent or STATE['echo']}/hsp-order", json={"input": {"x": x}, "payer": payer})


def redeem(client, invocation_id: str):
    return client.post(f"/api/v1/invocations/{invocation_id}/redeem")


def calls() -> int:
    return STATE["market"].agent_row(STATE["echo"])["calls"]


def test_off_until_the_operator_names_the_team_and_the_address(stack):
    base = stack["market"].url
    provider, demo = login(base, "provider", "provider1234"), login(base)
    market = stack["app"].state.market
    STATE.update(provider=provider, demo=demo, admin=login(base, "admin", "admin1234"), market=market)
    r = provider.post("/api/v1/agents", json={"kind": "python", "name": "Rail Echo", "category": "Test", "code": CODE,
                                              "pricing": {"model": "per_call", "price": "1.00"}, "sample_input": {"x": 1}})
    assert r.status_code == 201, r.text
    STATE["echo"] = r.json()["agent"]["id"]
    STATE["key"], STATE["payer"] = new_wallet()
    assert order(demo, STATE["payer"]).status_code == 409 and redeem(demo, "inv_x").status_code == 409
    fake = STATE["fake"] = FakeHspMcp()
    stack["app"].state.mcp_rail = McpRail(
        market.db, market, lambda: HspMcpClient("https://fake.hsp/", transport=fake.transport),
        merchant=TEAM, pay_to=TREASURY, token=find_token("sepolia", "USDC"))


def test_the_market_opens_the_order_and_serves_only_after_hsp_has_the_payment(stack):
    demo = STATE["demo"]
    assert order(demo, "0x1234").status_code == 400
    r = order(demo, STATE["payer"])
    flow = r.json()
    assert r.status_code == 402 and flow["rail"] == "hsp-mcp" and flow["merchant_name"] == TEAM and flow["pay_to"] == TREASURY
    assert flow["amount_usd"] == "1.10" and flow["chain_id"] == 11155111 and flow["flow_id"] in flow["pay_with"]
    before = calls()
    early = redeem(demo, flow["invocation_id"])
    assert early.status_code == 402 and early.json()["error"] == "payment_not_confirmed" and calls() == before
    assert redeem(STATE["provider"], flow["invocation_id"]).status_code == 404  # not this account's order
    assert pay(flow, STATE["key"], STATE["payer"]) == "settled"
    done = redeem(demo, flow["invocation_id"])
    assert done.status_code == 200, done.text
    body = done.json()
    assert body["result"] == {"echo": 1} and body["receipt"]["rail"] == "hsp-mcp" and body["receipt"]["payer"] == STATE["payer"]
    assert body["receipt"]["tx_hash"].startswith("0x") and len(body["receipt"]["tx_hash"]) == 66
    assert calls() == before + 1
    again = redeem(demo, flow["invocation_id"])  # asked twice: the stored result, the agent is not run again
    assert again.status_code == 200 and again.json()["result"] == {"echo": 1} and calls() == before + 1
    STATE["paid"] = body


def test_a_payment_that_is_not_exactly_this_order_does_not_run_the_agent(stack):
    demo, fake = STATE["demo"], STATE["fake"]
    other_key, other = new_wallet()
    flow = order(demo, STATE["payer"], 2).json()
    assert pay(flow, other_key, other) == "settled"  # someone else's wallet paid it, not the one the buyer named
    before = calls()
    r = redeem(demo, flow["invocation_id"])
    assert r.status_code == 402 and "wallet named in the order" in r.json()["message"] and calls() == before

    flow = order(demo, STATE["payer"], 3).json()
    assert pay(flow, STATE["key"], STATE["payer"]) == "settled"
    lies = [({"attribution": False}, "team name"), ({"payment": {"to_pay_address": "0x" + "99" * 20}}, "recipient address"),
            ({"payment": {"token_address": "0x" + "77" * 20}}, "token or chain"), ({"payment": {"chain": "eip155:1"}}, "token or chain"),
            ({"payment": {"usd_amount": "0.50"}}, "too low"), ({"payment": {"usd_amount": "abc"}}, "cannot be read"),
            ({"payment": {"amount": "0.50"}}, "too low"), ({"payment": {"amount": ""}}, "cannot be read"),  # what really moved
            ({"payment": {"tx_signature": ""}}, "transaction hash")]
    for tamper, word in lies:
        fake.tamper.update(tamper)
        try:
            r = redeem(demo, flow["invocation_id"])
        finally:
            fake.tamper.clear()
        assert r.status_code == 402 and word in r.json()["message"] and calls() == before, (tamper, r.text)
    fake.orders[flow["flow_id"]]["status"] = "payment-timeout"  # not a status we know as settled
    assert redeem(demo, flow["invocation_id"]).status_code == 402 and calls() == before
    fake.orders[flow["flow_id"]]["status"] = "payment-finalized"
    assert redeem(demo, flow["invocation_id"]).status_code == 200 and calls() == before + 1


def test_the_review_is_the_paying_wallets_and_names_that_payment(stack):
    demo, provider, rep = STATE["demo"], STATE["provider"], stack["app"].state.reputation
    inv = STATE["paid"]["invocation_id"]
    stranger = provider.post("/api/v1/me/reviews", json={"invocation_id": inv, "score": 5, "reason": "Good"})
    assert stranger.status_code == 403 and "REVIEW_NOT_PAYER" in {v["code"] for v in stranger.json()["violations"]}
    r = demo.post("/api/v1/me/reviews", json={"invocation_id": inv, "score": 5, "reason": "It returned the input as it was"})
    assert r.status_code == 201 and r.json()["status"] == "recorded", r.text
    row = rep.db.one("SELECT payer FROM reviews WHERE invocation_id = ?", (inv,))
    assert row["payer"].lower() == STATE["payer"].lower()  # the wallet that paid, not the account's market wallet
    noted = rep.db.one("SELECT * FROM review_attestations WHERE invocation_id = ?", (inv,))
    assert noted["payment_tx"] == STATE["paid"]["receipt"]["tx_hash"] and noted["payment_chain_id"] == 11155111
    assert noted["pay_to"] == TREASURY and noted["status"] == "unsigned"


def test_a_seller_cannot_buy_from_itself_and_an_account_pays_from_one_wallet(stack):
    provider, demo = STATE["provider"], STATE["demo"]
    _key, wallet = new_wallet()
    own = order(provider, wallet, 5)  # the sale would be paid out of the treasury while its price sits elsewhere
    assert own.status_code == 403 and own.json()["error"] == "own_agent"
    other = order(demo, wallet, 6)  # a second wallet for the same account would count as a second buyer
    assert other.status_code == 409 and other.json()["error"] == "payer_mismatch"
    assert order(STATE["admin"], STATE["payer"], 6).status_code == 409  # nor one wallet for two accounts
    assert order(demo, STATE["payer"].upper().replace("0X", "0x"), 6).status_code == 402  # the same wallet, any spelling


def test_unpaid_orders_are_limited_and_never_block_the_gateway_sweep(stack):
    demo, market, rail = STATE["demo"], STATE["market"], stack["app"].state.mcp_rail
    fake_calls = len([c for c in STATE["fake"].calls if c == "create_order"])
    made = []
    while True:
        r = order(demo, STATE["payer"], 100 + len(made))
        if r.status_code != 402:
            break
        made.append(r.json()["invocation_id"])
        assert len(made) < 20
    assert r.status_code == 429 and r.json()["error"] == "too_many_open_orders"
    assert len([c for c in STATE["fake"].calls if c == "create_order"]) == fake_calls + len(made)  # the refused one opened nothing
    market.db.execute("UPDATE invocations SET created_at = '2020-01-01T00:00:00Z' WHERE client = 'hsp-mcp' "
                      "AND status = 'payment_required'")
    assert stack["market"].url and STATE["admin"].post("/api/v1/admin/sweep-unredeemed", params={"older_than_sec": 0}).status_code in (200, 403)
    stale = market.db.query("SELECT id FROM invocations WHERE status = 'payment_required' AND created_at <= '2021-01-01' "
                            "AND COALESCE(client, '') != 'hsp-mcp'")
    assert stale == []  # the gateway sweep's window holds none of ours
    assert rail.expire_stale() >= len(made)  # past their time they stop counting as open
    assert order(demo, STATE["payer"], 999).status_code == 402
    flow_of = market.db.one("SELECT flow_id FROM mcp_orders WHERE invocation_id = ?", (made[0],))["flow_id"]
    late = {"flow_id": flow_of, "merchant_name": TEAM, "pay_to": TREASURY, "amount_usd": "1.10"}
    assert pay(late, STATE["key"], STATE["payer"]) == "settled"
    assert redeem(demo, made[0]).status_code == 200  # a payment that came after all is still honoured


def test_ceiling_applies_and_refunds_on_this_rail_are_left_to_the_operator(stack):
    demo, provider, admin = STATE["demo"], STATE["provider"], STATE["admin"]
    r = provider.post("/api/v1/agents", json={"kind": "python", "name": "Rail Pricey", "category": "Test", "code": CODE,
                                              "pricing": {"model": "per_call", "price": "2.00"}, "sample_input": {"x": 1}})
    over = order(demo, STATE["payer"], 1, r.json()["agent"]["id"])
    assert over.status_code == 403 and over.json()["code"] == "OVER_CREDIT_CAP"  # no HSP order is opened
    flow = order(demo, STATE["payer"], 9).json()
    assert pay(flow, STATE["key"], STATE["payer"]) == "settled" and redeem(demo, flow["invocation_id"]).status_code == 200
    bad = demo.post("/api/v1/me/reviews", json={"invocation_id": flow["invocation_id"], "score": 1, "reason": "The value is different"})
    assert bad.status_code == 201
    assert flow["invocation_id"] in [d["invocation_id"] for d in admin.get("/api/v1/admin/disputes").json()]
    inv, market = flow["invocation_id"], STATE["market"]
    ledger = lambda: market.db.one("SELECT status FROM ledger WHERE invocation_id = ?", (inv,))["status"]  # noqa: E731
    assert ledger() == "rail"  # the price is on Sepolia, not in the treasury settlements are paid from
    market.db.update("ledger", "invocation_id", inv, {"created_at": "2020-01-01T00:00:00Z"})
    admin.post("/api/v1/settlements/run")
    assert ledger() == "rail"  # so a settlement run does not pay it
    assert inv in [r["invocation_id"] for r in admin.get("/api/v1/admin/rail").json()]
    refund = admin.post(f"/api/v1/admin/disputes/{inv}/refund")
    assert refund.status_code == 409 and refund.json()["error"] == "not_refundable"  # the money is not in the guard's treasury
    assert admin.post(f"/api/v1/admin/disputes/{inv}/not-sent").status_code == 409
    done = admin.post(f"/api/v1/admin/disputes/{inv}/sent")  # the operator refunded the buyer by hand
    assert done.status_code == 200 and ledger() == "refunded"

    kept = STATE["paid"]["invocation_id"]  # a sale nobody complained about: paid out once its money is moved
    assert market.db.one("SELECT status FROM ledger WHERE invocation_id = ?", (kept,))["status"] == "rail"
    assert admin.post(f"/api/v1/admin/rail/{kept}/funded").status_code == 200
    assert market.db.one("SELECT status FROM ledger WHERE invocation_id = ?", (kept,))["status"] == "unsettled"
    assert admin.post(f"/api/v1/admin/rail/{kept}/funded").status_code == 409
    assert demo.get("/api/v1/admin/rail").status_code in (401, 403)


def test_naming_a_wallet_in_an_unpaid_order_does_not_take_it_from_its_owner(stack):
    rail, (key, wallet) = stack["app"].state.mcp_rail, new_wallet()
    squatter, owner = {"id": "u_squatter", "username": "squatter"}, {"id": "u_owner", "username": "owner"}

    def open_order(user, x, payer=wallet):
        return asyncio.run(rail.create(user, STATE["echo"], {"x": x}, payer))

    assert open_order(squatter, 1)[0] == 402  # an address is public: anyone can name it, and never pay
    status, flow = open_order(owner, 2)
    assert status == 402  # the owner is not locked out by that
    assert pay(flow, key, wallet) == "settled"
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
