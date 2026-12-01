"""ReviewAttester against a fake JSON-RPC node that behaves like EAS with the ReviewResolver behind it."""
import asyncio
import json

import httpx
import pytest
import rlp
from eth_abi import decode, encode
from eth_account import Account
from eth_utils import keccak
from hspkit.attestation import EAS_ADDRESS, payment_ref, selector
from hspkit.attester import REVOKED_UID, TRANSFER_TOPIC, ZERO_UID, AttestError, AttestPending, ReviewAttester

KEY = "0x" + "11" * 32
ME = Account.from_key(KEY).address
RESOLVER = "0x" + "aa" * 20
SELLER, PAYER, TREASURY = "0x" + "b1" * 20, "0x" + "c2" * 20, "0x" + "d3" * 20
PAY_TX = "0x" + "ab" * 32
MAIN, OTHER = "http://chain-133", "http://chain-sepolia"
ATTEST = selector("attest((bytes32,(address,uint64,bool,bytes32,bytes,uint256)))")
REVOKE = selector("revoke((bytes32,(bytes32,uint256)))")


def topic(addr: str) -> str:
    return "0x" + "00" * 12 + addr[2:]


class FakeNode:
    def __init__(self):
        self.reviews: dict[bytes, str] = {}      # paymentRef → uid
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
        assert call["to"] == RESOLVER and bytes.fromhex(call["data"][2:10]) == selector("reviewOf(bytes32)")
        return self.reviews.get(bytes.fromhex(call["data"][10:]), ZERO_UID)

    def eth_estimateGas(self, call):
        if self.refuse:
            raise RuntimeError(self.refuse)
        assert call["from"] == ME and call["to"] == EAS_ADDRESS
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
        assert "0x" + to.hex() == EAS_ADDRESS
        tx_hash = "0x" + keccak(bytes.fromhex(raw[2:])).hex()
        self.sent.append(tx_hash)
        if self.mine:
            self.receipts[tx_hash] = {"status": self.status, "logs": []}
            if self.status == "0x1":
                self.apply(data, tx_hash)
        return tx_hash

    def apply(self, data: bytes, tx_hash: str) -> None:
        if data[:4] == ATTEST:
            (_schema, (_to, _exp, _rev, _ref, review, _value)), = decode(
                ["(bytes32,(address,uint64,bool,bytes32,bytes,uint256))"], data[4:])
            self.reviews[review[:32]] = "0x" + keccak(text=tx_hash).hex()
        else:
            assert data[:4] == REVOKE
            (_schema, (uid, _value)), = decode(["(bytes32,(bytes32,uint256))"], data[4:])
            ref = next(k for k, v in self.reviews.items() if v == "0x" + uid.hex())
            self.reviews[ref] = REVOKED_UID

    def eth_getTransactionReceipt(self, tx_hash):
        return self.receipts.get(tx_hash)


@pytest.fixture
def node():
    return FakeNode()


def attester(node: FakeNode, **kw) -> ReviewAttester:
    dep = {"resolver": RESOLVER, "schema_uid": "0x" + "5c" * 32, "chain_id": 133, "network": "hashkey-testnet"}
    return ReviewAttester(dep, MAIN, kw.pop("key", lambda: KEY), transport=httpx.MockTransport(node.handler),
                          receipt_wait=0.02, poll=0.01, **kw)


def review(ref: str = "inv_1", **kw) -> dict:
    return {"ref": ref, "payment_tx": PAY_TX, "payment_chain_id": 133, "seller": SELLER, "payer": PAYER,
            "amount_usd": "0.05", "score": 5, "reason": "좋았다", **kw}


def test_attest_writes_once_and_reads_the_uid_back_from_the_chain(node):
    at = attester(node)
    out = asyncio.run(at.attest(**review()))
    assert out["tx_hash"] == node.sent[0] and out["uid"] == node.reviews[payment_ref("inv_1")]
    assert asyncio.run(at.review_uid("inv_1")) == out["uid"] and asyncio.run(at.receipt_ok(out["tx_hash"])) is True
    again = asyncio.run(at.attest(**review(score=1)))  # the payment already has its review: nothing is sent
    assert again == {"uid": out["uid"], "tx_hash": ""} and len(node.sent) == 1


def test_the_key_is_read_only_when_something_is_signed(node):
    reads: list[int] = []

    def key() -> str:
        reads.append(1)
        return KEY

    at = attester(node, key=key)
    asyncio.run(at.review_uid("inv_1"))
    asyncio.run(at.payment_settled(PAY_TX, 133, PAYER))
    asyncio.run(at.receipt_ok(PAY_TX))
    assert reads == []
    asyncio.run(at.attest(**review()))
    asyncio.run(at.attest(**review()))  # second time nothing is sent, so the key stays unread
    assert reads == [1]


def test_bad_review_data_never_reaches_the_node(node):
    at = attester(node)
    for bad in ({"score": 6}, {"payment_tx": "0x" + "00" * 32}, {"payment_chain_id": 0}, {"ref": "INV_1"},
                {"amount_usd": "0"}):
        with pytest.raises(ValueError):
            asyncio.run(at.attest(**review(**bad)))
    assert node.calls == []


def test_a_refusal_by_the_resolver_sends_nothing(node):
    node.refuse = "execution reverted: NotAttester"
    with pytest.raises(AttestError, match="NotAttester"):
        asyncio.run(attester(node).attest(**review()))
    assert node.sent == []


def test_a_failed_transaction_is_not_a_recorded_review(node):
    node.status = "0x0"
    at = attester(node)
    with pytest.raises(AttestError, match="실패"):
        asyncio.run(at.attest(**review()))
    assert asyncio.run(at.review_uid("inv_1")) is None and asyncio.run(at.receipt_ok(node.sent[0])) is False


def test_no_receipt_in_time_is_pending_and_names_the_transaction(node):
    node.mine = False
    at = attester(node)
    with pytest.raises(AttestPending) as e:
        asyncio.run(at.attest(**review()))
    assert e.value.tx_hash == node.sent[0] and asyncio.run(at.receipt_ok(e.value.tx_hash)) is None
    assert asyncio.run(at.review_state("inv_1")) == ZERO_UID


def test_revoke_closes_the_payment_for_good(node):
    at = attester(node)
    with pytest.raises(AttestError, match="리뷰가 없습니다"):
        asyncio.run(at.revoke("inv_1"))
    asyncio.run(at.attest(**review()))
    out = asyncio.run(at.revoke("inv_1"))
    assert out["tx_hash"] == node.sent[1] and asyncio.run(at.review_state("inv_1")) == REVOKED_UID
    assert asyncio.run(at.review_uid("inv_1")) is None
    assert asyncio.run(at.revoke("inv_1")) == {"tx_hash": ""} and len(node.sent) == 2  # already revoked: nothing sent
    with pytest.raises(AttestError, match="다시 쓸 수 없습니다"):
        asyncio.run(at.attest(**review()))
    assert len(node.sent) == 2


def test_payment_must_be_a_successful_transfer_of_the_token_from_the_payer_on_its_chain(node):
    at = attester(node, payment_rpcs={11155111: OTHER})
    settled = lambda *a: asyncio.run(at.payment_settled(*a))  # noqa: E731
    usdc = "0x" + "e5" * 20
    assert settled(PAY_TX, 1, PAYER) == (False, "체인 1 의 RPC 가 없어 결제 거래를 확인하지 못했습니다", False)
    ok, why, later = settled(PAY_TX, 133, PAYER)
    assert not ok and "없습니다" in why and later  # not there (yet): a simulated hash, or a node that is behind
    log = {"address": usdc, "topics": [TRANSFER_TOPIC, topic(PAYER), topic(TREASURY)],
           "data": "0x" + encode(["uint256"], [50_000]).hex()}
    node.receipts[PAY_TX] = {"status": "0x0", "logs": [log]}
    assert settled(PAY_TX, 133, PAYER)[1:] == ("결제 거래가 실패한 거래입니다", False)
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

    out = asyncio.run(at.attest(**review(), on_sent=on_sent))
    assert seen == [(out["tx_hash"], 0)] and node.sent == [out["tx_hash"]]
    asyncio.run(at.attest(**review(), on_sent=on_sent))  # already recorded: nothing is sent, nothing is announced
    assert len(seen) == 1


def test_a_reply_lost_after_sending_is_pending_not_a_failure(node):
    for method in ("eth_sendRawTransaction", "eth_getTransactionReceipt"):
        node.drop_reply, seen = {method}, []
        ref = f"inv_{method[4:8].lower()}"
        with pytest.raises(AttestPending) as e:
            asyncio.run(attester(node).attest(**review(ref), on_sent=seen.append))
        assert seen == [e.value.tx_hash] and node.sent[-1] == e.value.tx_hash  # the node has it; we know its hash
        node.drop_reply = set()
        again = asyncio.run(attester(node).attest(**review(ref)))  # looked up first: it is there, nothing is sent
        assert again["tx_hash"] == "" and again["uid"] == node.reviews[payment_ref(ref)]
    sent = len(node.sent)
    node.drop_reply = {"eth_estimateGas"}  # before sending, a lost reply is an ordinary failure: nothing is out
    with pytest.raises(AttestError) as e:
        asyncio.run(attester(node).attest(**review("inv_before")))
    assert not isinstance(e.value, AttestPending) and len(node.sent) == sent


def test_the_nodes_own_refusal_is_a_failure_but_already_known_is_not(node):
    node.send_error = "replacement transaction underpriced"
    with pytest.raises(AttestError) as e:
        asyncio.run(attester(node).attest(**review()))
    assert e.value.rejected and not isinstance(e.value, AttestPending) and node.sent == []
    node.send_error = "already known"  # the node says it has this transaction
    with pytest.raises(AttestPending):
        asyncio.run(attester(node).attest(**review()))


def test_a_revoke_whose_reply_is_lost_is_pending_too(node):
    at, seen = attester(node), []
    asyncio.run(at.attest(**review()))
    node.drop_reply = {"eth_sendRawTransaction"}
    with pytest.raises(AttestPending):
        asyncio.run(at.revoke("inv_1", on_sent=seen.append))
    node.drop_reply = set()
    assert seen == [node.sent[-1]] and asyncio.run(at.review_state("inv_1")) == REVOKED_UID
    assert asyncio.run(at.revoke("inv_1")) == {"tx_hash": ""} and len(node.sent) == 2


def test_from_files_is_off_until_the_schema_is_registered(tmp_path, node):
    dep, key = tmp_path / "hashkey-testnet.json", tmp_path / "key.json"
    record = {"resolver": RESOLVER, "schema_uid": "0x" + "5c" * 32, "chain_id": 133, "network": "hashkey-testnet",
              "register_tx": None}
    assert ReviewAttester.from_files(dep, key, MAIN) is None
    dep.write_text(json.dumps(record))
    assert ReviewAttester.from_files(dep, key, MAIN) is None  # no key file
    key.write_text(json.dumps({"key": KEY}))
    assert ReviewAttester.from_files(dep, key, MAIN) is None  # deployed, schema not registered yet
    dep.write_text(json.dumps({**record, "register_tx": "0x" + "ee" * 32}))
    at = ReviewAttester.from_files(dep, key, MAIN, transport=httpx.MockTransport(node.handler), receipt_wait=0.02, poll=0.01)
    assert at is not None and at.payment_rpcs == {133: MAIN}
    assert asyncio.run(at.attest(**review()))["uid"] == node.reviews[payment_ref("inv_1")]
