"""The buyer signs a review only after holding the market's ticket against its own values and its own node.

Each test is a way a market (or someone in between) could try to get the paying wallet's signature on something
the buyer did not mean.
"""
import json

import pytest
from eth_account import Account
from hspkit.attestation import (
    REVIEW_SCHEMA,
    attest_digest,
    eas_domain,
    parse_signature,
    review_data,
    review_facts,
    schema_uid,
    sign_digest,
    signer_of,
    voucher_digest,
)
from hspkit.review_sign import MAX_AHEAD, review_to_sign, sign_with_key_file

# anvil's published development keys: they hold nothing anywhere but on a local anvil chain
GATE_KEY = "0xac0974bec39a17e36ba4a6b4d238ff944bacb478cbed5efcae784d7bf4f2ff80"
PAYER_KEY = "0x59c6995e998f97a5a0044966f0945389dc9e86dae88c7a8412f4603b6b78690d"
GATE, PAYER = Account.from_key(GATE_KEY).address, Account.from_key(PAYER_KEY).address
RESOLVER, OTHER_RESOLVER = "0x" + "aa" * 20, "0x" + "bb" * 20
SELLER = "0x3C44CdDdB6a900fa2b585dd299e03d12FA4293BC"
CHAIN, NOW = 133, 1_800_000_000.0
MINE = {"ref": "inv_1", "payment_tx": "0x" + "ab" * 32, "payment_chain_id": 11155111, "seller": SELLER, "payer": PAYER,
        "amount_usd": "0.05", "score": 4, "reason": "It was good"}


def ticket(resolver: str = RESOLVER, nonce: int = 7, deadline: int = int(NOW) + 3600, **change) -> dict:
    """What an honest market hands over, with ``change`` applied to the review before it vouches for it."""
    facts = review_facts(**{**MINE, **change})
    data = review_data(facts, sign_digest(GATE_KEY, voucher_digest(facts, resolver, CHAIN)))
    return {"data": "0x" + data.hex(), "schema": schema_uid(REVIEW_SCHEMA, resolver), "nonce": nonce, "deadline": deadline}


BOUGHT = {"seller": SELLER, "payment_tx": MINE["payment_tx"], "payment_chain_id": 11155111, "paid_usd": "0.0504"}


def ask(t: dict, **kw):
    own = {"payer": PAYER, "invocation_id": "inv_1", "score": 4, "reason": "It was good", "resolver": RESOLVER,
           "chain_id": CHAIN, "chain_domain": eas_domain(CHAIN), "eas_nonce": 7, "now": NOW, "bought": BOUGHT}
    return review_to_sign(t, **{**own, **kw})


def test_a_ticket_that_matches_gives_the_message_eas_will_check():
    t = ticket()
    digest, reasons, review = ask(t)
    assert reasons == [] and review["gate"] == GATE and review["seller"] == SELLER and review["score"] == 4
    assert digest == attest_digest(chain_id=CHAIN, attester=PAYER, schema=schema_uid(REVIEW_SCHEMA, RESOLVER),
                                   recipient=SELLER, data=bytes.fromhex(t["data"][2:]), nonce=7, deadline=t["deadline"])


def test_the_message_is_built_from_the_buyers_values_not_the_markets():
    t = {**ticket(), "digest": "0x" + "ee" * 32, "attester": GATE, "recipient": GATE, "typed_data": {"primaryType": "Other"}}
    digest, reasons, _ = ask(t)
    assert reasons == [] and digest == ask(ticket())[0]  # whatever else the ticket says is not what gets signed


@pytest.mark.parametrize("change, word", [
    ({"score": 5}, "score differs"),
    ({"reason": "It was the best"}, "review text differs"),
    ({"ref": "inv_2"}, "another payment"),
    ({"payer": GATE}, "not the buyer's wallet"),
])
def test_a_review_that_is_not_what_the_buyer_wrote_is_not_signed(change, word):
    digest, reasons, _ = ask(ticket(**change))
    assert digest is None and any(word in r for r in reasons), reasons


@pytest.mark.parametrize("change, word", [
    ({"seller": "0x" + "22" * 20}, "shown at purchase"),            # the review is moved to another seller
    ({"payment_tx": "0x" + "cd" * 32}, "wallet's payment record"),  # …or pinned on a payment that is not the buyer's
    ({"payment_chain_id": 999}, "wallet's payment record"),
    ({"amount_usd": "1000"}, "more than was paid"),                 # …or made to weigh more than was paid
    ({"amount_usd": "0.050401"}, "more than was paid"),
])
def test_a_review_of_another_seller_or_another_payment_is_not_signed(change, word):
    """A real voucher from a real gate, every field the buyer typed in order: only its own record of the purchase
    tells the buyer that the seller, the payment or the amount is not the one it means."""
    digest, reasons, review = ask(ticket(**change))
    assert digest is None and any(word in r for r in reasons), reasons
    assert review["gate"] == GATE  # the voucher itself is fine: the market vouched for the altered review


def test_no_more_than_was_paid_but_less_is_fine():
    assert ask(ticket(amount_usd="0.0504"))[1] == [] and ask(ticket(amount_usd="0.05"))[1] == []


@pytest.mark.parametrize("missing", ["seller", "payment_tx", "payment_chain_id", "paid_usd"])
def test_a_purchase_the_buyer_has_no_record_of_is_not_reviewed_on_chain(missing):
    digest, reasons, _ = ask(ticket(), bought={k: v for k, v in BOUGHT.items() if k != missing})
    assert digest is None and "purchase record" in reasons[0]
    for junk in ("", None, "0x12", "zero"):
        assert ask(ticket(), bought={**BOUGHT, missing: junk})[0] is None


def test_a_review_that_names_the_buyer_as_its_seller_is_not_signed():
    digest, reasons, _ = ask(ticket(seller=GATE), payer=GATE)  # the review data says payer PAYER; asked as GATE
    assert digest is None and reasons


def test_a_ticket_for_another_review_contract_is_not_signed():
    digest, reasons, _ = ask(ticket(resolver=OTHER_RESOLVER))  # the market's own contract, not the one in the policy
    assert digest is None and any("schema the market presented" in r for r in reasons)
    # the same ticket with the schema field rewritten to look right: the message is still built for the policy's
    # contract, and the voucher inside no longer belongs to a gate of it
    forged = {**ticket(resolver=OTHER_RESOLVER), "schema": schema_uid(REVIEW_SCHEMA, RESOLVER)}
    digest, reasons, review = ask(forged)
    assert reasons == [] and review["gate"] != GATE  # the caller asks the policy's contract whether this is a gate


def test_the_turn_and_the_deadline_come_from_the_buyers_own_view():
    assert ask(ticket(nonce=8))[0] is None  # not the turn the chain says
    assert ask(ticket(), eas_nonce=8)[0] is None
    assert ask(ticket(deadline=int(NOW)))[0] is None  # already over
    assert ask(ticket(deadline=int(NOW - 1)))[0] is None
    assert ask(ticket(deadline=int(NOW + MAX_AHEAD) + 1))[0] is None  # could be carried to the chain long after
    assert ask(ticket(deadline=int(NOW + MAX_AHEAD)))[0] is not None


@pytest.mark.parametrize("silent", ["chain_id", "chain_domain", "eas_nonce"])
def test_nothing_is_signed_when_the_buyers_node_does_not_answer(silent):
    digest, reasons, _ = ask(ticket(), **{silent: None})
    assert digest is None and "node did not answer" in reasons[0]


def test_nothing_is_signed_for_another_chain_or_another_eas():
    assert ask(ticket(), chain_id=1, chain_domain=eas_domain(1))[0] is None  # not a chain reviews are written on
    assert ask(ticket(), chain_domain=eas_domain(177))[0] is None  # the node's EAS signs under another domain
    assert ask(ticket(), chain_domain=b"\x00" * 32)[0] is None


@pytest.mark.parametrize("data", ["0x", "0x00", "not hex", None, "0x" + "00" * 351, "0x" + "00" * 384])
def test_a_ticket_that_cannot_be_read_is_not_signed(data):
    digest, reasons, _ = ask({**ticket(), "data": data})
    assert digest is None and reasons


def test_a_ticket_without_a_turn_or_a_deadline_is_not_signed():
    t = ticket()
    assert ask({k: v for k, v in t.items() if k != "nonce"})[0] is None
    assert ask({**t, "deadline": "soon"})[0] is None


def test_the_key_file_must_be_the_paying_wallets(tmp_path):
    digest, _, _ = ask(ticket())
    mine, other = tmp_path / "payer.json", tmp_path / "gate.json"
    mine.write_text(json.dumps({"key": PAYER_KEY}))
    other.write_text(json.dumps({"key": GATE_KEY}))
    signature = sign_with_key_file(digest, mine, PAYER)
    assert signer_of(digest, parse_signature(signature)) == PAYER
    with pytest.raises(ValueError):
        sign_with_key_file(digest, other, PAYER)
    with pytest.raises(OSError):
        sign_with_key_file(digest, tmp_path / "missing.json", PAYER)
