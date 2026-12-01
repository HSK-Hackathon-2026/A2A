"""AgentPort on the gateway's on-chain mode (CHAIN_MODE=hashkey-testnet) against an in-memory HashKey Chain.

Every money movement is a transferWithAuthorization relayed to the USDC contract. The fake chain verifies each one the
way FiatToken does. Covered: paid call (payer wallet → treasury), automatic refund (treasury → payer), and provider
settlement (treasury → payout address).
"""
import json
import os
import time

import httpx
import pytest
from conftest import login
from hsp_gateway.onchain import decode_transfer_with_authorization
from hsp_gateway.testing import TWA, USDC, FakeHskChain
from hspkit.canonical import to_units
from hspkit.mandate import new_wallet


@pytest.fixture(scope="module")
def onchain(tmp_path_factory):
    from hsp_gateway.app import create_app as gateway_app
    from hspkit.testing import UvicornThread, free_port

    os.environ["LLM_DISABLED"] = "1"
    os.environ.pop("HSK_RELAYER_KEY", None)
    from agent_market.app import create_app as market_app

    fake = FakeHskChain()
    key, relayer = new_wallet()
    key_file = tmp_path_factory.mktemp("keys") / "relayer.json"
    key_file.write_text(json.dumps({"address": relayer, "key": key}))
    fake.fund_native(relayer, 10**18)
    fake.mint(USDC, relayer, to_units("50", 6))  # funds the capped on-chain faucet (1 USDC per new wallet)
    gport = free_port()
    gw = UvicornThread(gateway_app(tmp_path_factory.mktemp("gw"), f"http://127.0.0.1:{gport}",
                                   chain_mode="hashkey-testnet", rpc_transport=httpx.MockTransport(fake.handle),
                                   relayer_key_file=key_file, poll_interval=0.1), port=gport).start()
    mport = free_port()
    market = UvicornThread(market_app(tmp_path_factory.mktemp("market"), f"http://127.0.0.1:{mport}", gw.url),
                           port=mport).start()
    end = time.time() + 30
    while time.time() < end:
        if {"word-stats", "unit-converter"} <= {a["id"] for a in httpx.get(f"{market.url}/api/v1/agents").json()}:
            break
        time.sleep(0.3)
    yield {"gw": gw.url, "market": market.url, "fake": fake, "relayer": relayer}
    market.stop()
    gw.stop()


def _relayed(fake: FakeHskChain, tx_hash: str) -> dict:
    t = next(t for t in fake.sent if t["hash"] == tx_hash)
    assert t["to"] == USDC.contract.lower() and t["data"][:4] == TWA
    return decode_transfer_with_authorization(t["data"])


def test_paid_call_refund_and_settlement_move_real_usdc(onchain):
    fake, base = onchain["fake"], onchain["market"]
    demo = login(base)
    me = demo.get("/api/v1/auth/me").json()["user"]
    wallet = me["wallet_address"]
    assert fake.balance(USDC, wallet) == to_units("1", 6)  # capped on-chain faucet
    treasury = demo.get("/api/v1/system").json()["hsp"]["treasury"]

    # 1) paid call: the payer's Payment Mandate signature moves USDC wallet → treasury on chain
    ok = demo.post("/api/v1/me/calls", json={"agent_id": "web-search", "input": {"query": "on-chain"}, "wait": True}).json()
    assert ok["status"] == "succeeded", ok
    pay = _relayed(fake, ok["receipt"]["tx_hash"])
    assert pay["from"].lower() == wallet.lower() and pay["to"].lower() == treasury.lower() and pay["value"] == 11_000
    tx = httpx.get(f"{onchain['gw']}/sandbox/chain/txs/{ok['receipt']['tx_hash']}").json()
    assert tx["onchain"] and tx["status"] == "included" and tx["explorer_url"].endswith(tx["hash"])

    # 2) the provider's code fails → the treasury refunds the payer on chain
    prov = login(base, "provider", "provider1234")
    code = "def run(input):\n    if input.get('fail'):\n        raise ValueError('boom')\n    return {'ok': True}\n"
    reg = prov.post("/api/v1/agents", json={"kind": "python", "name": "On-chain Fail", "category": "Test",
                                            "pricing": {"model": "per_call", "price": "0.02"}, "code": code,
                                            "sample_input": {"x": 1}})
    assert reg.status_code == 201, reg.text
    aid = reg.json()["agent"]["id"]
    fail = demo.post("/api/v1/me/calls", json={"agent_id": aid, "input": {"fail": True}, "wait": True}).json()
    assert fail["status"] == "agent_failed" and fail["refund"]["status"] == "executed", fail
    refund = _relayed(fake, fail["refund"]["tx_hash"])
    assert refund["from"].lower() == treasury.lower() and refund["to"].lower() == wallet.lower()
    assert refund["value"] == 22_000
    assert fake.balance(USDC, wallet) == to_units("1", 6) - 11_000  # only the successful call is spent

    # 3) the operator settles providers: treasury → payout addresses, on chain
    admin = login(base, "admin", "admin1234")
    res = admin.post("/api/v1/settlements/run").json()
    labs = next(s for s in res if s["provider_name"] == "Market Labs")
    assert labs["status"] == "executed" and labs["mode"] == "manual"
    payout = _relayed(fake, labs["tx_hash"])
    assert payout["from"].lower() == treasury.lower() and payout["value"] == 10_000
    assert fake.balance(USDC, payout["to"]) == 10_000
    info = httpx.get(f"{onchain['gw']}/sandbox/info").json()["chain"]
    assert info["mode"] == "hashkey-testnet" and info["relayer"] == onchain["relayer"]
