"""Live bridge (HSP_UPSTREAM_URL): this gateway in front of HashKey's real HSP, through one fixed-IP egress proxy.

A second gateway plays HashKey's HSP ("hsp", in on-chain mode like the real one). The bridge forwards the HSP API to it
through a recording proxy that stands in for the fixed-IP egress (HSP_PROXY_URL), and executes treasury transfers on
its own relayer. Both relayers act on one shared in-memory HashKey Chain, as both would on the real testnet.
The ``network`` test probes the REAL HSP QA once, read-only and without credentials.
"""
import asyncio
import json
import os
import time

import httpx
import pytest
from fastapi.testclient import TestClient
from hsp_gateway.app import create_app
from hsp_gateway.onchain import decode_transfer_with_authorization
from hsp_gateway.testing import TWA, USDC, FakeHskChain, RecordingProxy
from hsp_gateway.upstream import ENVIRONMENTS, mask_secret_url, probe_access, resolve_upstream
from hspkit import es256k
from hspkit.canonical import to_units
from hspkit.mandate import attach_signature, build_payment_mandate, new_wallet, sign_typed_data, transfer_authorization
from hspkit.merchant import HspMerchantClient, MerchantConfig
from hspkit.networks import find_token
from hspkit.testing import UvicornThread, free_port

CF_BLOCK = ("<!DOCTYPE html><html><head><title>Attention Required! | Cloudflare</title></head>"
            "<body><h1>Sorry, you have been blocked</h1></body></html>")


def _gateway(tmp, fake: FakeHskChain, **kw):
    key, relayer = new_wallet()
    key_file = tmp / "relayer.json"
    key_file.write_text(json.dumps({"address": relayer, "key": key}))
    fake.fund_native(relayer, 10**18)
    port = free_port()
    app = create_app(tmp, f"http://127.0.0.1:{port}", chain_mode="hashkey-testnet",
                     rpc_transport=httpx.MockTransport(fake.handle), relayer_key_file=key_file, poll_interval=0.1, **kw)
    return UvicornThread(app, port=port).start(), app, relayer


@pytest.fixture(scope="module")
def live(tmp_path_factory):
    os.environ.pop("HSK_RELAYER_KEY", None)
    fake = FakeHskChain()
    hsp, _, hsp_relayer = _gateway(tmp_path_factory.mktemp("hsp"), fake)
    priv, pub = es256k.generate_keypair()
    treasury_key, treasury = new_wallet()
    m = httpx.post(f"{hsp.url}/sandbox/merchants", json={"merchant_name": "Bridge Shop", "public_key_pem": pub,
                                                        "pay_to": [treasury]}).json()["data"]  # = HashKey onboarding
    proxy = RecordingProxy().start()
    bridge, bridge_app, bridge_relayer = _gateway(
        tmp_path_factory.mktemp("bridge"), fake, upstream_url=hsp.url, upstream_proxy=proxy.url,
        upstream_credentials=(m["app_key"], m["app_secret"]))
    merchant = HspMerchantClient(MerchantConfig(bridge.url, m["app_key"], m["app_secret"], "Bridge Shop", priv,
                                                treasury, [find_token("hashkey-testnet", "USDC")]))
    yield {"fake": fake, "hsp": hsp, "hsp_relayer": hsp_relayer, "bridge": bridge, "bridge_app": bridge_app,
           "bridge_relayer": bridge_relayer, "proxy": proxy, "merchant": merchant, "treasury": treasury,
           "treasury_key": treasury_key}
    bridge.stop()
    hsp.stop()
    proxy.stop()


def _merchant(c: dict, call):
    """Run one merchant API call in its own event loop (the client is closed after each run)."""
    async def go():
        try:
            return await call(c["merchant"])
        finally:
            await c["merchant"].aclose()
    return asyncio.run(go())


def _flow(c: dict, flow_id: str) -> dict:
    r = httpx.get(f"{c['bridge'].url}/api/v1/payment/flow/{flow_id}").json()
    assert r["code"] == 0, r
    return r["data"]


def _wait_payment(c: dict, flow_id: str, status: str, timeout: float = 15) -> dict:
    end, p = time.time() + timeout, {}
    while time.time() < end:
        pays = _flow(c, flow_id)["payments"]
        p = pays[-1] if pays else {}
        if p.get("status") == status:
            return p
        time.sleep(0.1)
    raise AssertionError(f"payment did not reach {status}: {p.get('status')} {p.get('status_reason')}")


def _wait_tx(base_url: str, tx_hash: str, timeout: float = 10) -> dict:
    """Wait until the gateway sees its relayed tx in a block (the fake chain mines on the gateways' head polls)."""
    end, t = time.time() + timeout, {}
    while time.time() < end:
        t = httpx.get(f"{base_url}/sandbox/chain/txs/{tx_hash}").json()
        if t.get("status") in ("included", "failed"):
            return t
        time.sleep(0.1)
    raise AssertionError(f"tx not mined: {t}")


def test_hsp_api_goes_upstream_through_the_fixed_ip_proxy(live):
    c, fake, proxy = live, live["fake"], live["proxy"]
    order = _merchant(c, lambda m: m.create_order(m.build_cart_contents(
        cart_id="BR-1", payment_request_id="PR-BR-1", items=[{"label": "Agent call", "amount": "0.05"}],
        expires_in=600)))
    # the merchant's HMAC-signed request left through the egress proxy byte for byte, and HSP accepted it
    sent = proxy.seen("/api/v1/merchant/orders")
    assert sent and sent[0]["url"].startswith(c["hsp"].url) and sent[0]["headers"].get("x-signature")
    flow = _flow(c, order["flow_id"])
    assert flow["source"] == "upstream" and flow["cart_mandate"]["contents"]["id"] == "BR-1"
    assert flow["options"][0]["coin"] == "USDC" and flow["options"][0]["pay_to"] == c["treasury"]
    assert flow["payments"] == []

    # the payer's Payment Mandate reaches HSP through the bridge; HSP's relayer executes it on chain
    key, payer = new_wallet()
    fake.mint(USDC, payer, to_units("1", 6))
    unsigned = build_payment_mandate(flow, 0, payer)
    pm = attach_signature(unsigned, sign_typed_data(key, unsigned["typed_data"]))
    r = httpx.post(f"{c['bridge'].url}/api/v1/payment/pay-mandate",
                   json={"flow_id": flow["flow_id"], "payment_mandate": pm}).json()
    assert r["code"] == 0, r
    pay = _wait_payment(c, order["flow_id"], "payment-included")
    tx = next(t for t in fake.sent if t["hash"] == pay["tx_signature"])
    assert tx["from"].lower() == c["hsp_relayer"].lower() and tx["data"][:4] == TWA
    moved = decode_transfer_with_authorization(tx["data"])
    assert moved["from"].lower() == payer.lower() and moved["to"].lower() == c["treasury"].lower()
    assert moved["value"] == 50_000

    # the merchant reads the result through the bridge too
    got = _merchant(c, lambda m: m.get_payment(flow_id=order["flow_id"]))
    assert got["status"].startswith("payment-") and got["tx_signature"] == pay["tx_signature"]
    assert proxy.seen("/api/v1/payment/pay-mandate") and proxy.seen("/api/v1/merchant/payments")

    # rebuilt from documented APIs only (the forwarded order + the merchant payment query), the document matches
    doc = asyncio.run(c["bridge_app"].state.upstream.flow(order["flow_id"], source="orders"))
    assert doc["source"] == "bridge" and doc["cart_mandate"] == flow["cart_mandate"]
    assert doc["options"] == flow["options"] and doc["cart_hash"] == flow["cart_hash"]
    assert doc["payments"][-1]["request_id"] == pm["payment_mandate_contents"]["payment_response"]["request_id"]
    info = httpx.get(f"{c['bridge'].url}/sandbox/info").json()
    assert info["mode"] == "live-bridge" and info["upstream"]["flows"] >= 1 and info["upstream"]["payments_query"]


def test_treasury_transfers_stay_on_the_bridge_relayer(live):
    c, fake = live, live["fake"]
    fake.mint(USDC, c["treasury"], 30_000)
    _, customer = new_wallet()
    auth, td = transfer_authorization(find_token("hashkey-testnet", "USDC").to_dict(), c["treasury"], customer,
                                      20_000, 300, "refund:BR-1")
    r = httpx.post(f"{c['bridge'].url}/sandbox/chain/transfer", json={
        "network": "hashkey-testnet", "token": "USDC", "authorization": auth,
        "signature": sign_typed_data(c["treasury_key"], td), "kind": "refund"}).json()
    assert r["code"] == 0, r
    tx = next(t for t in fake.sent if t["hash"] == r["data"]["tx_hash"])
    assert tx["from"].lower() == c["bridge_relayer"].lower()  # HSP has no refund API: our relayer sends it
    # the broadcast returns before inclusion: wait for the bridge to follow its own tx into a block (as the guard does)
    assert _wait_tx(c["bridge"].url, r["data"]["tx_hash"])["status"] == "included"
    assert fake.balance(USDC, customer) == 20_000
    assert not c["proxy"].seen("/sandbox")  # nothing but the HSP API leaves through the egress proxy


def test_a_cloudflare_block_says_what_to_allow_list(tmp_path):
    def hsp(request: httpx.Request) -> httpx.Response:
        if request.url.host == "api.ipify.org":
            return httpx.Response(200, text="203.0.113.7")
        return httpx.Response(403, text=CF_BLOCK, headers={"content-type": "text/html; charset=UTF-8",
                                                            "server": "cloudflare", "cf-ray": "8f0a1b2c3d4e-KIX"})

    app = create_app(tmp_path, "http://127.0.0.1:1", upstream_url="qa",
                     upstream_proxy="http://ops:s3cret@198.51.100.4:3128", upstream_credentials=("ak_test", "sk"),
                     upstream_transport=httpx.MockTransport(hsp))
    with TestClient(app) as client:
        r = client.get("/api/v1/merchant/payments", params={"flow_id": "x"})
        assert r.status_code == 403 and r.json()["code"] == 10006 and "allow-listed" in r.json()["msg"]
        chk = client.get("/sandbox/upstream/check").json()
        assert chk["egress_ip"] == "203.0.113.7" and chk["unauthenticated"]["state"] == "blocked"
        assert chk["ok"] is False and "authenticated" not in chk  # credentials are not tried while blocked
        info = client.get("/sandbox/info").json()
        assert info["upstream"]["url"] == ENVIRONMENTS["qa"] and info["upstream"]["last"]["result"] == "blocked"
        assert "s3cret" not in json.dumps(info) and info["upstream"]["proxy"] == "http://ops:***@198.51.100.4:3128"


def test_access_probe_separates_ip_allow_listing_from_credentials():
    def hsp(request: httpx.Request) -> httpx.Response:
        if request.url.host == "api.ipify.org":
            return httpx.Response(200, text="198.51.100.4")
        if "x-signature" in request.headers:
            return httpx.Response(404, json={"code": 10003, "msg": "payment not found", "data": None})
        return httpx.Response(401, json={"code": 10002, "msg": "Unauthorized", "data": None})

    r = asyncio.run(probe_access("qa", credentials=("ak", "sk"), transport=httpx.MockTransport(hsp)))
    assert r["egress_ip"] == "198.51.100.4" and r["reachable"] and r["ok"]
    assert r["unauthenticated"]["state"] == "unauthorized" and r["authenticated"]["state"] == "authenticated"


def test_upstream_url_rules():
    assert resolve_upstream("qa") == "https://merchant-qa.hashkeymerchant.com"
    assert resolve_upstream("https://merchant-qa.hashkeymerchant.com/api/v1/") == ENVIRONMENTS["qa"]
    with pytest.raises(ValueError):
        resolve_upstream("https://example.com/prefix")  # HMAC signs the path: no prefixes
    assert mask_secret_url("http://u:p@h:1") == "http://u:***@h:1" and mask_secret_url("http://h:1") == "http://h:1"


@pytest.mark.network
def test_real_hsp_qa_answer_is_understood():
    """From an IP that is not allow-listed, the real QA answers with Cloudflare's block page: we must detect it."""
    try:
        r = asyncio.run(probe_access("qa", egress_url=None, timeout=15))
    except httpx.HTTPError as e:
        pytest.skip(f"HSP QA unreachable: {e}")
    state = r["unauthenticated"]["state"]
    if state == "unreachable":
        pytest.skip(f"HSP QA unreachable: {r['unauthenticated']['detail']}")
    assert state in ("blocked", "unauthorized", "forbidden", "reachable"), r
