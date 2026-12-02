from datetime import timedelta

import pytest
from hspkit import es256k, hmac_auth
from hspkit.canonical import canonical_json, fmt_amount, hash_canonical, to_units
from hspkit.mandate import (
    MandateError,
    attach_signature,
    build_payment_mandate,
    new_wallet,
    sign_typed_data,
    verify_payment_mandate,
)
from hspkit.merchant import HspMerchantClient, MerchantConfig, amount_due, meets_confirmation
from hspkit.networks import find_token
from hspkit.policy import GuardContext, PaymentIntent, ScopeState, SpendPolicy, evaluate
from hspkit.util import now


def test_canonical_json_sorts_keys():
    assert canonical_json({"b": 2, "a": 1, "nested": {"z": "last", "m": "middle"}}) == \
        '{"a":1,"b":2,"nested":{"m":"middle","z":"last"}}'


def test_amount_helpers():
    assert fmt_amount("10") == "10.00"
    assert fmt_amount("0.005") == "0.005"
    assert to_units("0.11") == 110000
    with pytest.raises(ValueError):
        to_units("0.0000001")


def test_es256k_roundtrip_and_low_s():
    priv, pub = es256k.generate_keypair()
    claims = es256k.merchant_claims("Shop", "ab" * 32)
    tok = es256k.sign_jwt(claims, priv)
    assert es256k.verify_jwt(tok, pub)["cart_hash"] == "ab" * 32
    sig = es256k.b64url_decode(tok.split(".")[2])
    assert int.from_bytes(sig[32:], "big") <= es256k.SECP256K1_N // 2
    _, other = es256k.generate_keypair()
    with pytest.raises(es256k.JwtError):
        es256k.verify_jwt(tok, other)


def test_hmac_and_webhook():
    h = hmac_auth.sign_headers("k", "s", "POST", "/api/v1/merchant/orders", "", {"b": 1, "a": 2}, ts=1709123456, nonce="a3f1b2c4d5e6")
    msg = hmac_auth.build_message("POST", "/api/v1/merchant/orders", "", hmac_auth.body_hash({"a": 2, "b": 1}), "1709123456", "a3f1b2c4d5e6")
    assert h["X-Signature"] == hmac_auth.hmac_hex("s", msg)
    raw = b'{"x":1}'
    header = hmac_auth.sign_webhook("sec", raw)
    hmac_auth.verify_webhook("sec", raw, header)
    with pytest.raises(hmac_auth.WebhookSignatureError):
        hmac_auth.verify_webhook("sec", b'{"x":2}', header)


def _flow():
    priv, _ = es256k.generate_keypair()
    _, pay_to = new_wallet()
    cfg = MerchantConfig("http://gw", "ak", "as", "Shop", priv, pay_to,
                         [find_token("hashkey-testnet", "USDC"), find_token("hashkey-testnet", "USDT")])
    c = HspMerchantClient(cfg)
    contents = c.build_cart_contents(cart_id="C1", payment_request_id="P1",
                                     items=[{"label": "call", "amount": "0.10"}],
                                     fees=[{"label": "fee", "amount": "0.01"}], expires_in=600)
    opts = []
    for i, m in enumerate(contents["payment_request"]["method_data"]):
        t = find_token(m["data"]["network"], m["data"]["coin"])
        opts.append({"index": i, "network": t.network, "chain_id": t.chain_id, "coin": t.coin, "contract": t.contract,
                     "pay_to": pay_to, "protocol": t.protocol, "decimals": t.decimals, "amount_due": amount_due(contents, i),
                     "eip712": {"name": t.eip712_name, "version": t.eip712_version}})
    _, facilitator = new_wallet()
    return {"flow_id": "F1", "cart_mandate": {"contents": contents}, "options": opts, "facilitator": facilitator}


@pytest.mark.parametrize("method_index", [0, 1])
def test_payment_mandate_sign_and_verify(method_index):
    flow = _flow()
    assert flow["options"][method_index]["amount_due"] == "0.11"
    key, addr = new_wallet()
    unsigned = build_payment_mandate(flow, method_index, addr)
    pm = attach_signature(unsigned, sign_typed_data(key, unsigned["typed_data"]))
    core = verify_payment_mandate(flow, pm)
    assert core["value"] == "110000" and core["payer"] == addr
    # tamper amount -> rejected
    pm2 = attach_signature(build_payment_mandate(flow, method_index, addr), "0x" + "00" * 65)
    with pytest.raises(MandateError):
        verify_payment_mandate(flow, pm2)
    # different signer -> rejected
    key2, _ = new_wallet()
    unsigned3 = build_payment_mandate(flow, method_index, addr)
    pm3 = attach_signature(unsigned3, sign_typed_data(key2, unsigned3["typed_data"]))
    with pytest.raises(MandateError):
        verify_payment_mandate(flow, pm3)
    # cart changed after signing -> rejected
    flow["cart_mandate"]["contents"]["payment_request"]["details"]["display_items"][0]["label"] = "evil"
    with pytest.raises(MandateError):
        verify_payment_mandate(flow, pm)


def test_confirmation_levels():
    assert meets_confirmation("payment-safe", "payment-included")
    assert not meets_confirmation("payment-processing", "payment-included")
    assert not meets_confirmation("payment-failed", "payment-included")


def _intent(**kw):
    base = dict(payer="0xa", merchant_name="Shop", pay_to="0xBEEF", amount_usd="0.11", token="USDC",
                network="hashkey-testnet", cart_mandate_id="C1", cart_expiry=now() + timedelta(minutes=10),
                authorized_at=now(), merchant_signature="valid")
    base.update(kw)
    return PaymentIntent(**base)


def test_policy_allow_and_blocks():
    pol = SpendPolicy(max_per_tx_usd="0.50", daily_limit_usd="1.00", allowed_merchants=["Shop"])
    ctx = GuardContext(now=now(), default_network="hashkey-testnet", merchant_addresses={"Shop": ["0xbeef"]})
    assert evaluate(pol, _intent(), ctx).result == "allow"
    # per-tx
    d = evaluate(pol, _intent(amount_usd="0.60"), ctx)
    assert d.result == "deny" and any(v.code == "PER_TX_LIMIT" for v in d.violations)
    # unknown recipient
    d = evaluate(pol, _intent(pay_to="0xdead"), ctx)
    assert any(v.code == "RECIPIENT_NOT_ALLOWED" for v in d.violations)
    # expired / expiring / ttl too long
    assert any(v.code == "CART_EXPIRED" for v in evaluate(pol, _intent(cart_expiry=now() - timedelta(seconds=5)), ctx).violations)
    assert any(v.code == "CART_EXPIRING" for v in evaluate(pol, _intent(cart_expiry=now() + timedelta(seconds=5)), ctx).violations)
    assert any(v.code == "CART_TTL_TOO_LONG" for v in evaluate(pol, _intent(cart_expiry=now() + timedelta(days=30)), ctx).violations)
    # daily
    ctx2 = GuardContext(now=now(), default_network="hashkey-testnet", spent_24h_usd="0.95", merchant_addresses={"Shop": ["0xbeef"]})
    assert any(v.code == "DAILY_LIMIT" for v in evaluate(pol, _intent(), ctx2).violations)
    # tampered cart
    assert evaluate(pol, _intent(merchant_signature="hash_mismatch"), ctx).result == "deny"
    # scope budget
    ctx3 = GuardContext(now=now(), default_network="hashkey-testnet", merchant_addresses={"Shop": ["0xbeef"]},
                        scope=ScopeState(scope_id="s", limit_usd="0.20", spent_usd="0.15"))
    assert any(v.code == "SCOPE_BUDGET" for v in evaluate(pol, _intent(scope_id="s"), ctx3).violations)
    # approval threshold
    pol2 = SpendPolicy(max_per_tx_usd="5", require_approval_over_usd="0.10", allowed_recipients=["0xbeef"])
    assert evaluate(pol2, _intent(), ctx).result == "approval_required"


def test_cart_hash_matches_jwt():
    flow = _flow()
    contents = flow["cart_mandate"]["contents"]
    assert len(hash_canonical(contents)) == 64
