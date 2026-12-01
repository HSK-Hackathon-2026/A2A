"""HashKey Chain client for the gateway's on-chain mode (``CHAIN_MODE=hashkey-testnet``).

In on-chain mode the gateway no longer keeps balances in SQLite. It relays the payer's EIP-3009 authorization to the
real USDC contract (``transferWithAuthorization``). That authorization is the same EIP-712 signature the Payment Mandate
carries. Gas is paid from the gateway's facilitator (relayer) key. Treasury refunds and settlements use the same call.

No web3 dependency: JSON-RPC over httpx, ABI encoding with eth_abi, transaction signing with eth_account.
Testnet only. The relayer key lives in its own file outside the data folder, so ``reset-data.sh`` never strands
funded testnet gas or USDC. Only the relayer's address is ever shown.
"""
from __future__ import annotations

import itertools
import json
import logging
import os
import secrets
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx
from eth_abi import decode, encode
from eth_account import Account
from eth_account.messages import encode_typed_data
from eth_utils import keccak, to_checksum_address

log = logging.getLogger("hsp_gateway.chain")


def _selector(signature: str) -> bytes:
    return keccak(text=signature)[:4]


SEL_TRANSFER_WITH_AUTHORIZATION = _selector(
    "transferWithAuthorization(address,address,uint256,uint256,uint256,bytes32,uint8,bytes32,bytes32)")
SEL_TRANSFER = _selector("transfer(address,uint256)")
SEL_BALANCE_OF = _selector("balanceOf(address)")
SEL_AUTHORIZATION_STATE = _selector("authorizationState(address,bytes32)")
SEL_NAME = _selector("name()")
SEL_VERSION = _selector("version()")
SEL_DOMAIN_SEPARATOR = _selector("DOMAIN_SEPARATOR()")
SEL_ERROR = bytes.fromhex("08c379a0")  # Error(string)
SEL_PANIC = bytes.fromhex("4e487b71")  # Panic(uint256)
TWA_TYPES = ["address", "address", "uint256", "uint256", "uint256", "bytes32", "uint8", "bytes32", "bytes32"]

# Testnet only. Mainnet (chain id 177) is deliberately absent: this sandbox never moves real funds.
CHAINS: dict[str, dict[str, Any]] = {
    "hashkey-testnet": {"chain_id": 133, "label": "HashKey Chain Testnet", "native": "HSK",
                        "rpc_url": "https://testnet.hsk.xyz", "explorer_url": "https://testnet-explorer.hskchain.net",
                        "faucet_url": "https://faucet.hsk.xyz"},
}
DEFAULT_RELAYER_KEY_FILE = Path(__file__).resolve().parents[2] / ".secrets" / "hsk-relayer.json"


class ChainError(Exception):
    """JSON-RPC transport failure or an error object returned by the node."""

    def __init__(self, message: str, *, code: int | None = None, data: Any = None):
        super().__init__(message)
        self.code = code
        self.data = data

    @property
    def is_revert(self) -> bool:
        return self.code in (3, -32000, -32015) or "revert" in str(self).lower()


def revert_reason(e: ChainError) -> str:
    """Human-readable revert reason (``Error(string)``/``Panic(uint256)`` data, else the node's message)."""
    data = e.data.get("data") if isinstance(e.data, dict) else e.data
    if isinstance(data, str) and data.startswith("0x") and len(data) >= 10:
        raw = bytes.fromhex(data[2:])
        try:
            if raw[:4] == SEL_ERROR:
                return str(decode(["string"], raw[4:])[0])
            if raw[:4] == SEL_PANIC:
                return f"panic 0x{int.from_bytes(raw[4:36], 'big'):02x}"
        except Exception:  # noqa: BLE001 - fall back to the message
            pass
    msg = str(e)
    for prefix in ("execution reverted: ", "execution reverted"):
        if msg.startswith(prefix):
            msg = msg[len(prefix):]
    return msg.strip() or "execution reverted"


# ---------------------------------------------------------------- calldata
def split_signature(signature: str) -> tuple[int, bytes, bytes]:
    raw = bytes.fromhex(str(signature).removeprefix("0x"))
    if len(raw) != 65:
        raise ValueError("signature must be 65 bytes (r, s, v)")
    v = raw[64] + 27 if raw[64] < 27 else raw[64]
    return v, raw[:32], raw[32:64]


def nonce_bytes(nonce: str) -> bytes:
    raw = bytes.fromhex(str(nonce).removeprefix("0x"))
    if len(raw) != 32:
        raise ValueError("EIP-3009 nonce must be bytes32")
    return raw


def transfer_with_authorization_data(auth: dict[str, Any], signature: str) -> bytes:
    """Calldata for ``transferWithAuthorization`` from an EIP-3009 authorization and its EIP-712 signature."""
    v, r, s = split_signature(signature)
    return SEL_TRANSFER_WITH_AUTHORIZATION + encode(TWA_TYPES, [
        to_checksum_address(auth["from"]), to_checksum_address(auth["to"]), int(auth["value"]),
        int(auth["validAfter"]), int(auth["validBefore"]), nonce_bytes(auth["nonce"]), v, r, s])


def decode_transfer_with_authorization(data: bytes) -> dict[str, Any]:
    if data[:4] != SEL_TRANSFER_WITH_AUTHORIZATION:
        raise ValueError("not a transferWithAuthorization call")
    f, t, value, after, before, nonce, v, r, s = decode(TWA_TYPES, data[4:])
    return {"from": to_checksum_address(f), "to": to_checksum_address(t), "value": int(value),
            "validAfter": int(after), "validBefore": int(before), "nonce": "0x" + bytes(nonce).hex(),
            "signature": "0x" + bytes(r).hex() + bytes(s).hex() + f"{int(v):02x}"}


def erc20_transfer_data(to: str, value: int) -> bytes:
    return SEL_TRANSFER + encode(["address", "uint256"], [to_checksum_address(to), int(value)])


def eip3009_typed_data(token: dict[str, Any], auth: dict[str, Any]) -> dict[str, Any]:
    """EIP-712 TransferWithAuthorization for ``token`` (``Token.to_dict()``-like: contract, chain_id, eip712_*)."""
    return {
        "types": {
            "EIP712Domain": [{"name": "name", "type": "string"}, {"name": "version", "type": "string"},
                             {"name": "chainId", "type": "uint256"}, {"name": "verifyingContract", "type": "address"}],
            "TransferWithAuthorization": [
                {"name": "from", "type": "address"}, {"name": "to", "type": "address"},
                {"name": "value", "type": "uint256"}, {"name": "validAfter", "type": "uint256"},
                {"name": "validBefore", "type": "uint256"}, {"name": "nonce", "type": "bytes32"}],
        },
        "primaryType": "TransferWithAuthorization",
        "domain": {"name": token.get("eip712_name") or "USD Coin", "version": token.get("eip712_version") or "2",
                   "chainId": int(token["chain_id"]), "verifyingContract": to_checksum_address(token["contract"])},
        "message": {"from": to_checksum_address(auth["from"]), "to": to_checksum_address(auth["to"]),
                    "value": int(auth["value"]), "validAfter": int(auth["validAfter"]),
                    "validBefore": int(auth["validBefore"]), "nonce": nonce_bytes(auth["nonce"])},
    }


def domain_separator(token: dict[str, Any]) -> str:
    """The EIP-712 domain separator our signatures use (must equal the contract's ``DOMAIN_SEPARATOR()``)."""
    t = keccak(text="EIP712Domain(string name,string version,uint256 chainId,address verifyingContract)")
    return "0x" + keccak(encode(["bytes32", "bytes32", "bytes32", "uint256", "address"], [
        t, keccak(text=token.get("eip712_name") or "USD Coin"), keccak(text=token.get("eip712_version") or "2"),
        int(token["chain_id"]), to_checksum_address(token["contract"])])).hex()


# ---------------------------------------------------------------- relayer key
def relayer_key_file() -> Path:
    return Path(os.environ.get("HSK_RELAYER_KEY_FILE") or DEFAULT_RELAYER_KEY_FILE)


def load_relayer_key(path: Path | None = None, *, create: bool = True) -> str:
    """Return the relayer (facilitator) private key; ``HSK_RELAYER_KEY`` overrides the file.

    The file is created on first use with mode 0600 next to a ``.gitignore`` that ignores everything.
    """
    env = os.environ.get("HSK_RELAYER_KEY")
    if env:
        Account.from_key(env)  # validate
        return env
    path = path or relayer_key_file()
    if path.exists():
        return json.loads(path.read_text(encoding="utf-8"))["key"]
    if not create:
        raise FileNotFoundError(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    ignore = path.parent / ".gitignore"
    if not ignore.exists():
        ignore.write_text("*\n", encoding="utf-8")
    key = "0x" + secrets.token_hex(32)
    body = {"address": Account.from_key(key).address, "key": key, "network": "hashkey-testnet",
            "note": "HSP gateway relayer for HashKey Chain TESTNET only. Pays gas and funds the on-chain faucet. "
                    "Do not share; never use on mainnet."}
    tmp = path.with_name(path.name + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(body, f, indent=2)
    os.replace(tmp, path)
    log.info("created HSK relayer key file %s (address %s)", path, body["address"])
    return key


# ---------------------------------------------------------------- client
@dataclass
class ChainConfig:
    network: str = "hashkey-testnet"
    chain_id: int = 133
    rpc_url: str = "https://testnet.hsk.xyz"
    explorer_url: str = "https://testnet-explorer.hskchain.net"
    gas_multiplier: float = 1.25
    timeout: float = 15.0

    @classmethod
    def for_network(cls, network: str, *, rpc_url: str | None = None, explorer_url: str | None = None) -> ChainConfig:
        spec = CHAINS.get(network)
        if not spec:
            raise ValueError(f"unsupported CHAIN_MODE {network!r} (supported: simulated, {', '.join(CHAINS)})")
        return cls(network=network, chain_id=spec["chain_id"], rpc_url=(rpc_url or spec["rpc_url"]).rstrip("/"),
                   explorer_url=(explorer_url or spec["explorer_url"]).rstrip("/"))


class ChainClient:
    """Minimal JSON-RPC client: reads, eth_call simulation, and EIP-1559 sends from the relayer key (thread-safe)."""

    def __init__(self, cfg: ChainConfig, key: str, *, transport: httpx.BaseTransport | None = None):
        self.cfg = cfg
        self._account = Account.from_key(key)
        self.address: str = self._account.address
        self._http = httpx.Client(timeout=cfg.timeout, transport=transport,
                                  headers={"User-Agent": "hsp-gateway-sandbox"})
        self._ids = itertools.count(1)
        self._send_lock = threading.Lock()
        self._nonce: int | None = None

    def close(self) -> None:
        self._http.close()

    def rpc(self, method: str, params: list[Any] | None = None) -> Any:
        try:
            r = self._http.post(self.cfg.rpc_url, json={"jsonrpc": "2.0", "id": next(self._ids), "method": method,
                                                        "params": params or []})
        except httpx.HTTPError as e:
            raise ChainError(f"{method}: {type(e).__name__}: {e}") from e
        if r.status_code >= 400:
            raise ChainError(f"{method}: HTTP {r.status_code}")
        try:
            body = r.json()
        except ValueError as e:
            raise ChainError(f"{method}: invalid JSON-RPC response") from e
        err = body.get("error")
        if err:
            raise ChainError(str(err.get("message") or err), code=err.get("code"), data=err.get("data"))
        return body.get("result")

    # ------------------------------------------------------------ reads
    def chain_id(self) -> int:
        return int(self.rpc("eth_chainId"), 16)

    def block_number(self) -> int:
        return int(self.rpc("eth_blockNumber"), 16)

    def tag_number(self, tag: str) -> int | None:
        """Block number of ``safe`` / ``finalized`` (None when the node does not support the tag)."""
        try:
            b = self.rpc("eth_getBlockByNumber", [tag, False])
        except ChainError:
            return None
        return int(b["number"], 16) if b else None

    def native_balance(self, address: str) -> int:
        return int(self.rpc("eth_getBalance", [to_checksum_address(address), "latest"]), 16)

    def call(self, to: str, data: bytes, *, sender: str | None = None) -> bytes:
        tx: dict[str, Any] = {"to": to_checksum_address(to), "data": "0x" + data.hex()}
        if sender:
            tx["from"] = to_checksum_address(sender)
        out = self.rpc("eth_call", [tx, "latest"]) or "0x"
        return bytes.fromhex(out[2:])

    def erc20_balance(self, token: str, owner: str) -> int:
        out = self.call(token, SEL_BALANCE_OF + encode(["address"], [to_checksum_address(owner)]))
        return int.from_bytes(out[:32], "big") if out else 0

    def authorization_used(self, token: str, authorizer: str, nonce: str) -> bool:
        out = self.call(token, SEL_AUTHORIZATION_STATE + encode(["address", "bytes32"],
                                                                 [to_checksum_address(authorizer), nonce_bytes(nonce)]))
        return bool(int.from_bytes(out[:32], "big")) if out else False

    def read_string(self, token: str, selector: bytes) -> str | None:
        try:
            return str(decode(["string"], self.call(token, selector))[0])
        except (ChainError, Exception):  # noqa: BLE001 - optional metadata
            return None

    def receipt(self, tx_hash: str) -> dict[str, Any] | None:
        return self.rpc("eth_getTransactionReceipt", [tx_hash])

    def transaction(self, tx_hash: str) -> dict[str, Any] | None:
        return self.rpc("eth_getTransactionByHash", [tx_hash])

    # ------------------------------------------------------------ writes
    def simulate(self, to: str, data: bytes) -> str | None:
        """eth_call the call exactly as the relayer would send it. Returns the revert reason, or None if it succeeds."""
        try:
            self.call(to, data, sender=self.address)
            return None
        except ChainError as e:
            if e.is_revert:
                return revert_reason(e)
            raise

    def send(self, to: str, data: bytes) -> str:
        """Sign an EIP-1559 transaction with the relayer key, broadcast it, return the tx hash."""
        with self._send_lock:
            for attempt in (1, 2):
                if self._nonce is None:
                    self._nonce = int(self.rpc("eth_getTransactionCount", [self.address, "pending"]), 16)
                call = {"from": self.address, "to": to_checksum_address(to), "data": "0x" + data.hex()}
                gas = int(int(self.rpc("eth_estimateGas", [call]), 16) * self.cfg.gas_multiplier) + 10_000
                tip = self._priority_fee()
                max_fee = 2 * self._base_fee() + tip
                need = gas * max_fee
                have = self.native_balance(self.address)
                if have < need:
                    raise ChainError(f"relayer {self.address} has {have / 1e18:.6f} HSK, needs ≥ {need / 1e18:.6f} HSK "
                                     f"for gas — fund it from the testnet faucet")
                tx = {"type": 2, "chainId": self.cfg.chain_id, "nonce": self._nonce, "to": to_checksum_address(to),
                      "value": 0, "data": "0x" + data.hex(), "gas": gas, "maxPriorityFeePerGas": tip,
                      "maxFeePerGas": max_fee}
                signed = Account.sign_transaction(tx, self._account.key)
                try:
                    h = self.rpc("eth_sendRawTransaction", ["0x" + bytes(signed.raw_transaction).hex()])
                except ChainError as e:
                    self._nonce = None  # re-read the account nonce
                    if attempt == 1 and "nonce" in str(e).lower():
                        continue
                    raise
                self._nonce += 1
                return str(h or "0x" + bytes(signed.hash).hex())
        raise ChainError("broadcast failed")  # pragma: no cover

    def _base_fee(self) -> int:
        b = self.rpc("eth_getBlockByNumber", ["latest", False]) or {}
        if b.get("baseFeePerGas"):
            return int(b["baseFeePerGas"], 16)
        return int(self.rpc("eth_gasPrice"), 16)

    def _priority_fee(self) -> int:
        try:
            return int(self.rpc("eth_maxPriorityFeePerGas"), 16)
        except ChainError:
            return 1_000_000  # 0.001 gwei — plenty on an OP-stack L2

    # ------------------------------------------------------------ explorer links
    def tx_url(self, tx_hash: str) -> str:
        return f"{self.cfg.explorer_url}/tx/{tx_hash}"

    def address_url(self, address: str) -> str:
        return f"{self.cfg.explorer_url}/address/{address}"


# ---------------------------------------------------------------- self-check (live)
def signature_selfcheck(client: ChainClient, token: dict[str, Any]) -> dict[str, Any]:
    """Prove that our EIP-712 / EIP-3009 signatures are accepted by the REAL token contract, without spending anything.

    A fresh wallet with zero balance signs ``transferWithAuthorization``; ``eth_call`` must get past the contract's
    signature check and stop at the balance check ("transfer amount exceeds balance"). The same call with a tampered
    value must fail the signature check ("invalid signature").
    """
    key = "0x" + secrets.token_hex(32)
    payer = Account.from_key(key).address
    auth = {"from": payer, "to": client.address, "value": 10_000, "validAfter": 0,
            "validBefore": 2_000_000_000, "nonce": "0x" + secrets.token_hex(32)}
    sig = "0x" + bytes(Account.sign_message(encode_typed_data(full_message=eip3009_typed_data(token, auth)),
                                            key).signature).hex()
    genuine = client.simulate(token["contract"], transfer_with_authorization_data(auth, sig))
    tampered = client.simulate(token["contract"], transfer_with_authorization_data({**auth, "value": 10_001}, sig))
    onchain_ds = client.call(token["contract"], SEL_DOMAIN_SEPARATOR)
    ds = domain_separator(token)
    return {
        "payer": payer, "genuine_reason": genuine, "tampered_reason": tampered,
        "domain_separator": ds, "domain_separator_onchain": "0x" + onchain_ds.hex(),
        "domain_matches": onchain_ds.hex() == ds.removeprefix("0x"),
        "signature_accepted": bool(genuine) and "invalid signature" not in genuine.lower()
                              and "exceeds balance" in genuine.lower(),
        "tampered_rejected": bool(tampered) and "invalid signature" in tampered.lower(),
    }
