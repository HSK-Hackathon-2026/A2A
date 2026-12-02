"""The buyer's spend policy can ask things of the seller: a minimum credit tier, a ceiling for sellers nobody has
reviewed yet, and a review record on-chain. The guard learns the seller's facts from the market's own records (the
item resolver), never from the paying client, and refuses before anything is signed."""
import asyncio
from types import SimpleNamespace

from conftest import login

CODE = "def run(input):\n    return {'echo': input.get('x')}\n"
RESOLVER = "0x" + "4e" * 20
STATE: dict = {}


def call(agent_id: str, x: int = 1) -> dict:
    inp = {"query": f"rules {x}"} if agent_id == "web-search" else {"x": x}
    return STATE["demo"].post("/api/v1/me/calls", json={"agent_id": agent_id, "input": inp, "wait": True}).json()


def codes(res: dict) -> set[str]:
    return {v["code"] for v in (res.get("decision") or {}).get("violations") or []}


def test_the_seller_facts_come_from_the_market(stack):
    base = stack["market"].url
    STATE.update(demo=login(base), provider=login(base, "provider", "provider1234"))
    r = STATE["provider"].post("/api/v1/agents", json={"kind": "python", "name": "Rule Echo", "category": "Test",
                                                       "code": CODE, "pricing": {"model": "per_call", "price": "0.05"},
                                                       "sample_input": {"x": 1}})
    assert r.status_code == 201, r.text
    STATE["echo"] = r.json()["agent"]["id"]
    ok = call(STATE["echo"])
    assert ok["status"] == "succeeded", ok
    facts = stack["app"].state.guard.guard
    resolved = asyncio.run(facts.resolve_item(ok["decision"]["flow_id"]))
    assert resolved["agent_id"] == STATE["echo"] and resolved["seller_tier"] == "NEW" and resolved["seller_reviews"] == 0
    assert resolved["seller_exempt"] is False and resolved["listed_price_usd"] == "0.05"
    assert "seller_onchain_reviews" not in resolved  # the buyer's policy does not ask for the chain
    platform = asyncio.run(facts.resolve_item(call("web-search")["decision"]["flow_id"]))
    assert platform["seller_exempt"] is True and "seller_tier" not in platform


def test_a_minimum_tier_refuses_a_new_seller_but_not_the_platform(stack):
    demo = STATE["demo"]
    assert demo.put("/api/v1/me/policy", json={"min_seller_tier": "bronze"}).json()["policy"]["min_seller_tier"] == "BRONZE"
    try:
        res = call(STATE["echo"], 2)
        assert res["status"] == "blocked" and "SELLER_TIER" in codes(res) and not res["decision"].get("signature")
        assert call("web-search")["status"] == "succeeded"  # the platform's own sellers are exempt
    finally:
        demo.put("/api/v1/me/policy", json={"min_seller_tier": None})


def test_a_ceiling_for_sellers_nobody_has_reviewed(stack):
    demo = STATE["demo"]
    demo.put("/api/v1/me/policy", json={"new_seller_max_usd": "0.01"})
    try:
        res = call(STATE["echo"], 3)
        assert res["status"] == "blocked" and "SELLER_NEW_CAP" in codes(res)
    finally:
        demo.put("/api/v1/me/policy", json={"new_seller_max_usd": None})
    assert call(STATE["echo"], 4)["status"] == "succeeded"


def test_an_onchain_review_record_is_read_from_the_review_chain(stack):
    demo, node, rep = STATE["demo"], stack["chain"], stack["app"].state.reputation
    payout = demo.get(f"/api/v1/agents/{STATE['echo']}").json()["provider"]["payout_address"]
    old = rep.attester
    # the review contract is played by the fake node (the market's attester only lends its node and address here)
    rep.attester = SimpleNamespace(rpc_url="https://node.test", resolver=RESOLVER, _transport=node.transport,
                                   network="hashkey-testnet", chain_id=133, schema_uid="0x" + "5c" * 32, explorer=None)
    demo.put("/api/v1/me/policy", json={"min_onchain_reviews": 2, "min_seller_score": "4.0"})
    try:
        res = call(STATE["echo"], 5)  # no contract answers at that address: the record cannot be read
        assert res["status"] == "blocked" and "SELLER_ONCHAIN" in codes(res), res
        node.resolver = RESOLVER
        node.reviews[payout.lower()] = (3, 460)  # three reviews on-chain, average 4.6
        assert call(STATE["echo"], 6)["status"] == "succeeded"
        node.reviews[payout.lower()] = (3, 300)  # average 3.0: below the buyer's minimum
        res = call(STATE["echo"], 7)
        assert res["status"] == "blocked" and "SELLER_ONCHAIN" in codes(res)
        node.reviews[payout.lower()] = (3, 460)
        node.resolver_version = "1.0.0"  # a contract whose reviews did not need the buyer: its record is not read
        res = call(STATE["echo"], 8)
        assert res["status"] == "blocked" and "SELLER_ONCHAIN" in codes(res)
    finally:
        rep.attester, node.resolver, node.resolver_version = old, "", "2.0.0"
        demo.put("/api/v1/me/policy", json={"min_onchain_reviews": 0, "min_seller_score": None})
