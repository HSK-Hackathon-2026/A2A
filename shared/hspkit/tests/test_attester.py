"""ReviewAttester against a fake JSON-RPC node that behaves like EAS with the ReviewResolver behind it."""
import asyncio
import json

import httpx
import pytest
import rlp
from eth_abi import decode, encode
from eth_account import Account
from eth_utils import keccak, to_checksum_address
from hspkit.attestation import (
    EAS_ADDRESS,
    REVIEW_SCHEMA,
    attest_digest,
    decode_review,
    eas_domain,
    parse_signature,
    payment_ref,
    schema_uid,
    selector,
    sign_digest,
    signature_hex,
    signer_of,
    voucher_digest,
)
from hspkit.attester import (
    TRANSFER_TOPIC,
    VOIDED_UID,
    ZERO_UID,
    AttestError,
    AttestPending,
    AttestStale,
    ReviewAttester,
)

KEY = "0x" + "11" * 32  # the market's gate key
ME = Account.from_key(KEY).address
BUYER_KEY = "0x59c6995e998f97a5a0044966f0945389dc9e86dae88c7a8412f4603b6b78690d"  # anvil dev key 1
OTHER_KEY = "0x5de4111afa1a4b94908f83103eb1f1706367c2e68ca870fc3fb9a804cdab365a"  # anvil dev key 2
RESOLVER = to_checksum_address("0x" + "aa" * 20)
SCHEMA = "0x" + "5c" * 32
SELLER, PAYER, TREASURY = "0x" + "b1" * 20, Account.from_key(BUYER_KEY).address, "0x" + "d3" * 20
PAY_TX = "0x" + "ab" * 32
MAIN, OTHER = "http://chain-133", "http://chain-sepolia"
NOW = 1_800_000_000.0
ATTEST_BY_DELEGATION = selector("attestByDelegation((bytes32,(address,uint64,bool,bytes32,bytes,uint256),"
                                "(uint8,bytes32,bytes32),address,uint64))")
VOID = selector("voidReview(bytes32)")
REQUEST = "(bytes32,(address,uint64,bool,bytes32,bytes,uint256),(uint8,bytes32,bytes32),address,uint64)"


def topic(addr: str) -> str:
    return "0x" + "00" * 12 + addr[2:]


class FakeNode:
    def __init__(self):
        self.reviews: dict[bytes, str] = {}      # paymentRef → uid, or VOIDED_UID
        self.gates: set[str] = {ME.lower()}      # registered on the resolver
        self.nonces: dict[str, int] = {}         # EAS's count per attester
        self.domain = eas_domain(133)            # what EAS.getDomainSeparator() answers
        self.receipts: dict[str, dict] = {}
        self.sent: list[str] = []
        self.calls: list[tuple[str, str]] = []   # (url, method)
        self.mine, self.status, self.refuse = True, "0x1", None
        self.send_error: str | None = None   # the node answers eth_sendRawTransaction with this error
        self.drop_reply: set[str] = set()    # methods whose reply never arrives (the request is still handled)

    def handler(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        url, method, params = str(request.url).rstrip("/"), body["method"], body["params"]
        self.calls.append((url, method))
        try:
            result = getattr(self, method)(*params)
        except RuntimeError as e:
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": body["id"], "error": {"message": str(e)}})
        if method in self.drop_reply:
            raise httpx.ReadTimeout("no reply", request=request)
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": body["id"], "result": result})

    def eth_call(self, call, _block):
        sel, args = bytes.fromhex(call["data"][2:10]), bytes.fromhex(call["data"][10:])
        if call["to"] == RESOLVER and sel == selector("reviewOf(bytes32)"):
            return self.reviews.get(args, ZERO_UID)
        if call["to"] == RESOLVER and sel == selector("isGate(address)"):
            return "0x" + encode(["bool"], [decode(["address"], args)[0] in self.gates]).hex()
        if call["to"] == EAS_ADDRESS and sel == selector("getDomainSeparator()"):
            return "0x" + self.domain.hex()
        if call["to"] == EAS_ADDRESS and sel == selector("getNonce(address)"):
            return "0x" + encode(["uint256"], [self.nonces.get(decode(["address"], args)[0], 0)]).hex()
        raise AssertionError(f"unexpected eth_call to {call['to']}: {call['data'][:10]}")

    @staticmethod
    def target(data: bytes) -> str:
        """The contract each kind of call has to go to: a review through EAS, a void on the resolver."""
        assert data[:4] in (ATTEST_BY_DELEGATION, VOID), f"unexpected call {data[:4].hex()}"
        return EAS_ADDRESS if data[:4] == ATTEST_BY_DELEGATION else RESOLVER

    def check(self, data: bytes) -> None:
        """What EAS and the resolver would refuse (a revert shows at eth_estimateGas, before anything is sent)."""
        if data[:4] == VOID:
            if ME.lower() not in self.gates:
                raise RuntimeError("execution reverted: NotGate")
            return
        ((schema, (recipient, _exp, _rev, _ref, body, _value), (v, r, s), attester, deadline),) = decode([REQUEST], data[4:])
        digest = attest_digest(chain_id=133, attester=attester, schema="0x" + schema.hex(), recipient=recipient, data=body,
                               nonce=self.nonces.get(attester, 0), deadline=deadline)
        if signer_of(digest, (v, r, s)).lower() != attester.lower():
            raise RuntimeError("execution reverted: InvalidSignature")
        review = decode_review(body)
        if review["payer"].lower() != attester.lower():
            raise RuntimeError("execution reverted: NotPayer")
        gate = signer_of(voucher_digest(review["facts"], RESOLVER, 133), review["voucher"])
        if gate.lower() not in self.gates:
            raise RuntimeError("execution reverted: NotGate")
        if self.reviews.get(body[:32]):
            raise RuntimeError("execution reverted: AlreadyReviewed")

    def eth_estimateGas(self, call):
        if self.refuse:
            raise RuntimeError(self.refuse)
        data = bytes.fromhex(call["data"][2:])
        assert call["from"] == ME and call["to"] == self.target(data)
        self.check(data)
        return hex(200_000)

    def eth_gasPrice(self):
        return hex(10**9)

    def eth_getTransactionCount(self, _addr, _block):
        return hex(len(self.sent))

    def eth_sendRawTransaction(self, raw):
        if self.send_error:
            raise RuntimeError(self.send_error)
        assert Account.recover_transaction(raw) == ME
        _nonce, _price, _gas, to, _value, data, *_sig = rlp.decode(bytes.fromhex(raw[2:]))
        assert "0x" + to.hex() == self.target(data).lower()
        tx_hash = "0x" + keccak(bytes.fromhex(raw[2:])).hex()
        self.sent.append(tx_hash)
        if self.mine:
            self.receipts[tx_hash] = {"status": self.status, "logs": []}
            if self.status == "0x1":
                self.apply(data, tx_hash)
        return tx_hash

    def apply(self, data: bytes, tx_hash: str) -> None:
        if data[:4] == ATTEST_BY_DELEGATION:
            ((_schema, (_to, _exp, _rev, _ref, body, _value), _sig, attester, _deadline),) = decode([REQUEST], data[4:])
            self.reviews[body[:32]] = "0x" + keccak(text=tx_hash).hex()
            self.nonces[attester] = self.nonces.get(attester, 0) + 1  # EAS counts every delegated attestation
        else:
            (ref,) = decode(["bytes32"], data[4:])
            self.reviews[ref] = VOIDED_UID

    def eth_getTransactionReceipt(self, tx_hash):
        return self.receipts.get(tx_hash)


@pytest.fixture
def node():
    return FakeNode()


def attester(node: FakeNode, **kw) -> ReviewAttester:
    dep = {"resolver": RESOLVER, "schema_uid": SCHEMA, "chain_id": 133, "network": "hashkey-testnet"}
    return ReviewAttester(dep, MAIN, kw.pop("key", lambda: KEY), transport=httpx.MockTransport(node.handler),
                          receipt_wait=0.02, poll=0.01, **kw)


def review(ref: str = "inv_1", **kw) -> dict:
    return {"ref": ref, "payment_tx": PAY_TX, "payment_chain_id": 133, "seller": SELLER, "payer": PAYER,
            "amount_usd": "0.05", "score": 5, "reason": "It was good", **kw}


def run(coro):
    return asyncio.run(coro)


def ticket(at: ReviewAttester, ref: str = "inv_1", **kw) -> dict:
    return run(at.ticket(**review(ref, **kw), now=NOW))


def buyer_signs(t: dict, key: str = BUYER_KEY) -> str:
    return signature_hex(sign_digest(key, bytes.fromhex(t["digest"][2:])))


def carry(t: dict, ref: str = "inv_1", key: str = BUYER_KEY, **kw) -> dict:
    """What the market sends to attest(): the ticket plus the buyer's signature over it."""
    return {"ref": ref, "data": t["data"], "signature": buyer_signs(t, key), "payer": PAYER, "nonce": t["nonce"],
            "deadline": t["deadline"], "now": NOW, **kw}


def test_the_ticket_is_what_the_buyer_signs_and_attest_writes_once_and_reads_the_uid_back(node):
    at = attester(node)
    t = ticket(at)
    # a careful buyer rebuilds the message from the review data itself, and gets the market's digest
    fields = decode_review(bytes.fromhex(t["data"][2:]))
    assert fields["payer"] == PAYER and fields["seller"].lower() == SELLER and fields["score"] == 5
    assert t["resolver"] == RESOLVER and t["attester"] == PAYER and t["review_chain_id"] == 133 and t["nonce"] == 0
    assert t["deadline"] == int(NOW + at.sign_window)
    assert attest_digest(chain_id=133, attester=PAYER, schema=SCHEMA, recipient=SELLER, data=bytes.fromhex(t["data"][2:]),
                         nonce=t["nonce"], deadline=t["deadline"]).hex() == t["digest"][2:]
    assert t["typed_data"]["message"]["attester"] == PAYER and t["typed_data"]["message"]["nonce"] == 0
    assert node.sent == []  # a ticket sends nothing
    out = run(at.attest(**carry(t)))
    assert out["tx_hash"] == node.sent[0] and out["uid"] == node.reviews[payment_ref("inv_1")]
    assert node.nonces[PAYER.lower()] == 1  # EAS recorded the buyer's turn
    assert run(at.review_uid("inv_1")) == out["uid"] and run(at.receipt_ok(out["tx_hash"])) is True
    again = run(at.attest(**carry(t)))  # the payment already has its review: nothing is sent
    assert again == {"uid": out["uid"], "tx_hash": ""} and len(node.sent) == 1


def test_the_key_is_read_only_when_something_is_signed(node):
    reads: list[int] = []

    def key() -> str:
        reads.append(1)
        return KEY

    at = attester(node, key=key)
    run(at.review_uid("inv_1"))
    run(at.payment_settled(PAY_TX, 133, PAYER))
    run(at.receipt_ok(PAY_TX))
    assert reads == []
    t = ticket(at)  # the voucher is signed
    assert len(reads) == 1
    run(at.attest(**carry(t)))  # the transaction is signed
    assert len(reads) == 2
    run(at.attest(**carry(t)))  # second time nothing is sent, so the key stays unread
    run(at.review_state("inv_1"))
    assert len(reads) == 2
    with pytest.raises(AttestError):
        run(at.attest(**carry(t, key=OTHER_KEY)))  # refused before anything is signed
    assert len(reads) == 2


def test_bad_review_data_never_reaches_the_key_or_the_node(node):
    reads: list[int] = []
    at = attester(node, key=lambda: reads.append(1) or KEY)
    for bad in ({"score": 6}, {"payment_tx": "0x" + "00" * 32}, {"payment_chain_id": 0}, {"ref": "INV_1"},
                {"amount_usd": "0"}):
        with pytest.raises(ValueError):
            run(at.ticket(**review(**bad), now=NOW))
    assert node.calls == [] and reads == []


def test_only_the_payers_signature_is_carried_to_the_chain(node):
    at = attester(node)
    t = ticket(at)
    gate_sig = signature_hex(sign_digest(KEY, bytes.fromhex(t["digest"][2:])))  # the market signing for the buyer
    stranger = buyer_signs(t, OTHER_KEY)
    node.calls.clear()
    wrong_digest = signature_hex(sign_digest(BUYER_KEY, keccak(text="something else")))
    high_s = "0x" + gate_sig[2:66] + "ff" * 32 + gate_sig[-2:]  # s in the upper half
    for sig in (gate_sig, stranger, wrong_digest, "0x" + "00" * 65, "0x1234", "", high_s):
        with pytest.raises(AttestError) as e:
            run(at.attest(**{**carry(t), "signature": sig}))
        assert not isinstance(e.value, AttestPending)
    assert node.sent == [] and node.calls == []  # not a single request: it is refused before the chain is asked
    with pytest.raises(ValueError):
        parse_signature(high_s)


def test_a_signature_for_another_nonce_or_deadline_or_review_is_not_the_payers_for_this_one(node):
    at = attester(node)
    t = ticket(at)
    sig = buyer_signs(t)
    t2 = ticket(at, "inv_2", score=1)
    for change in ({"nonce": t["nonce"] + 1}, {"deadline": t["deadline"] + 1}, {"data": t2["data"]}):
        with pytest.raises(AttestError):
            run(at.attest(**{**carry(t), "signature": sig, **change}))
    assert node.sent == []


def test_data_that_belongs_to_another_payment_or_payer_is_refused(node):
    at = attester(node)
    t = ticket(at)  # inv_1, paid by PAYER
    node.calls.clear()
    with pytest.raises(AttestError, match="does not belong to this payment"):
        run(at.attest(**carry(t, ref="inv_2")))
    other_payer = Account.from_key(OTHER_KEY).address
    with pytest.raises(AttestError, match="does not belong to this payment"):
        run(at.attest(**{**carry(t, key=OTHER_KEY), "payer": other_payer}))  # a real signature, but of someone else's review
    with pytest.raises(AttestError):
        run(at.attest(**{**carry(t), "data": "0x1234"}))
    assert node.sent == [] and node.calls == []


def test_a_deadline_in_the_past_or_a_spent_nonce_is_stale_and_sends_nothing(node):
    at = attester(node)
    t = ticket(at)
    with pytest.raises(AttestStale):
        run(at.attest(**carry(t, now=t["deadline"] + 1)))
    with pytest.raises(AttestStale):
        run(at.attest(**carry(t, now=float(t["deadline"]))))  # the deadline itself is already too late
    node.nonces[PAYER.lower()] = 1  # the buyer's turn was used by another attestation since the ticket
    with pytest.raises(AttestStale) as e:
        run(at.attest(**carry(t)))
    assert isinstance(e.value, AttestError) and not isinstance(e.value, AttestPending)
    assert node.sent == []
    fresh = ticket(at)  # asking again gives the buyer's current turn, and that one goes through
    assert fresh["nonce"] == 1 and run(at.attest(**carry(fresh)))["tx_hash"] == node.sent[0]


def test_a_payment_that_already_has_a_review_is_returned_and_nothing_is_sent(node):
    at = attester(node)
    t = ticket(at)
    node.reviews[payment_ref("inv_1")] = "0x" + "77" * 32  # written by someone's earlier attempt
    out = run(at.attest(**carry(t, now=t["deadline"] + 10)))  # even with an old signature: the review is there
    assert out == {"uid": "0x" + "77" * 32, "tx_hash": ""} and node.sent == []


def test_a_voided_payment_cannot_be_reviewed_again(node):
    at = attester(node)
    t = ticket(at)
    assert run(at.void("inv_1", close=True))["tx_hash"] == node.sent[0]  # closed before any review was written
    with pytest.raises(AttestError, match="cannot be written again"):
        run(at.attest(**carry(t)))
    assert len(node.sent) == 1 and run(at.review_state("inv_1")) == VOIDED_UID


def test_a_refusal_by_the_chain_sends_nothing(node):
    at = attester(node)
    t = ticket(at)
    node.refuse = "execution reverted: NotPayer"
    with pytest.raises(AttestError, match="NotPayer"):
        run(at.attest(**carry(t)))
    assert node.sent == []


def test_a_failed_transaction_is_not_a_recorded_review(node):
    node.status = "0x0"
    at = attester(node)
    t = ticket(at)
    with pytest.raises(AttestError, match="The transaction failed"):
        run(at.attest(**carry(t)))
    assert run(at.review_uid("inv_1")) is None and run(at.receipt_ok(node.sent[0])) is False


def test_no_receipt_in_time_is_pending_and_names_the_transaction(node):
    node.mine = False
    at = attester(node)
    t = ticket(at)
    with pytest.raises(AttestPending) as e:
        run(at.attest(**carry(t)))
    assert e.value.tx_hash == node.sent[0] and run(at.receipt_ok(e.value.tx_hash)) is None
    assert run(at.review_state("inv_1")) == ZERO_UID


def test_the_review_is_sent_to_eas_and_the_void_to_the_resolver(node):
    at = attester(node)
    run(at.attest(**carry(ticket(at))))
    run(at.void("inv_1"))
    sent_to = [(m, u) for u, m in node.calls if m == "eth_sendRawTransaction"]
    assert len(sent_to) == 2 and len(node.sent) == 2  # FakeNode.eth_sendRawTransaction asserts which contract each went to
    # and a call to the wrong contract is not accepted by the fake itself
    with pytest.raises(AssertionError):
        node.target(selector("revoke(bytes32)"))


def test_void_takes_the_review_out_of_the_count_and_closes_the_payment_for_good(node):
    at = attester(node)
    with pytest.raises(AttestError, match="no review on-chain"):
        run(at.void("inv_1"))  # never reviewed, and not asked to close
    assert node.sent == []
    t = ticket(at)
    run(at.attest(**carry(t)))
    out = run(at.void("inv_1"))
    assert out["tx_hash"] == node.sent[1] and run(at.review_state("inv_1")) == VOIDED_UID
    assert run(at.review_uid("inv_1")) is None
    assert run(at.void("inv_1")) == {"tx_hash": ""} and len(node.sent) == 2  # already voided: nothing sent
    assert run(at.void("inv_1", close=True)) == {"tx_hash": ""} and len(node.sent) == 2
    with pytest.raises(AttestError, match="cannot be written again"):
        run(at.attest(**carry(t)))
    assert len(node.sent) == 2


def test_void_with_close_shuts_a_payment_that_has_no_review_yet(node):
    at = attester(node)
    out = run(at.void("inv_9", close=True))
    assert out["tx_hash"] == node.sent[0] and run(at.review_state("inv_9")) == VOIDED_UID


def test_a_void_the_chain_does_not_take_sends_nothing(node):
    at = attester(node)
    run(at.attest(**carry(ticket(at))))
    node.gates.clear()  # the key is no longer a gate: the resolver reverts at estimate time
    with pytest.raises(AttestError, match="NotGate"):
        run(at.void("inv_1"))
    assert len(node.sent) == 1


def test_a_ticket_is_refused_when_the_key_is_not_a_registered_gate(node):
    node.gates.clear()
    reads: list[int] = []
    at = attester(node, key=lambda: reads.append(1) or KEY)
    with pytest.raises(AttestError, match="not registered as a gate"):
        run(at.ticket(**review(), now=NOW))
    assert node.sent == []


def test_a_ticket_is_refused_when_eas_signs_under_another_domain(node):
    node.domain = b"\x01" * 32
    at = attester(node)
    with pytest.raises(AttestError, match="signing domain"):
        run(at.ticket(**review(), now=NOW))
    assert not any(m in ("getNonce", "isGate") for _, m in node.calls) and node.sent == []
    node.domain = eas_domain(133)  # once the chain agrees, the same attester gives a ticket
    assert ticket(at)["digest"].startswith("0x")


def test_payment_must_be_a_successful_transfer_of_the_token_from_the_payer_on_its_chain(node):
    at = attester(node, payment_rpcs={11155111: OTHER})
    settled = lambda *a: run(at.payment_settled(*a))  # noqa: E731
    usdc = "0x" + "e5" * 20
    no_rpc = "No RPC for chain 1, so the payment transaction could not be checked"
    assert settled(PAY_TX, 1, PAYER) == (False, no_rpc, False)
    ok, why, later = settled(PAY_TX, 133, PAYER)
    assert not ok and "not on chain 133" in why and later  # not there (yet): a simulated hash, or a node that is behind
    log = {"address": usdc, "topics": [TRANSFER_TOPIC, topic(PAYER), topic(TREASURY)],
           "data": "0x" + encode(["uint256"], [50_000]).hex()}
    node.receipts[PAY_TX] = {"status": "0x0", "logs": [log]}
    assert settled(PAY_TX, 133, PAYER)[1:] == ("The payment transaction failed", False)
    node.receipts[PAY_TX] = {"status": "0x1", "logs": [{**log, "topics": [TRANSFER_TOPIC, topic(SELLER), topic(TREASURY)]}]}
    assert not settled(PAY_TX, 133, PAYER)[0]  # someone else's payment
    node.receipts[PAY_TX] = {"status": "0x1", "logs": [log]}
    assert settled(PAY_TX, 133, PAYER.upper().replace("0X", "0x")) == (True, "", False)
    assert settled(PAY_TX, 133, PAYER, TREASURY)[0] and not settled(PAY_TX, 133, PAYER, SELLER)[0]
    assert settled(PAY_TX, 133, PAYER, TREASURY, usdc.upper().replace("0X", "0x"))[0]
    assert not settled(PAY_TX, 133, PAYER, TREASURY, "0x" + "77" * 20)[0]  # a Transfer event from some other contract
    node.receipts[PAY_TX] = {"status": "0x1", "logs": [{**log, "data": "0x" + encode(["uint256"], [0]).hex()}]}
    assert not settled(PAY_TX, 133, PAYER, TREASURY, usdc)[0]  # a transfer of nothing is not a payment
    node.receipts[PAY_TX] = {"status": "0x1", "logs": [log]}
    node.calls.clear()
    assert settled(PAY_TX, 11155111, PAYER)[0]  # looked up on the chain the payment is said to be on
    assert node.calls == [(OTHER, "eth_getTransactionReceipt")]


def test_the_hash_is_handed_over_before_the_node_gets_the_transaction(node):
    at, seen = attester(node), []

    def on_sent(tx_hash: str) -> None:
        seen.append((tx_hash, len(node.sent)))  # nothing has been sent yet when this runs

    t = ticket(at)
    out = run(at.attest(**carry(t), on_sent=on_sent))
    assert seen == [(out["tx_hash"], 0)] and node.sent == [out["tx_hash"]]
    run(at.attest(**carry(t), on_sent=on_sent))  # already recorded: nothing is sent, nothing is announced
    assert len(seen) == 1


def test_a_reply_lost_after_sending_is_pending_not_a_failure(node):
    for method in ("eth_sendRawTransaction", "eth_getTransactionReceipt"):
        node.drop_reply, seen = {method}, []
        ref = f"inv_{method[4:8].lower()}"
        at = attester(node)
        t = ticket(at, ref)
        with pytest.raises(AttestPending) as e:
            run(at.attest(**carry(t, ref=ref), on_sent=seen.append))
        assert seen == [e.value.tx_hash] and node.sent[-1] == e.value.tx_hash  # the node has it; we know its hash
        node.drop_reply = set()
        again = run(attester(node).attest(**carry(t, ref=ref)))  # looked up first: it is there, nothing is sent
        assert again["tx_hash"] == "" and again["uid"] == node.reviews[payment_ref(ref)]
    sent = len(node.sent)
    at = attester(node)
    t = ticket(at, "inv_before")
    node.drop_reply = {"eth_estimateGas"}  # before sending, a lost reply is an ordinary failure: nothing is out
    with pytest.raises(AttestError) as e:
        run(at.attest(**carry(t, ref="inv_before")))
    assert not isinstance(e.value, AttestPending) and len(node.sent) == sent


def test_the_nodes_own_refusal_is_a_failure_but_already_known_is_not(node):
    at = attester(node)
    t = ticket(at)
    node.send_error = "replacement transaction underpriced"
    with pytest.raises(AttestError) as e:
        run(at.attest(**carry(t)))
    assert e.value.rejected and not isinstance(e.value, AttestPending) and node.sent == []
    node.send_error = "already known"  # the node says it has this transaction
    with pytest.raises(AttestPending):
        run(at.attest(**carry(t)))


def test_a_void_whose_reply_is_lost_is_pending_too(node):
    at, seen = attester(node), []
    run(at.attest(**carry(ticket(at))))
    node.drop_reply = {"eth_sendRawTransaction"}
    with pytest.raises(AttestPending):
        run(at.void("inv_1", on_sent=seen.append))
    node.drop_reply = set()
    assert seen == [node.sent[-1]] and run(at.review_state("inv_1")) == VOIDED_UID
    assert run(at.void("inv_1")) == {"tx_hash": ""} and len(node.sent) == 2


def test_from_files_is_off_until_the_schema_is_registered_and_the_resolver_is_version_two(tmp_path, node):
    dep, key = tmp_path / "hashkey-testnet.json", tmp_path / "key.json"
    schema = schema_uid(REVIEW_SCHEMA, RESOLVER)
    record = {"resolver": RESOLVER, "schema_uid": schema, "chain_id": 133, "network": "hashkey-testnet",
              "register_tx": None, "resolver_version": "2.0.0"}
    assert ReviewAttester.from_files(dep, key, MAIN) is None
    dep.write_text(json.dumps(record))
    assert ReviewAttester.from_files(dep, key, MAIN) is None  # no key file
    key.write_text(json.dumps({"key": KEY}))
    assert ReviewAttester.from_files(dep, key, MAIN) is None  # deployed, schema not registered yet
    registered = {**record, "register_tx": "0x" + "ee" * 32}
    dep.write_text(json.dumps({k: v for k, v in registered.items() if k != "resolver_version"}))
    assert ReviewAttester.from_files(dep, key, MAIN) is None  # a record of the version 1 resolver
    dep.write_text(json.dumps({**registered, "resolver_version": "1.0.0"}))
    assert ReviewAttester.from_files(dep, key, MAIN) is None
    dep.write_text(json.dumps(registered))
    at = ReviewAttester.from_files(dep, key, MAIN, transport=httpx.MockTransport(node.handler), receipt_wait=0.02, poll=0.01)
    assert at is not None and at.payment_rpcs == {133: MAIN}
    assert at.schema_uid == schema
    assert run(at.attest(**carry(ticket(at))))["uid"] == node.reviews[payment_ref("inv_1")]
