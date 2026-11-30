"""Networks and tokens supported by HSP (Merchant API v2.3.0 onboarding table).

``protocol`` is the on-chain authorization scheme used by the gateway:
``eip3009`` (USDC: transferWithAuthorization) or ``permit2`` (USDT/HSK).
``eip712_name``/``eip712_version`` are the token's EIP-712 domain values used for
EIP-3009 signatures (USDC v2 domain).
"""
from __future__ import annotations

from dataclasses import asdict, dataclass

PERMIT2_ADDRESS = "0x000000000022D473030F116dDEE9F6B43aC78BA3"
X402_METHOD = "https://www.x402.org/"


@dataclass(frozen=True)
class Token:
    network: str
    chain_id: int
    coin: str
    contract: str
    decimals: int
    stable: bool
    protocol: str  # eip3009 | permit2
    testnet: bool
    eip712_name: str = ""
    eip712_version: str = ""

    @property
    def caip2(self) -> str:
        return f"eip155:{self.chain_id}"

    def to_dict(self) -> dict:
        d = asdict(self)
        d["caip2"] = self.caip2
        return d


def _usdc(network: str, chain_id: int, contract: str, testnet: bool, name: str = "USD Coin") -> Token:
    return Token(network, chain_id, "USDC", contract, 6, True, "eip3009", testnet, name, "2")


def _p2(network: str, chain_id: int, coin: str, contract: str, decimals: int, stable: bool, testnet: bool) -> Token:
    return Token(network, chain_id, coin, contract, decimals, stable, "permit2", testnet)


TOKENS: tuple[Token, ...] = (
    # mainnet
    _p2("ethereum", 1, "HSK", "0xe7c6bf469e97eeb0bfb74c8dbff5bd47d4c1c98a", 18, False, False),
    _p2("ethereum", 1, "USDT", "0xdac17f958d2ee523a2206206994597c13d831ec7", 6, True, False),
    _usdc("ethereum", 1, "0xa0b86991c6218b36c1d19d4a2e9eb0ce3606eb48", False),
    _usdc("hashkey", 177, "0x054ed45810DbBAb8B27668922D110669c9D88D0a", False),
    _p2("hashkey", 177, "USDT", "0xf1b50ed67a9e2cc94ad3c477779e2d4cbfff9029", 6, True, False),
    _usdc("base", 8453, "0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913", False),
    _usdc("arbitrum", 42161, "0xaf88d065e77c8cC2239327C5EDb3A432268e5831", False),
    _p2("arbitrum", 42161, "USDT", "0xFd086bC7CD5C481DCC9C85ebE478A1C0b69FCbb9", 6, True, False),
    _p2("bsc", 56, "USDT", "0x55d398326f99059fF775485246999027B3197955", 18, True, False),
    # testnet
    # name() on this contract returns "USDC" (read on-chain 2026-11-30), not "USD Coin"
    _usdc("sepolia", 11155111, "0x1c7D4B196Cb0C7B01d743Fbc6116a902379C7238", True, "USDC"),
    _p2("sepolia", 11155111, "USDT", "0xff5588b3b38dff1b4b49bfdcbf985e84d8751a0e", 6, True, True),
    _p2("sepolia", 11155111, "HSK", "0x31bdac8e4b897e470b70ebe286f94245baa793c2", 18, False, True),
    _usdc("base-sepolia", 84532, "0x036CbD53842c5426634e7929541eC2318f3dCF7e", True),
    _usdc("hashkey-testnet", 133, "0x8FE3cB719Ee4410E236Cd6b72ab1fCDC06eF53c6", True),
    _p2("hashkey-testnet", 133, "USDT", "0x372325443233fEbaC1F6998aC750276468c83CC6", 6, True, True),
    _p2("bsc-testnet", 97, "USDT", "0xBDec532A2675D3a6a091624b1FE878Ff58a43997", 18, True, True),
    _p2("arbitrum-sepolia", 421614, "USDT", "0xc52f0FD29292393D253420205BF1dDCc5a0ED224", 6, True, True),
    _usdc("arbitrum-sepolia", 421614, "0x75faf114eafb1BDbe2F0316DF893fd58CE46AA4d", True),
)

DEFAULT_NETWORK = "hashkey-testnet"


def find_token(network: str, coin: str) -> Token | None:
    for t in TOKENS:
        if t.network == network and t.coin.upper() == str(coin).upper():
            return t
    return None


def find_token_by_contract(chain_id: int, contract: str) -> Token | None:
    c = contract.lower()
    for t in TOKENS:
        if t.chain_id == chain_id and t.contract.lower() == c:
            return t
    return None


def parse_method_list(spec: str) -> list[Token]:
    """Parse ``"hashkey-testnet:USDC,hashkey-testnet:USDT"`` into tokens."""
    out: list[Token] = []
    for part in (spec or "").split(","):
        part = part.strip()
        if not part:
            continue
        network, _, coin = part.partition(":")
        tok = find_token(network.strip(), coin.strip())
        if tok is None:
            raise ValueError(f"unsupported network/coin: {part}")
        out.append(tok)
    return out
