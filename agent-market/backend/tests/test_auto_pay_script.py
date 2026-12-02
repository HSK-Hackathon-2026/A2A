"""scripts/hsp-mcp-pay.py --auto: the same payment with nobody at the keyboard.

The real script runs against the in-process fake of HSP's server and a fake node of the payment chain. pytest's
stdin is not a terminal, so every question the manual mode asks would be a "no" here: a payment that goes
through was let through by the policy and the chain's answers alone.
"""
import argparse
import asyncio
import importlib.util
import json
import time
from pathlib import Path

import pytest
from hspkit.auto_pay import ChainView, load_policy
from hspkit.chain_fake import FakeChainNode
from hspkit.hsp_mcp import HspMcpClient
from hspkit.hsp_mcp_fake import FakeHspMcp
from hspkit.mandate import new_wallet
from hspkit.networks import find_token

SCRIPT = Path(__file__).resolve().parents[3] / "scripts" / "hsp-mcp-pay.py"
TEAM, PAYEE = "Call of Agents", "0xCDd6c69e04C8FE14877102A201037DCda3AAe092"
TOKEN = find_token("sepolia", "USDC")
DOMAIN = {"name": "USDC", "version": "2", "chainId": TOKEN.chain_id, "verifyingContract": TOKEN.contract}


class Rig:
    def __init__(self, tmp_path, monkeypatch):
        spec = importlib.util.spec_from_file_location("hsp_mcp_pay_script", SCRIPT)
        self.mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.mod)
        self.tmp, self.node, self.fake = tmp_path, FakeChainNode(DOMAIN), FakeHspMcp()
        self.key, self.payer = new_wallet()
        monkeypatch.setattr(self.mod, "RECORDS", tmp_path / "records")
        monkeypatch.setattr(self.mod, "chain_view", lambda url: ChainView(url, transport=self.node.transport))

    def run(self, amount: str = "0.011", **policy) -> int:
        path = self.tmp / "policy.json"
        path.write_text(json.dumps({"max_usd": "0.05", "daily_usd": "0.05", "payees": [PAYEE], "merchants": [TEAM],
                                    "rpcs": {str(TOKEN.chain_id): "https://node.test"}, "payer": self.payer,
                                    "servers": ["https://fake.hsp"], **policy}), encoding="utf-8")
        a = argparse.Namespace(merchant=TEAM, pay_to=PAYEE, amount=amount, label="agent call", network="sepolia",
                               coin="USDC", flow=None, dry_run=False, url="https://fake.hsp/", proxy=None,
                               data_dir=str(self.tmp), timeout=5.0, auto=True, policy=str(path), rules=load_policy(path))
        wallet = {"address": self.payer, "label": "test wallet", "frozen": 0, "enc_key": None}

        async def go() -> int:
            client = HspMcpClient(a.url, transport=self.fake.transport)
            try:
                return await self.mod.pay(a, client, TOKEN, wallet, self.key)
            finally:
                await client.aclose()

        return asyncio.run(go())

    def records(self) -> list[dict]:
        files = sorted((self.tmp / "records").glob("*.json"), key=lambda p: p.stat().st_mtime)
        return [json.loads(p.read_text(encoding="utf-8")) for p in files]


@pytest.fixture
def rig(tmp_path, monkeypatch):
    return Rig(tmp_path, monkeypatch)


def test_it_pays_with_nobody_at_the_keyboard(rig):
    assert rig.run() == 0
    (record,) = rig.records()
    assert record["outcome"] == "settled" and record["approved_by"] == "policy" and len(rig.fake.signatures) == 1
    assert record["nonce"].startswith("0x") and record["token"].lower() == TOKEN.contract.lower()
    assert record["policy_limits"] == {"max_usd": "0.05", "daily_usd": "0.05"}


def test_above_the_owners_limit_nothing_is_signed(rig, capsys):
    assert rig.run(amount="0.06") == 1
    assert rig.fake.signatures == [] and rig.records() == []
    assert "per-payment limit of $0.05" in capsys.readouterr().out  # refused for this reason, not another


def test_the_chains_answer_can_stop_it_before_the_signature(rig, capsys):
    rig.node.frozen = {PAYEE.lower()}  # the token's issuer froze the receiving address
    capsys.readouterr()
    assert rig.run() == 1 and rig.fake.signatures == []
    assert "frozen by the token issuer" in capsys.readouterr().out
    rig.node.frozen, rig.node.domain = set(), {**DOMAIN, "name": "USD Coin"}  # not the token contract we sign for
    assert rig.run() == 1 and rig.fake.signatures == []
    rig.node.domain, rig.node.down = DOMAIN, True  # nobody to ask: not a pass
    assert rig.run() == 1 and rig.fake.signatures == []
    assert rig.run(chain_checks=False, rpcs={}) == 0  # only an owner who says so pays without asking the chain


def test_a_team_or_address_outside_the_policy_is_refused_before_any_order(rig):
    with pytest.raises(SystemExit):
        rig.run(payees=["0x" + "42" * 20])
    with pytest.raises(SystemExit):
        rig.run(merchants=["Somebody Else"])
    assert "create_order" not in rig.fake.calls and rig.fake.signatures == []


def test_the_next_payment_waits_for_the_signature_unless_the_chain_shows_it_spent(rig):
    assert rig.run() == 0
    with pytest.raises(SystemExit):  # its signature may still be out: no second one beside it
        rig.run()
    assert len(rig.fake.signatures) == 1
    rig.node.spend(rig.payer, rig.records()[-1]["nonce"])  # the token contract reports that number as used
    assert rig.run() == 0 and len(rig.fake.signatures) == 2
    assert [r.get("authorization_used") for r in rig.records()].count(True) == 1


def test_a_payment_that_is_over_does_not_make_the_next_one_wait_for_finality(rig):
    assert rig.run() == 0  # settled: the server said so, and this run checked what it said
    rig.node.spend(rig.payer, rig.records()[-1]["nonce"], final=False)  # our node shows it spent; not final yet
    assert rig.run() == 0 and len(rig.fake.signatures) == 2  # the agent buys again without waiting
    first = next(r for r in rig.records() if r.get("authorization_used"))
    assert first["authorization_seen"] == "latest" and first["outcome"] == "settled"


def test_a_payment_whose_result_is_not_known_still_waits_for_an_answer_the_chain_keeps(rig):
    assert rig.run() == 0
    path = next((rig.tmp / "records").glob("*.json"))
    record = json.loads(path.read_text(encoding="utf-8"))
    for outcome in ("pending", "unknown", "failed"):
        path.write_text(json.dumps({**record, "outcome": outcome}), encoding="utf-8")
        rig.node.spend(rig.payer, record["nonce"], final=False)  # spent in a block that may still be taken back
        with pytest.raises(SystemExit) as stop:
            rig.run()
        assert "still valid" in str(stop.value) and len(rig.fake.signatures) == 1  # its signature still counts as out
        assert not json.loads(path.read_text(encoding="utf-8")).get("authorization_used")


def test_a_settled_order_that_is_being_signed_for_again_is_not_taken_as_over(rig):
    assert rig.run() == 0
    path = next((rig.tmp / "records").glob("*.json"))
    record = json.loads(path.read_text(encoding="utf-8"))
    # a later run wrote "about to sign" into this record and died: "settled" is the earlier run's word
    path.write_text(json.dumps({**record, "signing_until": int(time.time()) + 3600}), encoding="utf-8")
    rig.node.spend(rig.payer, record["nonce"], final=False)
    with pytest.raises(SystemExit):
        rig.run()
    assert len(rig.fake.signatures) == 1


def test_a_spent_seen_before_finality_stops_counting_when_the_payment_is_no_longer_over(rig):
    assert rig.run() == 0
    path = next((rig.tmp / "records").glob("*.json"))
    nonce = json.loads(path.read_text(encoding="utf-8"))["nonce"]
    rig.node.spend(rig.payer, nonce, final=False)
    assert rig.run() == 0 and len(rig.fake.signatures) == 2  # the first is over: no wait
    first = json.loads(path.read_text(encoding="utf-8"))
    assert first["authorization_seen"] == "latest"
    second = next(p for p in (rig.tmp / "records").glob("*.json") if p != path)
    rig.node.spend(rig.payer, json.loads(second.read_text(encoding="utf-8"))["nonce"])  # the second one is final
    # the block is taken back and a status query now says the first payment failed: its signature is out again
    rig.node.unspend(rig.payer, nonce)
    path.write_text(json.dumps({**first, "outcome": "failed"}), encoding="utf-8")
    with pytest.raises(SystemExit) as stop:
        rig.run()
    assert "still valid" in str(stop.value) and len(rig.fake.signatures) == 2
    assert "authorization_used" not in json.loads(path.read_text(encoding="utf-8"))  # the provisional mark is gone


def test_a_block_taken_back_puts_the_signature_out_again_even_if_the_record_still_says_settled(rig):
    assert rig.run() == 0
    path = next((rig.tmp / "records").glob("*.json"))
    nonce = json.loads(path.read_text(encoding="utf-8"))["nonce"]
    rig.node.spend(rig.payer, nonce, final=False)
    assert rig.run() == 0
    second = next(p for p in (rig.tmp / "records").glob("*.json") if p != path)
    rig.node.spend(rig.payer, json.loads(second.read_text(encoding="utf-8"))["nonce"])
    rig.node.unspend(rig.payer, nonce)  # the node no longer shows the first number as used
    with pytest.raises(SystemExit):
        rig.run()
    assert len(rig.fake.signatures) == 2 and "authorization_used" not in json.loads(path.read_text(encoding="utf-8"))


def test_once_the_chain_will_not_take_it_back_the_mark_no_longer_depends_on_the_outcome(rig):
    assert rig.run() == 0
    path = next((rig.tmp / "records").glob("*.json"))
    nonce = json.loads(path.read_text(encoding="utf-8"))["nonce"]
    rig.node.spend(rig.payer, nonce, final=False)
    assert rig.run() == 0
    second = next(p for p in (rig.tmp / "records").glob("*.json") if p != path)
    rig.node.spend(rig.payer, json.loads(second.read_text(encoding="utf-8"))["nonce"])
    rig.node.spend(rig.payer, nonce)  # now final
    assert rig.run(daily_usd="0.50") == 0  # asked again on this run: the first record's mark becomes final
    assert json.loads(path.read_text(encoding="utf-8"))["authorization_seen"] == "finalized"


def test_a_payment_not_credited_to_our_team_is_not_taken_as_over(rig):
    assert rig.run() == 0
    path = next((rig.tmp / "records").glob("*.json"))
    record = json.loads(path.read_text(encoding="utf-8"))
    path.write_text(json.dumps({**record, "attribution_verified": False}), encoding="utf-8")
    rig.node.spend(rig.payer, record["nonce"], final=False)
    with pytest.raises(SystemExit):
        rig.run()
    assert len(rig.fake.signatures) == 1


def test_the_servers_word_alone_does_not_end_the_wait(rig):
    assert rig.run() == 0  # settled, says the server; the chain has not shown the signature spent
    with pytest.raises(SystemExit):
        rig.run()
    assert len(rig.fake.signatures) == 1


def test_the_daily_limit_counts_what_the_wallet_already_signed_for(rig):
    for _ in range(2):
        assert rig.run(max_usd="0.02", daily_usd="0.03") == 0
        rig.node.spend(rig.payer, rig.records()[-1]["nonce"])
    assert rig.run(max_usd="0.02", daily_usd="0.03") == 1  # a third 0.011 would pass 0.03
    assert len(rig.fake.signatures) == 2


def test_a_policy_is_one_wallets_and_an_unpinned_server_needs_the_owners_word(rig):
    with pytest.raises(SystemExit):
        rig.run(payer="0x" + "42" * 20)  # somebody else's policy file
    with pytest.raises(SystemExit):
        rig.run(servers=[])  # a server whose tool definitions nobody wrote down
    assert rig.fake.signatures == []


def test_a_spent_signature_without_a_known_result_stops_the_next_purchase(rig):
    assert rig.run() == 0
    path = next((rig.tmp / "records").glob("*.json"))
    record = json.loads(path.read_text(encoding="utf-8"))
    path.write_text(json.dumps({**record, "outcome": "unknown"}), encoding="utf-8")  # the reply was lost on the way
    rig.node.spend(rig.payer, record["nonce"])  # ...and the chain shows the money moved
    with pytest.raises(SystemExit) as stop:
        rig.run()  # buying again would pay twice: look at the first order instead
    assert "no new payment is made" in str(stop.value) and len(rig.fake.signatures) == 1
