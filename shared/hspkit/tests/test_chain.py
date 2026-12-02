"""hspkit.chain against the in-process node (hspkit.chain_fake): calldata, the token's own signing domain, and the
market's sender — simulate, send, receipts, and every way a send can end (reverted, refused, lost, pending)."""
import asyncio
import json
from dataclasses import replace

import pytest
from eth_account import Account
from hspkit.chain import (
    Chain,
    ChainError,
    GasKey,
    SendUnknown,
    decode_transfer_with_authorization,
    domain_separator,
    eip3009_typed_data,
    erc20_transfer_data,
    read_key_file,
    signature_selfcheck,
    split_signature,
    transfer_with_authorization_data,
)
from hspkit.chain_fake import FakeChainNode
from hspkit.mandate import new_wallet, sign_typed_data, transfer_authorization
from hspkit.networks import find_token

USDC = find_token("sepolia", "USDC")
DOMAIN = {"name": "USDC", "version": "2", "chainId": 11155111, "verifyingContract": USDC.contract}
SEPOLIA_USDC_SEPARATOR = "0xb90e5057db141a932946e64d09ccb7ffc9b00bd79fec26f698d29af0c83320a6"
SELLER = "0x2222222222222222222222222222222222222222"


def run(coro):
    return asyncio.run(coro)


class Rig:
    def __init__(self, **node_kw):
        self.node = FakeChainNode(dict(DOMAIN), **node_kw)
        self.chain = Chain.for_token(USDC, "https://node.test", explorer="https://sepolia.etherscan.io",
                                     transport=self.node.transport)
        self.key, self.payer = new_wallet()
        self.gas_key, gas_address = new_wallet()
        self.gas = GasKey(gas_address, lambda: self.gas_key)

    def authorization(self, value: int = 10_000, to: str = SELLER, token=USDC) -> tuple[dict, str]:
        auth, td = transfer_authorization(token.to_dict(), self.payer, to, value, 600, "ref:1")
        return auth, sign_typed_data(self.key, td)


def test_calldata_round_trip_and_signature_parts():
    rig = Rig()
    auth, sig = rig.authorization(12_345)
    data = transfer_with_authorization_data(auth, sig)
    back = decode_transfer_with_authorization(data)
    assert back["value"] == 12_345 and back["to"] == SELLER and back["nonce"] == auth["nonce"].lower()
    assert back["signature"].lower() == sig.lower()
    v, r, s = split_signature("0x" + "11" * 64 + "00")  # v of 0/1 is normalised to 27/28
    assert v == 27 and len(r) == len(s) == 32
    with pytest.raises(ValueError):
        split_signature("0x1234")
    assert erc20_transfer_data(SELLER, 5)[:4].hex() == "a9059cbb"


def test_signing_domain_comes_from_the_token_table():
    assert domain_separator(USDC) == SEPOLIA_USDC_SEPARATOR  # "USDC", not "USD Coin"
    td = eip3009_typed_data(USDC, {"from": SELLER, "to": SELLER, "value": 1, "validAfter": 0, "validBefore": 2,
                                   "nonce": "0x" + "00" * 32})
    assert td["domain"]["name"] == "USDC" and td["domain"]["chainId"] == 11155111
    with pytest.raises(ValueError):  # Permit2 tokens have no EIP-3009 domain
        domain_separator(find_token("sepolia", "USDT"))


def test_testnets_only():
    with pytest.raises(ValueError):
        Chain(1, "https://mainnet.example")
    with pytest.raises(ValueError):
        Chain(177, "https://hashkey.example")
    assert Chain(133, "https://testnet.hsk.xyz").chain_id == 133


def test_key_files(tmp_path):
    key, address = new_wallet()
    good = tmp_path / "gas.json"
    good.write_text(json.dumps({"address": address, "key": key}))
    assert read_key_file(good) == key and GasKey.from_file(good).address == address
    bad = tmp_path / "bad.json"
    bad.write_text(json.dumps({"address": SELLER, "key": key}))
    with pytest.raises(ChainError) as e:
        read_key_file(bad)
    assert key not in str(e.value)  # the key never appears in an error
    with pytest.raises(ChainError):
        read_key_file(tmp_path / "missing.json")
    liar = GasKey(SELLER, lambda: key)
    with pytest.raises(ChainError):
        liar.key()


def test_relay_moves_the_money_and_cannot_be_replayed():
    rig = Rig()
    rig.node.set_balance(rig.payer, 50_000)
    rig.node.set_balance(SELLER, 0)

    async def go():
        auth, sig = rig.authorization(10_000)
        sent = await rig.chain.relay_transfer_with_authorization(USDC, auth, sig, gas_key=rig.gas)
        assert sent["sender"] == rig.gas.address
        assert await rig.chain.wait_receipt(sent["tx_hash"], timeout=1, poll=0) is True
        assert rig.chain.tx_url(sent["tx_hash"]) == f"https://sepolia.etherscan.io/tx/{sent['tx_hash']}"
        assert await rig.chain.authorization_used(USDC.contract, rig.payer, auth["nonce"]) is True
        assert await rig.chain.erc20_balance(USDC.contract, SELLER) == 10_000
        n = len(rig.node.sent)
        with pytest.raises(ChainError) as e:  # the same authorization again: refused in simulation, nothing sent
            await rig.chain.relay_transfer_with_authorization(USDC, auth, sig, gas_key=rig.gas)
        assert "used or canceled" in str(e.value) and len(rig.node.sent) == n
        # a second transfer from the same gas account takes the next account nonce
        auth2, sig2 = rig.authorization(5_000)
        await rig.chain.relay_transfer_with_authorization(USDC, auth2, sig2, gas_key=rig.gas)
        assert [t["nonce"] for t in rig.node.sent] == [0, 1]
    run(go())
    assert rig.node.token_balance(rig.payer) == 35_000


def test_signature_for_another_domain_is_refused():
    rig = Rig()
    wrong = replace(USDC, eip712_name="USD Coin")

    async def go():
        auth, sig = rig.authorization(token=wrong)  # signed for "USD Coin": the contract's domain is "USDC"
        with pytest.raises(ChainError) as e:
            await rig.chain.relay_transfer_with_authorization(USDC, auth, sig, gas_key=rig.gas)
        assert "invalid signature" in str(e.value)
    run(go())
    assert rig.node.sent == []


def test_send_outcomes():
    async def outcome(**knobs):
        rig = Rig()
        for k, v in knobs.items():
            setattr(rig.node, k, v)
        auth, sig = rig.authorization()
        try:
            sent = await rig.chain.relay_transfer_with_authorization(USDC, auth, sig, gas_key=rig.gas)
        except SendUnknown as e:
            return rig, "unknown", e.tx_hash
        except ChainError as e:
            return rig, f"refused: {e}", None
        return rig, await rig.chain.wait_receipt(sent["tx_hash"], timeout=0.05, poll=0.01), sent["tx_hash"]

    async def go():
        rig, res, h = await outcome(revert_next=True)
        assert res is False and rig.node.receipts[h]["status"] == "0x0"
        rig, res, h = await outcome(pending=True)
        assert res is None
        rig.node.mine()
        assert await rig.chain.wait_receipt(h, timeout=0, poll=0) is True
        rig, res, h = await outcome(lose_reply_next=True)  # taken by the node; the hash is known locally
        assert res == "unknown" and h in rig.node.receipts
        rig, res, h = await outcome(drop_next=True)  # lost before the node had it
        assert res == "unknown" and h not in rig.node.txs
        rig, res, _ = await outcome(refuse_next="nonce too low")
        assert res.startswith("refused") and "nonce too low" in res
        rig = Rig()
        rig.node.native[rig.gas.address.lower()] = 0
        auth, sig = rig.authorization()
        with pytest.raises(ChainError) as e:  # no gas money: nothing is signed or sent
            await rig.chain.relay_transfer_with_authorization(USDC, auth, sig, gas_key=rig.gas)
        assert "needs at least" in str(e.value) and rig.node.sent == []
        rig = Rig()
        rig.node.down = True
        with pytest.raises(ChainError):
            await rig.chain.relay_transfer_with_authorization(USDC, auth, sig, gas_key=rig.gas)
    run(go())


def test_wrong_node_and_plain_erc20_send():
    async def go():
        other = FakeChainNode({**DOMAIN, "chainId": 84532})
        chain = Chain.for_token(USDC, "https://node.test", transport=other.transport)
        with pytest.raises(ChainError) as e:
            await chain.ensure_chain()
        assert "84532" in str(e.value)
        rig = Rig()
        rig.node.set_balance(rig.gas.address, 1_000)
        h = await rig.chain.send(USDC.contract, erc20_transfer_data(SELLER, 400), gas_key=rig.gas)
        assert await rig.chain.wait_receipt(h, timeout=0) is True
        assert rig.node.token_balance(rig.gas.address) == 600
        assert (await rig.chain.transaction(h))["from"] == rig.gas.address.lower()
        assert await rig.chain.block_number() >= 1_000 and await rig.chain.native_balance(SELLER) > 0
    run(go())


def test_signature_selfcheck_on_the_fake_contract():
    rig = Rig(balance=0)
    out = run(signature_selfcheck(rig.chain, USDC, recipient=Account.create().address))
    assert out["domain_matches"] and out["signature_accepted"] and out["tampered_rejected"]
