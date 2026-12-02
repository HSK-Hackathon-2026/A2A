"""Integration tests: merchant API (HMAC/JWT), payment-mandate execution, chain, webhooks."""
import asyncio
import time

import httpx
import pytest
from fastapi import FastAPI, Request
from hsp_gateway.app import create_app
from hspkit import es256k
from hspkit.hmac_auth import sign_headers
from hspkit.mandate import attach_signature, build_payment_mandate, new_wallet, sign_typed_data
from hspkit.merchant import HspError, HspMerchantClient, MerchantConfig
from hspkit.networks import find_token
from hspkit.testing import UvicornThread

received: list[dict] = []


def _receiver() -> FastAPI:
    app = FastAPI()

    @app.post("/hook")
    async def hook(request: Request):
        received.append({"raw": await request.body(), "sig": request.headers.get("x-signature")})
        return {"ok": True}

    return app


@pytest.fixture(scope="module")
def stack(tmp_path_factory):
    recv = UvicornThread(_receiver()).start()
    port = None
    from hspkit.testing import free_port
    port = free_port()
    gw = UvicornThread(create_app(tmp_path_factory.mktemp("gw"), f"http://127.0.0.1:{port}", block_time=0.2),
                       port=port).start()
    yield gw, recv
    gw.stop()
    recv.stop()


def _merchant(gw, recv, name="Test Shop"):
    priv, pub = es256k.generate_keypair()
    _, pay_to = new_wallet()
    r = httpx.post(f"{gw.url}/sandbox/merchants", json={"merchant_name": name, "public_key_pem": pub,
                                                        "webhook_url": f"{recv.url}/hook", "pay_to": [pay_to]})
    assert r.status_code == 200, r.text
    d = r.json()["data"]
    cfg = MerchantConfig(gw.url, d["app_key"], d["app_secret"], name, priv, pay_to,
                         [find_token("hashkey-testnet", "USDC"), find_token("hashkey-testnet", "USDT")])
    return HspMerchantClient(cfg)


def test_full_payment_flow(stack):
    gw, recv = stack

    async def run():
        m = _merchant(gw, recv)
        contents = m.build_cart_contents(cart_id="ORDER-1", payment_request_id="PR-1",
                                         items=[{"label": "Agent call", "amount": "0.10"}],
                                         fees=[{"label": "Platform fee", "amount": "0.01"}], expires_in=600)
        order = await m.create_order(contents, redirect_url="http://x/done")
        assert order["payment_url"].endswith(order["flow_id"]) and order["multi_pay"] is False
        # duplicate cart -> 40001
        with pytest.raises(HspError) as e:
            await m.create_order(contents)
        assert e.value.code == 40001
        assert await m.get_payment(payment_request_id="PR-1") is None
        flow = httpx.get(f"{gw.url}/api/v1/payment/flow/{order['flow_id']}").json()["data"]
        assert flow["options"][0]["amount_due"] == "0.11"
        key, payer = new_wallet()
        httpx.post(f"{gw.url}/sandbox/faucet", json={"address": payer, "amount": "5"})
        await asyncio.sleep(0.5)
        unsigned = build_payment_mandate(flow, 0, payer)
        pm = attach_signature(unsigned, sign_typed_data(key, unsigned["typed_data"]))
        r = httpx.post(f"{gw.url}/api/v1/payment/pay-mandate", json={"flow_id": flow["flow_id"], "payment_mandate": pm})
        assert r.json()["code"] == 0 and r.json()["data"]["status"] == "payment-processing", r.text
        # replay -> consumed
        r2 = httpx.post(f"{gw.url}/api/v1/payment/pay-mandate", json={"flow_id": flow["flow_id"], "payment_mandate": pm})
        assert r2.json()["code"] == 40001
        end = time.time() + 10
        status = None
        while time.time() < end:
            p = await m.get_payment(payment_request_id="PR-1")
            status = p["status"]
            if status == "payment-finalized":
                break
            await asyncio.sleep(0.2)
        assert status == "payment-finalized"
        assert p["tx_signature"] and p["payer_address"] == payer and p["order_amount"] == "0.11"
        lst = await m.get_payment(cart_mandate_id="ORDER-1")
        assert isinstance(lst, list) and len(lst) == 1
        bal = httpx.get(f"{gw.url}/sandbox/balances/{m.cfg.pay_to}").json()["balances"]
        assert any(b["coin"] == "USDC" and b["balance"] == "0.11" for b in bal)
        await asyncio.sleep(1.0)
        statuses = []
        import json as _j
        for w in received:
            m.verify_webhook(w["raw"], w["sig"])
            statuses.append(_j.loads(w["raw"])["status"])
        assert {"payment-included", "payment-safe", "payment-finalized"} <= set(statuses)
        await m.aclose()

    asyncio.run(run())


def test_security_rejections(stack):
    gw, recv = stack

    async def run():
        m = _merchant(gw, recv, "Shop 2")
        contents = m.build_cart_contents(cart_id="O2", payment_request_id="P2",
                                         items=[{"label": "x", "amount": "1.00"}], expires_in=600)
        body = {"cart_mandate": {"contents": contents, "merchant_authorization": m.sign_merchant_authorization(contents)}}
        path = "/api/v1/merchant/orders"
        # bad HMAC
        h = sign_headers(m.cfg.app_key, "wrong-secret", "POST", path, "", body)
        r = httpx.post(gw.url + path, json=body, headers=h)
        assert r.status_code == 401 and r.json()["code"] == 10002
        # nonce replay
        h = sign_headers(m.cfg.app_key, m.cfg.app_secret, "POST", path, "", body)
        assert httpx.post(gw.url + path, json=body, headers=h).json()["code"] == 0
        assert httpx.post(gw.url + path, json=body, headers=h).json()["code"] == 10002
        # tampered cart (jwt cart_hash mismatch)
        c2 = m.build_cart_contents(cart_id="O3", payment_request_id="P3", items=[{"label": "x", "amount": "1.00"}])
        jwt = m.sign_merchant_authorization(c2)
        c2["payment_request"]["details"]["display_items"][0]["amount"]["value"] = "0.01"
        c2["payment_request"]["details"]["total"]["amount"]["value"] = "0.01"
        b2 = {"cart_mandate": {"contents": c2, "merchant_authorization": jwt}}
        r = httpx.post(gw.url + path, json=b2, headers=sign_headers(m.cfg.app_key, m.cfg.app_secret, "POST", path, "", b2))
        assert r.json()["code"] == 10002
        # wrong modifier total
        c3 = m.build_cart_contents(cart_id="O4", payment_request_id="P4", items=[{"label": "x", "amount": "1.00"}],
                                   fees=[{"label": "fee", "amount": "0.10"}])
        c3["payment_request"]["details"]["modifiers"][0]["total"]["amount"]["value"] = "2.00"
        with pytest.raises(HspError) as e:
            await m.create_order(c3)
        assert e.value.code == 10001
        # unregistered pay_to
        _, other = new_wallet()
        m.cfg.pay_to = other
        c4 = m.build_cart_contents(cart_id="O5", payment_request_id="P5", items=[{"label": "x", "amount": "1.00"}])
        with pytest.raises(HspError) as e:
            await m.create_order(c4)
        assert "pay_to" in e.value.msg
        await m.aclose()

    asyncio.run(run())


def test_sandbox_merchant_rotation(stack):
    gw, recv = stack
    priv, pub = es256k.generate_keypair()
    _, pay_to = new_wallet()
    body = {"merchant_name": "Rotating Shop", "public_key_pem": pub, "pay_to": [pay_to]}
    first = httpx.post(f"{gw.url}/sandbox/merchants", json=body).json()
    assert first["code"] == 0
    dup = httpx.post(f"{gw.url}/sandbox/merchants", json=body).json()
    assert dup["code"] == 50001
    _, pub2 = es256k.generate_keypair()
    rot = httpx.post(f"{gw.url}/sandbox/merchants", json={**body, "public_key_pem": pub2, "replace": True}).json()["data"]
    assert rot["app_key"] == first["data"]["app_key"] and rot["app_secret"] != first["data"]["app_secret"]


def test_sandbox_merchant_rename_keeps_the_app_key(stack):
    gw, recv = stack
    _, pub = es256k.generate_keypair()
    old = httpx.post(f"{gw.url}/sandbox/merchants", json={"merchant_name": "Old Shop Name", "public_key_pem": pub}).json()
    other = httpx.post(f"{gw.url}/sandbox/merchants", json={"merchant_name": "Taken Name", "public_key_pem": pub}).json()
    key = old["data"]["app_key"]
    r = httpx.put(f"{gw.url}/sandbox/merchants/{key}", json={"merchant_name": "New Shop Name"})
    assert r.status_code == 200 and r.json()["merchant_name"] == "New Shop Name" and r.json()["app_key"] == key
    names = {m["merchant_name"] for m in httpx.get(f"{gw.url}/sandbox/merchants").json()}
    assert "New Shop Name" in names and "Old Shop Name" not in names
    taken = httpx.put(f"{gw.url}/sandbox/merchants/{key}", json={"merchant_name": "Taken Name"})
    assert taken.status_code == 409 and other["code"] == 0


def test_insufficient_balance_and_simulated_failure(stack):
    gw, recv = stack

    async def run():
        m = _merchant(gw, recv, "Shop 3")
        for cid, fund, sim in (("O-A", None, None), ("O-B", "5", "fail")):
            contents = m.build_cart_contents(cart_id=cid, payment_request_id=cid + "-PR",
                                             items=[{"label": "x", "amount": "1.00"}], expires_in=600)
            order = await m.create_order(contents)
            flow = httpx.get(f"{gw.url}/api/v1/payment/flow/{order['flow_id']}").json()["data"]
            key, payer = new_wallet()
            if fund:
                httpx.post(f"{gw.url}/sandbox/faucet", json={"address": payer, "amount": fund})
                await asyncio.sleep(0.5)
            unsigned = build_payment_mandate(flow, 0, payer)
            pm = attach_signature(unsigned, sign_typed_data(key, unsigned["typed_data"]))
            hdr = {"X-Sandbox-Simulate": sim} if sim else {}
            r = httpx.post(f"{gw.url}/api/v1/payment/pay-mandate", json={"flow_id": order["flow_id"], "payment_mandate": pm},
                           headers=hdr).json()
            assert r["code"] == 0
            for _ in range(40):
                p = await m.get_payment(flow_id=order["flow_id"])
                if p["status"] == "payment-failed":
                    break
                await asyncio.sleep(0.2)
            assert p["status"] == "payment-failed", p
        await m.aclose()

    asyncio.run(run())
