"""AgentPort + Delego HTTP API — two services on one origin.

AgentPort (``/``): the gateway to the agent economy — agent market, registration, A2A · MCP · OpenAI-compatible
bindings, the MandatePay standard, provider settlement and per-account wallets.
Delego (``/delego``): the user's AI agent — it delegates to AgentPort agents over A2A, pays within the spend policy of
its built-in guard, and is itself reachable over A2A (``/a2a/delego``).
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import shlex
import sys
from contextlib import asynccontextmanager
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx
from fastapi import Depends, FastAPI, HTTPException, Request, Response
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse
from hspkit.attestation import REVIEW_NETWORKS
from hspkit.attester import ReviewAttester
from hspkit.canonical import fmt_amount, to_decimal
from hspkit.db import Database
from hspkit.guard_client import GuardError
from hspkit.hsp_mcp import HspMcpClient
from hspkit.llm import LlmClient
from hspkit.networks import find_token
from hspkit.runtime import HspRuntime, MerchantSpec
from hspkit.util import env_int, iso_now
from hspkit.web import mount_spa
from pydantic import BaseModel, StrictInt

from .a2a_agentport import AgentPortA2A
from .agent import UserAgent
from .agents import PROVIDERS
from .auth import CSRF_COOKIE, SESSION_COOKIE, SESSION_DAYS, TOKEN_TTL_DAYS, Auth
from .calls import CallJobs
from .chat import ChatService
from .delego import DelegoService
from .demo_sellers import ChainData, seed_demo_sellers
from .demo_sellers import build_router as build_demo_router
from .guard import RULES, EmbeddedGuard
from .guard_routes import build_router as build_guard_router
from .http_agent import verify_market_signature
from .market import LEGACY_MERCHANT_NAMES, MERCHANT_KEY, MERCHANT_NAME, MERCHANT_PREFIX, Market
from .mcp_bridge import MarketBackend
from .mcp_rail import McpRail
from .mcp_server import build_server, sync_skills
from .migrate_en import migrate_guard, migrate_market
from .openai_api import build_router as build_openai_router
from .reputation_service import Reputation
from .sandbox_runner import PYTHON_TEMPLATE, check_code, run_python_agent
from .store import SCHEMA

log = logging.getLogger("agent_market")
ROOT = Path(__file__).resolve().parents[2]
EXAMPLES = ROOT / "examples" / "agents"
SPEC_PATH = ROOT.parent / "docs" / "standards" / "MandatePay-v0.1.md"
EXAMPLE_HTTP_SECRET = "demo-endpoint-secret"

USER_POLICY = {"max_per_tx_usd": "1.00", "daily_limit_usd": "10.00", "require_approval_over_usd": "0.08",
               "allowed_merchants": [MERCHANT_NAME], "max_cart_ttl_sec": 3600, "velocity_max_tx": 20}


class SignupIn(BaseModel):
    username: str
    password: str
    display_name: str | None = None


class LoginIn(BaseModel):
    username: str
    password: str


class InvokeIn(BaseModel):
    input: dict[str, Any] = {}
    consumer: str | None = None
    client: str | None = None


class QuoteIn(BaseModel):
    input: dict[str, Any] = {}


class CallIn(BaseModel):
    agent_id: str
    input: dict[str, Any] = {}
    max_price_usd: str | None = None
    scope_id: str | None = None
    client: str = "web"
    wait: bool = False


class AgentIn(BaseModel):
    kind: str
    name: str
    id: str | None = None
    summary: str | None = None
    description: str | None = None
    category: str | None = None
    tags: list[str] = []
    icon: str | None = None
    pricing: dict[str, Any]
    input_schema: dict[str, Any] | None = None
    sample_input: dict[str, Any] = {}
    code: str | None = None
    endpoint: str | None = None
    endpoint_secret: str | None = None
    provider_name: str | None = None
    payout_address: str | None = None


class CodeTestIn(BaseModel):
    code: str
    input: dict[str, Any] = {}


class AgentPatch(BaseModel):
    status: str | None = None
    pricing: dict[str, Any] | None = None
    summary: str | None = None


class InstallIn(BaseModel):
    agent_id: str
    max_price_usd: str | None = None


class TokenIn(BaseModel):
    label: str = "MCP"
    scopes: list[str] = ["read", "pay"]
    ttl_days: int = TOKEN_TTL_DAYS


class ChatSessionIn(BaseModel):
    title: str | None = None
    budget_usd: str = "1.00"


class ChatMsgIn(BaseModel):
    text: str


class HspOrderIn(BaseModel):
    input: dict[str, Any] = {}
    payer: str  # the wallet that will pay the HSP order


class ReviewIn(BaseModel):
    invocation_id: str
    score: StrictInt | None = None
    reason: str | None = None
    agent_output: str | None = None  # an AI reviewer's raw answer: only a score and a reason are read from it


class ReviewSignatureIn(BaseModel):
    signature: str  # the paying wallet's signature over the review ticket: 0x and 130 hex digits (r, s, v)


class McpDispatch:
    """Route ``/mcp`` (exact path) to the MCP Streamable HTTP app; everything else to FastAPI."""

    def __init__(self, app: Any, mcp_app: Any):
        self.app = app
        self.mcp_app = mcp_app

    async def __call__(self, scope: dict, receive: Any, send: Any) -> None:
        if scope.get("type") == "http" and scope.get("path", "").rstrip("/") == "/mcp":
            scope = {**scope, "path": "/mcp", "raw_path": b"/mcp"}
            await self.mcp_app(scope, receive, send)
            return
        await self.app(scope, receive, send)


def review_attester() -> ReviewAttester | None:
    """Reviews go on-chain only when the operator names a network and a key file:
    ``REVIEW_ATTEST_NETWORK`` (hashkey-testnet | hashkey) and ``REVIEW_ATTESTER_KEY_FILE``. The deployment record
    comes from ``contracts/deployments/<network>.json`` (or ``REVIEW_DEPLOYMENT_FILE``). Settlement transactions
    on other chains are looked up through ``REVIEW_PAYMENT_RPCS`` ("11155111=https://…,…")."""
    network, key_file = os.environ.get("REVIEW_ATTEST_NETWORK"), os.environ.get("REVIEW_ATTESTER_KEY_FILE")
    if not network and not key_file:
        return None
    spec = REVIEW_NETWORKS.get(network or "")
    if not spec or not key_file:
        log.warning("On-chain review records off: REVIEW_ATTEST_NETWORK (%s) and REVIEW_ATTESTER_KEY_FILE must be set together",
                    "|".join(REVIEW_NETWORKS))
        return None
    deployment = os.environ.get("REVIEW_DEPLOYMENT_FILE") or ROOT.parent / "contracts" / "deployments" / f"{network}.json"
    rpcs: dict[int, str] = {}
    for part in filter(None, (x.strip() for x in os.environ.get("REVIEW_PAYMENT_RPCS", "").split(","))):
        chain_id, _, url = part.partition("=")
        if chain_id.strip().isdigit() and url.strip().startswith("http"):
            rpcs[int(chain_id)] = url.strip()
        else:
            log.warning("Could not read a REVIEW_PAYMENT_RPCS entry (expected chain_id=URL)")
    # a short wait: a transaction that is not seen at once is left as pending and looked at on later sweeps
    attester = ReviewAttester.from_files(deployment, key_file, os.environ.get("REVIEW_ATTEST_RPC") or spec["rpc"],
                                         payment_rpcs=rpcs, explorer=spec.get("explorer"), receipt_wait=20.0)
    if attester is None:
        log.warning("On-chain review records off: the deployment record (%s) or the key file is missing, the schema is "
                    "not registered yet, or the record is of the earlier (v1) contract, from before buyer-signed "
                    "reviews", deployment)
        return None
    relayer_files = [os.environ.get("HSK_RELAYER_KEY_FILE"), ROOT.parent / "hsp-gateway-sandbox" / ".secrets" / "hsk-relayer.json"]
    attester.shares_relayer_key = any(f and Path(f).resolve() == Path(key_file).resolve() for f in relayer_files)
    log.info("On-chain review records on: %s resolver %s", network, attester.resolver)
    return attester


def mcp_rail(db: Database, market: Market) -> McpRail | None:
    """Calls can also be paid through HSP's Agentic Payment MCP server when the operator names the team and the
    receiving address: ``HSP_MCP_MERCHANT`` and ``HSP_MCP_PAY_TO`` (token: ``HSP_MCP_NETWORK``/``HSP_MCP_COIN``,
    default sepolia USDC; server and proxy: ``HSP_MCP_URL``, ``HSP_PROXY_URL``)."""
    merchant, pay_to = os.environ.get("HSP_MCP_MERCHANT"), os.environ.get("HSP_MCP_PAY_TO")
    if not merchant and not pay_to:
        return None
    token = find_token(os.environ.get("HSP_MCP_NETWORK", "sepolia"), os.environ.get("HSP_MCP_COIN", "USDC"))
    try:
        if not merchant or not pay_to or token is None or not token.stable:
            raise ValueError("HSP_MCP_MERCHANT, HSP_MCP_PAY_TO and a supported dollar stablecoin are all required")
        rail = McpRail(db, market, HspMcpClient, merchant=merchant, pay_to=pay_to, token=token,
                       confirmation=os.environ.get("HSP_MCP_CONFIRMATION", "payment-included"))
    except ValueError as e:
        log.warning("HSP MCP payment rail off: %s", e)
        return None
    log.info("HSP MCP payment rail on: %s → %s (%s %s)", merchant, pay_to, token.network, token.coin)
    return rail


def create_app(data_dir: str | Path | None = None, public_url: str | None = None,
               gateway_url: str | None = None) -> FastAPI:
    port = env_int("PORT", 4100)
    data = Path(data_dir or os.environ.get("DATA_DIR") or ROOT / "data")
    data.mkdir(parents=True, exist_ok=True)
    public = (public_url or os.environ.get("PUBLIC_URL") or f"http://localhost:{port}").rstrip("/")
    gateway = (gateway_url or os.environ.get("HSP_GATEWAY_URL") or "http://localhost:4000").rstrip("/")
    mode = os.environ.get("HSP_MODE", "sandbox")
    merchant_name = os.environ.get("HSP_MERCHANT_NAME") or MERCHANT_NAME
    user_policy = {**USER_POLICY, "allowed_merchants": [merchant_name]}
    db = Database(data / "market.db", SCHEMA)
    # Spend Guard built into Delego: custody of the account wallet + policy check before every signature (every
    # channel: Delego, A2A, MCP, OpenAI API, AgentPort web console, HTTP API), human approvals and the decision log,
    # running in this process (no separate service).
    guard = EmbeddedGuard(data / "guard", gateway, mode)
    rt = HspRuntime("agent-market", data, public, guard=guard.client("agent-market"), gateway_url=gateway, mode=mode)
    llm = LlmClient()
    market = Market(db, rt, llm, data / "media", public)
    # reviews of paid calls → credit tier → price ceiling per call and payout hold for user-registered providers
    market.reputation = reputation = Reputation(db, attester=review_attester())
    # no voucher for a payment from a wallet the guard holds the key of: its "buyer's signature" would be ours too
    reputation.custody = lambda address: bool(guard.guard.db.one(
        "SELECT 1 AS x FROM wallets WHERE lower(address) = ?", (str(address).lower(),)))
    rail = mcp_rail(db, market)
    background: set[asyncio.Task] = set()

    def attest_soon() -> None:
        """Write new reviews on-chain without making the reviewer wait for a block."""
        if reputation.attester is not None and not background:  # one sweep at a time is enough: it reads the rows afresh
            task = asyncio.create_task(reputation.attest_pending())
            background.add(task)
            task.add_done_callback(background.discard)
    auth = Auth(db)
    calls = CallJobs(market, rt, public)

    async def ensure_user_wallet(u: dict[str, Any]) -> dict[str, Any]:
        if u.get("wallet_id") and guard.guard.wallet_row(u["wallet_id"]):
            return u
        w = await rt.agent_wallet(f"user:{u['id']}", f"{u['username']} agent wallet", kind="agent",
                                  policy=user_policy, fund={"USDC": "20"}, owner=u["username"])
        db.update("users", "id", u["id"], {"wallet_id": w["id"], "wallet_address": w["address"]})
        return auth.user(u["id"])  # type: ignore[return-value]

    # MandatePay bindings: A2A (AgentPort agents as A2A agents) + MCP server + OpenAI-compatible API
    backend = MarketBackend(db=db, market=market, calls=calls, rt=rt, auth=auth, self_url=public, public_url=public,
                            merchant_name=merchant_name,
                            ensure_wallet=ensure_user_wallet)
    mcp_server = build_server(backend)
    mcp_app = mcp_server.streamable_http_app(streamable_http_path="/mcp")
    agentport_a2a = AgentPortA2A(db=db, market=market, backend=backend, public_url=public)
    # Delego: LLM over the OpenAI-compatible API, delegation to AgentPort agents over A2A (the registry at /a2a/agents)
    agent_runtime = UserAgent(llm, rt, public)
    chat = ChatService(db, rt, agent_runtime)
    delego = DelegoService(db=db, chat=chat, auth=auth, ensure_wallet=ensure_user_wallet, public_url=public)

    # demo agents a user published (one Python upload, one external HTTP API); also the reference for migrate_en
    seed_agents: dict[str, dict[str, Any]] = {
        "word-stats": {
            "kind": "python", "id": "word-stats", "name": "Word stats (Python upload)", "category": "Data",
            "summary": "Counts the characters and words in a text and lists the top words. An example of a Python agent "
                       "uploaded by a user.",
            "description": "An agent uploaded as Python code. It runs in the market's isolated sandbox (no network, only "
                           "part of the standard library allowed).",
            "tags": ["python", "text", "statistics"], "pricing": {"model": "per_call", "price": "0.005"},
            "sample_input": {"text": "Agents pay other agents. Payments are settled on HSP."},
            "input_schema": {"type": "object", "required": ["text"], "properties": {"text": {"type": "string"}}},
            "provider_name": "Community Dev"},
        "unit-converter": {
            "kind": "http", "id": "unit-converter", "name": "Unit converter (API)", "category": "Utility",
            "summary": "Converts units of length, weight and temperature. An example of an agent registered as an "
                       "external HTTP endpoint.",
            "description": "An example of a provider-run HTTP API published on the market. Once the payment is confirmed, "
                           "the market calls the endpoint with an HMAC signature header.",
            "tags": ["api", "conversion"], "pricing": {"model": "per_call", "price": "0.002"},
            "sample_input": {"value": 12, "from": "in", "to": "cm"},
            "input_schema": {"type": "object", "required": ["value", "from", "to"], "properties": {
                "value": {"type": "number"}, "from": {"type": "string"}, "to": {"type": "string"}}},
            "endpoint": f"{public}/examples/agents/unit-convert", "endpoint_secret": EXAMPLE_HTTP_SECRET,
            "provider_name": "Community Dev"},
    }

    async def seed_demo() -> None:
        for username, pw, name, role in (("demo", "demo1234", "Demo user", "user"),
                                         ("provider", "provider1234", "Community Dev", "provider"),
                                         ("admin", "admin1234", "Operator", "admin")):
            u = auth.by_username(username) or auth.create_user(username, pw, name, role)
            await ensure_user_wallet(auth.user(u["id"]))  # type: ignore[arg-type]
        prov = auth.user(auth.by_username("provider")["id"])  # type: ignore[index]
        assert prov
        for aid, spec in seed_agents.items():
            if db.one("SELECT 1 FROM agents WHERE id = ?", (aid,)):
                continue
            body = dict(spec)
            if body["kind"] == "python":
                body["code"] = (EXAMPLES / "word_stats.py").read_text(encoding="utf-8")
            try:
                await market.register(prov, body)
            except HTTPException as e:
                log.warning("seed %s agent failed: %s", body["kind"], e.detail)

    async def housekeeping() -> None:
        while True:
            await asyncio.sleep(30)
            try:
                sync_skills(mcp_server, backend)
                done = await market.sweep_unredeemed()
                if done:
                    log.info("refunded %d unredeemed payments", len(done))
                attest_soon()  # retries, receipts that came late, reviews dropped since
                if app.state.mcp_rail is not None:
                    app.state.mcp_rail.expire_stale()
            except Exception:  # noqa: BLE001
                log.exception("housekeeping failed")

    demo_sellers = os.environ.get("DEMO_SELLERS") == "1"  # the demo's seller line-up and its labelled history

    async def seed_and_sync() -> None:
        await seed_demo()
        if demo_sellers:
            await seed_demo_sellers(auth, market, db, EXAMPLES, public, ensure_user_wallet)
        sync_skills(mcp_server, backend)

    # automatic provider settlement: every SETTLEMENT_INTERVAL_SEC (0 = off) pay providers owed ≥ SETTLEMENT_MIN_USD,
    # or whose oldest unsettled entry is older than SETTLEMENT_MAX_AGE_SEC. The operator can still run it by hand.
    auto_settle = {"interval_sec": env_int("SETTLEMENT_INTERVAL_SEC", 600),
                   "min_usd": os.environ.get("SETTLEMENT_MIN_USD", "1.00"),
                   "max_age_sec": env_int("SETTLEMENT_MAX_AGE_SEC", 86400), "last_run_at": None, "last_settled": 0}

    async def settlement_loop() -> None:
        while True:
            await asyncio.sleep(auto_settle["interval_sec"])
            try:
                done = await market.run_settlement(mode="auto", min_usd=auto_settle["min_usd"],
                                                   max_age_sec=auto_settle["max_age_sec"])
                auto_settle.update(last_run_at=iso_now(), last_settled=len(done))
                if done:
                    log.info("auto settlement: %s", ", ".join(f"{s['provider_name']} ${s['amount']} {s['status']}"
                                                              for s in done))
            except Exception:  # noqa: BLE001
                log.exception("auto settlement failed")

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        guard.start()
        # English-only release: system-written values stored in Korean by earlier releases (idempotent)
        moved_en = {**migrate_market(db, seeds=seed_agents, providers=PROVIDERS,
                                    seed_code={"word-stats": (EXAMPLES / "word_stats.py").read_text(encoding="utf-8")}),
                    **migrate_guard(guard.guard.db)}
        if any(moved_en.values()):
            log.info("carried stored values over to English: %s", {k: v for k, v in moved_en.items() if v})
        # the HSP merchant was renamed (Agent Market → AgentPort): carry spend policies and the treasury label over
        # before the first payment; the gateway record itself is renamed in place by rt.start (same app_key)
        moved = guard.guard.rename_merchant(LEGACY_MERCHANT_NAMES, merchant_name)
        if any(moved.values()):
            log.info("merchant renamed to %s: %s", merchant_name, moved)
        await rt.start([MerchantSpec(MERCHANT_KEY, merchant_name, prefix=MERCHANT_PREFIX, confirmation="payment-included",
                                     default_ttl=1800, previous_names=LEGACY_MERCHANT_NAMES)])
        await guard.guard.sync_merchants(force=True)      # sandbox: the directory now shows the renamed merchant
        if rt.mode == "live":
            # HSP has no merchant directory: the guard trusts our own merchant key and treasury
            for pw in rt.paywalls.values():
                c = pw.merchant.cfg
                guard.guard.add_merchant(c.merchant_name, c.public_key_pem, [c.pay_to])
            # our gateway as live bridge (HSP_UPSTREAM_URL) keeps serving /sandbox/* on HashKey Chain: relayer for
            # refunds and settlements, balances. Straight at HashKey's HSP there is none, so treasury transfers stay off.
            try:
                async with httpx.AsyncClient(timeout=5) as c:
                    hz = (await c.get(f"{gateway}/healthz")).json()
            except (httpx.HTTPError, ValueError):
                hz = {}
            guard.guard.helpers = bool(hz.get("upstream"))
            if guard.guard.helpers and hz.get("chain") == "simulated":
                log.warning("live bridge runs a simulated chain: refunds and settlements will not reach HashKey Chain")
        if reputation.attester is not None and getattr(reputation.attester, "shares_relayer_key", False):
            # the gateway keeps its own nonce for the relayer key: a second sender with that key makes its
            # settlement transactions collide. Fine while the gateway's chain is simulated, not otherwise.
            try:
                async with httpx.AsyncClient(timeout=5) as c:
                    chain_mode = (await c.get(f"{gateway}/healthz")).json().get("chain")
            except (httpx.HTTPError, ValueError):
                chain_mode = None
            if chain_mode != "simulated":
                log.warning("On-chain review records off: the attester key is the gateway's relayer key. While the gateway "
                            "sends transactions to a real chain, give the attester a key of its own "
                            "(REVIEW_ATTESTER_KEY_FILE)")
                reputation.attester = None
        await market.seed()
        sync_skills(mcp_server, backend)
        app.state.seed_task = asyncio.create_task(seed_and_sync())
        app.state.llm_task = asyncio.create_task(llm.available(refresh=True))
        app.state.housekeeping = asyncio.create_task(housekeeping())
        app.state.settlement_task = (asyncio.create_task(settlement_loop()) if auto_settle["interval_sec"] > 0
                                     else None)
        async with mcp_server.session_manager.run():
            yield
        app.state.housekeeping.cancel()
        if app.state.settlement_task:
            app.state.settlement_task.cancel()
        await rt.stop()
        await guard.stop()

    app = FastAPI(title="AgentPort · Delego", version="1.0.0", lifespan=lifespan,
                  description="AgentPort — The Gateway to Agent Economy (A2A · MCP · OpenAI-compatible bindings, "
                              "pay-per-call on HSP) and Delego, the A2A AI agent service on top of it.")
    app.state.market = market
    app.state.reputation = reputation
    app.state.mcp_rail = rail
    app.state.guard = guard
    app.state.auth = auth
    app.add_middleware(McpDispatch, mcp_app=mcp_app)
    app.add_middleware(CORSMiddleware, allow_origins=["*"], allow_methods=["*"], allow_headers=["*"],
                       expose_headers=["PAYMENT-REQUIRED", "PAYMENT-RESPONSE", "Mcp-Session-Id"])
    app.include_router(rt.webhook_router())
    app.include_router(build_openai_router(market=market, backend=backend, chat=chat, auth=auth,
                                           ensure_wallet=ensure_user_wallet, llm=llm))
    app.include_router(build_guard_router(embedded=guard, auth=auth, chat=chat, ensure_wallet=ensure_user_wallet,
                                          user_policy=user_policy, gateway_url=rt.gateway_url))
    app.include_router(agentport_a2a.router())

    def read_scope(request: Request) -> dict[str, Any]:
        return auth.require_scope(request, "read")

    app.include_router(delego.router(read_scope))

    # authority levels (auth.py): read → pay (API token scopes) → human session (+CSRF on cookies) → admin
    def current(request: Request) -> dict[str, Any]:
        return auth.require_scope(request, "read")

    def actor(request: Request) -> dict[str, Any]:
        return auth.require_scope(request, "pay")

    def human(request: Request) -> dict[str, Any]:
        return auth.require_human(request)

    def admin(request: Request) -> dict[str, Any]:
        return auth.require_admin(request)

    def admin_view(request: Request) -> dict[str, Any]:
        """Reading the operator's queues: an admin's own login session. No CSRF token is asked for, because
        nothing changes (the browser sends that token only with requests that change something)."""
        user, ctx = auth.require(request), auth.context(request)
        if not ctx or not ctx.human or user.get("role") != "admin":
            raise HTTPException(403, "Only an operator (admin) can view this")
        return user

    def set_session(response: Response, token: str, csrf: str) -> None:
        age = SESSION_DAYS * 86400
        response.set_cookie(SESSION_COOKIE, token, httponly=True, samesite="lax", max_age=age)
        response.set_cookie(CSRF_COOKIE, csrf, httponly=False, samesite="lax", max_age=age)

    def optional(request: Request) -> dict[str, Any] | None:
        return auth.resolve(request)

    # ------------------------------------------------------------ system
    @app.get("/healthz")
    async def healthz() -> dict:
        return {"ok": True}

    @app.get("/api/v1/system")
    async def system() -> dict:
        await llm.available()
        pw = rt.paywalls.get(MERCHANT_KEY)
        return {"hsp": {"mode": rt.mode, "gateway_url": rt.gateway_url,
                        "merchant": pw.merchant.cfg.merchant_name if pw else merchant_name,
                        "treasury": rt.treasuries.get(MERCHANT_KEY, {}).get("address"),
                        "guard": {"embedded": True, "rules": len(RULES)}},
                "settlement": {"auto": auto_settle["interval_sec"] > 0, **auto_settle},
                "services": {
                    "agentport": {"name": "AgentPort", "path": "/", "tagline": "The Gateway to Agent Economy",
                                  "a2a": {"card": f"{public}/.well-known/agent-card.json", "registry": f"{public}/a2a/agents",
                                          "gateway": f"{public}/a2a"},
                                  "mcp": f"{public}/mcp", "openai": f"{public}/v1"},
                    "delego": {"name": "Delego", "path": "/delego", "tagline": "Think, Delegate, and Execute",
                               "model": "delego/auto",
                               "a2a": {"card": f"{public}/a2a/delego/.well-known/agent-card.json",
                                       "endpoint": f"{public}/a2a/delego"}}},
                "llm": llm.info(), "stats": market.stats(), "public_url": public}

    @app.get("/.well-known/agent-card.json")
    async def agent_card() -> dict:
        return agentport_a2a.gateway_card()

    # ------------------------------------------------------------ auth
    @app.post("/api/v1/auth/signup")
    async def signup(body: SignupIn, response: Response) -> dict:
        u = auth.create_user(body.username, body.password, body.display_name)
        u = await ensure_user_wallet(u)
        token, csrf, u = auth.login_session(body.username, body.password)
        set_session(response, token, csrf)
        return {"user": u, "token": token, "csrf_token": csrf}

    @app.post("/api/v1/auth/login")
    async def login(body: LoginIn, response: Response) -> dict:
        token, csrf, u = auth.login_session(body.username, body.password)
        u = await ensure_user_wallet(u)
        set_session(response, token, csrf)
        return {"user": u, "token": token, "csrf_token": csrf}

    @app.post("/api/v1/auth/logout")
    async def logout(request: Request, response: Response) -> dict:
        tok = request.cookies.get(SESSION_COOKIE)
        if tok:
            auth.logout(tok)
        response.delete_cookie(SESSION_COOKIE)
        response.delete_cookie(CSRF_COOKIE)
        return {"ok": True}

    @app.get("/api/v1/auth/me")
    async def me(request: Request) -> dict:
        ctx = auth.context(request)
        if not ctx:
            return {"user": None, "auth": None}
        out: dict[str, Any] = {"user": ctx.user, "auth": {"kind": ctx.kind, "via": ctx.via, "scopes": sorted(ctx.scopes),
                                                          "human": ctx.human, "admin": ctx.user.get("role") == "admin"}}
        if ctx.human:
            out["csrf_token"] = ctx.csrf
        return out

    # ------------------------------------------------------------ catalogue
    @app.get("/api/v1/agents")
    async def agents(q: str | None = None, category: str | None = None, sort: str = "featured") -> list:
        out, credits = market.list_agents(q, category, sort), {}
        for a in out:  # the seller's tier next to every listing: one lookup per provider
            pid = (a.get("provider") or {}).get("id")
            if pid and pid not in credits:
                c = reputation.credit_view(pid)
                credits[pid] = {"tier": c["tier"], "exempt": c["exempt"], "max_price_usd": c.get("max_price_usd"),
                                "average": c.get("average"), "counted": c.get("counted", 0),
                                "seeded": c.get("seeded", False)}
            a["credit"] = credits.get(pid)
        return out

    @app.get("/api/v1/categories")
    async def categories() -> list:
        return market.categories()

    @app.get("/api/v1/agents/{agent_id}")
    async def agent(agent_id: str, user: dict | None = Depends(optional)) -> dict:
        a = market.agent(agent_id)
        v = market.view(a, detail=True)
        if not user or user["id"] != a["owner_user_id"]:
            v["code"] = v["code"] if a["kind"] == "python" else None
        v["recent"] = [{"id": i["id"], "status": i["status"], "amount": i["amount"], "created_at": i["created_at"],
                        "duration_ms": i["duration_ms"], "client": i["client"]} for i in market.invocations(agent_id=agent_id, limit=10)]
        v["credit"] = reputation.credit_view(a["provider_id"])
        v["reviews"] = reputation.list(agent_id=agent_id, limit=10)
        return v

    @app.post("/api/v1/agents/{agent_id}/quote")
    async def quote(agent_id: str, body: QuoteIn) -> dict:
        a = market.agent(agent_id)
        return market.quote(a, market.validate_input(a, body.input))

    @app.post("/api/v1/agents/{agent_id}/invoke")
    async def invoke(agent_id: str, body: InvokeIn, request: Request) -> JSONResponse:
        status, out, headers = await market.invoke(agent_id, body.input, request.headers.get("x-hsp-payment"),
                                                   consumer=body.consumer, client=body.client or "api")
        return JSONResponse(out, status_code=status, headers=headers)

    @app.get("/api/v1/invocations/{inv_id}")
    async def invocation(inv_id: str, user: dict | None = Depends(optional)) -> dict:
        """One call's record: its input, result, receipt and refund. For the buyer and the operator only; to
        anyone else it does not exist (ids appear in public listings, so knowing one must not be enough)."""
        inv = market.invocation(inv_id)
        if not inv or not user or (inv.get("user_id") != user["id"] and user.get("role") != "admin"):
            raise HTTPException(404, "invocation not found")
        inv.pop("input_hash", None)
        return inv

    # ------------------------------------------------------------ registration
    @app.get("/api/v1/agents-template/python")
    async def python_template() -> dict:
        from .sandbox_runner import ALLOWED_MODULES

        return {"code": PYTHON_TEMPLATE, "allowed_modules": sorted(ALLOWED_MODULES),
                "limits": {"cpu_seconds": 5, "timeout_seconds": 10, "network": False, "file_write": False}}

    @app.post("/api/v1/agents/test-code")
    async def test_code(body: CodeTestIn, user: dict = Depends(actor)) -> dict:
        issues = check_code(body.code)
        if issues:
            return {"ok": False, "issues": issues, "error": "Code policy violation"}
        return await run_python_agent(body.code, body.input)

    @app.post("/api/v1/agents", status_code=201)
    async def register(body: AgentIn, user: dict = Depends(actor)) -> dict:
        out = await market.register(user, body.model_dump())
        sync_skills(mcp_server, backend)
        return out

    @app.patch("/api/v1/agents/{agent_id}")
    async def patch_agent(agent_id: str, body: AgentPatch, user: dict = Depends(actor)) -> dict:
        a = market.agent(agent_id)
        if a["owner_user_id"] != user["id"]:
            raise HTTPException(403, "You can only edit agents you published")
        upd: dict[str, Any] = {}
        if body.status in ("active", "disabled"):
            upd["status"] = body.status
        if body.pricing:
            from . import pricing as _p
            try:
                upd["pricing"] = json.dumps(_p.validate_pricing(body.pricing))
            except (_p.PricingError, ValueError) as e:
                raise HTTPException(400, str(e)) from e
        if body.summary is not None:
            upd["summary"] = body.summary[:140]
        db.update("agents", "id", agent_id, upd)
        sync_skills(mcp_server, backend)
        return market.view(market.agent(agent_id), detail=True)

    # ------------------------------------------------------------ user (wallet / calls)
    @app.post("/api/v1/me/calls")
    async def me_call(body: CallIn, request: Request, user: dict = Depends(actor)) -> dict:
        user = await ensure_user_wallet(user)
        installed = db.one("SELECT max_price_usd FROM installs WHERE user_id = ? AND agent_id = ?", (user["id"], body.agent_id))
        max_price = body.max_price_usd or (installed or {}).get("max_price_usd")
        # the payment channel (spend-policy channel rules) comes from how the caller authenticated, never from the body:
        # a person in the web UI is "web", a program holding an API token is "api"
        ctx = auth.context(request)
        client = "web" if ctx and ctx.human else "api"
        if body.wait:
            return await calls.run_call(user, body.agent_id, body.input, max_price_usd=max_price, scope_id=body.scope_id,
                                        client=client, approval_wait=0)
        return calls.start(user, body.agent_id, body.input, max_price_usd=max_price, scope_id=body.scope_id,
                           client=client, approval_wait=180)

    @app.get("/api/v1/me/calls/{call_id}")
    async def me_call_status(call_id: str, user: dict = Depends(current)) -> dict:
        job = calls.get(call_id, user["id"])
        if not job:
            raise HTTPException(404, "call not found")
        return job

    @app.get("/api/v1/me/invocations")
    async def me_invocations(user: dict = Depends(current)) -> list:
        return market.invocations(user_id=user["id"], limit=100)

    @app.get("/api/v1/me/installs")
    async def installs(user: dict = Depends(current)) -> list:
        rows = db.query("SELECT * FROM installs WHERE user_id = ? ORDER BY created_at", (user["id"],))
        out = []
        for r in rows:
            a = market.agent_row(r["agent_id"])
            if a:
                out.append({**market.view(a, detail=True), "max_price_usd": r["max_price_usd"], "installed_at": r["created_at"]})
        return out

    @app.post("/api/v1/me/installs")
    async def install(body: InstallIn, user: dict = Depends(actor)) -> dict:
        market.agent(body.agent_id)
        from hspkit.util import iso_now
        db.insert("installs", {"user_id": user["id"], "agent_id": body.agent_id, "max_price_usd": body.max_price_usd,
                               "created_at": iso_now()}, or_replace=True)
        return {"ok": True}

    @app.delete("/api/v1/me/installs/{agent_id}")
    async def uninstall(agent_id: str, user: dict = Depends(actor)) -> dict:
        db.execute("DELETE FROM installs WHERE user_id = ? AND agent_id = ?", (user["id"], agent_id))
        return {"ok": True}

    @app.get("/api/v1/me/tokens")
    async def tokens(user: dict = Depends(current)) -> list:
        return auth.list_api_tokens(user["id"])

    @app.post("/api/v1/me/tokens")
    async def new_token(body: TokenIn, user: dict = Depends(human)) -> dict:
        return auth.issue_api_token(user["id"], body.label, body.scopes, body.ttl_days)

    @app.delete("/api/v1/me/tokens/{token_id}")
    async def revoke_token(token_id: str, user: dict = Depends(human)) -> dict:
        return auth.revoke_api_token(user["id"], token_id)

    venv_py = str(ROOT.parent / ".venv" / "bin" / "python")
    mcp_python = venv_py if os.path.exists(venv_py) else sys.executable

    @app.get("/api/v1/mcp/config")
    async def mcp_config() -> dict:
        py = mcp_python
        q = shlex.quote(py)
        env = {"AGENT_MARKET_URL": public, "AGENT_MARKET_TOKEN": "<your token>"}
        return {
            "mcp_url": f"{public}/mcp",
            "openai_base_url": f"{public}/v1",
            "extension": {"identifier": "org.hsp2026/mandatepay", "version": "0.1", "spec": f"{public}/standards/mandatepay"},
            "claude_code": f"claude mcp add --transport http agent-market {public}/mcp "
                           f"--header 'Authorization: Bearer <your token>'",
            "claude_desktop": {"mcpServers": {"agent-market": {"command": py, "args": ["-m", "agent_market.mcp_server"],
                                                               "env": env}}},
            "claude_code_stdio": f"claude mcp add agent-market --env AGENT_MARKET_URL={public} "
                                 f"--env AGENT_MARKET_TOKEN='<your token>' -- {q} -m agent_market.mcp_server",
            "openai_python": (
                "from openai import OpenAI\n"
                f"client = OpenAI(base_url=\"{public}/v1\", api_key=\"<your token>\")\n"
                "r = client.chat.completions.create(model=\"agent-market/auto\", "
                "messages=[{\"role\": \"user\", \"content\": \"Translate 'Hello' into Korean\"}],\n"
                "    extra_body={\"mandatepay\": {\"budget_usd\": \"0.50\"}})\n"
                "print(r.choices[0].message.content, r.model_extra[\"mandatepay\"][\"totalUsd\"])"),
            "openai_curl_skill": (f"curl -i {public}/v1/chat/completions -H 'Content-Type: application/json' "
                                  "-d '{\"model\":\"skill/translator-lite\",\"messages\":[{\"role\":\"user\","
                                  "\"content\":\"{\\\"text\\\":\\\"Hello\\\",\\\"target_lang\\\":\\\"ko\\\"}\"}]}'"),
        }

    @app.get("/api/v1/standards/mandatepay")
    async def mandatepay_spec() -> dict:
        text = SPEC_PATH.read_text(encoding="utf-8") if SPEC_PATH.exists() else "# MandatePay v0.1\n\n(spec file not found)"
        return {"identifier": "org.hsp2026/mandatepay", "version": "0.1", "markdown": text}

    # ------------------------------------------------------------ provider / ledger
    @app.get("/api/v1/provider/dashboard")
    async def provider_dashboard(user: dict = Depends(current)) -> dict:
        mine = db.query("SELECT * FROM agents WHERE owner_user_id = ?", (user["id"],))
        pids = {a["provider_id"] for a in mine}
        ledger = market.ledger_summary()
        return {"agents": [market.view(a, detail=True) for a in mine],
                "ledger": [p for p in ledger["providers"] if p["provider_id"] in pids],
                "settlements": [s for s in ledger["settlements"] if s["provider_id"] in pids]}

    @app.get("/api/v1/ledger")
    async def ledger(user: dict = Depends(current)) -> dict:
        full = market.ledger_summary()
        if user.get("role") == "admin":
            return {**full, "scope": "all"}
        mine = {r["id"] for r in db.query("SELECT id FROM providers WHERE owner_user_id = ?", (user["id"],))}
        rows = [p for p in full["providers"] if p["provider_id"] in mine]
        totals = {"calls": sum(p["calls"] for p in rows),
                  "gross": fmt_amount(sum((to_decimal(p["gross"]) for p in rows), start=Decimal(0))),
                  "fees": fmt_amount(sum((to_decimal(p["fees"]) for p in rows), start=Decimal(0))),
                  "unsettled": fmt_amount(sum((to_decimal(p["unsettled"]) for p in rows), start=Decimal(0)))}
        return {"providers": rows, "totals": totals, "scope": "own",
                "settlements": [x for x in full["settlements"] if x.get("provider_id") in mine]}

    @app.post("/api/v1/admin/sweep-unredeemed")
    async def sweep_unredeemed(request: Request, older_than_sec: int = 900) -> dict:
        """Refund settled-but-unredeemed payments now (loopback only; also runs every 30 s with a 15 min cutoff)."""
        if (request.client.host if request.client else "") not in ("127.0.0.1", "::1", "localhost"):
            raise HTTPException(403, "loopback only")
        if "x-market-invocation" in request.headers:
            # the market's own call to a seller's endpoint, pointed back at us (a name that resolves to loopback
            # at connect time): it arrives from loopback and is still not the operator
            raise HTTPException(403, "not from an agent call")
        return {"refunded": await market.sweep_unredeemed(max(0, older_than_sec))}

    @app.post("/api/v1/settlements/run")
    async def settle(user: dict = Depends(admin)) -> list:
        return await market.run_settlement()

    # ------------------------------------------------------------ HSP MCP rail
    @app.post("/api/v1/agents/{agent_id}/hsp-order")
    async def hsp_order(agent_id: str, body: HspOrderIn, user: dict = Depends(actor)) -> JSONResponse:
        """Open an HSP order for one call. The buyer pays it from its own wallet, then redeems the result."""
        if app.state.mcp_rail is None:
            raise HTTPException(409, "The HSP MCP payment rail is off")
        status, out = await app.state.mcp_rail.create(user, agent_id, body.input, body.payer)
        return JSONResponse(out, status_code=status)

    @app.post("/api/v1/invocations/{invocation_id}/redeem")
    async def redeem(invocation_id: str, user: dict = Depends(actor)) -> JSONResponse:
        """The result of a call paid through HSP, once HSP reports that payment."""
        if app.state.mcp_rail is None:
            raise HTTPException(409, "The HSP MCP payment rail is off")
        status, out = await app.state.mcp_rail.redeem(user, invocation_id)
        return JSONResponse(out, status_code=status)

    # ------------------------------------------------------------ reviews / credit
    @app.post("/api/v1/me/reviews")
    async def add_review(body: ReviewIn, request: Request, user: dict = Depends(actor)) -> JSONResponse:
        """Review one paid call. Only its payer can, once, and the provider it counts for comes from our record."""
        user = await ensure_user_wallet(user)
        ctx = auth.context(request)
        inv = market.invocation(body.invocation_id)
        rail = app.state.mcp_rail
        paid_by = None
        if inv and rail is not None and rail.order(inv["id"]):  # paid through HSP MCP: our record of that order
            order = rail.paid_order(inv["id"])
            paid_by = order["payer"] if order else None
        else:
            order = await rt.paywalls[MERCHANT_KEY].refresh(inv["payment_id"]) if inv and inv.get("payment_id") else None
        status, out = reputation.submit(user, body.invocation_id, order=order, score=body.score, reason=body.reason,
                                        agent_output=body.agent_output, human=bool(ctx and ctx.human), paid_by=paid_by)
        if status == 201:
            attest_soon()
        return JSONResponse(out, status_code=status)

    @app.post("/api/v1/me/reviews/{review_id}/ticket")
    async def review_ticket(review_id: str, user: dict = Depends(actor)) -> JSONResponse:
        """What the buyer has to sign for this review to be written on-chain. The market vouches for the payment
        here; the review itself is the buyer's: it reaches the chain only with the paying wallet's signature."""
        status, out = await reputation.ticket(user, review_id)
        return JSONResponse(out, status_code=status)

    @app.post("/api/v1/me/reviews/{review_id}/signature")
    async def review_signature(review_id: str, body: ReviewSignatureIn, user: dict = Depends(actor)) -> JSONResponse:
        """The paying wallet's signature over the ticket. The market then carries the review to the chain."""
        status, out = await reputation.sign(user, review_id, body.signature)
        if status == 200:
            attest_soon()
        return JSONResponse(out, status_code=status)

    @app.get("/api/v1/agents/{agent_id}/reviews")
    async def agent_reviews(agent_id: str) -> dict:
        a = market.agent(agent_id)
        return {"credit": reputation.credit_view(a["provider_id"]), "reviews": reputation.list(agent_id=agent_id)}

    @app.get("/api/v1/provider/payouts")
    async def provider_payouts(user: dict = Depends(current)) -> list:
        """What the caller's providers may be paid now, what is still held and until when, and what is disputed."""
        mine = db.query("SELECT id FROM providers WHERE owner_user_id = ?", (user["id"],))
        return [{**reputation.payout_view(p["id"]), "credit": reputation.credit_view(p["id"])} for p in mine]

    @app.get("/api/v1/admin/reviews/held")
    async def held_reviews(user: dict = Depends(admin_view)) -> list:
        return reputation.list(status="held")

    @app.post("/api/v1/admin/reviews/{review_id}/attest")
    async def attest_review(review_id: str, retry: bool = False, user: dict = Depends(admin)) -> dict:
        """The operator sees where the on-chain record of a review is; with ``retry=true`` a failed, skipped or
        stuck one is started over. Retrying a stuck record sends a new transaction while the old one may still be
        waiting, so it has to be asked for."""
        if reputation.attester is None:
            raise HTTPException(409, "On-chain review records are off")
        if retry:
            reputation.retry_attestation(review_id)
        await reputation.attest_pending(only=review_id)
        return {"review_id": review_id, "onchain": reputation.onchain_view(review_id, detail=True)}

    @app.post("/api/v1/admin/reviews/{review_id}/{action}")
    async def decide_review(review_id: str, action: str, user: dict = Depends(admin)) -> dict:
        """The operator records or drops a review that was held for a human look (suspected steering text), or
        withdraws a recorded one."""
        if action not in ("accept", "drop"):
            raise HTTPException(400, "action must be accept or drop")
        out = reputation.decide(review_id, action == "accept")
        if out is None:
            raise HTTPException(404, "This review cannot be accepted or dropped")
        attest_soon()
        return out

    @app.get("/api/v1/admin/disputes")
    async def disputes(user: dict = Depends(admin_view)) -> list:
        """Payments a bad review keeps back from the seller, waiting for the operator: refund or release."""
        return reputation.open_disputes()

    @app.post("/api/v1/admin/disputes/{invocation_id}/{action}")
    async def decide_dispute(invocation_id: str, action: str, user: dict = Depends(admin)) -> JSONResponse:
        if action == "refund":
            status, out = await market.refund_disputed(invocation_id, user["username"])
        elif action == "release":
            status, out = await market.release_disputed(invocation_id, user["username"])
        elif action in ("sent", "not-sent"):  # the operator checked a refund the market could not follow itself
            status, out = await market.resolve_refund(invocation_id, action == "sent", user["username"])
        else:
            raise HTTPException(400, "action must be one of refund, release, sent, not-sent")
        return JSONResponse(out, status_code=status)

    @app.post("/api/v1/admin/settlements/{settlement_id}/{action}")
    async def resolve_settlement(settlement_id: str, action: str, user: dict = Depends(admin)) -> JSONResponse:
        """A settlement whose transfer the market could not follow: the operator says how it ended."""
        if action not in ("sent", "not-sent"):
            raise HTTPException(400, "action must be sent or not-sent")
        status, out = await market.resolve_settlement(settlement_id, action == "sent")
        return JSONResponse(out, status_code=status)

    @app.get("/api/v1/admin/rail")
    async def rail_attention(user: dict = Depends(admin_view)) -> list:
        """HSP MCP rail: paid calls that failed, runs cut off, sales whose money is not in the treasury yet."""
        return app.state.mcp_rail.attention() if app.state.mcp_rail is not None else []

    @app.post("/api/v1/admin/rail/{invocation_id}/funded")
    async def rail_funded(invocation_id: str, user: dict = Depends(admin)) -> JSONResponse:
        """The operator moved a rail sale's money into the treasury: the seller's entry joins normal settlement."""
        status, out = await market.fund_rail_earning(invocation_id)
        return JSONResponse(out, status_code=status)

    # ------------------------------------------------------------ chat (gemma4 user agent)
    @app.get("/api/v1/chat/sessions")
    async def chat_sessions(user: dict = Depends(current)) -> list:
        return chat.sessions(user["id"])

    @app.post("/api/v1/chat/sessions", status_code=201)
    async def chat_new(body: ChatSessionIn, user: dict = Depends(actor)) -> dict:
        user = await ensure_user_wallet(user)
        return await chat.create_session(user, body.title, body.budget_usd)

    @app.get("/api/v1/chat/sessions/{sid}")
    async def chat_get(sid: str, user: dict = Depends(current)) -> dict:
        s = chat.session(sid, user["id"])
        if not s:
            raise HTTPException(404, "Conversation not found")
        assert rt.guard
        try:
            budget = await rt.guard.get_budget(s["scope_id"])
        except GuardError:
            budget = None
        return {"session": s, "messages": chat.messages(sid), "budget": budget, "running_run_id": chat.running_run(sid)}

    @app.delete("/api/v1/chat/sessions/{sid}")
    async def chat_delete(sid: str, user: dict = Depends(actor)) -> dict:
        chat.delete_session(sid, user["id"])
        return {"ok": True}

    @app.post("/api/v1/chat/sessions/{sid}/messages")
    async def chat_send(sid: str, body: ChatMsgIn, user: dict = Depends(actor)) -> dict:
        if not body.text.strip():
            raise HTTPException(400, "Enter a message")
        user = await ensure_user_wallet(user)
        s = chat.session(sid, user["id"])
        if not s:
            raise HTTPException(404, "Conversation not found")
        try:
            run = chat.start(user, text=body.text.strip(), session=s)
        except RuntimeError as e:
            raise HTTPException(409, str(e)) from e
        return {"run_id": run["id"], "session_id": sid}

    @app.get("/api/v1/chat/runs/{run_id}")
    async def chat_run(run_id: str, after: int = 0, user: dict = Depends(current)) -> dict:
        r = chat.get_run(run_id, user["id"], after)
        if not r:
            raise HTTPException(404, "run not found")
        return r

    # ------------------------------------------------------------ media & examples
    @app.get("/media/{name}")
    async def media(name: str) -> FileResponse:
        p = (data / "media" / name).resolve()
        if not p.is_file() or (data / "media").resolve() not in p.parents:
            raise HTTPException(404, "not found")
        return FileResponse(p)

    @app.post("/examples/agents/unit-convert", include_in_schema=False)
    async def example_unit_convert(request: Request) -> dict:
        raw = await request.body()
        if request.headers.get("x-market-invocation") != "healthcheck" and not verify_market_signature(
                EXAMPLE_HTTP_SECRET, raw, request.headers.get("x-market-timestamp"), request.headers.get("x-market-signature")):
            raise HTTPException(401, "invalid market signature")
        inp = json.loads(raw).get("input", {})
        factors = {"mm": 0.001, "cm": 0.01, "m": 1.0, "km": 1000.0, "in": 0.0254, "ft": 0.3048, "mi": 1609.344,
                   "g": 0.001, "kg": 1.0, "lb": 0.45359237, "oz": 0.028349523}
        v, f, t = float(inp.get("value", 0)), str(inp.get("from")), str(inp.get("to"))
        if {f, t} <= {"c", "f", "k"}:
            c = v if f == "c" else (v - 32) * 5 / 9 if f == "f" else v - 273.15
            out = c if t == "c" else c * 9 / 5 + 32 if t == "f" else c + 273.15
        elif f in factors and t in factors:
            out = v * factors[f] / factors[t]
        else:
            raise HTTPException(400, f"Unsupported units: {f} → {t}")
        return {"output": {"value": v, "from": f, "to": t, "result": round(out, 6)}}

    if demo_sellers:
        app.state.chain_data = ChainData()
        app.include_router(build_demo_router(app.state.chain_data))
    mount_spa(app, Path(os.environ.get("AGENT_MARKET_DIST") or ROOT / "frontend" / "dist"), "AgentPort · Delego")
    return app


def main() -> None:
    import uvicorn

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    uvicorn.run(create_app(), host=os.environ.get("HOST", "127.0.0.1"), port=env_int("PORT", 4100), log_level="warning")


if __name__ == "__main__":
    main()
