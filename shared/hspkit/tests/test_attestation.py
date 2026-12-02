"""Review attestations: the bytes we sign and send must be the bytes ReviewResolver and EAS expect."""
import re
from pathlib import Path

import pytest
from eth_abi import decode
from eth_account import Account
from eth_account.messages import _hash_eip191_message, encode_typed_data
from eth_utils import keccak
from hspkit.attestation import (
    ATTEST_TYPE,
    EAS_ADDRESS,
    REVIEW_DATA_BYTES,
    REVIEW_SCHEMA,
    ZERO32,
    attest_by_delegation_calldata,
    attest_digest,
    attest_typed_data,
    decode_review,
    eas_domain,
    parse_signature,
    payment_ref,
    register_calldata,
    review_data,
    review_facts,
    schema_uid,
    selector,
    sign_digest,
    signature_hex,
    signer_of,
    void_calldata,
    voucher_digest,
)

SELLER = "0x00000000000000000000000000000000005e11e4"
PAYER = "0x0000000000000000000000000000000000000b0b"
RESOLVER = "0x1111111111111111111111111111111111111111"
TX = "0x" + "ab" * 32
SEPOLIA = 11155111
GATE_KEY = "0xac0974bec39a17e36ba4a6b4d238ff944bacb478cbed5efcae784d7bf4f2ff80"  # anvil dev key 0
BUYER_KEY = "0x59c6995e998f97a5a0044966f0945389dc9e86dae88c7a8412f4603b6b78690d"  # anvil dev key 1
GATE = Account.from_key(GATE_KEY).address
BUYER = Account.from_key(BUYER_KEY).address
SECP256K1_N = 0xFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFEBAAEDCE6AF48A03BBFD25E8CD0364141
SCHEMA = schema_uid(REVIEW_SCHEMA, RESOLVER)


def facts(**kw):
    args = {"ref": "inv_1", "payment_tx": TX, "payment_chain_id": SEPOLIA, "seller": SELLER, "payer": PAYER,
            "amount_usd": "1", "score": 5, "reason": "x"}
    return review_facts(**{**args, **kw})


def data_for(**kw):
    f = facts(**kw)
    return review_data(f, sign_digest(GATE_KEY, voucher_digest(f, RESOLVER, 133)))


def test_selectors_are_the_ones_eas_exposes():
    # values of the deployed contracts (eas-contracts IEAS.attestByDelegation, ISchemaRegistry.register)
    assert selector("attestByDelegation((bytes32,(address,uint64,bool,bytes32,bytes,uint256),(uint8,bytes32,bytes32),"
                    "address,uint64))").hex() == "3c042715"
    assert selector("register(string,address,bool)").hex() == "60d7a278"


def test_eas_signs_under_the_domain_both_chains_report():
    # read from getDomainSeparator() on the live chains: testnet 133 and mainnet 177
    assert eas_domain(133).hex() == "c3e5cfb31e3126705849a4f79543fac15208b855e1345ff58faf552c2896612e"
    assert eas_domain(177).hex() == "4cff8057caacf43c20ed5c570f8bdc7b32daf5049ccc98e4140b2aa684dbb5c2"


def test_the_attest_type_is_the_one_eas_reports():
    assert ATTEST_TYPE.hex() == "feb2925a02bae3dae48d424a0437a2b6ac939aa9230ddc55a1a76f065d988076"  # getAttestTypeHash()


def test_the_digest_the_buyer_signs_is_what_a_wallet_hashes_from_the_typed_data():
    data = data_for()
    fields = {"chain_id": 133, "attester": PAYER, "schema": SCHEMA, "recipient": SELLER, "data": data,
              "nonce": 7, "deadline": 1_900_000_000}
    typed = attest_typed_data(**fields)
    assert typed["primaryType"] == "Attest" and typed["domain"]["verifyingContract"] == EAS_ADDRESS
    assert typed["message"]["revocable"] is False and typed["message"]["expirationTime"] == 0
    wallet = _hash_eip191_message(encode_typed_data(full_message=typed))
    assert attest_digest(**fields) == wallet
    # what the buyer is shown is what is signed: any change to a field changes the digest
    for name, other in (("nonce", 8), ("deadline", 1_900_000_001), ("chain_id", 177), ("attester", GATE),
                        ("recipient", GATE), ("schema", schema_uid(REVIEW_SCHEMA, GATE)),
                        ("data", data_for(score=4))):
        assert attest_digest(**{**fields, name: other}) != wallet, name


def test_review_data_is_eleven_static_words_and_round_trips():
    f = facts(amount_usd="1.000201", score=4, reason="Accurate — every source was cited")
    voucher = sign_digest(GATE_KEY, voucher_digest(f, RESOLVER, 133))
    data = review_data(f, voucher)
    assert len(data) == REVIEW_DATA_BYTES == 352  # ReviewResolver rejects any other length
    r = decode_review(data)
    assert r["payment_ref"] == "0x" + payment_ref("inv_1").hex() and r["amount_micros"] == 1_000_201 and r["score"] == 4
    assert r["payment_tx"] == TX and r["payment_chain_id"] == SEPOLIA  # where to look the payment up
    assert r["seller"].lower() == SELLER and r["payer"].lower() == PAYER
    # the text itself is not on-chain
    assert r["reason_hash"] == "0x" + keccak(text="Accurate — every source was cited").hex()
    assert r["facts"] == f and r["voucher"] == voucher
    assert signer_of(voucher_digest(r["facts"], RESOLVER, 133), r["voucher"]) == GATE
    for bad in (data[:-32], data + b"\x00" * 32, b""):
        with pytest.raises(ValueError):
            decode_review(bad)


def test_voucher_covers_every_fact_the_resolver_and_the_chain():
    f = facts()
    base = voucher_digest(f, RESOLVER, 133)
    others = [payment_ref("inv_2"), b"\xcd" * 32, SEPOLIA + 1, PAYER, SELLER, 2_000_000, 4, keccak(text="y")]
    assert len(others) == len(f) == 8
    for i, other in enumerate(others):
        assert other != f[i]
        assert voucher_digest([*f[:i], other, *f[i + 1:]], RESOLVER, 133) != base, f"fact {i}"
    assert voucher_digest(f, GATE, 133) != base and voucher_digest(f, RESOLVER, 177) != base
    assert voucher_digest(f, RESOLVER, 133) == base  # and it is deterministic


def test_the_voucher_signature_names_the_gate_and_nobody_else():
    f = facts()
    digest = voucher_digest(f, RESOLVER, 133)
    sig = sign_digest(GATE_KEY, digest)
    assert signer_of(digest, sig) == GATE
    assert signer_of(voucher_digest(f, RESOLVER, 177), sig) != GATE  # carried to another chain: someone else


def test_signature_hex_is_r_s_v_and_parses_back():
    sig = sign_digest(BUYER_KEY, keccak(text="m"))
    text = signature_hex(sig)
    assert re.fullmatch(r"0x[0-9a-f]{130}", text) and int(text[-2:], 16) in (27, 28)
    assert parse_signature(text) == sig and parse_signature(text.upper().replace("0X", "0x")) == sig


def test_a_signature_that_is_not_65_bytes_low_s_and_v_27_or_28_is_refused():
    v, r, s = sign_digest(BUYER_KEY, keccak(text="m"))
    good = r.hex() + s.hex()
    high_s = (SECP256K1_N - int.from_bytes(s, "big")).to_bytes(32, "big").hex()
    for bad in ("0x" + good, "0x" + good + "1b00", "0x" + good[:-2] + "1b", "", None, 5, bytes.fromhex(good + "1b"),
                "0x" + good + "zz",
                "0x" + good + "00", "0x" + good + "01", "0x" + good + "1d", "0x" + good + "ff",  # v
                "0x" + r.hex() + high_s + "1b", "0x" + r.hex() + high_s + "1c",  # s in the upper half
                "0x" + "00" * 32 + s.hex() + "1b"):  # r of zero
        with pytest.raises(ValueError):
            parse_signature(bad)
    assert parse_signature("0x" + good + "1b")[0] == 27 and parse_signature("0x" + good + "1c")[0] == 28


@pytest.mark.parametrize("score", [0, 6, True, "5", 4.0])
def test_score_outside_one_to_five_is_not_encoded(score):
    with pytest.raises(ValueError):
        facts(score=score)


@pytest.mark.parametrize("bad", [
    {"payment_tx": "0x" + "00" * 32}, {"payment_tx": "0xabc"}, {"payment_tx": "ab" * 32}, {"payment_tx": None},
    {"payment_chain_id": 0}, {"payment_chain_id": "133"}, {"payment_chain_id": True}, {"payment_chain_id": 2**64},
    {"amount_usd": "0"}, {"amount_usd": "0.0000001"},
])
def test_review_without_a_payment_to_point_at_is_not_encoded(bad):
    with pytest.raises(ValueError):  # the contract would reject these too; fail before anything is signed
        facts(**bad)


def test_schema_is_the_one_in_the_contract_and_the_uid_follows_eas_formula():
    sol = (Path(__file__).resolve().parents[3] / "contracts" / "src" / "ReviewResolver.sol").read_text(encoding="utf-8")
    in_contract = re.search(r'string public constant SCHEMA =\s*"([^"]+)"', sol)
    assert in_contract and in_contract.group(1) == REVIEW_SCHEMA
    packed = REVIEW_SCHEMA.encode() + bytes.fromhex(RESOLVER[2:]) + b"\x00"  # abi.encodePacked(string, address, bool)
    assert schema_uid(REVIEW_SCHEMA, RESOLVER) == "0x" + keccak(packed).hex()  # not revocable by default


@pytest.mark.parametrize("ref", ["", " inv_1", "inv_1 ", "inv 1", "inv_1\n", "inv​_1", "INV_1", "Inv_1", "x" * 129,
                                 None, 123])
def test_payment_reference_has_one_spelling(ref):
    with pytest.raises(ValueError):
        payment_ref(ref)


def test_schema_uid_changes_with_the_resolver_and_with_revocable():
    a, b = schema_uid(REVIEW_SCHEMA, RESOLVER), schema_uid(REVIEW_SCHEMA, PAYER)
    assert a != b and len(a) == 66
    assert schema_uid(REVIEW_SCHEMA, RESOLVER, True) != a and schema_uid(REVIEW_SCHEMA, RESOLVER, False) == a


def test_register_calldata_registers_a_schema_that_cannot_be_revoked():
    reg = bytes.fromhex(register_calldata(RESOLVER)[2:])
    assert reg[:4] == selector("register(string,address,bool)")
    assert decode(["string", "address", "bool"], reg[4:]) == (REVIEW_SCHEMA, RESOLVER, False)


def test_attest_by_delegation_calldata_carries_the_schema_recipient_data_signature_and_attester():
    data = data_for()
    sig = sign_digest(BUYER_KEY, keccak(text="m"))
    raw = bytes.fromhex(attest_by_delegation_calldata(SCHEMA, SELLER, data, sig, BUYER, 1_900_000_000)[2:])
    assert raw[:4].hex() == "3c042715"
    ((schema, (recipient, expiry, revocable, ref_uid, body, value), (v, r, s), attester, deadline),) = decode(
        ["(bytes32,(address,uint64,bool,bytes32,bytes,uint256),(uint8,bytes32,bytes32),address,uint64)"], raw[4:])
    assert "0x" + schema.hex() == SCHEMA and recipient.lower() == SELLER and body == data
    assert (expiry, revocable, ref_uid, value) == (0, False, ZERO32, 0)  # the terms the resolver insists on
    assert (v, r, s) == sig and attester.lower() == BUYER.lower() and deadline == 1_900_000_000


def test_void_calldata_names_the_payment_reference():
    raw = bytes.fromhex(void_calldata("inv_1")[2:])
    assert raw[:4] == selector("voidReview(bytes32)") and raw[4:] == payment_ref("inv_1") and len(raw) == 36
    with pytest.raises(ValueError):
        void_calldata("INV_1")
