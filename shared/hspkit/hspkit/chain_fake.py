"""A chain node as far as hspkit asks it: for tests and for the attack demo. Nothing here is a chain.

Reads (``hspkit.auto_pay.ChainView``): the token's DOMAIN_SEPARATOR, isBlacklisted, authorizationState, balanceOf, and
a review contract's version / reviewCount / averageTimes100.

Sends (``hspkit.chain.Chain``): signed EIP-1559 transactions carrying ``transferWithAuthorization`` or an ERC-20
``transfer`` on the token. The node checks what a real one and the USDC contract would: chain id, account nonce, gas
money, and the EIP-3009 signature against the token's own domain (FiatToken style). Knobs make a send revert, lose
its answer, be refused, or stay pending.
"""
from __future__ import annotations

import json
import time
from typing import Any

import httpx
from eth_abi import decode, encode
from eth_account import Account
from eth_account.messages import encode_typed_data
from eth_account.typed_transactions import TypedTransaction
from eth_utils import keccak, to_checksum_address
from hexbytes import HexBytes

from .auto_pay import domain_separator
from .chain import TOPIC_TRANSFER

GAS_USED = 60_000
BASE_FEE = 10**9
_TWA_TYPES = ["address", "address", "uint256", "uint256", "uint256", "bytes32", "uint8", "bytes32", "bytes32"]


def _sel(sig: str) -> bytes:
    return keccak(text=sig)[:4]


TWA = _sel("transferWithAuthorization(address,address,uint256,uint256,uint256,bytes32,uint8,bytes32,bytes32)")
TRANSFER = _sel("transfer(address,uint256)")


class Revert(Exception):
    pass


class FakeChainNode:
    def __init__(self, domain: dict[str, Any], balance: int = 40_000_000):
        self.chain, self.domain, self.balance = int(domain["chainId"]), dict(domain), balance
        self.frozen: set[str] = set()   # lower-case addresses the token's issuer has frozen
        self.used: set[tuple[str, str]] = set()   # (authorizer, nonce) pairs already spent, as the newest block shows
        self.final: set[tuple[str, str]] = set()  # …and those of them the chain will not take back
        self.token = str(domain["verifyingContract"]).lower()
        self.resolver = ""              # the review contract, when one is played
        self.resolver_version = "2.0.0"  # what that contract answers to version()
        self.reviews: dict[str, tuple[int, int]] = {}   # seller → (count, average × 100)
        self.down = False
        # token balances per address; an address not listed holds ``balance`` (the knob the read-only tests use)
        self.balances: dict[str, int] = {}
        self.native: dict[str, int] = {}   # gas money in wei; an address not listed holds ``native_default``
        self.native_default = 10**18
        self.nonces: dict[str, int] = {}
        self.block = 1_000
        self.final_lag = 0          # how many blocks the newest finalized block is behind the newest one
        self.behind_sec = 0         # how far this node's newest block is behind the clock (a node that lags)
        self.txs: dict[str, dict[str, Any]] = {}
        self.receipts: dict[str, dict[str, Any]] = {}
        self.pool: list[str] = []          # accepted, not yet in a block (``pending`` keeps them here)
        self.sent: list[dict[str, Any]] = []   # every accepted transaction, decoded
        self.methods: list[str] = []
        # knobs for sends
        self.pending = False        # True: accepted transactions wait in the pool until mine() is called
        self.revert_next = False    # the next accepted transaction is included with status 0
        self.refuse_next: str | None = None   # the next eth_sendRawTransaction answers with this error message
        self.drop_next = False      # the next eth_sendRawTransaction is lost on the way (never accepted, no answer)
        self.lose_reply_next = False  # the next one is accepted and mined, but its answer is lost
        self.finalize_on_mine = True  # authorizations spent by a mined transfer count as final at once
        self.transport = httpx.MockTransport(self.handle)

    # ------------------------------------------------------------ setup / inspection
    def spend(self, authorizer: str, nonce: str, final: bool = True) -> None:
        """The token contract now reports that number as used. ``final=False``: in a block that is not final yet."""
        self.used.add((authorizer.lower(), nonce.lower()))
        if final:
            self.final.add((authorizer.lower(), nonce.lower()))

    def unspend(self, authorizer: str, nonce: str) -> None:
        """A reorganisation took the block back: the number is not used after all."""
        self.used.discard((authorizer.lower(), nonce.lower()))

    def token_balance(self, address: str) -> int:
        return self.balances.get(address.lower(), self.balance)

    def set_balance(self, address: str, units: int) -> None:
        self.balances[address.lower()] = units

    def record_transfer(self, tx_hash: str, sender: str, recipient: str, units: int, *, ok: bool = True) -> None:
        """A transaction somebody else sent (HSP's settlement of a payment) as the node shows it afterwards: its
        receipt with the token's Transfer log."""
        topics = [TOPIC_TRANSFER, *("0x" + "0" * 24 + a.lower()[2:] for a in (sender, recipient))]
        log = {"address": self.token, "topics": topics, "data": hex(units)}
        self.block += 1
        self.receipts[tx_hash] = {"transactionHash": tx_hash, "blockNumber": hex(self.block),
                                  "status": "0x1" if ok else "0x0", "gasUsed": hex(GAS_USED), "from": sender.lower(),
                                  "to": self.token, "logs": [log] if ok else []}

    def mine(self) -> None:
        """Put every pooled transaction into a new block."""
        self.block += 1
        for h in self.pool:
            t = self.txs[h]
            ok = True
            if self.revert_next:
                self.revert_next, ok = False, False
            else:
                try:
                    self._execute(t["from"], t["to"], t["data"], dry_run=False)
                except Revert:
                    ok = False
            self.receipts[h] = {"transactionHash": h, "blockNumber": hex(self.block), "status": "0x1" if ok else "0x0",
                                "gasUsed": hex(GAS_USED), "from": t["from"], "to": t["to"]}
        self.pool = []

    # ------------------------------------------------------------ JSON-RPC
    def _ok(self, rid: Any, result: Any) -> httpx.Response:
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": rid, "result": result})

    def _err(self, rid: Any, code: int, message: str, data: str | None = None) -> httpx.Response:
        err: dict[str, Any] = {"code": code, "message": message}
        if data is not None:
            err["data"] = data
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": rid, "error": err})

    def handle(self, request: httpx.Request) -> httpx.Response:
        if self.down:
            raise httpx.ConnectError("node down", request=request)
        body = json.loads(request.content)
        rid, method, params = body.get("id"), body["method"], body.get("params") or []
        self.methods.append(method)
        if method == "eth_chainId":
            return self._ok(rid, hex(self.chain))
        if method == "eth_call":
            return self._eth_call(rid, params)
        if method == "eth_blockNumber":
            return self._ok(rid, hex(self.block))
        if method == "eth_getBlockByNumber":
            lag = self.final_lag if params and params[0] == "finalized" else 0
            return self._ok(rid, {"number": hex(self.block - lag), "baseFeePerGas": hex(BASE_FEE),
                                  "timestamp": hex(int(time.time()) - self.behind_sec)})
        if method == "eth_gasPrice":
            return self._ok(rid, hex(BASE_FEE))
        if method == "eth_maxPriorityFeePerGas":
            return self._ok(rid, hex(1_000_000))
        if method == "eth_getBalance":
            return self._ok(rid, hex(self.native.get(str(params[0]).lower(), self.native_default)))
        if method == "eth_getTransactionCount":
            return self._ok(rid, hex(self.nonces.get(str(params[0]).lower(), 0)))
        if method == "eth_estimateGas":
            tx = params[0]
            try:
                self._execute(str(tx.get("from") or "").lower(), str(tx["to"]).lower(),
                              bytes.fromhex(str(tx["data"])[2:]), dry_run=True)
            except Revert as e:
                return self._revert(rid, e)
            return self._ok(rid, hex(GAS_USED))
        if method == "eth_sendRawTransaction":
            return self._send(request, rid, str(params[0]))
        if method == "eth_getTransactionReceipt":
            return self._ok(rid, self.receipts.get(str(params[0])))
        if method == "eth_getTransactionByHash":
            t = self.txs.get(str(params[0]))
            return self._ok(rid, {"hash": t["hash"], "from": t["from"], "to": t["to"], "nonce": hex(t["nonce"])}
                            if t else None)
        return self._err(rid, -32601, f"method {method} not found")

    def _revert(self, rid: Any, e: Revert) -> httpx.Response:
        data = "0x" + (bytes.fromhex("08c379a0") + encode(["string"], [str(e)])).hex()
        return self._err(rid, 3, f"execution reverted: {e}", data)

    def _eth_call(self, rid: Any, params: list[Any]) -> httpx.Response:
        to = str(params[0]["to"]).lower()
        data = bytes.fromhex(params[0]["data"][2:])
        sel, args = data[:4], data[4:]
        revert = self._err(rid, 3, "revert")

        def is_(sig: str) -> bool:
            return sel == keccak(text=sig)[:4]

        if self.resolver and to == self.resolver.lower():
            count, avg = self.reviews.get("0x" + args[12:32].hex(), (0, 0))
            if is_("version()"):
                return self._ok(rid, "0x" + encode(["string"], [self.resolver_version]).hex())
            if not (is_("reviewCount(address)") or is_("averageTimes100(address)")):
                return revert
            out = encode(["uint256"], [count if is_("reviewCount(address)") else avg])
        elif to != self.token:  # a question put to some other contract is not answered by the token
            return revert
        elif is_("DOMAIN_SEPARATOR()"):
            out = bytes.fromhex((domain_separator(self.domain) or "0x" + "00" * 32)[2:])
        elif is_("isBlacklisted(address)"):
            out = encode(["bool"], ["0x" + args[12:32].hex() in self.frozen])
        elif is_("authorizationState(address,bytes32)"):
            asked = params[1] if len(params) > 1 else "latest"
            out = encode(["bool"], [("0x" + args[12:32].hex(), "0x" + args[32:64].hex())
                                    in (self.final if asked == "finalized" else self.used)])
        elif is_("balanceOf(address)"):
            out = encode(["uint256"], [self.token_balance("0x" + args[12:32].hex())])
        elif sel in (TWA, TRANSFER):  # a simulation of a send
            try:
                out = self._execute(str(params[0].get("from") or "").lower(), to, data, dry_run=True)
            except Revert as e:
                return self._revert(rid, e)
        else:
            return revert
        return self._ok(rid, "0x" + out.hex())

    def _send(self, request: httpx.Request, rid: Any, raw_hex: str) -> httpx.Response:
        if self.drop_next:
            self.drop_next = False
            raise httpx.ReadTimeout("no reply", request=request)
        if self.refuse_next:
            msg, self.refuse_next = self.refuse_next, None
            return self._err(rid, -32000, msg)
        raw = HexBytes(raw_hex)
        tx = TypedTransaction.from_bytes(raw).as_dict()
        sender = Account.recover_transaction(raw).lower()
        if tx["chainId"] != self.chain:
            return self._err(rid, -32000, "invalid chain id")
        if tx["nonce"] != self.nonces.get(sender, 0):
            return self._err(rid, -32000, f"nonce too low: next nonce {self.nonces.get(sender, 0)}, tx nonce {tx['nonce']}")
        if self.native.get(sender, self.native_default) < tx["gas"] * tx["maxFeePerGas"]:
            return self._err(rid, -32000, "insufficient funds for gas * price + value")
        self.nonces[sender] = tx["nonce"] + 1
        self.native[sender] = self.native.get(sender, self.native_default) - GAS_USED * BASE_FEE
        h = "0x" + keccak(bytes(raw)).hex()
        to = tx["to"]
        to = ("0x" + bytes(to).hex()) if isinstance(to, (bytes, bytearray)) else "0x" + str(to).removeprefix("0x")
        data = tx["data"]
        data = bytes(data) if isinstance(data, (bytes, bytearray)) else bytes.fromhex(str(data).removeprefix("0x"))
        rec = {"hash": h, "from": sender, "to": to.lower(), "data": data, "nonce": tx["nonce"], "gas": tx["gas"]}
        self.txs[h] = rec
        self.sent.append(rec)
        self.pool.append(h)
        if not self.pending:
            self.mine()
        if self.lose_reply_next:
            self.lose_reply_next = False
            raise httpx.ReadTimeout("no reply", request=request)
        return self._ok(rid, h)

    # ------------------------------------------------------------ execution (the token contract)
    def _signer(self, auth: dict[str, Any], v: int, r: bytes, s: bytes) -> str:
        td = {
            "types": {
                "EIP712Domain": [{"name": "name", "type": "string"}, {"name": "version", "type": "string"},
                                 {"name": "chainId", "type": "uint256"}, {"name": "verifyingContract", "type": "address"}],
                "TransferWithAuthorization": [
                    {"name": "from", "type": "address"}, {"name": "to", "type": "address"},
                    {"name": "value", "type": "uint256"}, {"name": "validAfter", "type": "uint256"},
                    {"name": "validBefore", "type": "uint256"}, {"name": "nonce", "type": "bytes32"}],
            },
            "primaryType": "TransferWithAuthorization",
            "domain": {"name": self.domain["name"], "version": self.domain["version"], "chainId": self.chain,
                       "verifyingContract": to_checksum_address(self.token)},
            "message": auth,
        }
        return Account.recover_message(encode_typed_data(full_message=td), signature=r + s + bytes([v]))

    def _execute(self, sender: str, to: str, data: bytes, *, dry_run: bool) -> bytes:
        if to != self.token:
            raise Revert("call to non-contract")
        sel, args = data[:4], data[4:]
        if sel == TRANSFER:
            dest, value = decode(["address", "uint256"], args)
            self._move(sender, dest.lower(), int(value), dry_run)
            return encode(["bool"], [True])
        if sel == TWA:
            frm, dest, value, after, before, nonce, v, r, s = decode(_TWA_TYPES, args)
            t = int(time.time())
            if not t > after:
                raise Revert("FiatTokenV2: authorization is not yet valid")
            if not t < before:
                raise Revert("FiatTokenV2: authorization is expired")
            key = (frm.lower(), "0x" + bytes(nonce).hex())
            if key in self.used:
                raise Revert("FiatTokenV2: authorization is used or canceled")
            if frm.lower() in self.frozen or dest.lower() in self.frozen:
                raise Revert("Blacklistable: account is blacklisted")
            auth = {"from": to_checksum_address(frm), "to": to_checksum_address(dest), "value": int(value),
                    "validAfter": int(after), "validBefore": int(before), "nonce": bytes(nonce)}
            if self._signer(auth, int(v), bytes(r), bytes(s)).lower() != frm.lower():
                raise Revert("FiatTokenV2: invalid signature")
            self._move(frm.lower(), dest.lower(), int(value), dry_run)
            if not dry_run:
                self.spend(key[0], key[1], final=self.finalize_on_mine)
            return b""
        raise Revert("unsupported call")

    def _move(self, frm: str, to: str, value: int, dry_run: bool) -> None:
        if self.token_balance(frm) < value:
            raise Revert("ERC20: transfer amount exceeds balance")
        if not dry_run:
            self.balances[frm] = self.token_balance(frm) - value
            self.balances[to] = self.token_balance(to) + value
