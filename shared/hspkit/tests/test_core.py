from datetime import timedelta

import pytest
from hspkit import es256k, hmac_auth, x402
from hspkit.canonical import canonical_json, fmt_amount, hash_canonical, to_units
from hspkit.hsp_mcp_pay import cart_mandate
from hspkit.hsp_status import meets_confirmation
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


def test_hmac_signature_of_market_calls():
    sig = hmac_auth.hmac_hex("secret", "1709123456.{}")
    assert len(sig) == 64 and sig == hmac_auth.hmac_hex("secret", b"1709123456.{}")
    assert hmac_auth.safe_equal(sig, sig) and not hmac_auth.safe_equal(sig, hmac_auth.hmac_hex("other", "1709123456.{}"))


def test_request_fingerprint_binds_agent_and_input():
    a = x402.request_fingerprint("web-search", {"query": "x", "n": 1})
    assert a == x402.request_fingerprint("web-search", {"n": 1, "query": "x"})  # key order does not matter
    assert a != x402.request_fingerprint("web-search", {"query": "y", "n": 1})
    assert a != x402.request_fingerprint("translator", {"query": "x", "n": 1})


def test_order_from_402_reads_only_an_hsp_order():
    order = {"error": "payment_required", "rail": "hsp-mcp", "flow_id": "flow_1", "invocation_id": "inv_1",
             "merchant_name": "Call of Agents", "pay_to": "0x" + "11" * 20, "amount_usd": "0.011",
             "network": "sepolia", "coin": "USDC"}
    assert x402.order_from_402(order) is order
    assert x402.expected_from_order(order) == {"merchant_name": "Call of Agents", "pay_to": "0x" + "11" * 20,
                                               "amount_usd": "0.011", "network": "sepolia", "coin": "USDC"}
    assert x402.order_from_402({**order, "rail": "gateway"}) is None
    assert x402.order_from_402({**order, "pay_to": ""}) is None
    assert x402.order_from_402({"error": "payment_not_confirmed"}) is None and x402.order_from_402("text") is None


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


def test_cart_hash_is_stable():
    contents = cart_mandate(order_id="inv_1", payment_request_id="pr-inv_1", label="call", amount_usd="0.11",
                            token=find_token("sepolia", "USDC"), cart_expiry=now() + timedelta(minutes=10))["contents"]
    assert len(hash_canonical(contents)) == 64 and hash_canonical(contents) == hash_canonical(dict(contents))


ORDER_402 = {"error": "payment_required", "rail": "hsp-mcp", "flow_id": "flow_1", "invocation_id": "inv_1",
             "merchant_name": "Call of Agents", "pay_to": "0x" + "11" * 20, "amount_usd": "0.011",
             "network": "sepolia", "coin": "USDC"}


class _PaidGuard:
    async def authorize(self, wallet_id, flow_id, **kw):
        return {"decision_id": "dec_1", "execution_status": "executed", "payment": {"status": "payment-included"}}


def test_a_paid_retry_that_fails_in_transport_is_unconfirmed_not_an_error():
    """After the guard has paid, a timeout or a dropped connection of the retry (it includes the seller's run) is
    asked again, then reported as unconfirmed with the invocation id: never as a plain error."""
    import asyncio

    import httpx

    seen: list = []

    def handle(request: httpx.Request) -> httpx.Response:
        seen.append(request.headers.get(x402.PAYMENT_HEADER))
        if request.headers.get(x402.PAYMENT_HEADER) is None:
            return httpx.Response(402, json=ORDER_402)
        raise httpx.ReadTimeout("the agent is still running", request=request)

    pc = x402.PayingClient(_PaidGuard(), "w1", agent="test", redeem_wait=0.05, poll=0.01,
                           transport=httpx.MockTransport(handle))
    with pytest.raises(x402.PaymentUnconfirmed) as e:
        asyncio.run(pc.request("POST", "http://market.test/api/v1/agents/a/invoke", json_body={"input": {}}))
    assert e.value.invocation_id == "inv_1" and e.value.decision["decision_id"] == "dec_1"
    assert seen[0] is None and len(seen) >= 2 and set(seen[1:]) == {"inv_1"}  # asked again, never ordered again


def test_ensure_wallet_finds_a_known_wallet_without_reading_its_balance(tmp_path):
    """Start-up must not wait on the payment chain: a stored wallet is found in the wallet list (no balance read)."""
    import asyncio

    from hspkit.bootstrap import ensure_wallet

    class Guard:
        def __init__(self):
            self.calls: list = []

        async def create_wallet(self, label, kind, *, policy=None, owner=None):
            self.calls.append("create")
            return {"id": "w1", "address": "0x" + "22" * 20, "kind": kind}

        async def list_wallets(self, kind=None):
            self.calls.append("list")
            return [{"id": "w1", "address": "0x" + "22" * 20, "kind": "treasury"}]

        async def get_wallet(self, wallet_id):  # reads balances from the payment chain
            self.calls.append("get")
            raise AssertionError("get_wallet reads the chain")

    g = Guard()
    first = asyncio.run(ensure_wallet(g, tmp_path, "treasury:market", "Treasury", "treasury"))
    again = asyncio.run(ensure_wallet(g, tmp_path, "treasury:market", "Treasury", "treasury"))
    assert first["id"] == again["id"] == "w1" and g.calls == ["create", "list"]
