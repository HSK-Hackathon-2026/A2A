"""Paying with nobody at the keyboard: the owner's policy and the chain's answers decide, and anything the policy
does not allow is refused."""
import asyncio
import json
from decimal import Decimal

import pytest
from hspkit.auto_pay import (
    ChainView,
    PolicyError,
    chain_reasons,
    decide,
    domain_separator,
    load_policy,
    screen_address,
    seller_chain_reason,
    seller_ok,
)
from hspkit.chain_fake import FakeChainNode

USDC = "0x1c7D4B196Cb0C7B01d743Fbc6116a902379C7238"
PAYEE, PAYER = "0xCDd6c69e04C8FE14877102A201037DCda3AAe092", "0x9d01B593A9e901bF0B3512e212e4CCdbFe0E8A82"
LOOKALIKE = "0xCDd6" + "11" * 16 + "e092"  # the same first and last characters as PAYEE, another address
DOMAIN = {"name": "USDC", "version": "2", "chainId": 11155111, "verifyingContract": USDC}
POLICY = {"max_usd": "0.05", "daily_usd": "0.20", "payees": [PAYEE], "merchants": ["Call of Agents"],
          "rpcs": {"11155111": "https://node.test"}, "payer": PAYER}


def policy(tmp_path, **changes):
    path = tmp_path / "policy.json"
    path.write_text(json.dumps({**POLICY, **changes}), encoding="utf-8")
    return load_policy(path)


def facts(**changes):
    base = {"merchant_name": "Call of Agents", "pay_to": PAYEE, "signed_to": PAYEE, "payer": PAYER,
            "amount_usd": "0.011", "token_amount": "0.011004 USDC", "token_total_raw": "11004", "token_address": USDC,
            "chain_id": 11155111, "protocol": "eip3009", "domain": dict(DOMAIN), "nonce": "0x" + "ab" * 32, "warnings": []}
    return {**base, **changes}


def test_the_policy_file_is_read_strictly(tmp_path):
    p = policy(tmp_path)
    assert p.max_usd == Decimal("0.05") and p.payees == {PAYEE.lower()} and p.rpcs == {11155111: "https://node.test"}
    for bad in ({"max_usdd": "1"}, {"max_usd": "0"}, {"max_usd": "abc"}, {"payees": []}, {"payees": ["0x12"]},
                {"payees": ["0x" + "00" * 20]}, {"payees": ["0x" + "00" * 18 + "dead"]}, {"merchants": []},
                {"daily_usd": "0.01"}, {"min_tier": "PLATINUM"}, {"rpcs": {"sepolia": "https://x"}},
                {"rpcs": {"1": "ftp://x"}}, {"rpcs": {"1": "http://node.test"}}, {"chain_checks": "no"}, {"payer": "0x12"},
                {"servers": ["http://plain.test"]}, {"review_rpc": "https://x"}, {"min_onchain_reviews": -1}):
        with pytest.raises(PolicyError):
            policy(tmp_path, **bad)
    for missing in ("max_usd", "daily_usd", "payees", "merchants", "payer"):  # a missing limit is not "no limit"
        path = tmp_path / "p.json"
        path.write_text(json.dumps({k: v for k, v in POLICY.items() if k != missing}), encoding="utf-8")
        with pytest.raises(PolicyError):
            load_policy(path)
    with pytest.raises(PolicyError):
        load_policy(tmp_path / "nope.json")
    assert policy(tmp_path, rpcs={"31337": "http://127.0.0.1:8545"}).rpcs == {31337: "http://127.0.0.1:8545"}  # this machine
    open_file = tmp_path / "open.json"
    open_file.write_text(json.dumps(POLICY), encoding="utf-8")
    open_file.chmod(0o666)  # whoever can write the file sets the limits
    with pytest.raises(PolicyError):
        load_policy(open_file)


def test_addresses_nobody_should_pay():
    assert screen_address(PAYEE, [PAYEE]) is None and screen_address(PAYER, [PAYEE]) is None
    assert "zero address" in screen_address("0x" + "00" * 20, [])
    assert "reserved system address" in screen_address("0x" + "00" * 19 + "09", [])
    assert "burn address" in screen_address("0x" + "00" * 18 + "dEaD", [])
    assert "address poisoning" in screen_address(LOOKALIKE, [PAYEE])  # the ends match, the address does not
    assert screen_address("0x1234", []) and screen_address(None, [])


def test_the_seller_is_looked_at_before_anything_is_ordered(tmp_path):
    p = policy(tmp_path, min_tier="NEW", min_score="3.5", min_reviews=3, new_seller_max_usd="0.02")
    good = {"tier": "SILVER", "counted": 13, "average": "4.75"}
    assert seller_ok(p, good, "0.011") is None
    assert seller_ok(p, None, "0.011") is None and seller_ok(p, {"exempt": True}, "0.011") is None  # the market's own
    assert "per-payment limit of $0.05" in seller_ok(p, good, "0.06")
    assert "RESTRICTED" in seller_ok(p, {"tier": "RESTRICTED", "counted": 5, "average": "1.2"}, "0.01")
    assert "below the policy minimum 3.5" in seller_ok(p, {"tier": "BRONZE", "counted": 4, "average": "3.1"}, "0.01")
    assert seller_ok(p, {"tier": "NEW", "counted": 2, "average": "1.0"}, "0.01") is None  # too few reviews to judge by
    assert "no reviews" in seller_ok(p, {"tier": "NEW", "counted": 0, "average": "0"}, "0.03")
    assert seller_ok(p, {"tier": "NEW", "counted": 0, "average": "0"}, "0.02") is None
    assert "Unknown seller tier" in seller_ok(p, {"tier": "DIAMOND"}, "0.01")
    strict = policy(tmp_path, min_tier="SILVER")
    assert "BRONZE" in seller_ok(strict, {"tier": "BRONZE", "counted": 9, "average": "5"}, "0.01")


def test_what_the_wallet_signs_by_itself(tmp_path):
    p, zero = policy(tmp_path), Decimal(0)
    assert decide(p, "sign", facts(), zero) is None
    assert decide(p, "submit", facts(final_verified=True), zero) is None
    refused = {
        "raised warnings": facts(warnings=["[FEE_HIGH] The fee is high"]),
        "Team name not in the policy": facts(merchant_name="Call 0f Agents"),
        "Recipient address not in the policy": facts(pay_to=PAYER, signed_to=PAYER),
        "address poisoning": facts(pay_to=LOOKALIKE, signed_to=LOOKALIKE),
        "address in the signature": facts(signed_to=PAYER),
        "per-payment limit of $0.05": facts(token_amount="0.060000 USDC"),
        "amount cannot be read": facts(token_amount="lots"),
    }
    for word, f in refused.items():
        assert word in decide(p, "sign", f, zero), word
    assert "per-payment limit of $0.05" in decide(p, "sign", facts(amount_usd="0.06"), zero)  # what was asked counts too, not only what moves
    assert "24 h limit" in decide(p, "sign", facts(), Decimal("0.19"))
    assert decide(p, "sign", facts(), Decimal("0.18")) is None
    assert "No confirmation" in decide(p, "submit", facts(), zero)  # nobody compared what is submitted with what was signed
    assert "Unknown step" in decide(p, "pay", facts(), zero)
    assert "belongs to wallet" in decide(p, "sign", facts(payer=PAYEE), zero)  # the policy is one wallet's, not whoever holds the file


def test_domain_separator_is_the_one_sepolia_usdc_reports():
    # read from the contract on Ethereum Sepolia on 2026-12-01
    assert domain_separator(DOMAIN) == "0xb90e5057db141a932946e64d09ccb7ffc9b00bd79fec26f698d29af0c83320a6"
    assert domain_separator({**DOMAIN, "salt": "0x00"}) is None and domain_separator({"name": "USDC"}) is None


def ask(node: FakeChainNode, **changes) -> list[str]:
    return asyncio.run(chain_reasons(ChainView("https://node.test", transport=node.transport), facts(**changes)))


def test_the_chain_is_asked_before_signing():
    node = FakeChainNode(DOMAIN)
    assert ask(node) == []
    node.chain = 1
    assert "not a node of the payment chain" in ask(node)[0]
    node.chain, node.domain = 11155111, {**DOMAIN, "name": "USD Coin"}  # a contract that is not the token we sign for
    assert any("differs from the domain" in r for r in ask(node))
    node.domain = DOMAIN
    node.frozen = {PAYEE.lower()}
    assert any("frozen by the token issuer" in r and "recipient address" in r for r in ask(node))
    node.frozen = set()
    node.spend(PAYER, "0x" + "ab" * 32)
    assert any("already been used" in r for r in ask(node))  # a quote that hands back a number already spent
    node.used, node.balance = set(), 11_003
    assert any("balance is too low" in r for r in ask(node))
    node.balance, node.down = 40_000_000, True
    assert ask(node) != []  # no answer is a reason, not a pass


def test_a_spent_signature_is_known_from_the_chain():
    node = FakeChainNode(DOMAIN)
    view = ChainView("https://node.test", transport=node.transport)
    nonce = "0x" + "cd" * 32
    assert asyncio.run(view.authorization_used(USDC, PAYER, nonce)) is False
    node.spend(PAYEE, nonce)  # someone else's number: not ours
    assert asyncio.run(view.authorization_used(USDC, PAYER, nonce)) is False
    node.spend(PAYER, nonce)
    assert asyncio.run(view.authorization_used(USDC, PAYER, nonce)) is True
    assert asyncio.run(view.authorization_used(USDC, PAYER, "0x1234")) is None  # not a nonce: not known
    node.down = True
    assert asyncio.run(view.authorization_used(USDC, PAYER, nonce)) is None


def test_the_seller_is_judged_by_the_review_contract_not_by_the_markets_word(tmp_path):
    resolver, seller = "0xA3E7E259021f83e83967Fd25605490911B0b2C2e", "0x0eF24Cae179D646c17046059f15E9193bb7E2633"
    p = policy(tmp_path, review_rpc="https://reviews.test", review_resolver=resolver, min_score="3.5", min_reviews=3,
               min_onchain_reviews=2, new_seller_max_usd="0.02")
    node = FakeChainNode(DOMAIN)
    node.resolver, node.reviews[seller.lower()] = resolver, (5, 460)
    view = ChainView("https://reviews.test", transport=node.transport)
    record = asyncio.run(view.review_record(resolver, seller))
    assert record == (5, Decimal("4.6")) and seller_chain_reason(p, record, 5, "0.04") is None
    assert "than the chain holds (5)" in seller_chain_reason(p, record, 9, "0.01")       # the market claims records the chain lacks
    assert "below the policy minimum 3.5" in seller_chain_reason(p, (4, Decimal("2.5")), 0, "0.01")  # whatever tier the market shows
    assert "paid at most $0.02" in seller_chain_reason(p, (1, Decimal("5")), 1, "0.03")      # few records: the small ceiling
    assert seller_chain_reason(p, (1, Decimal("5")), 1, "0.02") is None
    assert "could not be read from the chain" in seller_chain_reason(p, None, 0, "0.01")          # no answer is not a pass
    assert asyncio.run(view.review_record("0x" + "77" * 20, seller)) is None      # another contract: no answer
    node.resolver_version = "1.0.0"  # the older contract: its counts were written by the market alone
    assert asyncio.run(view.review_record(resolver, seller)) is None
    node.resolver_version = "2.0.0"


def test_a_seller_whose_chain_record_cannot_be_read_is_at_most_a_new_seller(tmp_path):
    strict = policy(tmp_path, review_rpc="https://reviews.test", review_resolver="0x" + "aa" * 20)
    assert "2.0.0" in seller_chain_reason(strict, None, 0, "0.001")  # says what may be wrong, and does not buy
    lax = policy(tmp_path, review_rpc="https://reviews.test", review_resolver="0x" + "aa" * 20, chain_checks=False,
                 new_seller_max_usd="0.02", min_onchain_reviews=1)
    assert "0.02" in seller_chain_reason(lax, None, 0, "0.05")  # going on without the chain is not going on without a limit
    assert seller_chain_reason(lax, None, 0, "0.02") is None
