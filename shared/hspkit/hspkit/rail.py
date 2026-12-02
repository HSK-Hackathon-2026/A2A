"""One configuration object for the payment rail: the HSP Agentic Payment MCP server and the chain it settles on.

Product code runs only against public testnets: HSP QA settles Sepolia USDC by default. Tests inject in-process doubles
through ``client_factory`` (``FakeHspMcp().transport``) and ``chain_transport`` (``FakeChainNode().transport``); no
other switch exists.
"""
from __future__ import annotations

import os
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

import httpx

from .auto_pay import ChainView
from .chain import Chain, GasKey
from .hsp_mcp import MCP_QA_URL, HspMcpClient
from .hsp_mcp_checks import Expected
from .hsp_status import (  # re-exported: the rail is where callers look for them
    STATUS_FLOW,
    SUCCESS_STATES,
    TERMINAL,
    confirmed_states,
    meets_confirmation,
    money,
    status_rank,
)
from .networks import Token, find_token

__all__ = ["DEFAULT_MERCHANT", "DEFAULT_RPCS", "EXPLORERS", "FAUCETS", "STATUS_FLOW", "SUCCESS_STATES", "TERMINAL",
           "RailConfig", "confirmed_states", "meets_confirmation", "money", "status_rank"]

DEFAULT_MERCHANT = "Call of Agents"
DEFAULT_NETWORK, DEFAULT_COIN = "sepolia", "USDC"
DEFAULT_CONFIRMATION = "payment-included"
EXPLORERS: dict[str, str] = {
    "sepolia": "https://sepolia.etherscan.io",
    "hashkey-testnet": "https://testnet-explorer.hskchain.net",
}
DEFAULT_RPCS: dict[str, str] = {
    "sepolia": "https://ethereum-sepolia-rpc.publicnode.com",
    "hashkey-testnet": "https://testnet.hsk.xyz",
}
# Circle's public faucet hands out testnet USDC on several chains; the market has no faucet of its own
FAUCETS: dict[str, str] = {"sepolia": "https://faucet.circle.com", "hashkey-testnet": "https://faucet.hsk.xyz"}


def _default_token() -> Token:
    tok = find_token(DEFAULT_NETWORK, DEFAULT_COIN)
    assert tok is not None
    return tok


def _env(name: str) -> str | None:
    v = os.environ.get(name)
    return v.strip() if v and v.strip() else None


@dataclass
class RailConfig:
    mcp_url: str = MCP_QA_URL
    proxy: str | None = None
    merchant: str = DEFAULT_MERCHANT
    pay_to: str | None = None          # None until the app fills in the custodial treasury address
    token: Token = field(default_factory=_default_token)
    confirmation: str = DEFAULT_CONFIRMATION
    rpc_url: str | None = DEFAULT_RPCS[DEFAULT_NETWORK]   # node of the payment chain; None: the chain is not asked
    explorer: str | None = None        # defaults to EXPLORERS[token.network]
    gas_key_file: Path | None = None   # pays gas for treasury transfers (else the treasury's own key)
    client_factory: Callable[[], HspMcpClient] | None = None
    chain_transport: httpx.AsyncBaseTransport | None = None
    faucet_url: str | None = None      # defaults to FAUCETS[token.network]
    _chain: Chain | None = field(default=None, init=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        if not self.token.testnet:
            raise ValueError(f"{self.token.coin} on {self.token.network} is a mainnet token: the rail runs on testnets only")
        if status_rank(self.confirmation) < status_rank("payment-included"):
            raise ValueError(f"confirmation must be payment-included or later (got {self.confirmation!r})")
        self.mcp_url = self.mcp_url.strip()
        if self.explorer is None:
            self.explorer = EXPLORERS.get(self.token.network)
        if self.faucet_url is None:
            self.faucet_url = FAUCETS.get(self.token.network)
        if self.explorer:
            self.explorer = self.explorer.rstrip("/")
        if self.gas_key_file is not None:
            self.gas_key_file = Path(self.gas_key_file)

    @classmethod
    def from_env(cls, **overrides: Any) -> RailConfig:
        """HSP_MCP_URL, HSP_PROXY_URL, HSP_MCP_MERCHANT, HSP_MCP_PAY_TO, HSP_MCP_NETWORK / HSP_MCP_COIN,
        HSP_MCP_CONFIRMATION, PAYMENT_RPC_URL, CHAIN_GAS_KEY_FILE. ``overrides`` win over the environment."""
        network = _env("HSP_MCP_NETWORK") or DEFAULT_NETWORK
        coin = _env("HSP_MCP_COIN") or DEFAULT_COIN
        token = find_token(network, coin)
        if "token" not in overrides and token is None:
            raise ValueError(f"HSP_MCP_NETWORK/HSP_MCP_COIN: unsupported token {network}:{coin}")
        gas = _env("CHAIN_GAS_KEY_FILE")
        values: dict[str, Any] = {
            "mcp_url": _env("HSP_MCP_URL") or MCP_QA_URL,
            "proxy": _env("HSP_PROXY_URL"),
            "merchant": _env("HSP_MCP_MERCHANT") or DEFAULT_MERCHANT,
            "pay_to": _env("HSP_MCP_PAY_TO"),
            "confirmation": _env("HSP_MCP_CONFIRMATION") or DEFAULT_CONFIRMATION,
            "gas_key_file": Path(gas).expanduser() if gas else None,
        }
        if token is not None:
            values["token"] = token
        tok = overrides.get("token", token)
        values["rpc_url"] = _env("PAYMENT_RPC_URL") or (DEFAULT_RPCS.get(tok.network) if tok else None)
        values.update(overrides)
        return cls(**values)

    def with_(self, **changes: Any) -> RailConfig:
        """A copy with some fields changed (the chain client is not shared with the copy). A copy moved to another
        network gets that network's explorer, faucet and node unless they are given: the old ones would link to and
        ask the wrong chain (a copy without a node stays without one)."""
        tok = changes.get("token")
        if isinstance(tok, Token) and tok.network != self.token.network:
            changes.setdefault("explorer", None)
            changes.setdefault("faucet_url", None)
            if "rpc_url" not in changes:
                changes["rpc_url"] = DEFAULT_RPCS.get(tok.network) if self.rpc_url else None
        return replace(self, **changes)

    # ------------------------------------------------------------------ clients
    @property
    def is_qa(self) -> bool:
        """The server whose tool definitions are pinned (``hsp_mcp_checks.HSP_QA_TOOL_PINS``)."""
        return self.mcp_url.rstrip("/") == MCP_QA_URL.rstrip("/")

    def client(self) -> HspMcpClient:
        """A new MCP client (one per payment: a client holds one session id and request counter)."""
        if self.client_factory is not None:
            return self.client_factory()
        return HspMcpClient(self.mcp_url, proxy=self.proxy or "", client_name="hspkit-rail")

    def chain_view(self) -> ChainView | None:
        """Read-only questions to the payment chain (``auto_pay.chain_reasons``); None without a node."""
        if not self.rpc_url:
            return None
        return ChainView(self.rpc_url, transport=self.chain_transport)

    def chain(self) -> Chain | None:
        """The payment chain's client (one per configuration, so its send nonce is never shared); None without a node."""
        if not self.rpc_url:
            return None
        if self._chain is None:
            self._chain = Chain.for_token(self.token, self.rpc_url, explorer=self.explorer,
                                          transport=self.chain_transport)
        return self._chain

    def gas_key(self) -> GasKey | None:
        return GasKey.from_file(self.gas_key_file) if self.gas_key_file else None

    def expected(self, *, payer: str, amount_usd: str, pay_to: str | None = None, merchant: str | None = None,
                 token: Token | None = None) -> Expected:
        """What a payer agrees to for an order of this rail (fill it from the payer's own state, never HSP's)."""
        tok = token or self.token
        to = pay_to or self.pay_to
        if not to:
            raise ValueError("pay_to is not configured")
        return Expected(merchant_name=merchant or self.merchant, pay_to=to, amount_usd=str(amount_usd), payer=payer,
                        chain_id=tok.chain_id, token=tok.contract)

    # ------------------------------------------------------------------ links and views
    def tx_url(self, tx_hash: str | None) -> str | None:
        return f"{self.explorer}/tx/{tx_hash}" if self.explorer and tx_hash else None

    def address_url(self, address: str | None) -> str | None:
        return f"{self.explorer}/address/{address}" if self.explorer and address else None

    def network_view(self, address: str | None = None) -> dict[str, Any]:
        """``network`` of the wallet view: where the money is and where to get testnet tokens."""
        return {"name": self.token.network, "chain_id": self.token.chain_id, "coin": self.token.coin,
                "token": self.token.contract, "explorer": self.explorer, "faucet_url": self.faucet_url,
                "address_url": self.address_url(address)}

    def public(self) -> dict[str, Any]:
        """What ``/api/v1/system`` may show: no secrets (the proxy and RPC URLs can carry credentials)."""
        return {"rail": "hsp-mcp", "mode": "testnet", "mcp_url": self.mcp_url, "proxy": bool(self.proxy),
                "merchant": self.merchant, "pay_to": self.pay_to, "network": self.token.network,
                "chain_id": self.token.chain_id, "coin": self.token.coin, "token": self.token.contract,
                "confirmation": self.confirmation, "explorer": self.explorer, "faucet_url": self.faucet_url,
                "payment_rpc": bool(self.rpc_url), "gas_key": bool(self.gas_key_file)}
