"""hspkit.rail.RailConfig: one testnet configuration for the HSP MCP rail, and the status helpers it re-exports."""
from pathlib import Path

import pytest
from hspkit.chain_fake import FakeChainNode
from hspkit.hsp_mcp import MCP_QA_URL, HspMcpClient
from hspkit.hsp_mcp_fake import USDC, FakeHspMcp
from hspkit.hsp_status import confirmed_states
from hspkit.networks import find_token
from hspkit.rail import RailConfig

ENV = ("HSP_MCP_URL", "HSP_PROXY_URL", "HSP_MCP_MERCHANT", "HSP_MCP_PAY_TO", "HSP_MCP_NETWORK", "HSP_MCP_COIN",
       "HSP_MCP_CONFIRMATION", "PAYMENT_RPC_URL", "CHAIN_GAS_KEY_FILE")
PAY_TO = "0xCDd6c69e04C8FE14877102A201037DCda3AAe092"


@pytest.fixture
def clean_env(monkeypatch):
    for name in ENV:
        monkeypatch.delenv(name, raising=False)
    return monkeypatch


def test_defaults_are_hsp_qa_on_sepolia(clean_env):
    r = RailConfig.from_env()
    assert r.mcp_url == MCP_QA_URL and r.is_qa and r.merchant == "Call of Agents" and r.pay_to is None
    assert r.token == find_token("sepolia", "USDC") and r.confirmation == "payment-included"
    assert r.rpc_url == "https://ethereum-sepolia-rpc.publicnode.com" and r.explorer == "https://sepolia.etherscan.io"
    assert r.faucet_url == "https://faucet.circle.com" and r.gas_key_file is None


def test_environment_and_overrides(clean_env, tmp_path):
    clean_env.setenv("HSP_MCP_URL", "https://mcp.example/")
    clean_env.setenv("HSP_PROXY_URL", "socks5h://user:secret@127.0.0.1:1080")
    clean_env.setenv("HSP_MCP_MERCHANT", "Team X")
    clean_env.setenv("HSP_MCP_PAY_TO", PAY_TO)
    clean_env.setenv("HSP_MCP_NETWORK", "hashkey-testnet")
    clean_env.setenv("HSP_MCP_CONFIRMATION", "payment-safe")
    clean_env.setenv("PAYMENT_RPC_URL", "https://rpc.example/key-123")
    clean_env.setenv("CHAIN_GAS_KEY_FILE", str(tmp_path / "gas.json"))
    r = RailConfig.from_env(merchant="Override")
    assert r.merchant == "Override" and r.pay_to == PAY_TO and r.token.chain_id == 133 and not r.is_qa
    assert r.explorer == "https://testnet-explorer.hskchain.net" and r.gas_key_file == Path(tmp_path / "gas.json")
    pub = r.public()
    assert pub["proxy"] is True and pub["payment_rpc"] is True and pub["gas_key"] is True
    assert "secret" not in str(pub) and "key-123" not in str(pub)  # no credentials in what the UI sees
    assert pub["rail"] == "hsp-mcp" and pub["mode"] == "testnet" and pub["chain_id"] == 133
    clean_env.setenv("HSP_MCP_COIN", "DOGE")
    with pytest.raises(ValueError):
        RailConfig.from_env()


def test_testnet_only_and_confirmation_floor():
    with pytest.raises(ValueError):
        RailConfig(token=find_token("ethereum", "USDC"))
    with pytest.raises(ValueError):
        RailConfig(confirmation="payment-submitted")
    assert confirmed_states("payment-safe") == {"payment-safe", "payment-finalized"}
    assert confirmed_states("payment-submitted") == {"payment-included", "payment-safe", "payment-finalized"}


def test_clients_links_and_expected():
    fake, node = FakeHspMcp(), FakeChainNode({"name": "USDC", "version": "2", "chainId": 11155111,
                                              "verifyingContract": USDC})
    r = RailConfig(pay_to=PAY_TO, rpc_url="https://node.test", chain_transport=node.transport,
                   client_factory=lambda: HspMcpClient("https://fake.hsp/", transport=fake.transport))
    assert r.client().url == "https://fake.hsp/" and r.client() is not r.client()  # one client per payment
    assert r.chain() is r.chain() and r.chain().chain_id == 11155111  # one sender per configuration
    assert r.chain_view() is not None and r.gas_key() is None
    assert r.tx_url("0xab") == "https://sepolia.etherscan.io/tx/0xab" and r.tx_url(None) is None
    view = r.network_view(PAY_TO)
    assert view["address_url"].endswith(PAY_TO) and view["faucet_url"] and view["name"] == "sepolia"
    exp = r.expected(payer="0x" + "11" * 20, amount_usd="0.011")
    assert exp.merchant_name == "Call of Agents" and exp.pay_to == PAY_TO and exp.token == USDC
    bare = r.with_(rpc_url=None, pay_to=None)
    assert bare.chain() is None and bare.chain_view() is None and r.chain() is not None
    with pytest.raises(ValueError):
        bare.expected(payer="0x" + "11" * 20, amount_usd="1")
    hsk = r.with_(token=find_token("hashkey-testnet", "USDC"))  # another network: its own links and node
    assert hsk.explorer == "https://testnet-explorer.hskchain.net" and hsk.faucet_url == "https://faucet.hsk.xyz"
    assert hsk.rpc_url == "https://testnet.hsk.xyz" and hsk.tx_url("0xab").startswith(hsk.explorer)
    assert r.with_(token=find_token("hashkey-testnet", "USDC"), rpc_url="https://own.node").rpc_url == "https://own.node"
    assert bare.with_(token=find_token("hashkey-testnet", "USDC")).rpc_url is None  # no node stays no node
    assert r.with_(merchant="x").explorer == "https://sepolia.etherscan.io"
    plain = RailConfig(proxy="socks5h://127.0.0.1:1080")
    assert plain.client().proxy == "socks5h://127.0.0.1:1080"


def test_status_helpers_are_reexported_by_the_rail():
    from hspkit import hsp_status, rail
    assert hsp_status.money is rail.money and hsp_status.meets_confirmation("payment-safe", "payment-included")
    assert rail.status_rank("payment-finalized") > rail.status_rank("payment-included")
