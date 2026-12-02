"""Seller rules of the spend policy (ported from hspkit.auto_pay.seller_ok / seller_chain_reason), the rail-network
default and the renamed order check."""
from datetime import UTC, datetime, timedelta

import pytest
from hspkit.auto_pay import TIERS
from hspkit.policy import SELLER_TIERS, GuardContext, PaymentIntent, SpendPolicy, evaluate, seller_checks
from pydantic import ValidationError

PAY_TO = "0x" + "ab" * 20
NOW = datetime(2026, 12, 2, 3, 0, tzinfo=UTC)


def intent(amount: str = "0.05", kind: str = "payment", **seller) -> PaymentIntent:
    return PaymentIntent(kind=kind, payer="0x" + "11" * 20, merchant_name="Call of Agents", pay_to=PAY_TO,
                         amount_usd=amount, token="USDC", network="sepolia", merchant_signature="valid",
                         cart_expiry=NOW + timedelta(minutes=10), agent_id="echo", agent_name="Echo",
                         reference_ok=True, purpose="payout", **seller)


def ctx() -> GuardContext:
    return GuardContext(now=NOW, merchant_addresses={"Call of Agents": [PAY_TO]}, default_network="sepolia")


def policy(**kw) -> SpendPolicy:
    return SpendPolicy(allowed_merchants=["Call of Agents"], **kw)


def codes(p: SpendPolicy, i: PaymentIntent) -> set[str]:
    return {v.code for v in evaluate(p, i, ctx()).violations}


def test_tiers_match_auto_pay_and_fields_are_validated():
    assert SELLER_TIERS == TIERS
    assert SpendPolicy(min_seller_tier="silver").min_seller_tier == "SILVER"
    for bad in ({"min_seller_tier": "PLATINUM"}, {"min_seller_score": "6"}, {"min_seller_score": "0"},
                {"new_seller_max_usd": "-1"}, {"min_onchain_reviews": -1}, {"min_seller_reviews": -2},
                {"allowed_networks": ["moon"]}, {"max_signature_validity_sec": 0}):
        with pytest.raises(ValidationError):
            SpendPolicy(**bad)
    p = SpendPolicy()
    assert p.allowed_networks == [] and p.max_signature_validity_sec == 3600 and p.min_seller_tier is None
    assert SpendPolicy(allowed_networks=["sepolia", " sepolia", ""]).allowed_networks == ["sepolia"]


def test_empty_networks_mean_the_rail_network():
    assert evaluate(policy(), intent(), ctx()).result == "allow"
    no_rail = GuardContext(now=NOW, merchant_addresses={"Call of Agents": [PAY_TO]})
    assert "NETWORK_NOT_ALLOWED" in {v.code for v in evaluate(policy(), intent(), no_rail).violations}
    assert "NETWORK_NOT_ALLOWED" in codes(policy(allowed_networks=["hashkey-testnet"]), intent())


def test_no_seller_rule_runs_unless_set():
    assert seller_checks(policy(), intent()) == []
    assert evaluate(policy(), intent(seller_tier="RESTRICTED"), ctx()).result == "allow"


def test_tier_rule():
    p = policy(min_seller_tier="BRONZE")
    assert "SELLER_TIER" in codes(p, intent(seller_tier="NEW"))
    assert "SELLER_TIER" in codes(p, intent())  # not known: refused
    assert "SELLER_TIER" in codes(p, intent(seller_tier="WEIRD"))
    assert "SELLER_TIER" not in codes(p, intent(seller_tier="SILVER"))
    assert "SELLER_TIER" in codes(policy(min_seller_tier="RESTRICTED"), intent(seller_tier="RESTRICTED"))
    assert "SELLER_TIER" not in codes(p, intent(seller_exempt=True))  # run by the market itself
    transfer = evaluate(p, intent(kind="transfer"), ctx())  # seller rules are for purchases only
    assert "SELLER_TIER" not in {c.code for c in transfer.checks}


def test_score_rule():
    p = policy(min_seller_score="3.5", min_seller_reviews=3)
    assert "SELLER_SCORE" in codes(p, intent(seller_reviews=5, seller_score="3.1"))
    assert "SELLER_SCORE" not in codes(p, intent(seller_reviews=5, seller_score="4.0"))
    assert "SELLER_SCORE" not in codes(p, intent(seller_reviews=2, seller_score="1.0"))  # too few reviews to judge
    assert "SELLER_SCORE" in codes(p, intent())  # review count not known
    assert "SELLER_SCORE" in codes(p, intent(seller_reviews=5))  # average not known


def test_new_seller_cap():
    p = policy(new_seller_max_usd="0.02")
    assert "SELLER_NEW_CAP" in codes(p, intent("0.05", seller_reviews=0))
    assert "SELLER_NEW_CAP" not in codes(p, intent("0.02", seller_reviews=0))
    assert "SELLER_NEW_CAP" not in codes(p, intent("0.05", seller_reviews=1))
    assert "SELLER_NEW_CAP" in codes(p, intent("0.05"))  # not known, and over the cap
    assert "SELLER_NEW_CAP" not in codes(p, intent("0.01"))  # within the cap nothing needs to be known
    assert "SELLER_NEW_CAP" in codes(p, intent("0.01", seller_reviews=0, listed_price_usd="0.03"))


def test_onchain_rule():
    p = policy(min_onchain_reviews=2, new_seller_max_usd="0.02", min_seller_score="3.5", min_seller_reviews=1)
    base = {"seller_reviews": 4, "seller_score": "4.5"}
    assert "SELLER_ONCHAIN" in codes(p, intent(**base))  # the record could not be read
    assert "SELLER_ONCHAIN" in codes(p, intent(**base, seller_onchain_reviews=1, seller_onchain_claimed=3))
    assert "SELLER_ONCHAIN" in codes(p, intent(**base, seller_onchain_reviews=3, seller_onchain_average="2.0"))
    # enough on-chain reviews for the minimum average to apply, and the average is not known: the rule fails
    assert "SELLER_ONCHAIN" in codes(p, intent(**base, seller_onchain_reviews=3, seller_onchain_claimed=3))
    assert "SELLER_ONCHAIN" in codes(p, intent("0.05", **base, seller_onchain_reviews=1))  # few on chain, over cap
    assert "SELLER_ONCHAIN" not in codes(p, intent("0.02", **base, seller_onchain_reviews=1, seller_onchain_average="4.0"))
    assert "SELLER_ONCHAIN" not in codes(p, intent("0.05", **base, seller_onchain_reviews=3,
                                                  seller_onchain_average="4.0", seller_onchain_claimed=3))
    assert "SELLER_ONCHAIN" not in codes(p, intent(seller_exempt=True))


def test_order_check_is_named_for_hsp():
    d = evaluate(policy(), intent(), ctx())
    ms = next(c for c in d.checks if c.code == "MERCHANT_SIGNATURE")
    assert ms.name == "HSP order checks" and ms.ok
    bad = evaluate(policy(), intent().model_copy(update={"merchant_signature": "invalid"}), ctx())
    assert "MERCHANT_SIGNATURE" in {v.code for v in bad.violations}
    unknown = intent().model_copy(update={"merchant_signature": "unknown_merchant"})
    assert evaluate(policy(require_merchant_signature=False), unknown, ctx()).result == "allow"
