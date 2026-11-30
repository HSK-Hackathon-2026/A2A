"""On-chain mode (CHAIN_MODE=hashkey-testnet).

Most tests use a fake JSON-RPC chain. The fake checks our calldata and EIP-712 signatures the way FiatToken does.
The ``network`` tests call the REAL HashKey Chain testnet with eth_call only (read-only, nothing is spent).
"""
import asyncio
import json
import os
import time
from datetime import timedelta

import httpx
import pytest
from fastapi import FastAPI, Request
from hsp_gateway.app import create_app
from hsp_gateway.onchain import (
    ChainClient,
    ChainConfig,
    ChainError,
    decode_transfer_with_authorization,
    signature_selfcheck,
    transfer_with_authorization_data,
)
from hsp_gateway.testing import TWA, USDC, FakeHskChain
from hspkit import es256k
from hspkit.canonical import to_units
from hspkit.mandate import (
    attach_signature,
    build_payment_mandate,
    mandate_hash,
    new_wallet,
    sign_typed_data,
    transfer_authorization,
    verify_payment_mandate,
)
from hspkit.merchant import HspMerchantClient, MerchantConfig
from hspkit.networks import find_token
from hspkit.testing import UvicornThread, free_port
from hspkit.util import iso, now

hooks: list[dict] = []


def _receiver() -> FastAPI:
    app = FastAPI()

    @app.post("/hook")
    async def hook(request: Request):
        hooks.append(json.loads(await request.body()))
        return {"ok": True}

    return app


@pytest.fixture(scope="module")
def chain(tmp_path_factory):
    os.environ.pop("HSK_RELAYER_KEY", None)
    fake = FakeHskChain()
    key, relayer = new_wallet()
    key_file = tmp_path_factory.mktemp("keys") / "relayer.json"
    key_file.write_text(json.dumps({"address": relayer, "key": key}))
    fake.fund_native(relayer, 10**18)                   # 1 HSK for gas
    fake.mint(USDC, relayer, to_units("2.5", 6))          # on-chain faucet budget
    recv = UvicornThread(_receiver()).start()
    port = free_port()
    app = create_app(tmp_path_factory.mktemp("gw"), f"http://127.0.0.1:{port}", chain_mode="hashkey-testnet",
                     rpc_transport=httpx.MockTransport(fake.handle), relayer_key_file=key_file, poll_interval=0.1)
    gw = UvicornThread(app, port=port).start()
    yield {"url": gw.url, "fake": fake, "relayer": relayer, "key": key, "recv": recv}
    gw.stop()
    recv.stop()


def _order(c: dict, cart_id: str, amount: str = "0.10") -> tuple[dict, str]:
    priv, pub = es256k.generate_keypair()
    _, pay_to = new_wallet()
    r = httpx.post(f"{c['url']}/sandbox/merchants", json={"merchant_name": f"Shop {cart_id}", "public_key_pem": pub,
                                                           "webhook_url": f"{c['recv'].url}/hook", "pay_to": [pay_to]})
    d = r.json()["data"]
    m = HspMerchantClient(MerchantConfig(c["url"], d["app_key"], d["app_secret"], f"Shop {cart_id}", priv, pay_to,
                                         [find_token("hashkey-testnet", "USDC"), find_token("hashkey-testnet", "USDT")]))

    async def create() -> dict:
        contents = m.build_cart_contents(cart_id=cart_id, payment_request_id=f"PR-{cart_id}",
                                         items=[{"label": "Agent call", "amount": amount}],
                                         fees=[{"label": "Platform fee", "amount": "0.01"}], expires_in=600)
        order = await m.create_order(contents)
        await m.aclose()
        return order

    order = asyncio.run(create())
    return httpx.get(f"{c['url']}/api/v1/payment/flow/{order['flow_id']}").json()["data"], pay_to


def _pay(c: dict, flow: dict, key: str, payer: str, method_index: int = 0) -> httpx.Response:
    unsigned = build_payment_mandate(flow, method_index, payer)
    pm = attach_signature(unsigned, sign_typed_data(key, unsigned["typed_data"]))
    return httpx.post(f"{c['url']}/api/v1/payment/pay-mandate", json={"flow_id": flow["flow_id"], "payment_mandate": pm})


def _wait_payment(c: dict, flow_id: str, status: str, timeout: float = 15) -> dict:
    end = time.time() + timeout
    p: dict = {}
    while time.time() < end:
        pays = httpx.get(f"{c['url']}/api/v1/payment/flow/{flow_id}").json()["data"]["payments"]
        p = pays[-1] if pays else {}
        if p.get("status") == status:
            return p
        time.sleep(0.1)
    raise AssertionError(f"payment did not reach {status}: {p.get('status')} {p.get('status_reason')}")


def _wait_tx(c: dict, h: str, timeout: float = 10) -> dict:
    end = time.time() + timeout
    t: dict = {}
    while time.time() < end:
        t = httpx.get(f"{c['url']}/sandbox/chain/txs/{h}").json()
        if t.get("status") in ("included", "failed"):
            return t
        time.sleep(0.1)
    raise AssertionError(f"tx not mined: {t}")


def test_payment_mandate_executes_on_chain(chain):
    fake = chain["fake"]
    flow, pay_to = _order(chain, "ONCHAIN-1")
    key, payer = new_wallet()
    fake.mint(USDC, payer, to_units("5", 6))
    r = _pay(chain, flow, key, payer)
    d = r.json()["data"]
    assert r.json()["code"] == 0 and d["status"] == "payment-processing", r.text
    assert d["tx_explorer_url"].endswith(d["tx_signature"])
    # the relayer sent transferWithAuthorization to the real USDC address; the payer's signature verifies on "chain"
    sent = next(t for t in fake.sent if t["hash"] == d["tx_signature"])
    assert sent["from"] == chain["relayer"].lower() and sent["to"] == USDC.contract.lower() and sent["data"][:4] == TWA
    assert sent["type"] == 2
    auth = decode_transfer_with_authorization(sent["data"])
    assert auth["from"] == payer and auth["to"] == pay_to and auth["value"] == to_units("0.11", 6)
    p = _wait_payment(chain, flow["flow_id"], "payment-finalized")
    statuses = [h["status"] for h in p["history"]]
    assert statuses[-4:] == ["payment-processing", "payment-included", "payment-safe", "payment-finalized"], statuses
    assert "safe head" in p["history"][-2]["reason"] and p["block_number"]
    assert fake.balance(USDC, payer) == to_units("4.89", 6) and fake.balance(USDC, pay_to) == to_units("0.11", 6)
    bal = httpx.get(f"{chain['url']}/sandbox/balances/{payer}").json()["balances"]
    assert next(b for b in bal if b["coin"] == "USDC")["balance"] == "4.89"
    tx = httpx.get(f"{chain['url']}/sandbox/chain/txs/{d['tx_signature']}").json()
    assert tx["status"] == "included" and tx["onchain"] and tx["explorer_url"].endswith(d["tx_signature"])
    end = time.time() + 5
    while time.time() < end and not any(h.get("status") == "payment-finalized" and h.get("tx_signature") == d["tx_signature"]
                                        for h in hooks):
        time.sleep(0.1)
    assert any(h.get("status") == "payment-finalized" for h in hooks)
    # the same mandate cannot be relayed twice
    again = _pay(chain, flow, key, payer)
    assert again.status_code == 400 and "consumed" in again.json()["msg"]


def test_usdt_and_unfunded_payments_are_not_broadcast(chain):
    fake = chain["fake"]
    sent_before = len(fake.sent)
    flow, _ = _order(chain, "ONCHAIN-2")
    key, payer = new_wallet()
    usdt = _pay(chain, flow, key, payer, method_index=1)
    assert usdt.status_code == 400 and "USDC" in usdt.json()["msg"]
    broke = _pay(chain, flow, key, payer).json()["data"]
    assert broke["status"] == "payment-failed" and "insufficient USDC balance" in broke["status_reason"]
    assert len(fake.sent) == sent_before


def test_reverted_receipt_fails_the_payment(chain):
    fake = chain["fake"]
    flow, _ = _order(chain, "ONCHAIN-3")
    key, payer = new_wallet()
    fake.mint(USDC, payer, to_units("1", 6))
    fake.revert_next_at_execution = True
    d = _pay(chain, flow, key, payer).json()["data"]
    assert d["status"] == "payment-processing"
    p = _wait_payment(chain, flow["flow_id"], "payment-failed")
    assert "receipt status 0" in p["status_reason"]


def test_treasury_transfer_is_relayed_on_chain(chain):
    fake = chain["fake"]
    tkey, treasury = new_wallet()
    _, dest = new_wallet()
    fake.mint(USDC, treasury, to_units("1", 6))
    auth, td = transfer_authorization(USDC.to_dict(), treasury, dest, to_units("0.25", 6), 300, "refund:test")
    body = {"network": "hashkey-testnet", "token": "USDC", "authorization": auth, "kind": "refund",
            "signature": sign_typed_data(tkey, td), "ref": {"flow_id": "f1"}}
    r = httpx.post(f"{chain['url']}/sandbox/chain/transfer", json=body).json()
    assert r["code"] == 0 and r["data"]["explorer_url"].endswith(r["data"]["tx_hash"])
    tx = _wait_tx(chain, r["data"]["tx_hash"])
    assert tx["status"] == "included" and tx["kind"] == "refund" and tx["ref"]["relayer"] == chain["relayer"]
    assert fake.balance(USDC, dest) == to_units("0.25", 6)
    replay = httpx.post(f"{chain['url']}/sandbox/chain/transfer", json=body)
    assert replay.status_code == 409
    other, _ = new_wallet()
    auth2, td2 = transfer_authorization(USDC.to_dict(), treasury, dest, 1, 300, "refund:forged")
    forged = httpx.post(f"{chain['url']}/sandbox/chain/transfer", json={**body, "authorization": auth2,
                                                                         "signature": sign_typed_data(other, td2)})
    assert forged.status_code == 401


def test_faucet_is_capped_and_never_fails_callers(chain):
    fake = chain["fake"]
    _, a = new_wallet()
    out = httpx.post(f"{chain['url']}/sandbox/faucet", json={"address": a, "amount": "100"}).json()["data"]
    assert out["amount"] == "1.00" and out["capped"] is True and out["tx_hash"]
    assert _wait_tx(chain, out["tx_hash"])["status"] == "included" and fake.balance(USDC, a) == to_units("1", 6)
    out2 = httpx.post(f"{chain['url']}/sandbox/faucet", json={"address": a, "amount": "1"}).json()["data"]
    assert out2["tx_hash"]
    _wait_tx(chain, out2["tx_hash"])
    empty = httpx.post(f"{chain['url']}/sandbox/faucet", json={"address": a, "amount": "1"})
    assert empty.status_code == 200 and empty.json()["data"]["skipped"] is True
    assert chain["relayer"] in empty.json()["data"]["reason"]


def test_info_shows_relayer_but_never_its_key(chain):
    r = httpx.get(f"{chain['url']}/sandbox/info")
    info = r.json()["chain"]
    assert info["mode"] == "hashkey-testnet" and info["chain_id"] == 133 and info["relayer"] == chain["relayer"]
    assert info["relayer_balances"]["ready_for_gas"] is True and "HSK" in info["relayer_balances"]
    assert chain["key"].removeprefix("0x") not in r.text
    assert httpx.get(f"{chain['url']}/sandbox/stats").json()["chain"]["onchain"] is True
    assert httpx.get(f"{chain['url']}/healthz").json()["chain"] == "hashkey-testnet"


# ---------------------------------------------------------------- real HashKey Chain testnet (read-only)
def _live_client() -> ChainClient:
    client = ChainClient(ChainConfig.for_network("hashkey-testnet"), new_wallet()[0])
    try:
        assert client.chain_id() == 133
    except ChainError as e:
        pytest.skip(f"HashKey Chain testnet RPC unreachable: {e}")
    return client


@pytest.mark.network
def test_real_usdc_contract_accepts_our_eip3009_signatures():
    r = signature_selfcheck(_live_client(), USDC.to_dict())
    assert r["domain_matches"], r
    assert r["signature_accepted"], r       # stops at the balance check, past the signature check
    assert r["tampered_rejected"], r        # "FiatTokenV2: invalid signature"


@pytest.mark.network
def test_real_usdc_contract_accepts_a_payment_mandate_signature():
    """The exact payment path: payer wallet signs a Payment Mandate → gateway verifies → calldata to the real USDC."""
    client = _live_client()
    _, pay_to = new_wallet()
    contents = {"id": "LIVE-CART", "merchant_name": "Live check", "user_cart_confirmation_required": False,
                "cart_expiry": iso(now() + timedelta(minutes=10)),
                "payment_request": {"method_data": [], "details": {"id": "LIVE-PR", "total": {
                    "label": "Total", "amount": {"currency": "USD", "value": "0.01"}}}}}
    flow = {"flow_id": "live-flow", "cart_mandate": {"contents": contents}, "facilitator": client.address, "options": [{
        "index": 0, "network": "hashkey-testnet", "chain_id": 133, "coin": "USDC", "contract": USDC.contract,
        "decimals": 6, "protocol": "eip3009", "pay_to": pay_to, "amount_due": "0.01",
        "eip712": {"name": "USD Coin", "version": "2"}}]}
    key, payer = new_wallet()
    unsigned = build_payment_mandate(flow, 0, payer)
    pm = attach_signature(unsigned, sign_typed_data(key, unsigned["typed_data"]))
    core = verify_payment_mandate(flow, pm)
    auth = {"from": core["payer"], "to": core["pay_to"], "value": core["value"], "validAfter": core["valid_after"],
            "validBefore": core["valid_before"], "nonce": mandate_hash(core)}
    reason = client.simulate(USDC.contract, transfer_with_authorization_data(auth, pm["user_authorization"]))
    assert reason and "exceeds balance" in reason and "invalid signature" not in reason, reason
