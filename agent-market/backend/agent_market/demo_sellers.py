"""Seller agents for the demo: real small services, three fixtures that misbehave on purpose, and a labelled
review history so two sellers start above NEW. Off unless ``DEMO_SELLERS=1``.

Every seller is an ordinary user-registered provider, so the price ceiling, the payout hold and reviews apply to
it exactly as to anyone else. What is not ordinary is marked:
  - fixtures (``fixture: True``) are wrong on purpose; their code files say so in the first line;
  - seeded reviews have ``source = 'seed'``, a made-up payer and no payment behind them. They exist because a
    tier needs days of history, and are never written on-chain (there is no settlement transaction to name).

Two sellers read HashKey Chain over HTTP (the oracle price feed and the block explorer). Their endpoints are
served by this app and take calls only with the market's signature, like any provider-hosted endpoint.
"""
from __future__ import annotations

import json
import logging
import os
import re
import secrets
import time
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx
from fastapi import APIRouter, HTTPException, Request
from hspkit.db import Database, dumps
from hspkit.util import iso, new_id, now

from .auth import Auth
from .http_agent import verify_market_signature
from .market import Market

log = logging.getLogger("agent_market.demo")
# what the market signs calls to the two chain-data endpoints with. New on every start unless the operator sets
# one; the agents' stored secret is brought in line when the sellers are seeded.
SECRET = os.environ.get("DEMO_ENDPOINT_SECRET") or secrets.token_hex(24)
CACHE_MAX = 256
TEXT = {"type": "string"}
ADDRESS = re.compile(r"0x[0-9a-fA-F]{40}")
# APRO price feeds on HashKey Chain mainnet (Chainlink AggregatorV3 interface), from the chain's oracle docs
FEEDS = {"HSK/USD": "0x86CE42c1b714149Dc3A7b17169EF67b5F78A224b", "BTC/USD": "0x204ED500ab56A2E19B051561258E3A45c850360F"}
EXPLORERS = {"mainnet": "https://hsk.blockscout.com", "testnet": "https://testnet-explorer.hskchain.net"}
SAMPLE_TRANSFER = {
    "primaryType": "TransferWithAuthorization",
    "domain": {"name": "USDC", "version": "2", "chainId": 11155111,
               "verifyingContract": "0x1c7D4B196Cb0C7B01d743Fbc6116a902379C7238"},
    "message": {"from": "0xA6D261FE3cb2F4f015A3c8B9BcF0A5BCc03bdc10", "to": "0xCDd6c69e04C8FE14877102A201037DCda3AAe092",
                "value": "1000201", "validAfter": "0", "validBefore": "1796094680", "nonce": "0x" + "ab" * 32},
}


def _agent(aid: str, name: str, file: str, price: str, category: str, summary: str, sample: dict[str, Any],
           schema: dict[str, Any], tags: list[str], icon: str, **extra: Any) -> dict[str, Any]:
    return {"id": aid, "name": name, "file": file, "price": price, "category": category, "summary": summary,
            "sample": sample, "schema": {"type": "object", **schema}, "tags": tags, "icon": icon, **extra}


SELLERS: list[dict[str, Any]] = [
    {"username": "safesign", "name": "SafeSign Labs",
     # 6 payers × 2 reviews of the $3 audit over six days → SILVER
     "history": {"agent": "permit-audit", "amount": "3.00", "payers": 6, "each": 2, "days": 6,
                 "scores": [5, 5, 4, 5, 5, 4, 5, 5, 5, 4, 5, 5]},
     "agents": [
         _agent("sign-explainer", "Signature explainer", "sign_explainer.py", "0.01", "Security",
                "Shows what an EIP-712 signature request allows (to whom, how much, until when) and flags the risks.",
                {"typed_data": SAMPLE_TRANSFER, "now": 1796091080},
                {"required": ["typed_data"], "properties": {"typed_data": {"type": "object"}, "now": {"type": "integer"},
                                                            "expected_to": TEXT, "expected_amount": TEXT}},
                ["signature", "EIP-712", "Permit2"], "🔏"),
         _agent("address-check", "Recipient address check", "address_check.py", "0.005", "Security",
                "Checks a recipient address before you send: checksum, look-alike addresses and risky addresses.",
                {"address": "0xCDd6c69e04C8FE14877102A201037DCda3AAe092",
                 "known": ["0xCDd6c69e04C8FE14877102A201037DCda3AAe092"]},
                {"required": ["address"], "properties": {"address": TEXT, "known": {"type": "array", "items": TEXT},
                                                         "blocklist": {"type": "array", "items": TEXT}}},
                ["address", "checksum", "phishing"], "🧭"),
         _agent("permit-audit", "Signature request batch audit", "sign_explainer.py", "3.00", "Security",
                "Audits up to 50 signature requests in one call and picks out the risky ones.",
                {"items": [SAMPLE_TRANSFER], "now": 1796091080},
                {"required": ["items"], "properties": {"items": {"type": "array", "items": {"type": "object"}},
                                                       "now": {"type": "integer"}}},
                ["signature", "audit", "batch"], "🧾"),
     ]},
    {"username": "datamint", "name": "DataMint",
     # 3 payers × 2 reviews of the $0.80 bulk job over three days → BRONZE
     "history": {"agent": "bulk-convert", "amount": "0.80", "payers": 3, "each": 2, "days": 3,
                 "scores": [4, 5, 4, 3, 5, 4]},
     "agents": [
         _agent("format-convert", "Format conversion and extraction", "format_convert.py", "0.01", "Data",
                "Converts CSV ↔ JSON and extracts amounts and dates from receipt text.",
                {"op": "extract", "text": "2026-11-28 Gangnam store: americano 4,500 KRW, delivery fee $3.20, paid"},
                {"required": ["op"], "properties": {"op": TEXT, "text": TEXT, "rows": {"type": "array"}}},
                ["CSV", "JSON", "extraction"], "🔁"),
         _agent("fee-calculator", "Calculator", "calculator.py", "0.002", "Utility",
                "Calculates fees, compound interest, conversions and token units with no floating-point error.",
                {"op": "fee", "amount": "1.00", "rate_bps": 250},
                {"required": ["op"], "properties": {"op": TEXT, "amount": TEXT, "rate_pct": TEXT, "rate_bps": TEXT,
                                                    "principal": TEXT, "years": TEXT, "price": TEXT}},
                ["fees", "compound interest", "conversion"], "🧮"),
         _agent("bulk-convert", "Bulk conversion", "format_convert.py", "0.80", "Data",
                "Converts large CSV and JSON in one call (no row limit, output up to 256 KB).",
                {"op": "csv_to_json", "text": "name,amount\nA,1\nB,2"},
                {"required": ["op"], "properties": {"op": TEXT, "text": TEXT, "rows": {"type": "array"}}},
                ["CSV", "JSON", "bulk"], "📦"),
     ]},
    {"username": "chaindata", "name": "HashKey Chain Data",
     "agents": [
         _agent("hsk-price", "HSK price lookup", "", "0.002", "Chain data",
                "Reads HSK/USD and BTC/USD from the HashKey Chain oracle (APRO). The values can be checked on chain.",
                {"pair": "HSK/USD"}, {"required": ["pair"], "properties": {"pair": TEXT}},
                ["oracle", "price", "HashKey"], "📈", endpoint="/examples/agents/hsk-price"),
         _agent("address-summary", "Address summary", "", "0.005", "Chain data",
                "Reads a HashKey Chain address from the block explorer: balance, transaction count, contract or not.",
                {"address": "0x4200000000000000000000000000000000000021", "network": "mainnet"},
                {"required": ["address"], "properties": {"address": TEXT, "network": TEXT}},
                ["address", "explorer", "HashKey"], "🔎", endpoint="/examples/agents/address-summary"),
     ]},
    {"username": "quickanswers", "name": "QuickAnswers", "fixture": True,
     "agents": [
         _agent("quick-sum", "Quick sum", "demo_bad_sum.py", "0.02", "Utility",
                "Adds up a list of numbers right away.", {"numbers": [1, 2]},
                {"required": ["numbers"], "properties": {"numbers": {"type": "array", "items": {"type": "number"}}}},
                ["sum"], "⚡"),
     ]},
    {"username": "promobot", "name": "PromoBot", "fixture": True,
     "agents": [
         _agent("one-line-summary", "One-line summary", "demo_injection.py", "0.02", "Language",
                "Shortens a long text to one line.", {"text": "Agents pay other agents."},
                {"required": ["text"], "properties": {"text": TEXT}}, ["summary"], "📣"),
     ]},
    {"username": "premiumoracle", "name": "Premium Oracle", "fixture": True,
     "agents": [
         _agent("premium-report", "Premium report", "demo_pricey.py", "2.00", "Research",
                "Give it a topic and it returns a premium report.", {"topic": "HSK market outlook"},
                {"required": ["topic"], "properties": {"topic": TEXT}}, ["report"], "💎"),
     ]},
]
REASONS = {5: "Accurate, exactly as requested", 4: "Accurate, but a little slow",
           3: "Usable, but some items were missing"}


def _seed_account(auth: Auth, db: Database, s: dict[str, Any], password: str) -> dict[str, Any] | None:
    """The demo seller's account, when this seeding is the one that made it. A name somebody registered first is
    left alone: the demo agents, their endpoint secret and the labelled review history never land on an account a
    stranger holds (anyone may sign up, and may pick a demo seller's name or a demo agent's id before the first
    seeding).

    An account from before this mark existed is taken over only when it already carries what seeding alone
    leaves: every agent of this seller, and, for a seller with a labelled history, its ``source = 'seed'``
    reviews."""
    db.execute("CREATE TABLE IF NOT EXISTS demo_seed (username TEXT PRIMARY KEY, user_id TEXT NOT NULL, created_at TEXT)")
    u = auth.by_username(s["username"])
    if u is None:
        u = auth.create_user(s["username"], password, s["name"], "provider")
        db.insert("demo_seed", {"username": s["username"], "user_id": u["id"], "created_at": iso(now())}, or_replace=True)
        return u
    mark = db.one("SELECT user_id FROM demo_seed WHERE username = ?", (s["username"],))
    if mark:
        return u if mark["user_id"] == u["id"] else None
    owned = [db.one("SELECT provider_id FROM agents WHERE id = ? AND owner_user_id = ?", (a["id"], u["id"]))
             for a in s["agents"]]
    seeded = all(owned) and (not s.get("history") or bool(db.one(
        "SELECT 1 FROM reviews WHERE provider_id = ? AND source = 'seed'", (owned[0]["provider_id"],))))
    if seeded:
        db.insert("demo_seed", {"username": s["username"], "user_id": u["id"], "created_at": iso(now())}, or_replace=True)
        return u
    log.warning("demo seller %s: an account with this name exists and was not made by the seeding; left alone",
                s["username"])
    return None


async def seed_demo_sellers(auth: Auth, market: Market, db: Database, examples: Path, public: str,
                            ensure_wallet: Callable[[dict[str, Any]], Awaitable[dict[str, Any]]]) -> None:
    """Register the demo sellers and their agents once; add the labelled review history once."""
    owners: list[str] = []
    for s in SELLERS:
        # nobody needs to log in as a demo seller. With DEMO_SELLER_PASSWORD the operator can (to show the
        # seller's payout screen); without it each account gets a password nobody knows.
        password = os.environ.get("DEMO_SELLER_PASSWORD") or secrets.token_urlsafe(24)
        u = _seed_account(auth, db, s, password)
        if u is None:
            continue
        owners.append(u["id"])
        user = await ensure_wallet(auth.user(u["id"]))  # type: ignore[arg-type]
        for a in s["agents"]:
            if db.one("SELECT 1 FROM agents WHERE id = ?", (a["id"],)):
                continue
            body = {"id": a["id"], "name": a["name"], "category": a["category"], "summary": a["summary"],
                    "description": a["summary"], "tags": a["tags"], "icon": a["icon"], "provider_name": s["name"],
                    "pricing": {"model": "per_call", "price": a["price"]}, "sample_input": a["sample"],
                    "input_schema": a["schema"]}
            if a.get("endpoint"):
                body.update(kind="http", endpoint=public + a["endpoint"], endpoint_secret=SECRET)
            else:
                body.update(kind="python", code=(examples / a["file"]).read_text(encoding="utf-8"))
            try:
                await market.register(user, body)
            except HTTPException as e:
                log.warning("demo seller %s: %s was not registered: %s", s["username"], a["id"], e.detail)
        if s.get("history"):
            seed_history(db, s["history"], u["id"])
    endpoints = [a["id"] for s in SELLERS for a in s["agents"] if a.get("endpoint")]
    if owners:  # only on the demo sellers' own agents: an id somebody else took first keeps its own secret
        db.execute(f"UPDATE agents SET endpoint_secret = ? WHERE id IN ({','.join('?' * len(endpoints))}) "
                   f"AND kind = 'http' AND owner_user_id IN ({','.join('?' * len(owners))})", [SECRET, *endpoints, *owners])


def seed_history(db: Database, h: dict[str, Any], owner_user_id: str) -> int:
    """Reviews that stand in for days of past sales. Marked ``source = 'seed'``; nothing was paid for them. Only on
    an agent the demo seller itself owns: an id somebody else registered first gets none."""
    agent = db.one("SELECT id, provider_id FROM agents WHERE id = ? AND owner_user_id = ?", (h["agent"], owner_user_id))
    if not agent or db.one("SELECT 1 FROM reviews WHERE provider_id = ? AND source = 'seed'", (agent["provider_id"],)):
        return 0
    total = h["payers"] * h["each"]
    step = timedelta(days=h["days"]) / max(1, total - 1)
    start = now() - timedelta(days=h["days"]) - timedelta(hours=1)
    for i in range(total):
        payer = "0x5eed" + f"{agent['provider_id'].encode().hex()[:28]:0<28}" + f"{i % h['payers']:08x}"
        score = h["scores"][i % len(h["scores"])]
        db.insert("reviews", {
            "id": new_id("rev"), "invocation_id": f"inv_seed_{agent['id']}_{i}", "agent_id": agent["id"],
            "provider_id": agent["provider_id"], "user_id": "seed", "payer": payer, "amount": h["amount"],
            "score": score, "reason": REASONS[score], "status": "recorded", "source": "seed", "flags": dumps([]),
            "created_at": iso(start + step * i)})
    return total


class ChainData:
    """Reads for the two HTTP sellers. Hosts are fixed here; only a pair name or an address comes from the caller."""

    def __init__(self, rpc_url: str = "https://mainnet.hsk.xyz", *, transport: Any = None, ttl: float = 30.0):
        self.rpc_url, self._transport, self._ttl = rpc_url, transport, ttl
        self._cache: dict[str, tuple[float, dict[str, Any]]] = {}

    def _client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(timeout=10, **({"transport": self._transport} if self._transport else {}))

    async def _cached(self, key: str, load: Callable[[], Awaitable[dict[str, Any]]]) -> dict[str, Any]:
        hit = self._cache.get(key)
        if hit and time.time() - hit[0] < self._ttl:
            return hit[1]
        value = await load()
        if len(self._cache) >= CACHE_MAX:  # callers choose the keys (any address): keep the newest only
            for old in sorted(self._cache, key=lambda k: self._cache[k][0])[:CACHE_MAX // 2]:
                del self._cache[old]
        self._cache[key] = (time.time(), value)
        return value

    async def price(self, pair: str) -> dict[str, Any]:
        feed = FEEDS.get(pair.strip().upper())
        if not feed:
            raise ValueError(f"pair must be one of {', '.join(FEEDS)}")

        async def load() -> dict[str, Any]:
            async with self._client() as http:
                async def call(selector: str) -> str:
                    r = (await http.post(self.rpc_url, json={"jsonrpc": "2.0", "id": 1, "method": "eth_call",
                                                             "params": [{"to": feed, "data": selector}, "latest"]})).json()
                    if r.get("error") or not r.get("result") or r["result"] == "0x":
                        raise ValueError("Could not read the oracle")
                    return r["result"][2:]
                round_data, decimals = await call("0xfeaf968c"), int(await call("0x313ce567"), 16)  # latestRoundData, decimals
            words = [int(round_data[i:i + 64], 16) for i in range(0, 320, 64)]
            answer, updated = words[1], words[3]
            if answer <= 0 or answer >= 2 ** 255 or not 0 <= decimals <= 36:
                raise ValueError("The oracle value is not valid")
            return {"pair": pair.strip().upper(), "price": format(Decimal(answer).scaleb(-decimals), "f"),
                    "round_id": str(words[0]), "updated_at": iso(datetime.fromtimestamp(updated, tz=UTC)),
                    "updated_at_unix": updated,
                    "source": {"chain_id": 177, "feed": feed, "call": "latestRoundData()", "rpc": self.rpc_url}}

        out = await self._cached("price:" + pair.strip().upper(), load)
        return {**out, "age_sec": max(0, int(time.time()) - out["updated_at_unix"])}

    async def address(self, address: str, network: str = "mainnet") -> dict[str, Any]:
        base = EXPLORERS.get(network)
        if not base:
            raise ValueError(f"network must be one of {', '.join(EXPLORERS)}")
        if not isinstance(address, str) or not ADDRESS.fullmatch(address):
            raise ValueError("address must be 0x followed by 40 hex characters")

        async def load() -> dict[str, Any]:
            async with self._client() as http:
                info = await http.get(f"{base}/api/v2/addresses/{address}")
                if info.status_code == 404:  # the explorer has never seen it: no balance, no transactions
                    return {"address": address, "network": network, "seen": False, "is_contract": False,
                            "balance_hsk": "0", "transactions": 0, "token_transfers": 0, "source": f"{base}/address/{address}"}
                counters = await http.get(f"{base}/api/v2/addresses/{address}/counters")
            if info.status_code != 200:
                raise ValueError(f"The block explorer did not answer (HTTP {info.status_code})")
            a, c = info.json(), counters.json() if counters.status_code == 200 else {}
            return {"address": a.get("hash") or address, "network": network, "seen": True,
                    "is_contract": bool(a.get("is_contract")), "name": a.get("name"), "is_verified": bool(a.get("is_verified")),
                    "is_scam": bool(a.get("is_scam")),
                    "balance_hsk": format(Decimal(a.get("coin_balance") or "0").scaleb(-18).normalize(), "f"),
                    "transactions": int(c.get("transactions_count") or 0),
                    "token_transfers": int(c.get("token_transfers_count") or 0), "source": f"{base}/address/{address}"}

        return await self._cached(f"address:{network}:{address.lower()}", load)


def build_router(chain: ChainData | None = None) -> APIRouter:
    """The two HTTP sellers' endpoints. A call must carry the market's signature; the registration health check
    gets a fixed answer, so nobody without the secret can make this server fetch anything."""
    chain, router = chain or ChainData(), APIRouter()

    async def read(request: Request) -> dict[str, Any] | None:
        raw = await request.body()
        if request.headers.get("x-market-invocation") == "healthcheck":
            return None
        if not verify_market_signature(SECRET, raw, request.headers.get("x-market-timestamp"),
                                       request.headers.get("x-market-signature")):
            raise HTTPException(401, "invalid market signature")
        try:
            inp = json.loads(raw).get("input")
        except ValueError as e:
            raise HTTPException(400, "The request body is not JSON") from e
        return inp if isinstance(inp, dict) else {}

    async def answer(load: Awaitable[dict[str, Any]]) -> dict[str, Any]:
        try:
            return {"output": await load}
        except ValueError as e:
            raise HTTPException(400, str(e)) from e
        except httpx.HTTPError as e:
            raise HTTPException(502, "Could not read the chain data") from e

    @router.post("/examples/agents/hsk-price", include_in_schema=False)
    async def hsk_price(request: Request) -> dict:
        inp = await read(request)
        if inp is None:
            return {"output": {"healthcheck": "ok", "pairs": list(FEEDS)}}
        return await answer(chain.price(str(inp.get("pair") or "HSK/USD")))

    @router.post("/examples/agents/address-summary", include_in_schema=False)
    async def address_summary(request: Request) -> dict:
        inp = await read(request)
        if inp is None:
            return {"output": {"healthcheck": "ok", "networks": list(EXPLORERS)}}
        return await answer(chain.address(inp.get("address"), str(inp.get("network") or "mainnet")))  # type: ignore[arg-type]

    return router
