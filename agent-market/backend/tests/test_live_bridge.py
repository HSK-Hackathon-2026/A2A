"""AgentPort in live mode (HSP_MODE=live) behind the live bridge, the topology used against HashKey's real HSP.

    market (HSP_MODE=live, HSP_APP_KEY…) ─▶ bridge (HSP_UPSTREAM_URL, HSP_PROXY_URL) ─▶ "HSP" ─▶ HashKey Chain
                                              └ refunds / settlements ─▶ bridge relayer ─▶ HashKey Chain

A gateway in on-chain mode plays HashKey's HSP QA; a recording proxy plays the fixed-IP egress. Both relayers act on
one in-memory HashKey Chain. Covered: a paid call executed by HSP, a refund and a settlement sent by the bridge's
relayer, and every HSP API call leaving through the egress proxy.
"""
import json
import os
import time

import httpx
import pytest
from conftest import login
from hsp_gateway.onchain import decode_transfer_with_authorization
from hsp_gateway.testing import TWA, USDC, FakeHskChain, RecordingProxy
from hspkit import es256k
from hspkit.canonical import to_units
from hspkit.mandate import new_wallet


def _gateway(tmp, fake: FakeHskChain, **kw):
    from hsp_gateway.app import create_app
    from hspkit.testing import UvicornThread, free_port

    key, relayer = new_wallet()
    key_file = tmp / "relayer.json"
    key_file.write_text(json.dumps({"address": relayer, "key": key}))
    fake.fund_native(relayer, 10**18)
    port = free_port()
    app = create_app(tmp, f"http://127.0.0.1:{port}", chain_mode="hashkey-testnet",
                     rpc_transport=httpx.MockTransport(fake.handle), relayer_key_file=key_file, poll_interval=0.1, **kw)
    return UvicornThread(app, port=port).start(), relayer


@pytest.fixture(scope="module")
def live(tmp_path_factory):
    from hspkit.testing import UvicornThread, free_port

    os.environ["LLM_DISABLED"] = "1"
    os.environ.pop("HSK_RELAYER_KEY", None)
    from agent_market.app import create_app as market_app

    fake = FakeHskChain()
    hsp, hsp_relayer = _gateway(tmp_path_factory.mktemp("hsp"), fake)
    priv, pub = es256k.generate_keypair()  # merchant onboarding at HashKey: our ES256K public key → app credentials
    m = httpx.post(f"{hsp.url}/sandbox/merchants", json={"merchant_name": "AgentPort",
                                                        "public_key_pem": pub}).json()["data"]
    key_path = tmp_path_factory.mktemp("secrets") / "merchant_private_key.pem"
    key_path.write_text(priv)
    proxy = RecordingProxy().start()
    bridge, bridge_relayer = _gateway(tmp_path_factory.mktemp("bridge"), fake, upstream_url=hsp.url,
                                      upstream_proxy=proxy.url, upstream_credentials=(m["app_key"], m["app_secret"]))
    # dev-all.sh runs the bridge on the gateway's own data dir, which still lists the sandbox-era "AgentPort"
    # under another key: the guard must keep trusting only the merchant key we onboarded at HashKey
    stale = httpx.post(f"{bridge.url}/sandbox/merchants", json={"merchant_name": "AgentPort",
                                                               "public_key_pem": es256k.generate_keypair()[1]})
    assert stale.status_code == 200, stale.text
    env = {"HSP_MODE": "live", "HSP_APP_KEY": m["app_key"], "HSP_APP_SECRET": m["app_secret"],
           "HSP_MERCHANT_PRIVATE_KEY_PATH": str(key_path), "SETTLEMENT_INTERVAL_SEC": "0"}
    old = {k: os.environ.get(k) for k in env}
    os.environ.update(env)
    market = None
    try:
        port = free_port()
        market = UvicornThread(market_app(tmp_path_factory.mktemp("market"), f"http://127.0.0.1:{port}", bridge.url),
                               port=port).start()
        end = time.time() + 30
        while time.time() < end:
            if {"web-search"} <= {a["id"] for a in httpx.get(f"{market.url}/api/v1/agents").json()}:
                break
            time.sleep(0.3)
        yield {"fake": fake, "market": market.url, "proxy": proxy, "hsp_relayer": hsp_relayer,
               "bridge_relayer": bridge_relayer}
    finally:
        if market:
            market.stop()
        bridge.stop()
        hsp.stop()
        proxy.stop()
        for k, v in old.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


def _tx(fake: FakeHskChain, tx_hash: str) -> tuple[dict, dict]:
    t = next(t for t in fake.sent if t["hash"] == tx_hash)
    assert t["to"] == USDC.contract.lower() and t["data"][:4] == TWA
    return t, decode_transfer_with_authorization(t["data"])


def test_live_mode_pays_refunds_and_settles_through_the_bridge(live):
    fake, base = live["fake"], live["market"]
    demo = login(base)
    wallet = demo.get("/api/v1/auth/me").json()["user"]["wallet_address"]
    system = demo.get("/api/v1/system").json()["hsp"]
    assert system["mode"] == "live"
    treasury = system["treasury"]
    assert fake.balance(USDC, wallet) == 0  # live: no sandbox faucet, the user funds the agent wallet
    # and no top-up button either: it would pay out of the bridge relayer's own testnet USDC
    assert demo.post("/api/v1/me/faucet").status_code == 400 and fake.balance(USDC, wallet) == 0
    fake.mint(USDC, wallet, to_units("1", 6))

    # 1) paid call: Cart Mandate created at HSP, guard signs the Payment Mandate, HSP's relayer executes it
    ok = demo.post("/api/v1/me/calls", json={"agent_id": "web-search", "input": {"query": "live integration"},
                                             "wait": True}).json()
    assert ok["status"] == "succeeded", ok
    t, pay = _tx(fake, ok["receipt"]["tx_hash"])
    assert t["from"].lower() == live["hsp_relayer"].lower()
    assert pay["from"].lower() == wallet.lower() and pay["to"].lower() == treasury.lower() and pay["value"] == 11_000

    # 2) the provider's code fails: the treasury refunds the payer; HSP has no refund API, the bridge relays it
    prov = login(base, "provider", "provider1234")
    code = "def run(input):\n    if input.get('fail'):\n        raise ValueError('boom')\n    return {'ok': True}\n"
    reg = prov.post("/api/v1/agents", json={"kind": "python", "name": "Live Fail", "category": "Test",
                                            "pricing": {"model": "per_call", "price": "0.02"}, "code": code,
                                            "sample_input": {"x": 1}})
    assert reg.status_code == 201, reg.text
    fail = demo.post("/api/v1/me/calls", json={"agent_id": reg.json()["agent"]["id"], "input": {"fail": True},
                                               "wait": True}).json()
    assert fail["status"] == "agent_failed" and fail["refund"]["status"] == "executed", json.dumps(
        fail.get("refund"), ensure_ascii=False)
    t, refund = _tx(fake, fail["refund"]["tx_hash"])
    assert t["from"].lower() == live["bridge_relayer"].lower()
    assert refund["from"].lower() == treasury.lower() and refund["to"].lower() == wallet.lower()
    assert fake.balance(USDC, wallet) == to_units("1", 6) - 11_000

    # 3) provider settlement: treasury → payout address, relayed by the bridge
    admin = login(base, "admin", "admin1234")
    labs = next(s for s in admin.post("/api/v1/settlements/run").json() if s["provider_name"] == "Market Labs")
    assert labs["status"] == "executed", labs
    t, payout = _tx(fake, labs["tx_hash"])
    assert t["from"].lower() == live["bridge_relayer"].lower() and payout["from"].lower() == treasury.lower()

    # every HSP API call left through the fixed-IP egress; the relayer's chain calls did not
    proxy = live["proxy"]
    for path in ("/api/v1/merchant/orders", "/api/v1/payment/flow/", "/api/v1/payment/pay-mandate",
                 "/api/v1/merchant/payments"):
        assert proxy.seen(path), path
    assert not proxy.seen("/sandbox")
