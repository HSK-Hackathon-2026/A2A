"""FastAPI app for the HSP gateway sandbox.

Merchant API (HMAC)   /api/v1/merchant/orders[/reusable], /api/v1/merchant/payments[/reusable]
Payment API (payer)   /api/v1/payment/flow/{flow_id}, /api/v1/payment/pay-mandate
Checkout              /flow/{flow_id}
Sandbox / explorer    /sandbox/*  (onboarding, faucet, chain, flows, webhooks)

CHAIN_MODE=hashkey-testnet executes payments, refunds and settlements on HashKey Chain testnet (see onchain.py).
HSP_UPSTREAM_URL=qa turns this gateway into a live bridge to HashKey's real HSP: the HSP API is forwarded there
through one fixed egress IP (HSP_PROXY_URL), and treasury transfers stay on the relayer (see upstream.py).
"""
from __future__ import annotations

import json
import logging
import os
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse, JSONResponse, Response
from hspkit.mandate import build_payment_mandate, checksum
from hspkit.util import env_float, env_int
from pydantic import BaseModel
from starlette.concurrency import run_in_threadpool

from .core import ApiError, Gateway, GatewayConfig, bad
from .onchain import ChainError
from .upstream import Upstream, UpstreamConfig

log = logging.getLogger("hsp_gateway")
STATIC = Path(__file__).parent / "static"


class MerchantIn(BaseModel):
    merchant_name: str
    public_key_pem: str
    webhook_url: str | None = None
    pay_to: list[str] = []
    replace: bool = False  # sandbox: rotate credentials of an existing merchant name

class MerchantPatch(BaseModel):
    webhook_url: str | None = None
    pay_to: list[str] | None = None
    merchant_name: str | None = None  # sandbox: rename the merchant, keeping its app_key and credentials

class FaucetIn(BaseModel):
    address: str
    amount: str = "100"
    token: str = "USDC"
    network: str = "hashkey-testnet"

class TransferIn(BaseModel):
    network: str = "hashkey-testnet"
    token: str = "USDC"
    authorization: dict[str, Any]
    signature: str
    memo: str = ""
    kind: str = "transfer"
    ref: dict[str, Any] = {}

class DevPayIn(BaseModel):
    flow_id: str
    method_index: int = 0
    simulate: str | None = None


def ok(data: Any) -> JSONResponse:
    return JSONResponse({"code": 0, "msg": "success", "data": data})


def create_app(data_dir: str | Path | None = None, public_url: str | None = None,
               block_time: float | None = None, *, chain_mode: str | None = None, rpc_url: str | None = None,
               rpc_transport: Any = None, relayer_key_file: str | Path | None = None,
               poll_interval: float | None = None, upstream_url: str | None = None,
               upstream_proxy: str | None = None, upstream_credentials: tuple[str, str] | None = None,
               upstream_transport: Any = None) -> FastAPI:
    port = env_int("GATEWAY_PORT", 4000)
    key_file = relayer_key_file or os.environ.get("HSK_RELAYER_KEY_FILE")
    cfg = GatewayConfig(
        data_dir=Path(data_dir or os.environ.get("GATEWAY_DATA_DIR") or Path.cwd() / "data"),
        public_url=(public_url or os.environ.get("GATEWAY_PUBLIC_URL") or f"http://localhost:{port}").rstrip("/"),
        block_time=block_time if block_time is not None else env_float("SANDBOX_BLOCK_TIME", 1.0),
        safe_depth=env_int("SANDBOX_SAFE_DEPTH", 3),
        final_depth=env_int("SANDBOX_FINAL_DEPTH", 6),
        chain_mode=(chain_mode or os.environ.get("CHAIN_MODE") or "simulated").strip().lower(),
        rpc_url=rpc_url or os.environ.get("HSK_RPC_URL") or None,
        explorer_url=os.environ.get("HSK_EXPLORER_URL") or None,
        relayer_key_file=Path(key_file) if key_file else None,
        faucet_cap=os.environ.get("CHAIN_FAUCET_AMOUNT", "1"),
        confirmations=os.environ.get("CHAIN_CONFIRMATIONS", "tags"),
        poll_interval=poll_interval if poll_interval is not None else env_float("CHAIN_POLL_INTERVAL", 1.5),
        rpc_transport=rpc_transport,
    )
    gw = Gateway(cfg)
    up_url = upstream_url or os.environ.get("HSP_UPSTREAM_URL") or None
    creds = upstream_credentials or (os.environ.get("HSP_APP_KEY"), os.environ.get("HSP_APP_SECRET"))
    up = Upstream(UpstreamConfig(url=up_url, proxy=upstream_proxy or os.environ.get("HSP_PROXY_URL") or None,
                                 app_key=creds[0], app_secret=creds[1], transport=upstream_transport,
                                 timeout=env_float("HSP_UPSTREAM_TIMEOUT", 20.0)), gw.db) if up_url else None
    if up and not gw.chain:
        log.warning("live bridge without CHAIN_MODE=hashkey-testnet: refunds and settlements stay on the simulated "
                    "chain while HSP pays on HashKey Chain")

    async def run(fn: Any, *args: Any) -> Any:
        """On-chain calls block on RPC: run them in a worker thread so the event loop keeps serving."""
        return await run_in_threadpool(fn, *args) if gw.chain else fn(*args)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        gw.start()
        yield
        await gw.stop()

    app = FastAPI(title="HSP Gateway Sandbox", version="2.3.0-sandbox", lifespan=lifespan)
    app.state.gw = gw
    app.state.upstream = up
    app.add_middleware(CORSMiddleware, allow_origins=["*"], allow_methods=["*"], allow_headers=["*"])

    @app.exception_handler(ApiError)
    async def _api_error(_: Request, e: ApiError) -> JSONResponse:
        return JSONResponse({"code": e.code, "msg": e.msg, "data": None}, status_code=e.http)

    @app.exception_handler(ChainError)
    async def _chain_error(_: Request, e: ChainError) -> JSONResponse:
        return JSONResponse({"code": 10005, "msg": f"HSK Chain: {e}", "data": None}, status_code=502)

    async def _json_body(request: Request) -> Any:
        raw = await request.body()
        if not raw:
            return None
        try:
            return json.loads(raw)
        except json.JSONDecodeError as e:
            raise bad("body must be JSON") from e

    async def _auth(request: Request, body: Any) -> dict:
        headers = {k.lower(): v for k, v in request.headers.items()}
        return gw.authenticate(request.method, request.url.path, request.url.query, headers, body)

    # ------------------------------------------------------------ live bridge (registered first: these win)
    if up:
        @app.get("/api/v1/payment/flow/{flow_id}")
        async def bridge_flow(flow_id: str) -> JSONResponse:
            return ok(await up.flow(flow_id))

        @app.api_route("/api/v1/{rest:path}", methods=["GET", "POST", "PUT", "PATCH", "DELETE"],
                       include_in_schema=False)
        async def bridge_api(request: Request) -> Response:
            return await up.forward(request)

    @app.get("/sandbox/upstream/check")
    async def upstream_check() -> JSONResponse:
        """Operator probe: egress IP seen through this gateway's egress, and what HSP answers to it."""
        if not up:
            raise ApiError(10003, "not a live bridge (set HSP_UPSTREAM_URL)", 404)
        return JSONResponse(await up.check())

    # ------------------------------------------------------------ merchant API
    @app.post("/api/v1/merchant/orders")
    async def create_order(request: Request) -> JSONResponse:
        body = await _json_body(request)
        m = await _auth(request, body)
        if not isinstance(body, dict):
            raise bad("JSON object body required")
        return ok(gw.create_order(m, body, reusable=False))

    @app.post("/api/v1/merchant/orders/reusable")
    async def create_reusable(request: Request) -> JSONResponse:
        body = await _json_body(request)
        m = await _auth(request, body)
        if not isinstance(body, dict):
            raise bad("JSON object body required")
        return ok(gw.create_order(m, body, reusable=True))

    @app.get("/api/v1/merchant/payments")
    async def payments(request: Request) -> JSONResponse:
        m = await _auth(request, None)
        q = request.query_params
        return ok(gw.query_payments(m["app_key"], cart_mandate_id=q.get("cart_mandate_id"),
                                    payment_request_id=q.get("payment_request_id"), flow_id=q.get("flow_id")))

    @app.get("/api/v1/merchant/payments/reusable")
    async def payments_reusable(request: Request) -> JSONResponse:
        m = await _auth(request, None)
        q = request.query_params
        if not q.get("cart_mandate_id"):
            raise bad("cart_mandate_id required")
        try:
            page = max(1, int(q.get("page", 1)))
            size = min(100, max(1, int(q.get("page_size", 20))))
        except ValueError as e:
            raise bad("page/page_size must be integers") from e
        return ok(gw.query_reusable(m["app_key"], q["cart_mandate_id"], page, size))

    # ------------------------------------------------------------ payment API
    @app.get("/api/v1/payment/flow/{flow_id}")
    async def flow_status(flow_id: str) -> JSONResponse:
        f = gw.flow(flow_id)
        if not f:
            raise ApiError(10003, "flow not found", 404)
        return ok(gw.flow_document(f))

    @app.get("/api/v1/payment/flow/{flow_id}/typed-data")
    async def flow_typed_data(flow_id: str, payer: str, method_index: int = 0) -> JSONResponse:
        f = gw.flow(flow_id)
        if not f:
            raise ApiError(10003, "flow not found", 404)
        try:
            payer = checksum(payer)
        except ValueError as e:
            raise bad("invalid payer address") from e
        return ok(build_payment_mandate(gw.flow_document(f, False), method_index, payer))

    @app.post("/api/v1/payment/pay-mandate")
    async def pay_mandate(request: Request) -> JSONResponse:
        body = await _json_body(request)
        if not isinstance(body, dict) or not body.get("flow_id") or not isinstance(body.get("payment_mandate"), dict):
            raise bad("flow_id and payment_mandate required")
        simulate = request.headers.get("x-sandbox-simulate") or body.get("simulate")
        return ok(await run(gw.submit_payment_mandate, body["flow_id"], body["payment_mandate"], simulate))

    # ------------------------------------------------------------ sandbox


    @app.post("/sandbox/merchants")
    async def sandbox_register(m: MerchantIn) -> JSONResponse:
        return ok(gw.register_merchant(m.merchant_name, m.public_key_pem, m.webhook_url, m.pay_to, m.replace))

    @app.get("/sandbox/merchants")
    async def sandbox_merchants() -> JSONResponse:
        return JSONResponse(gw.list_merchants())

    @app.get("/sandbox/merchants/{app_key}")
    async def sandbox_merchant(app_key: str) -> JSONResponse:
        m = gw.merchant(app_key)
        if not m:
            raise ApiError(50002, "App missing", 404)
        return JSONResponse(gw.merchant_public(m))

    @app.put("/sandbox/merchants/{app_key}")
    async def sandbox_merchant_update(app_key: str, patch: MerchantPatch) -> JSONResponse:
        return JSONResponse(gw.update_merchant(app_key, patch.webhook_url, patch.pay_to, patch.merchant_name))


    @app.post("/sandbox/faucet")
    async def faucet(f: FaucetIn) -> JSONResponse:
        return ok(await run(gw.faucet, f.address, f.network, f.token, f.amount))

    @app.get("/sandbox/balances/{address}")
    async def balances(address: str) -> JSONResponse:
        try:
            rows = await run(gw.balances, address)
        except ChainError as e:  # keep the shape callers expect; say why it is empty
            return JSONResponse({"address": address, "balances": [], "error": f"HSK Chain: {e}"})
        return JSONResponse({"address": address, "balances": rows})


    @app.post("/sandbox/chain/transfer")
    async def chain_transfer(t: TransferIn) -> JSONResponse:
        kind = t.kind if t.kind in ("transfer", "refund", "settlement", "payout") else "transfer"
        h = await run(gw.transfer_with_authorization, t.network, t.token, t.authorization, t.signature, t.memo, t.ref,
                      kind)
        out: dict[str, Any] = {"tx_hash": h}
        if gw.chain:
            out["explorer_url"] = gw.chain.tx_url(h)
        return ok(out)

    @app.get("/sandbox/chain/txs")
    async def chain_txs(limit: int = 50, address: str | None = None) -> JSONResponse:
        return JSONResponse(gw.recent_txs(min(limit, 500), address))

    @app.get("/sandbox/chain/txs/{tx_hash}")
    async def chain_tx(tx_hash: str) -> JSONResponse:
        t = gw.tx(tx_hash)
        if not t:
            raise ApiError(10003, "tx not found", 404)
        return JSONResponse(t)

    @app.get("/sandbox/chain/blocks")
    async def chain_blocks(limit: int = 20) -> JSONResponse:
        return JSONResponse(gw.recent_blocks(min(limit, 200)))

    @app.get("/sandbox/flows")
    async def sandbox_flows(limit: int = 50, app_key: str | None = None) -> JSONResponse:
        return JSONResponse(gw.recent_flows(min(limit, 500), app_key))

    @app.get("/sandbox/payments")
    async def sandbox_payments(limit: int = 50) -> JSONResponse:
        return JSONResponse(gw.recent_payments(min(limit, 500)))

    @app.get("/sandbox/webhooks")
    async def sandbox_webhooks(limit: int = 50) -> JSONResponse:
        return JSONResponse(gw.recent_webhooks(min(limit, 500)))

    @app.get("/sandbox/stats")
    async def sandbox_stats() -> JSONResponse:
        return JSONResponse(gw.stats())

    @app.get("/sandbox/info")
    async def sandbox_info() -> JSONResponse:
        chain = await run(lambda: gw.chain_info(balances=True))
        return JSONResponse({"mode": "live-bridge" if up else "sandbox", "spec": "HashKey Merchant API v2.3.0",
                             "public_url": cfg.public_url, "facilitator": gw.facilitator, "dev_wallet": gw.dev_wallet,
                             "head": gw.head, "block_time": cfg.block_time, "safe_depth": cfg.safe_depth,
                             "final_depth": cfg.final_depth, "chain": chain, "upstream": up.info() if up else None})


    @app.post("/sandbox/dev-wallet/pay")
    async def dev_pay(d: DevPayIn) -> JSONResponse:
        return ok(await run(gw.dev_wallet_pay, d.flow_id, d.method_index, d.simulate))

    @app.get("/healthz")
    async def healthz() -> dict:
        return {"ok": True, "head": gw.head, "chain": cfg.chain_mode, "upstream": up.url if up else None}

    # ------------------------------------------------------------ pages
    @app.get("/flow/{flow_id}", response_class=HTMLResponse)
    async def checkout(flow_id: str) -> HTMLResponse:
        html = (STATIC / "checkout.html").read_text(encoding="utf-8").replace("__FLOW_ID__", flow_id)
        return HTMLResponse(html)

    @app.get("/", response_class=HTMLResponse)
    async def explorer() -> HTMLResponse:
        return HTMLResponse((STATIC / "explorer.html").read_text(encoding="utf-8"))

    return app


def main() -> None:
    import uvicorn

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    port = env_int("GATEWAY_PORT", 4000)
    uvicorn.run(create_app(), host=os.environ.get("GATEWAY_HOST", "127.0.0.1"), port=port, log_level="warning")


if __name__ == "__main__":
    main()
