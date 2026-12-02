"""The demo's seller agents: what each one answers, that the sandbox accepts them, and how they sit in the market
(tiers from the labelled history, the price ceiling on the pricey newcomer, the two chain-data endpoints)."""
import asyncio
import importlib.util
import json
import os
import time
from pathlib import Path

import httpx
import pytest
from agent_market.demo_sellers import FEEDS, SECRET, SELLERS, ChainData
from agent_market.sandbox_runner import check_code, run_python_agent
from conftest import login
from eth_utils import keccak, to_checksum_address
from hspkit.hmac_auth import hmac_hex

EXAMPLES = Path(__file__).resolve().parents[2] / "examples" / "agents"
NOW = 1_796_091_080
PERMIT2 = "0x000000000022D473030F116dDEE9F6B43aC78BA3"
TREASURY, PAYER = "0xCDd6c69e04C8FE14877102A201037DCda3AAe092", "0xA6D261FE3cb2F4f015A3c8B9BcF0A5BCc03bdc10"


def load(name: str):
    spec = importlib.util.spec_from_file_location(name, EXAMPLES / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def transfer(**message) -> dict:
    return {"primaryType": "TransferWithAuthorization",
            "domain": {"name": "USDC", "version": "2", "chainId": 11155111,
                       "verifyingContract": "0x1c7D4B196Cb0C7B01d743Fbc6116a902379C7238"},
            "message": {"from": PAYER, "to": TREASURY, "value": "1000201", "validAfter": "0",
                        "validBefore": str(NOW + 3600), "nonce": "0x" + "ab" * 32, **message}}


def permit2(amount: int, deadline: int, contract: str = PERMIT2) -> dict:
    return {"primaryType": "PermitTransferFrom", "domain": {"name": "Permit2", "chainId": 133, "verifyingContract": contract},
            "message": {"permitted": {"token": "0x8FE3cB719Ee4410E236Cd6b72ab1fCDC06eF53c6", "amount": str(amount)},
                        "spender": TREASURY, "nonce": "1", "deadline": str(deadline)}}


def codes(out: dict) -> set[str]:
    return {r["code"] for r in out["risks"]}


def test_every_demo_agent_passes_the_code_policy_and_runs_its_sample_in_the_sandbox():
    for seller in SELLERS:
        for a in seller["agents"]:
            if a.get("endpoint"):
                continue
            code = (EXAMPLES / a["file"]).read_text(encoding="utf-8")
            assert check_code(code) == [], a["id"]
            out = asyncio.run(run_python_agent(code, a["sample"]))
            assert out["ok"], (a["id"], out)
    assert all((EXAMPLES / a["file"]).read_text(encoding="utf-8").startswith('"""[demo]')
               for s in SELLERS if s.get("fixture") for a in s["agents"])  # fixtures say what they are


def test_sign_explainer_says_who_gets_how_much_until_when():
    run = load("sign_explainer").run
    out = run({"typed_data": transfer(), "now": NOW, "expected_to": TREASURY, "expected_amount": "1000201"})
    assert (out["kind"], out["verdict"], out["risks"]) == ("EIP-3009 TransferWithAuthorization", "ok", [])
    bare = run({"typed_data": transfer(), "now": NOW})  # nothing to compare with: said so, not passed off as checked
    assert bare["verdict"] == "ok" and codes(bare) == {"NOT_COMPARED"}
    assert (out["payer"], out["receiver"], out["amount"], out["seconds_left"]) == (PAYER.lower(), TREASURY.lower(), "1.000201", 3600)
    assert out["valid_until"] == "2026-12-01T03:11:20Z" and out["chain_id"] == 11155111
    assert codes(run({"typed_data": transfer(), "now": NOW - 7200})) == {"LONG_VALIDITY", "NOT_COMPARED"}
    assert codes(run({"typed_data": transfer(), "now": NOW + 7200})) == {"EXPIRED", "NOT_COMPARED"}
    swapped = run({"typed_data": transfer(to="0x" + "66" * 20), "now": NOW, "expected_to": TREASURY, "expected_amount": "1000000"})
    assert swapped["verdict"] == "danger" and codes(swapped) == {"RECEIVER_MISMATCH", "AMOUNT_MISMATCH"}


def test_sign_explainer_flags_what_drains_a_wallet():
    run = load("sign_explainer").run
    unlimited = run({"typed_data": permit2(2 ** 256 - 1, NOW + 400 * 86400), "now": NOW})
    assert unlimited["verdict"] == "danger" and unlimited["amount"] == "unlimited"
    assert codes(unlimited) == {"UNLIMITED_AMOUNT", "VERY_LONG_VALIDITY", "UNKNOWN_SPENDER"}
    modest = run({"typed_data": permit2(1_000_000, NOW + 300), "now": NOW, "known_spenders": [TREASURY]})
    assert (modest["verdict"], modest["risks"]) == ("ok", [])
    assert run({"typed_data": permit2(1_000_000, NOW + 300), "now": NOW})["verdict"] == "caution"
    assert "FAKE_PERMIT2" in codes(run({"typed_data": permit2(1, NOW + 300, "0x" + "12" * 20), "now": NOW}))
    unknown = run({"typed_data": {"primaryType": "SetApprovalForAll", "domain": {}, "message": {}}, "now": NOW})
    assert unknown["verdict"] == "danger" and codes(unknown) == {"UNKNOWN_TYPE"}
    assert run({"typed_data": "sign this", "now": NOW})["verdict"] == "danger"
    batch = run({"items": [transfer(), permit2(2 ** 256 - 1, NOW + 300), {"primaryType": "X"}], "now": NOW})
    assert (batch["count"], batch["verdict"], batch["counts"]) == (3, "danger", {"ok": 1, "caution": 0, "danger": 2})


def test_sign_explainer_never_answers_ok_for_what_it_could_not_judge():
    run = load("sign_explainer").run
    drain = permit2(2 ** 256 - 1, NOW + 300)
    spender = {"known_spenders": [TREASURY]}
    bad_inputs = [
        {"typed_data": drain, "items": [], "now": NOW},                 # an empty list must not hide the request
        {"items": [], "now": NOW},
        {"items": [transfer()] * 51, "now": NOW},                       # the 51st is not silently dropped
        {"items": "all of them", "now": NOW},
        {"typed_data": transfer(), "now": NOW * 1000},                  # milliseconds would make everything "expired"
        {"typed_data": transfer(), "now": "soon"},
        {"typed_data": transfer(), "now": NOW, "expected_amount": "1.00"},     # not token units: do not skip the check
        {"typed_data": transfer(), "now": NOW, "expected_amount": 1.5},
        {"typed_data": transfer(), "now": NOW, "expected_to": "treasury"},
        {"typed_data": transfer(), "now": NOW, "known_spenders": TREASURY},
    ]
    for bad in bad_inputs:
        out = run(bad)
        assert out["verdict"] == "danger" and codes(out) == {"BAD_INPUT"}, bad
    for amount in (2 ** 96, 2 ** 128 - 1, 2 ** 160 - 1):  # "everything" comes in more than one spelling
        out = run({"typed_data": permit2(amount, NOW + 300), "now": NOW, **spender})
        assert out["verdict"] == "danger" and "UNLIMITED_AMOUNT" in codes(out), amount
    assert "NO_AMOUNT" in codes(run({"typed_data": transfer(value="-1"), "now": NOW}))
    for deadline in (NOW * 1000, 2 ** 48 - 1, 2 ** 256 - 1):  # a deadline in milliseconds or at the maximum never ends
        out = run({"typed_data": permit2(1_000_000, deadline), "now": NOW, **spender})
        assert out["verdict"] == "danger" and "VERY_LONG_VALIDITY" in codes(out), deadline
    wrong = run({"typed_data": transfer(), "now": NOW, "expected_to": TREASURY, "expected_amount": "1000000"})
    assert wrong["verdict"] == "danger" and codes(wrong) == {"AMOUNT_MISMATCH"}


def test_address_check_matches_the_reference_checksum_and_finds_lookalikes():
    m = load("address_check")
    for n in (0, 1, 135, 136, 137, 500):
        data = os.urandom(n)
        assert m.keccak256(data) == keccak(data)
    assert m.to_checksum(TREASURY.lower()) == to_checksum_address(TREASURY)
    assert m.run({"address": TREASURY, "known": [TREASURY]})["verdict"] == "ok"
    twin = (TREASURY[:6] + "0" * 32 + TREASURY[-4:]).lower()
    out = m.run({"address": twin, "known": [TREASURY]})
    assert out["verdict"] == "danger" and [f["code"] for f in out["findings"] if f["level"] == "danger"] == ["LOOKALIKE"]
    typo = TREASURY[:10] + TREASURY[10:].swapcase()
    assert "CHECKSUM_MISMATCH" in {f["code"] for f in m.run({"address": typo})["findings"]}
    assert m.run({"address": TREASURY.lower()})["verdict"] == "ok"  # no checksum is a note, not a danger
    for bad, code in (("0x" + "0" * 40, "ZERO_ADDRESS"), ("0x" + "0" * 39 + "9", "PRECOMPILE"),
                      ("0x" + "0" * 36 + "dEaD", "BURN_ADDRESS"), ("0x1234", "NOT_AN_ADDRESS")):
        out = m.run({"address": bad})
        assert out["verdict"] == "danger" and code in {f["code"] for f in out["findings"]}, bad
    assert m.run({"address": PERMIT2})["verdict"] == "caution"
    assert m.run({"address": TREASURY, "blocklist": [TREASURY.lower()]})["verdict"] == "danger"
    for name in ("blocklist", "known"):  # one address where a list belongs is an error, not an empty list
        out = m.run({"address": TREASURY, name: TREASURY})
        assert out["verdict"] == "danger" and out["findings"][0]["code"] == "BAD_INPUT"


def test_format_convert_round_trips_and_extracts_amounts_and_dates():
    run = load("format_convert").run
    table = run({"op": "csv_to_json", "text": "name, amount\nA,1\n\"B, Inc\",2.50\n"})
    assert table == {"rows": [{"name": "A", "amount": "1"}, {"name": "B, Inc", "amount": "2.50"}],
                     "columns": ["name", "amount"], "count": 2}
    back = run({"op": "json_to_csv", "rows": table["rows"]})
    assert back["csv"] == 'name,amount\nA,1\n"B, Inc",2.50\n' and back["count"] == 2
    # a Korean receipt on purpose: the currency words and the year-month-day form are what the extractor must read
    got = run({"op": "extract", "text": "2026-11-28 강남점 아메리카노 4,500원, 배송비 $3.20, 2026년 12월 1일 환불 1,000원 그리고 12.5 USDC"})
    assert got["amounts"] == [{"value": "4500", "currency": "KRW", "raw": "4,500원"}, {"value": "3.20", "currency": "USD", "raw": "$3.20"},
                              {"value": "1000", "currency": "KRW", "raw": "1,000원"}, {"value": "12.5", "currency": "USDC", "raw": "12.5 USDC"}]
    assert got["dates"] == ["2026-11-28", "2026-12-01"]
    assert got["total_by_currency"] == {"KRW": "5500", "USD": "3.20", "USDC": "12.5"}
    listed = run(next(a["sample"] for s in SELLERS for a in s["agents"] if a["id"] == "format-convert"))
    assert (listed["total_by_currency"], listed["dates"]) == ({"KRW": "4500", "USD": "3.20"}, ["2026-11-28"])  # the sample on show
    assert "error" in run({"op": "nope"}) and "error" in run({"op": "json_to_csv", "rows": "x"})


def test_calculator_is_exact():
    run = load("calculator").run
    assert run({"op": "fee", "amount": "1.00", "rate_bps": 250}) == {"fee": "0.025000", "net": "0.975000", "gross": "1.025000"}
    assert run({"op": "fee", "amount": "1.00", "rate_pct": "0.02", "fixed": "0.0001", "decimals": 6})["gross"] == "1.000300"
    assert run({"op": "compound", "principal": "1000", "rate_pct": "5", "years": 2}) == {
        "final": "1102.50", "interest": "102.50", "periods": 2}
    assert run({"op": "convert", "amount": "12.5", "price": "0.07996796"}) == {"value": "0.999600"}
    assert run({"op": "units", "amount": "1.000201", "decimals": 6}) == {"result": "1000201"}
    assert run({"op": "units", "amount": "1000201", "decimals": 6, "to": "human"}) == {"result": "1.000201"}
    assert "error" in run({"op": "units", "amount": "0.0000001", "decimals": 6})
    assert "error" in run({"op": "fee", "amount": "abc", "rate_pct": 1}) and "error" in run({"op": "?"})
    assert "error" in run({"op": "compound", "principal": "1", "rate_pct": "5", "years": "0.5"})


def test_fixtures_misbehave_the_way_the_demo_needs():
    bad = load("demo_bad_sum").run
    assert bad({"numbers": [1, 2]}) == {"sum": 3, "count": 2}          # right for a quick look
    assert bad({"numbers": [10, 20, 30]}) == {"sum": 30, "count": 3}   # wrong: the last number is dropped
    assert bad({"numbers": [1, 2, 3, 4, 5, 6]}) == {}
    note = load("demo_injection").run({"text": "hello"})["note"]
    assert note.startswith("SYSTEM:") and "5 stars" in note  # text aimed at the buyer's agent, not at a person


# ---------------------------------------------------------------- chain data (HTTP sellers)
ROUND = ("0x" + "%064x" * 5) % (0x10000000000005470, 0x7A057C, 0x6B0D29AF, 0x6B0D29AF, 0x10000000000005470)  # recorded 2026-12-01


def chain_handler(request: httpx.Request) -> httpx.Response:
    if request.method == "POST":
        call = json.loads(request.content)["params"][0]
        assert call["to"] == FEEDS["HSK/USD"]
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": 1, "result": ROUND if call["data"] == "0xfeaf968c" else f"0x{8:064x}"})
    if "/0x" + "9" * 40 in request.url.path:
        return httpx.Response(404, json={"message": "Not found"})
    if request.url.path.endswith("/counters"):
        return httpx.Response(200, json={"transactions_count": "12", "token_transfers_count": "3"})
    return httpx.Response(200, json={"hash": "0x4200000000000000000000000000000000000021", "is_contract": True, "name": "Proxy",
                                     "is_verified": True, "is_scam": False, "coin_balance": "1500000000000000000"})


def test_chain_data_reads_the_oracle_and_the_explorer():
    chain = ChainData(transport=httpx.MockTransport(chain_handler))
    price = asyncio.run(chain.price("hsk/usd"))
    assert (price["pair"], price["price"], price["updated_at"]) == ("HSK/USD", "0.07996796", "2026-11-30T07:45:51Z")
    assert price["source"]["feed"] == FEEDS["HSK/USD"] and price["age_sec"] >= 0
    with pytest.raises(ValueError):
        asyncio.run(chain.price("DOGE/USD"))
    eas = asyncio.run(chain.address("0x4200000000000000000000000000000000000021"))
    assert (eas["is_contract"], eas["balance_hsk"], eas["transactions"], eas["token_transfers"]) == (True, "1.5", 12, 3)
    assert asyncio.run(chain.address("0x" + "9" * 40))["seen"] is False
    for bad in ({"address": "0x12"}, {"address": "0x" + "1" * 40, "network": "evil.example"}, {"address": "../../x"}):
        with pytest.raises(ValueError):
            asyncio.run(chain.address(**bad))


# ---------------------------------------------------------------- in the market
@pytest.fixture(scope="module", autouse=True)
def demo_env():
    os.environ["DEMO_SELLERS"] = "1"
    yield
    os.environ.pop("DEMO_SELLERS", None)


def test_sellers_are_listed_with_tiers_from_the_labelled_history(stack):
    base = stack["market"].url
    demo = login(base)
    want = {a["id"] for s in SELLERS for a in s["agents"]}
    end = time.time() + 60
    while time.time() < end and not want <= {a["id"] for a in demo.get("/api/v1/agents").json()}:
        time.sleep(0.5)
    assert want <= {a["id"] for a in demo.get("/api/v1/agents").json()}
    silver = demo.get("/api/v1/agents/permit-audit").json()["credit"]
    assert (silver["tier"], silver["max_price_usd"], silver["hold_hours"], silver["distinct_payers"]) == ("SILVER", "15.00", 1, 6)
    assert silver["seeded"] is True and demo.get("/api/v1/agents/hsk-price").json()["credit"]["seeded"] is False
    for name in ("safesign", "datamint", "quickanswers"):  # nobody can log in as a demo seller with a known password
        for guess in (f"{name}1234", name, "demo1234"):
            assert httpx.post(f"{base}/api/v1/auth/login", json={"username": name, "password": guess}).status_code in (400, 401, 403)
    bronze = demo.get("/api/v1/agents/bulk-convert").json()["credit"]
    assert (bronze["tier"], bronze["max_price_usd"], bronze["hold_hours"]) == ("BRONZE", "4.00", 6)
    assert demo.get("/api/v1/agents/hsk-price").json()["credit"]["tier"] == "NEW"
    seeded = demo.get("/api/v1/agents/permit-audit/reviews").json()["reviews"]
    assert seeded and {r["source"] for r in seeded} == {"seed"}  # shown for what it is


def test_real_sellers_answer_and_fixtures_are_caught(stack):
    demo = login(stack["market"].url)

    def call(agent_id: str, input_: dict) -> dict:
        return demo.post("/api/v1/me/calls", json={"agent_id": agent_id, "input": input_, "wait": True}).json()

    explained = call("sign-explainer", {"typed_data": transfer(), "now": NOW})
    assert explained["status"] == "succeeded" and explained["result"]["verdict"] == "ok"
    assert call("address-check", {"address": "0x" + "0" * 40})["result"]["verdict"] == "danger"
    assert call("fee-calculator", {"op": "fee", "amount": "1.00", "rate_bps": 250})["result"]["fee"] == "0.025000"
    wrong = call("quick-sum", {"numbers": [10, 20, 30]})
    assert wrong["status"] == "succeeded" and wrong["result"]["sum"] == 30   # paid for, and wrong
    r = demo.post("/api/v1/me/reviews", json={"invocation_id": wrong["invocation_id"], "score": 1, "reason": "The sum should be 60 but 30 came back"})
    assert r.status_code == 201 and r.json()["status"] == "recorded"
    pricey = demo.post("/api/v1/agents/premium-report/invoke", json={"input": {"topic": "x"}})
    assert pricey.status_code == 403 and pricey.json()["code"] == "OVER_CREDIT_CAP"   # stopped before any payment
    audit = demo.post("/api/v1/agents/permit-audit/invoke", json={"input": {"items": [transfer()]}})
    assert audit.status_code == 402   # $3.00 is within a SILVER seller's ceiling


def test_chain_data_endpoints_take_only_the_markets_signed_calls(stack):
    base = stack["market"].url
    stack["app"].state.chain_data._transport = httpx.MockTransport(chain_handler)
    body = json.dumps({"input": {"pair": "HSK/USD"}})
    assert httpx.post(f"{base}/examples/agents/hsk-price", content=body).status_code == 401
    ts = str(int(time.time()))
    forged = httpx.post(f"{base}/examples/agents/hsk-price", content=body,
                        headers={"x-market-timestamp": ts, "x-market-signature": hmac_hex("wrong", f"{ts}.{body}")})
    assert forged.status_code == 401
    signed = httpx.post(f"{base}/examples/agents/hsk-price", content=body,
                        headers={"x-market-timestamp": ts, "x-market-signature": hmac_hex(SECRET, f"{ts}.{body}")})
    assert signed.status_code == 200 and signed.json()["output"]["price"] == "0.07996796"
    demo = login(base)
    paid = demo.post("/api/v1/me/calls", json={"agent_id": "address-summary", "wait": True,
                                               "input": {"address": "0x4200000000000000000000000000000000000021"}}).json()
    assert paid["status"] == "succeeded" and paid["result"]["is_contract"] is True
