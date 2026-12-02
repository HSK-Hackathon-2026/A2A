"""Direct access to the payment chain: reads, and the market's own sender for EIP-3009 transfers on a public testnet.

HSP settles purchases. Money the market sends itself (refunds, seller payouts from a treasury whose key it holds) is
an EIP-3009 ``transferWithAuthorization`` signed by the paying wallet and broadcast here; whoever broadcasts pays the
gas. JSON-RPC over httpx, ABI with eth_abi, transaction signing with eth_account (no web3 dependency).

Rules this module keeps:
- testnet only: a chain id that is not a testnet entry of ``networks.TOKENS`` is refused, and the node is asked for
  its chain id before anything is sent;
- the EIP-712 domain always comes from the local ``Token`` entry, never from a fallback name (Sepolia USDC's
  ``name()`` is "USDC", not "USD Coin");
- the gas key is read only when a transaction is signed, and only its address is ever shown;
- a send whose answer is lost raises ``SendUnknown`` with the hash computed locally: the transaction may be in a
  node's pool, so the caller must look it up and must not send it again.
"""
from __future__ import annotations

import asyncio
import itertools
import json
import secrets
import time
import weakref
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx
from eth_abi import decode, encode
from eth_account import Account
from eth_account.messages import encode_typed_data
from eth_utils import keccak, to_checksum_address

from .networks import TOKENS, Token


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
TOPIC_TRANSFER = "0x" + keccak(text="Transfer(address,address,uint256)").hex()


def transferred(receipt: dict[str, Any], token: str, sender: str, recipient: str) -> int:
    """Units of ``token`` the logs of a receipt show moving from ``sender`` to ``recipient`` (ERC-20 ``Transfer``).
    A log the node marks as removed (a reorganised block) does not count."""
    total = 0
    for log in receipt.get("logs") or []:
        topics = [str(t).lower() for t in log.get("topics") or []]
        if log.get("removed") or len(topics) != 3 or topics[0] != TOPIC_TRANSFER:
            continue
        if (str(log.get("address") or "").lower() == token.lower() and "0x" + topics[1][-40:] == sender.lower()
                and "0x" + topics[2][-40:] == recipient.lower()):
            total += int(str(log.get("data") or "0x0"), 16)
    return total
SEL_PANIC = bytes.fromhex("4e487b71")  # Panic(uint256)
TWA_TYPES = ["address", "address", "uint256", "uint256", "uint256", "bytes32", "uint8", "bytes32", "bytes32"]
TESTNET_CHAIN_IDS = frozenset(t.chain_id for t in TOKENS if t.testnet)
USER_AGENT = "hspkit-chain"


class ChainError(Exception):
    """JSON-RPC transport failure, or an error object the node returned (nothing was sent)."""

    def __init__(self, message: str, *, code: int | None = None, data: Any = None):
        super().__init__(message)
        self.code = code
        self.data = data

    @property
    def is_revert(self) -> bool:
        return self.code in (3, -32000, -32015) or "revert" in str(self).lower()


class SendUnknown(ChainError):
    """A signed transaction went to the node and no answer came back. It may be in the pool: look it up by
    ``tx_hash`` (computed locally) and never send it again."""

    def __init__(self, message: str, *, tx_hash: str):
        super().__init__(message)
        self.tx_hash = tx_hash


def revert_reason(e: ChainError) -> str:
    """Human-readable revert reason (``Error(string)`` / ``Panic(uint256)`` data, else the node's message)."""
    data = e.data.get("data") if isinstance(e.data, dict) else e.data
    if isinstance(data, str) and data.startswith("0x") and len(data) >= 10:
        try:
            raw = bytes.fromhex(data[2:])
            if raw[:4] == SEL_ERROR:
                return str(decode(["string"], raw[4:])[0])
            if raw[:4] == SEL_PANIC:
                return f"panic 0x{int.from_bytes(raw[4:36], 'big'):02x}"
        except Exception:  # noqa: BLE001 - fall back to the node's message
            pass
    msg = str(e)
    for prefix in ("execution reverted: ", "execution reverted"):
        if msg.startswith(prefix):
            msg = msg[len(prefix):]
    return msg.strip() or "execution reverted"


# ---------------------------------------------------------------- calldata and typed data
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


def _domain(token: Token) -> dict[str, Any]:
    if token.protocol != "eip3009" or not token.eip712_name or not token.eip712_version:
        raise ValueError(f"{token.coin} on {token.network} has no EIP-3009 signing domain in the token table")
    return {"name": token.eip712_name, "version": token.eip712_version, "chainId": token.chain_id,
            "verifyingContract": to_checksum_address(token.contract)}


def eip3009_typed_data(token: Token, auth: dict[str, Any]) -> dict[str, Any]:
    """EIP-712 ``TransferWithAuthorization`` for ``token``; the domain comes from the token table only."""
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
        "domain": _domain(token),
        "message": {"from": to_checksum_address(auth["from"]), "to": to_checksum_address(auth["to"]),
                    "value": int(auth["value"]), "validAfter": int(auth["validAfter"]),
                    "validBefore": int(auth["validBefore"]), "nonce": nonce_bytes(auth["nonce"])},
    }


def domain_separator(token: Token) -> str:
    """The EIP-712 domain separator our signatures use (must equal the contract's ``DOMAIN_SEPARATOR()``)."""
    d = _domain(token)
    t = keccak(text="EIP712Domain(string name,string version,uint256 chainId,address verifyingContract)")
    return "0x" + keccak(encode(["bytes32", "bytes32", "bytes32", "uint256", "address"], [
        t, keccak(text=d["name"]), keccak(text=d["version"]), d["chainId"], d["verifyingContract"]])).hex()


# ---------------------------------------------------------------- keys
def read_key_file(path: str | Path) -> str:
    """Private key from a key file ``{"address": "0x…", "key": "0x…"}``. The address, when present, must match the
    key: a file whose two halves disagree is refused rather than guessed at. The key is never logged."""
    try:
        body = json.loads(Path(path).read_text(encoding="utf-8"))
        key = str(body["key"])
        address = Account.from_key(key).address
    except (OSError, ValueError, KeyError, TypeError) as e:
        raise ChainError(f"Could not read the key file {path} ({type(e).__name__})") from None
    if body.get("address") and str(body["address"]).lower() != address.lower():
        raise ChainError(f"The key file {path} names another address than its key")
    return key


def key_file_address(path: str | Path) -> str:
    """Address of a key file (read through the key, so it is the address that will really sign)."""
    return Account.from_key(read_key_file(path)).address


@dataclass(frozen=True)
class GasKey:
    """The account that signs and pays for a transaction. ``load`` returns the private key and is called only when
    the transaction is signed; ``address`` is what the node is asked about before that."""
    address: str
    load: Callable[[], str]

    @classmethod
    def from_file(cls, path: str | Path) -> GasKey:
        p = Path(path)
        return cls(key_file_address(p), lambda: read_key_file(p))

    def key(self) -> str:
        key = self.load()
        if Account.from_key(key).address.lower() != self.address.lower():
            raise ChainError("The gas key does not belong to the address it was announced with")
        return key


# ---------------------------------------------------------------- client
class Chain:
    """One testnet's node. Reads return ``ChainError`` on any failure (callers decide what "not known" means)."""

    def __init__(self, chain_id: int, rpc_url: str, *, explorer: str | None = None,
                 transport: httpx.AsyncBaseTransport | None = None, timeout: float = 15.0,
                 gas_multiplier: float = 1.25):
        if int(chain_id) not in TESTNET_CHAIN_IDS:
            raise ValueError(f"chain {chain_id} is not a supported testnet: this client never moves mainnet funds")
        self.chain_id, self.rpc_url = int(chain_id), rpc_url
        self.explorer = (explorer or "").rstrip("/") or None
        self.gas_multiplier, self._transport, self._timeout = gas_multiplier, transport, timeout
        self._ids = itertools.count(1)
        self._nonces: dict[str, int] = {}
        # one send lock per event loop (asyncio locks belong to the loop they were first awaited on)
        self._locks: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Lock] = weakref.WeakKeyDictionary()

    @classmethod
    def for_token(cls, token: Token, rpc_url: str, **kw: Any) -> Chain:
        return cls(token.chain_id, rpc_url, **kw)

    def _lock(self) -> asyncio.Lock:
        loop = asyncio.get_running_loop()
        lock = self._locks.get(loop)
        if lock is None:
            lock = self._locks[loop] = asyncio.Lock()
        return lock

    async def rpc(self, method: str, params: list[Any] | None = None) -> Any:
        body = {"jsonrpc": "2.0", "id": next(self._ids), "method": method, "params": params or []}
        try:
            async with httpx.AsyncClient(transport=self._transport, timeout=self._timeout,
                                         headers={"User-Agent": USER_AGENT}) as http:
                r = await http.post(self.rpc_url, json=body)
        except httpx.HTTPError as e:
            raise ChainError(f"{method}: {type(e).__name__}: {e}") from e
        if r.status_code >= 400:
            raise ChainError(f"{method}: HTTP {r.status_code}")
        try:
            out = r.json()
        except ValueError as e:
            raise ChainError(f"{method}: invalid JSON-RPC response") from e
        err = out.get("error") if isinstance(out, dict) else None
        if err:
            raise ChainError(str(err.get("message") or err), code=err.get("code"), data=err.get("data"))
        return out.get("result") if isinstance(out, dict) else None

    # ------------------------------------------------------------ reads
    async def node_chain_id(self) -> int:
        return int(await self.rpc("eth_chainId"), 16)

    async def ensure_chain(self) -> None:
        """The node must be this chain's node: another chain's node would answer about other money."""
        got = await self.node_chain_id()
        if got != self.chain_id:
            raise ChainError(f"The node at the configured RPC URL is chain {got}, not chain {self.chain_id}")

    async def block_number(self) -> int:
        return int(await self.rpc("eth_blockNumber"), 16)

    async def latest_block(self) -> tuple[int, int]:
        """Number and timestamp of the newest block this node knows. A node that lags behind answers about an older
        chain, and behind one address there may be several nodes: what is concluded from this block is read at
        this block number, not at "latest" again."""
        out = await self.rpc("eth_getBlockByNumber", ["latest", False])
        number, stamp = (str(out.get(k) or "") for k in ("number", "timestamp")) if isinstance(out, dict) else ("", "")
        if not (number.startswith("0x") and stamp.startswith("0x")):
            raise ChainError("The node names no newest block")
        try:
            return int(number, 16), int(stamp, 16)
        except ValueError:
            raise ChainError("The node's newest block cannot be read") from None

    async def finalized_block(self) -> int:
        """The newest block the chain will not take back."""
        out = await self.rpc("eth_getBlockByNumber", ["finalized", False])
        if not isinstance(out, dict) or out.get("number") is None:
            raise ChainError("The node names no finalized block")
        return int(str(out["number"]), 16)

    async def native_balance(self, address: str) -> int:
        return int(await self.rpc("eth_getBalance", [to_checksum_address(address), "latest"]), 16)

    async def call(self, to: str, data: bytes, *, sender: str | None = None, block: str = "latest") -> bytes:
        tx: dict[str, Any] = {"to": to_checksum_address(to), "data": "0x" + data.hex()}
        if sender:
            tx["from"] = to_checksum_address(sender)
        out = await self.rpc("eth_call", [tx, block]) or "0x"
        return bytes.fromhex(str(out)[2:])

    async def erc20_balance(self, token: str, owner: str) -> int:
        out = await self.call(token, SEL_BALANCE_OF + encode(["address"], [to_checksum_address(owner)]))
        if len(out) < 32:
            raise ChainError("balanceOf: empty answer (not a token contract?)")
        return int.from_bytes(out[:32], "big")

    async def authorization_used(self, token: str, authorizer: str, nonce: str, block: str = "latest") -> bool:
        out = await self.call(token, SEL_AUTHORIZATION_STATE + encode(
            ["address", "bytes32"], [to_checksum_address(authorizer), nonce_bytes(nonce)]), block=block)
        if len(out) < 32:
            raise ChainError("authorizationState: empty answer")
        return bool(int.from_bytes(out[:32], "big"))

    async def receipt(self, tx_hash: str) -> dict[str, Any] | None:
        return await self.rpc("eth_getTransactionReceipt", [tx_hash])

    async def transaction(self, tx_hash: str) -> dict[str, Any] | None:
        return await self.rpc("eth_getTransactionByHash", [tx_hash])

    # ------------------------------------------------------------ writes
    async def simulate(self, to: str, data: bytes, *, sender: str) -> str | None:
        """eth_call exactly as it would be sent. The revert reason, or None when the call would succeed."""
        try:
            await self.call(to, data, sender=sender)
            return None
        except SendUnknown:
            raise
        except ChainError as e:
            if e.is_revert:
                return revert_reason(e)
            raise

    async def _fees(self) -> tuple[int, int]:
        try:
            tip = int(await self.rpc("eth_maxPriorityFeePerGas"), 16)
        except ChainError:
            tip = 1_000_000_000  # 1 gwei: enough for a public testnet
        block = await self.rpc("eth_getBlockByNumber", ["latest", False]) or {}
        base = int(block["baseFeePerGas"], 16) if block.get("baseFeePerGas") else int(await self.rpc("eth_gasPrice"), 16)
        return tip, 2 * base + tip

    async def send(self, to: str, data: bytes, *, gas_key: GasKey) -> str:
        """Sign an EIP-1559 transaction with ``gas_key`` and broadcast it; returns the tx hash.
        Refused by the node → ``ChainError`` (nothing sent). No answer → ``SendUnknown`` (may be in the pool)."""
        await self.ensure_chain()
        sender = to_checksum_address(gas_key.address)
        async with self._lock():
            nonce = self._nonces.get(sender.lower())
            if nonce is None:
                nonce = int(await self.rpc("eth_getTransactionCount", [sender, "pending"]), 16)
            call = {"from": sender, "to": to_checksum_address(to), "data": "0x" + data.hex()}
            gas = int(int(await self.rpc("eth_estimateGas", [call]), 16) * self.gas_multiplier) + 10_000
            tip, max_fee = await self._fees()
            have = await self.native_balance(sender)
            if have < gas * max_fee:
                raise ChainError(f"The gas account {sender} holds {have} wei but needs at least {gas * max_fee} wei "
                                 f"for this transaction on chain {self.chain_id}")
            tx = {"type": 2, "chainId": self.chain_id, "nonce": nonce, "to": to_checksum_address(to), "value": 0,
                  "data": "0x" + data.hex(), "gas": gas, "maxPriorityFeePerGas": tip, "maxFeePerGas": max_fee}
            signed = Account.sign_transaction(tx, gas_key.key())
            tx_hash = "0x" + bytes(signed.hash).hex()
            raw = "0x" + bytes(signed.raw_transaction).hex()
            del signed
            try:
                answer = await self.rpc("eth_sendRawTransaction", [raw])
            except ChainError as e:
                self._nonces.pop(sender.lower(), None)  # read the account's nonce again next time
                if e.code is None:  # transport failure: the node may have taken it
                    raise SendUnknown(f"No answer to eth_sendRawTransaction ({e})", tx_hash=tx_hash) from e
                raise
            self._nonces[sender.lower()] = nonce + 1
            return str(answer or tx_hash)

    async def relay_transfer_with_authorization(self, token: Token, authorization: dict[str, Any], signature: str, *,
                                                gas_key: GasKey) -> dict[str, Any]:
        """Broadcast a signed EIP-3009 authorization on ``token``: simulate first (a revert sends nothing), then send.
        Returns ``{"tx_hash", "sender"}``."""
        if token.chain_id != self.chain_id:
            raise ValueError(f"{token.coin} on {token.network} is not on chain {self.chain_id}")
        _domain(token)  # refuses a token without an EIP-3009 domain
        data = transfer_with_authorization_data(authorization, signature)
        await self.ensure_chain()
        reason = await self.simulate(token.contract, data, sender=gas_key.address)
        if reason is not None:
            raise ChainError(f"The token contract refuses this transfer: {reason}", code=3)
        return {"tx_hash": await self.send(token.contract, data, gas_key=gas_key), "sender": gas_key.address}

    async def wait_receipt(self, tx_hash: str, timeout: float = 90.0, poll: float = 2.0) -> bool | None:
        """True: included and succeeded · False: included and reverted · None: not seen within ``timeout``."""
        end = time.monotonic() + timeout
        while True:
            try:
                rec = await self.receipt(tx_hash)
            except ChainError:
                rec = None  # a node that does not answer now may answer later
            if rec:
                return str(rec.get("status")) in ("0x1", "1")
            if time.monotonic() >= end:
                return None
            await asyncio.sleep(poll)

    # ------------------------------------------------------------ explorer links
    def tx_url(self, tx_hash: str) -> str | None:
        return f"{self.explorer}/tx/{tx_hash}" if self.explorer and tx_hash else None

    def address_url(self, address: str) -> str | None:
        return f"{self.explorer}/address/{address}" if self.explorer and address else None


async def signature_selfcheck(chain: Chain, token: Token, *, recipient: str) -> dict[str, Any]:
    """Read-only proof that our EIP-3009 signatures pass the real token contract, without spending anything: a fresh
    wallet with no balance signs a transfer, and ``eth_call`` must get past the signature check and stop at the
    balance check; the same call with a changed value must fail the signature check."""
    key = "0x" + secrets.token_hex(32)
    payer = Account.from_key(key).address
    auth = {"from": payer, "to": recipient, "value": 10_000, "validAfter": 0, "validBefore": 2_000_000_000,
            "nonce": "0x" + secrets.token_hex(32)}
    sig = "0x" + bytes(Account.sign_message(encode_typed_data(full_message=eip3009_typed_data(token, auth)),
                                            key).signature).hex()
    genuine = await chain.simulate(token.contract, transfer_with_authorization_data(auth, sig), sender=recipient)
    tampered = await chain.simulate(token.contract, transfer_with_authorization_data({**auth, "value": 10_001}, sig),
                                    sender=recipient)
    onchain = "0x" + (await chain.call(token.contract, SEL_DOMAIN_SEPARATOR)).hex()
    ours = domain_separator(token)
    return {"payer": payer, "genuine_reason": genuine, "tampered_reason": tampered, "domain_separator": ours,
            "domain_separator_onchain": onchain, "domain_matches": onchain == ours,
            "signature_accepted": bool(genuine) and "invalid signature" not in genuine.lower()
            and "exceeds balance" in genuine.lower(),
            "tampered_rejected": bool(tampered) and "invalid signature" in tampered.lower()}
