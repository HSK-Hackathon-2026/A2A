"""scripts/a2a-buy.py: what the buyer writes down when it orders, and what it later holds a review ticket against.

The seller address comes from the order note (what this buyer was shown when it bought), the settlement transaction
and the amount from the wallet's own payment record. Neither is the market's word at review time.
"""
import argparse
import importlib.util
import json
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[3] / "scripts" / "a2a-buy.py"
PAYER, OTHER = "0x9d01B593A9e901bF0B3512e212e4CCdbFe0E8A82", "0x" + "7e" * 20
SELLER, TX = "0x0eF24Cae179D646c17046059f15E9193bb7E2633", "0x" + "ab" * 32


@pytest.fixture
def buy(tmp_path, monkeypatch):
    spec = importlib.util.spec_from_file_location("a2a_buy_script", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    monkeypatch.setattr(mod, "PURCHASES", tmp_path / "purchases")
    monkeypatch.setattr(mod, "PAYMENTS", tmp_path / "payments")
    (tmp_path / "payments").mkdir()
    return mod


def args(**kw) -> argparse.Namespace:
    return argparse.Namespace(**{"invocation": "inv_1", "seller": None, "payment_tx": None, "payment_chain": None,
                                 "paid_usd": None, **kw})


def order(invocation: str = "inv_1", flow: str = "flow-1") -> dict:
    return {"invocation_id": invocation, "flow_id": flow, "amount_usd": "0.011"}


def paid(buy, flow: str = "flow-1", **change) -> None:
    record = {"outcome": "settled", "payer": PAYER, "chain_id": 11155111,
              "payment": {"tx_signature": TX, "chain": "eip155:11155111", "usd_pay_amount": "0.011", "usd_amount": "0.011"}}
    record.update({k: v for k, v in change.items() if k != "payment"})
    record["payment"].update(change.get("payment", {}))
    (buy.PAYMENTS / f"{flow}.json").write_text(json.dumps(record))


def test_a_purchase_is_known_from_the_order_note_and_the_wallets_payment_record(buy):
    buy.note_purchase(order(), "sign-explainer", SELLER, PAYER)
    paid(buy)
    assert buy.bought(args(), PAYER) == {"seller": SELLER, "payment_tx": TX, "payment_chain_id": 11155111, "paid_usd": "0.011"}


def test_an_order_note_is_never_written_over(buy):
    buy.note_purchase(order(), "sign-explainer", SELLER, PAYER)
    buy.note_purchase(order(), "sign-explainer", SELLER, PAYER)  # the same order seen again: nothing changes
    with pytest.raises(SystemExit):  # the market hands out an invocation id this buyer already used, for another seller
        buy.note_purchase(order(), "other-agent", OTHER, PAYER)
    assert buy.bought(args(), PAYER)["seller"] == SELLER


def test_one_payment_is_not_taken_for_two_purchases(buy):
    buy.note_purchase(order(), "sign-explainer", SELLER, PAYER)
    with pytest.raises(SystemExit):  # a new order that points at the flow of an earlier purchase
        buy.note_purchase(order(invocation="inv_2"), "sign-explainer", SELLER, PAYER)
    assert not (buy.PURCHASES / "inv_2.json").exists()


def test_records_of_another_wallet_or_an_unfinished_payment_are_not_used(buy):
    buy.note_purchase(order(), "sign-explainer", SELLER, PAYER)
    paid(buy, payer=OTHER)
    assert buy.bought(args(), PAYER) == {"seller": SELLER}  # the payment record is another wallet's
    paid(buy, outcome="pending")
    assert buy.bought(args(), PAYER) == {"seller": SELLER}  # not settled: no transaction to point a review at
    paid(buy)
    assert buy.bought(args(), OTHER) == {}  # asked as a wallet that did not make this purchase


def test_the_settlement_chain_is_the_one_hsp_named_and_the_wallets_note_must_agree(buy):
    buy.note_purchase(order(), "sign-explainer", SELLER, PAYER)
    paid(buy, chain_id=None)  # an older record without the wallet's own note of the chain
    assert buy.bought(args(), PAYER)["payment_chain_id"] == 11155111
    paid(buy, chain_id=1)  # the two disagree: no chain id, so the review is not signed
    assert "payment_chain_id" not in buy.bought(args(), PAYER)
    paid(buy, payment={"chain": "sepolia"})
    assert "payment_chain_id" not in buy.bought(args(), PAYER)


def test_a_purchase_without_records_needs_every_fact_from_the_caller(buy):
    assert buy.bought(args(), PAYER) == {}
    assert buy.bought(args(invocation="../../etc/passwd"), PAYER) == {}  # an id never decides a path
    told = buy.bought(args(seller=SELLER, payment_tx=TX, payment_chain=11155111, paid_usd="0.011"), PAYER)
    assert told == {"seller": SELLER, "payment_tx": TX, "payment_chain_id": 11155111, "paid_usd": "0.011"}
