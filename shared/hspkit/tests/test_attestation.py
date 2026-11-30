"""Review attestations: the bytes we send must be the bytes ReviewResolver and EAS expect."""
import re
from pathlib import Path

import pytest
from eth_abi import decode
from eth_utils import keccak
from hspkit.attestation import (
    REVIEW_SCHEMA,
    attest_calldata,
    decode_review,
    payment_ref,
    register_calldata,
    review_data,
    schema_uid,
    selector,
)

SELLER = "0x00000000000000000000000000000000005e11e4"
PAYER = "0x0000000000000000000000000000000000000b0b"
RESOLVER = "0x1111111111111111111111111111111111111111"
TX = "0x" + "ab" * 32
SEPOLIA = 11155111


def review(**kw):
    args = {"ref": "inv_1", "payment_tx": TX, "payment_chain_id": SEPOLIA, "seller": SELLER, "payer": PAYER,
            "amount_usd": "1", "score": 5, "reason": "x"}
    return review_data(**{**args, **kw})


def test_selectors_are_the_ones_eas_exposes():
    # values of the deployed contracts (eas-contracts IEAS.attest, ISchemaRegistry.register)
    assert selector("attest((bytes32,(address,uint64,bool,bytes32,bytes,uint256)))").hex() == "f17325e7"
    assert selector("register(string,address,bool)").hex() == "60d7a278"


def test_review_data_is_eight_static_words_and_round_trips():
    data = review(amount_usd="1.000201", score=4, reason="정확했다")
    assert len(data) == 256  # ReviewResolver rejects any other length
    r = decode_review(data)
    assert r["payment_ref"] == "0x" + payment_ref("inv_1").hex() and r["amount_micros"] == 1_000_201 and r["score"] == 4
    assert r["payment_tx"] == TX and r["payment_chain_id"] == SEPOLIA  # where to look the payment up
    assert r["seller"].lower() == SELLER and r["payer"].lower() == PAYER
    assert r["reason_hash"] == "0x" + keccak(text="정확했다").hex()  # the text itself is not on-chain


@pytest.mark.parametrize("score", [0, 6, True, "5", 4.0])
def test_score_outside_one_to_five_is_not_encoded(score):
    with pytest.raises(ValueError):
        review(score=score)


@pytest.mark.parametrize("bad", [
    {"payment_tx": "0x" + "00" * 32}, {"payment_tx": "0xabc"}, {"payment_tx": "ab" * 32}, {"payment_tx": None},
    {"payment_chain_id": 0}, {"payment_chain_id": "133"}, {"payment_chain_id": True}, {"payment_chain_id": 2**64},
    {"amount_usd": "0"}, {"amount_usd": "0.0000001"},
])
def test_review_without_a_payment_to_point_at_is_not_encoded(bad):
    with pytest.raises(ValueError):  # the contract would reject these too; fail before a transaction is paid for
        review(**bad)


def test_schema_is_the_one_in_the_contract_and_the_uid_follows_eas_formula():
    sol = (Path(__file__).resolve().parents[3] / "contracts" / "src" / "ReviewResolver.sol").read_text(encoding="utf-8")
    in_contract = re.search(r'string public constant SCHEMA =\s*"([^"]+)"', sol)
    assert in_contract and in_contract.group(1) == REVIEW_SCHEMA
    packed = REVIEW_SCHEMA.encode() + bytes.fromhex(RESOLVER[2:]) + b"\x01"  # abi.encodePacked(string, address, bool)
    assert schema_uid(REVIEW_SCHEMA, RESOLVER) == "0x" + keccak(packed).hex()


@pytest.mark.parametrize("ref", ["", " inv_1", "inv_1 ", "inv 1", "inv_1\n", "inv​_1", "INV_1", "Inv_1", "x" * 129,
                                 None, 123])
def test_payment_reference_has_one_spelling(ref):
    with pytest.raises(ValueError):
        payment_ref(ref)


def test_schema_uid_changes_with_the_resolver():
    a, b = schema_uid(REVIEW_SCHEMA, RESOLVER), schema_uid(REVIEW_SCHEMA, PAYER)
    assert a != b and len(a) == 66 and schema_uid(REVIEW_SCHEMA, RESOLVER, False) != a


def test_attest_calldata_carries_the_schema_recipient_and_data():
    data = review()
    uid = schema_uid(REVIEW_SCHEMA, RESOLVER)
    raw = bytes.fromhex(attest_calldata(uid, SELLER, data)[2:])
    assert raw[:4].hex() == "f17325e7"
    ((schema, (recipient, expiry, revocable, ref_uid, body, value)),) = decode(
        ["(bytes32,(address,uint64,bool,bytes32,bytes,uint256))"], raw[4:])
    assert "0x" + schema.hex() == uid and recipient.lower() == SELLER and body == data
    assert (expiry, revocable, ref_uid, value) == (0, True, b"\x00" * 32, 0)
    reg = bytes.fromhex(register_calldata(RESOLVER)[2:])
    assert decode(["string", "address", "bool"], reg[4:]) == (REVIEW_SCHEMA, RESOLVER, True)
