"""Test helpers: an in-memory HashKey Chain and a recording egress proxy.

FakeHskChain serves JSON-RPC through httpx.MockTransport for on-chain mode tests:
``create_app(..., chain_mode="hashkey-testnet", rpc_transport=httpx.MockTransport(FakeHskChain().handle))``.
It checks the gateway's calldata independently: it decodes the signed raw transaction and the
transferWithAuthorization arguments. It then verifies the EIP-712 signature against its own copy of the USDC domain,
as FiatToken does. Blocks advance on every eth_blockNumber call. safe = head-3, finalized = head-6.

RecordingProxy stands in for the fixed-IP egress proxy of the live bridge (HSP_PROXY_URL).
"""
from __future__ import annotations

import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import urlsplit

import httpx
from eth_abi import decode, encode
from eth_account import Account
from eth_account.messages import encode_typed_data
from eth_account.typed_transactions import TypedTransaction
from eth_utils import keccak, to_checksum_address
from hexbytes import HexBytes
from hspkit.networks import find_token

USDC = find_token("hashkey-testnet", "USDC")
USDT = find_token("hashkey-testnet", "USDT")
assert USDC and USDT


def _sel(sig: str) -> bytes:
    return keccak(text=sig)[:4]


TWA = _sel("transferWithAuthorization(address,address,uint256,uint256,uint256,bytes32,uint8,bytes32,bytes32)")
TRANSFER = _sel("transfer(address,uint256)")
BALANCE_OF = _sel("balanceOf(address)")
AUTH_STATE = _sel("authorizationState(address,bytes32)")
GAS_USED = 60_000
BASE_FEE = 10**9


class Revert(Exception):
    pass


class RpcFail(Exception):
    def __init__(self, code: int, message: str):
        super().__init__(message)
        self.code = code


def _usdc_signer(auth: dict[str, Any], v: int, r: bytes, s: bytes) -> str:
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
        "domain": {"name": "USD Coin", "version": "2", "chainId": 133,
                   "verifyingContract": to_checksum_address(USDC.contract)},
        "message": auth,
    }
    return Account.recover_message(encode_typed_data(full_message=td), signature=r + s + bytes([v]))


class FakeHskChain:
    def __init__(self) -> None:
        self.lock = threading.RLock()
        self.block = 1_000
        self.native: dict[str, int] = {}
        self.tokens: dict[str, dict[str, int]] = {USDC.contract.lower(): {}, USDT.contract.lower(): {}}
        self.used: set[tuple[str, str]] = set()
        self.nonces: dict[str, int] = {}
        self.mempool: list[str] = []
        self.txs: dict[str, dict[str, Any]] = {}
        self.receipts: dict[str, dict[str, Any]] = {}
        self.sent: list[dict[str, Any]] = []  # every accepted transaction, decoded
        self.revert_next_at_execution = False
        self.methods: list[str] = []

    # ------------------------------------------------------------ setup / inspection
    def fund_native(self, address: str, wei: int) -> None:
        with self.lock:
            a = address.lower()
            self.native[a] = self.native.get(a, 0) + wei

    def mint(self, token: Any, address: str, units: int) -> None:
        with self.lock:
            bal = self.tokens[token.contract.lower()]
            bal[address.lower()] = bal.get(address.lower(), 0) + units

    def balance(self, token: Any, address: str) -> int:
        with self.lock:
            return self.tokens[token.contract.lower()].get(address.lower(), 0)

    # ------------------------------------------------------------ JSON-RPC
    def handle(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        rid, method, params = body.get("id"), body["method"], body.get("params") or []
        handler = getattr(self, "rpc_" + method, None)
        if handler is None:
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": rid,
                                             "error": {"code": -32601, "message": f"method {method} not found"}})
        with self.lock:
            self.methods.append(method)
            try:
                result = handler(*params)
            except Revert as e:
                data = "0x" + (bytes.fromhex("08c379a0") + encode(["string"], [str(e)])).hex()
                return httpx.Response(200, json={"jsonrpc": "2.0", "id": rid, "error": {
                    "code": 3, "message": f"execution reverted: {e}", "data": data}})
            except RpcFail as e:
                return httpx.Response(200, json={"jsonrpc": "2.0", "id": rid,
                                                 "error": {"code": e.code, "message": str(e)}})
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": rid, "result": result})

    def rpc_eth_chainId(self) -> str:
        return hex(133)

    def rpc_eth_blockNumber(self) -> str:
        self.mine()
        return hex(self.block)

    def rpc_eth_getBlockByNumber(self, tag: str, _full: bool = False) -> dict[str, Any]:
        n = {"latest": self.block, "pending": self.block, "safe": self.block - 3, "finalized": self.block - 6}.get(tag)
        n = int(tag, 16) if n is None else n
        return {"number": hex(n), "hash": "0x" + keccak(text=f"block{n}").hex(), "baseFeePerGas": hex(BASE_FEE)}

    def rpc_eth_getBalance(self, address: str, _tag: str = "latest") -> str:
        return hex(self.native.get(address.lower(), 0))

    def rpc_eth_maxPriorityFeePerGas(self) -> str:
        return hex(1_000_000)

    def rpc_eth_gasPrice(self) -> str:
        return hex(BASE_FEE)

    def rpc_eth_getTransactionCount(self, address: str, _tag: str = "pending") -> str:
        return hex(self.nonces.get(address.lower(), 0))

    def rpc_eth_call(self, tx: dict[str, Any], _tag: str = "latest") -> str:
        out = self._execute(tx.get("from"), tx["to"], bytes.fromhex(tx["data"][2:]), dry_run=True)
        return "0x" + out.hex()

    def rpc_eth_estimateGas(self, tx: dict[str, Any]) -> str:
        self._execute(tx.get("from"), tx["to"], bytes.fromhex(tx["data"][2:]), dry_run=True)
        return hex(GAS_USED)

    def rpc_eth_sendRawTransaction(self, raw_hex: str) -> str:
        raw = HexBytes(raw_hex)
        tx = TypedTransaction.from_bytes(raw).as_dict()
        sender = Account.recover_transaction(raw).lower()
        if tx["chainId"] != 133:
            raise RpcFail(-32000, "invalid chain id")
        if tx["nonce"] != self.nonces.get(sender, 0):
            raise RpcFail(-32000, f"nonce too low: next nonce {self.nonces.get(sender, 0)}, tx nonce {tx['nonce']}")
        cost = tx["gas"] * tx["maxFeePerGas"]
        if self.native.get(sender, 0) < cost:
            raise RpcFail(-32000, "insufficient funds for gas * price + value")
        self.nonces[sender] = tx["nonce"] + 1
        self.native[sender] -= GAS_USED * BASE_FEE
        h = "0x" + keccak(bytes(raw)).hex()
        to = "0x" + bytes(tx["to"]).hex() if isinstance(tx["to"], (bytes, bytearray)) else "0x" + str(tx["to"]).removeprefix("0x")
        data = bytes(tx["data"]) if isinstance(tx["data"], (bytes, bytearray)) else bytes.fromhex(str(tx["data"]).removeprefix("0x"))
        rec = {"hash": h, "from": sender, "to": to.lower(), "data": data, "nonce": tx["nonce"], "gas": tx["gas"],
               "maxFeePerGas": tx["maxFeePerGas"], "type": tx.get("type")}
        self.txs[h] = rec
        self.sent.append(rec)
        self.mempool.append(h)
        return h

    def rpc_eth_getTransactionReceipt(self, h: str) -> dict[str, Any] | None:
        return self.receipts.get(h)

    def rpc_eth_getTransactionByHash(self, h: str) -> dict[str, Any] | None:
        t = self.txs.get(h)
        return {"hash": h, "from": t["from"], "to": t["to"], "nonce": hex(t["nonce"])} if t else None

    # ------------------------------------------------------------ execution
    def mine(self) -> None:
        self.block += 1
        for h in self.mempool:
            t = self.txs[h]
            ok = True
            if self.revert_next_at_execution:
                self.revert_next_at_execution, ok = False, False
            else:
                try:
                    self._execute(t["from"], t["to"], t["data"], dry_run=False)
                except Revert:
                    ok = False
            self.receipts[h] = {"transactionHash": h, "blockNumber": hex(self.block), "status": "0x1" if ok else "0x0",
                                "blockHash": "0x" + keccak(text=f"block{self.block}").hex(), "gasUsed": hex(GAS_USED)}
        self.mempool = []

    def _execute(self, sender: str | None, to: str, data: bytes, *, dry_run: bool) -> bytes:
        token = to.lower()
        if token not in self.tokens:
            raise Revert("call to non-contract")
        bal = self.tokens[token]
        sel, args = data[:4], data[4:]
        if sel == BALANCE_OF:
            (owner,) = decode(["address"], args)
            return encode(["uint256"], [bal.get(owner.lower(), 0)])
        if sel == AUTH_STATE and token == USDC.contract.lower():
            owner, nonce = decode(["address", "bytes32"], args)
            return encode(["bool"], [(owner.lower(), bytes(nonce).hex()) in self.used])
        if sel == TRANSFER:
            dest, value = decode(["address", "uint256"], args)
            self._move(bal, (sender or "").lower(), dest.lower(), int(value), dry_run)
            return encode(["bool"], [True])
        if sel == TWA and token == USDC.contract.lower():
            frm, dest, value, after, before, nonce, v, r, s = decode(
                ["address", "address", "uint256", "uint256", "uint256", "bytes32", "uint8", "bytes32", "bytes32"], args)
            t = int(time.time())
            if not t > after:
                raise Revert("FiatTokenV2: authorization is not yet valid")
            if not t < before:
                raise Revert("FiatTokenV2: authorization is expired")
            key = (frm.lower(), bytes(nonce).hex())
            if key in self.used:
                raise Revert("FiatTokenV2: authorization is used or canceled")
            auth = {"from": to_checksum_address(frm), "to": to_checksum_address(dest), "value": int(value),
                    "validAfter": int(after), "validBefore": int(before), "nonce": bytes(nonce)}
            if _usdc_signer(auth, int(v), bytes(r), bytes(s)).lower() != frm.lower():
                raise Revert("FiatTokenV2: invalid signature")
            self._move(bal, frm.lower(), dest.lower(), int(value), dry_run)
            if not dry_run:
                self.used.add(key)
            return b""
        raise Revert("unsupported call")

    @staticmethod
    def _move(bal: dict[str, int], frm: str, to: str, value: int, dry_run: bool) -> None:
        if bal.get(frm, 0) < value:
            raise Revert("ERC20: transfer amount exceeds balance")
        if not dry_run:
            bal[frm] -= value
            bal[to] = bal.get(to, 0) + value


class RecordingProxy:
    """Minimal forward HTTP proxy: records each request (method, absolute URL, headers, body) and relays it.

    It plays the fixed-IP egress proxy in tests (``upstream_proxy=proxy.url``). Plain http:// targets only: httpx sends
    those in absolute form, so no CONNECT tunnel is needed.
    """

    def __init__(self) -> None:
        self.requests: list[dict[str, Any]] = []
        recorder = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def relay(self) -> None:
                n = int(self.headers.get("content-length") or 0)
                body = self.rfile.read(n) if n else b""
                recorder.requests.append({"method": self.command, "url": self.path, "body": body,
                                          "headers": {k.lower(): v for k, v in self.headers.items()}})
                headers = {k: v for k, v in self.headers.items()
                           if k.lower() not in ("host", "content-length", "connection", "proxy-connection", "keep-alive")}
                try:
                    r = httpx.request(self.command, self.path, headers=headers, content=body or None, timeout=30,
                                      trust_env=False)
                    status, content = r.status_code, r.content
                    ctype = r.headers.get("content-type", "application/octet-stream")
                except httpx.HTTPError as e:
                    status, content, ctype = 502, str(e).encode(), "text/plain"
                self.send_response(status)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(content)))
                self.end_headers()
                self.wfile.write(content)

            do_GET = do_POST = do_PUT = do_PATCH = do_DELETE = relay

            def log_message(self, *_: Any) -> None:
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"

    def start(self) -> RecordingProxy:
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        return self

    def stop(self) -> None:
        self.server.shutdown()
        self.server.server_close()

    def seen(self, path_prefix: str) -> list[dict[str, Any]]:
        return [r for r in self.requests if urlsplit(r["url"]).path.startswith(path_prefix)]
