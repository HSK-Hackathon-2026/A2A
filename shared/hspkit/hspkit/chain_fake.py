"""A chain node as far as hspkit.auto_pay asks it: for tests and for the attack demo. Nothing here is a chain."""
from __future__ import annotations

import json
from typing import Any

import httpx
from eth_abi import encode
from eth_utils import keccak

from .auto_pay import domain_separator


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
        self.transport = httpx.MockTransport(self.handle)

    def spend(self, authorizer: str, nonce: str, final: bool = True) -> None:
        """The token contract now reports that number as used. ``final=False``: in a block that is not final yet."""
        self.used.add((authorizer.lower(), nonce.lower()))
        if final:
            self.final.add((authorizer.lower(), nonce.lower()))

    def unspend(self, authorizer: str, nonce: str) -> None:
        """A reorganisation took the block back: the number is not used after all."""
        self.used.discard((authorizer.lower(), nonce.lower()))

    def handle(self, request: httpx.Request) -> httpx.Response:
        if self.down:
            raise httpx.ConnectError("node down")
        body = json.loads(request.content)
        if body["method"] == "eth_chainId":
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": body["id"], "result": hex(self.chain)})
        to = str(body["params"][0]["to"]).lower()
        data = bytes.fromhex(body["params"][0]["data"][2:])
        sel, args = data[:4], data[4:]
        revert = httpx.Response(200, json={"jsonrpc": "2.0", "id": body["id"], "error": {"code": 3, "message": "revert"}})

        def is_(sig: str) -> bool:
            return sel == keccak(text=sig)[:4]

        if self.resolver and to == self.resolver.lower():
            count, avg = self.reviews.get("0x" + args[12:32].hex(), (0, 0))
            if is_("version()"):
                return httpx.Response(200, json={"jsonrpc": "2.0", "id": body["id"],
                                                 "result": "0x" + encode(["string"], [self.resolver_version]).hex()})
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
            asked = body["params"][1] if len(body["params"]) > 1 else "latest"
            out = encode(["bool"], [("0x" + args[12:32].hex(), "0x" + args[32:64].hex())
                                    in (self.final if asked == "finalized" else self.used)])
        elif is_("balanceOf(address)"):
            out = encode(["uint256"], [self.balance])
        else:
            return revert
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": body["id"], "result": "0x" + out.hex()})
