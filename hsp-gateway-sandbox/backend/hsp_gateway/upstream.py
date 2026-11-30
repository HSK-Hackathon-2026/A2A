"""Live HSP bridge: this gateway in front of the real HashKey Merchant gateway (HSP), with one fixed egress IP.

HashKey's QA and production gateways sit behind Cloudflare and admit allow-listed source IPs only; any other IP gets
Cloudflare's 403 block page. So every HSP call of the market leaves through this bridge, from one fixed public IP:
run the bridge on that host, or point HSP_PROXY_URL at an HTTP proxy that runs there.

    agent-market ─ HMAC / Payment Mandate ─▶ bridge ─(HSP_PROXY_URL)─▶ HSP_UPSTREAM_URL /api/v1/merchant/*
                                                                                        /api/v1/payment/*
    guard refunds · settlements ─ EIP-3009 ─▶ bridge /sandbox/chain/transfer ─▶ HashKey Chain (own relayer)

* Requests go upstream byte for byte (path, raw query, body, X-App-Key / X-Signature / X-Timestamp / X-Nonce), so the
  merchant's HMAC signatures stay valid. Sandbox-only headers never leave.
* A Cloudflare block page comes back as a JSON error that says what to allow-list, not as HTML.
* The official docs publish the merchant API only. The payer-side flow lookup therefore does not rely on the
  upstream's undocumented response: the bridge keeps the Cart Mandate of every order it forwarded, derives the
  payment options itself, and reads the flow's payments through the documented merchant query API
  (HSP_APP_KEY / HSP_APP_SECRET).
* HSP has no refund or payout API: treasury transfers stay on this gateway's relayer (CHAIN_MODE=hashkey-testnet).
"""
from __future__ import annotations

import json
import logging
import secrets
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlencode, urlsplit, urlunsplit

import httpx
from hspkit.canonical import hash_canonical
from hspkit.db import Database, dumps, loads
from hspkit.hmac_auth import sign_headers
from hspkit.merchant import flow_id_from_url
from hspkit.util import iso_now, now, parse_iso
from starlette.requests import Request
from starlette.responses import Response

from .core import ApiError, cart_options

log = logging.getLogger("hsp_gateway.upstream")

ENVIRONMENTS = {
    "qa": "https://merchant-qa.hashkeymerchant.com",  # testnet tokens (HashKey Chain testnet, Sepolia, …)
    "stg": "https://merchant-stg.hashkeymerchant.com",  # mainnet tokens only
    "prod": "https://hsp.hashkey.com",  # mainnet tokens only
}
EGRESS_IP_URL = "https://api.ipify.org"
ORDER_PATHS = ("/api/v1/merchant/orders", "/api/v1/merchant/orders/reusable")
# never sent upstream: hop-by-hop, recomputed by httpx, browser-only, or sandbox-only
DROP_HEADERS = frozenset({
    "host", "content-length", "connection", "keep-alive", "proxy-authorization", "proxy-connection", "te",
    "trailer", "transfer-encoding", "upgrade", "accept-encoding", "cookie", "origin", "referer", "x-sandbox-simulate",
})
SCHEMA = """CREATE TABLE IF NOT EXISTS upstream_flows (
  flow_id TEXT PRIMARY KEY,
  app_key TEXT,
  cart_mandate_id TEXT,
  payment_request_id TEXT,
  multi_pay INTEGER DEFAULT 0,
  contents TEXT NOT NULL,
  merchant_authorization TEXT NOT NULL,
  redirect_url TEXT,
  payment_url TEXT,
  created_at TEXT
)"""


def resolve_upstream(url: str) -> str:
    """``qa`` / ``stg`` / ``prod`` or a full URL → base URL. The official base path is https://{host}/api/v1."""
    u = ENVIRONMENTS.get(url.strip().lower(), url.strip()).rstrip("/")
    u = u.removesuffix("/api/v1")
    p = urlsplit(u)
    if p.scheme not in ("http", "https") or not p.netloc:
        raise ValueError(f"HSP_UPSTREAM_URL must be qa, stg, prod or an http(s) URL, got {url!r}")
    if p.path not in ("", "/"):
        raise ValueError("HSP_UPSTREAM_URL must be the host root: request paths are HMAC-signed as /api/v1/…")
    return u


def mask_secret_url(url: str | None) -> str | None:
    """http://user:pw@1.2.3.4:3128 → http://user:***@1.2.3.4:3128: proxy passwords never reach logs or pages."""
    if not url:
        return None
    p = urlsplit(url)
    if p.password is None:
        return url
    host = (p.hostname or "") + (f":{p.port}" if p.port else "")
    return urlunsplit((p.scheme, f"{p.username}:***@{host}", p.path, p.query, p.fragment))


def is_cloudflare_block(r: httpx.Response) -> bool:
    return (r.status_code == 403 and "text/html" in r.headers.get("content-type", "")
            and ("cloudflare" in r.headers.get("server", "").lower() or "cf-ray" in r.headers))


def classify(r: httpx.Response) -> dict[str, Any]:
    """What one HSP response says about access from the calling IP and, for a signed request, the credentials."""
    if is_cloudflare_block(r):
        return {"state": "blocked", "http": r.status_code, "cf_ray": r.headers.get("cf-ray"),
                "detail": "Cloudflare blocked the source IP (not allow-listed)"}
    try:
        body = r.json()
    except ValueError:
        return {"state": "unexpected", "http": r.status_code,
                "detail": f"non-JSON response ({r.headers.get('content-type', '?')})"}
    code = body.get("code") if isinstance(body, dict) else None
    out = {"http": r.status_code, "code": code, "msg": body.get("msg") if isinstance(body, dict) else None}
    if code in (0, 10003):  # 10003: authenticated, the probe id just does not exist
        return {"state": "authenticated", **out, "detail": "HSP app layer reached, HMAC accepted"}
    if code == 10002:
        return {"state": "unauthorized", **out, "detail": "HSP app layer reached, HMAC missing or rejected"}
    if code in (50002, 50003, 10006):
        return {"state": "forbidden", **out, "detail": "HSP app layer reached, app key unknown or not permitted"}
    return {"state": "reachable", **out, "detail": "HSP app layer reached"}


def _client(proxy: str | None, transport: Any, timeout: float) -> httpx.AsyncClient:
    """Without ``proxy``, httpx still honours HTTPS_PROXY / NO_PROXY from the environment."""
    if transport is not None:
        return httpx.AsyncClient(transport=transport, timeout=timeout)
    return httpx.AsyncClient(proxy=proxy or None, timeout=timeout)


async def probe_access(base_url: str, *, proxy: str | None = None, credentials: tuple[str, str] | None = None,
                       transport: Any = None, timeout: float = 20.0,
                       egress_url: str | None = EGRESS_IP_URL) -> dict[str, Any]:
    """Read-only access check from this host, through ``proxy`` when given (the same egress the bridge uses).

    Reports the egress IP that HSP sees, the unauthenticated answer (Cloudflare block or the HSP app layer) and,
    with credentials, whether HMAC authentication passes. It sends GET /api/v1/merchant/payments with a random id only.
    """
    base = resolve_upstream(base_url)
    out: dict[str, Any] = {"upstream": base, "proxy": mask_secret_url(proxy)}
    path = "/api/v1/merchant/payments"
    query = urlencode({"payment_request_id": f"bridge-probe-{secrets.token_hex(6)}"})
    async with _client(proxy, transport, timeout) as c:
        if egress_url:
            try:
                out["egress_ip"] = (await c.get(egress_url)).text.strip()
            except httpx.HTTPError as e:
                out["egress_ip_error"] = str(e) or type(e).__name__
        try:
            out["unauthenticated"] = classify(await c.get(f"{base}{path}?{query}"))
        except httpx.HTTPError as e:
            out["unauthenticated"] = {"state": "unreachable", "detail": str(e) or type(e).__name__}
        if credentials and out["unauthenticated"]["state"] not in ("blocked", "unreachable"):
            headers = sign_headers(credentials[0], credentials[1], "GET", path, query)
            try:
                out["authenticated"] = classify(await c.get(f"{base}{path}?{query}", headers=headers))
            except httpx.HTTPError as e:
                out["authenticated"] = {"state": "unreachable", "detail": str(e) or type(e).__name__}
    reachable = out["unauthenticated"]["state"] not in ("blocked", "unreachable", "unexpected")
    out["reachable"] = reachable
    out["ok"] = reachable and (not credentials or (out.get("authenticated") or {}).get("state") == "authenticated")
    return out


@dataclass
class UpstreamConfig:
    url: str
    proxy: str | None = None
    app_key: str | None = None
    app_secret: str | None = None
    timeout: float = 20.0
    transport: Any = None  # tests: an httpx transport in place of the network (the proxy is then not used)


class Upstream:
    def __init__(self, cfg: UpstreamConfig, db: Database) -> None:
        self.cfg = cfg
        self.url = resolve_upstream(cfg.url)
        self.db = db
        db.execute(SCHEMA)
        self.counters: dict[str, int] = {"forwarded": 0, "blocked": 0, "unreachable": 0}
        self.last: dict[str, Any] | None = None

    @property
    def credentials(self) -> tuple[str, str] | None:
        return (self.cfg.app_key, self.cfg.app_secret) if self.cfg.app_key and self.cfg.app_secret else None

    def info(self) -> dict[str, Any]:
        return {"url": self.url, "proxy": mask_secret_url(self.cfg.proxy), "payments_query": bool(self.credentials),
                "counters": dict(self.counters), "last": self.last,
                "flows": self.db.scalar("SELECT COUNT(*) FROM upstream_flows")}

    async def check(self) -> dict[str, Any]:
        return await probe_access(self.url, proxy=self.cfg.proxy, credentials=self.credentials,
                                  transport=self.cfg.transport, timeout=self.cfg.timeout)

    # ------------------------------------------------------------------ forwarding
    async def send(self, method: str, path: str, query: str = "", *, headers: dict[str, str] | None = None,
                   content: bytes | None = None) -> httpx.Response:
        url = self.url + path + (f"?{query}" if query else "")
        try:
            async with _client(self.cfg.proxy, self.cfg.transport, self.cfg.timeout) as c:
                r = await c.request(method, url, headers=headers, content=content)
        except httpx.HTTPError as e:
            self._note("unreachable", method, path, str(e) or type(e).__name__)
            raise ApiError(10005, f"HSP upstream unreachable ({self.url}): {e or type(e).__name__}", 502) from e
        if is_cloudflare_block(r):
            self._note("blocked", method, path, f"cf-ray {r.headers.get('cf-ray', '-')}")
            raise ApiError(10006, f"HSP upstream {urlsplit(self.url).hostname} blocked this request at Cloudflare: "
                                  "the egress IP is not allow-listed. Register this gateway's egress IP with HashKey, "
                                  "or set HSP_PROXY_URL to a proxy on the allow-listed host "
                                  "(check with GET /sandbox/upstream/check)", 403)
        self._note("forwarded", method, path, r.status_code)
        return r

    async def forward(self, request: Request) -> Response:
        """Relay one HSP API request as is and return HSP's answer as is."""
        body = await request.body()
        headers = {k: v for k, v in request.headers.items() if k.lower() not in DROP_HEADERS}
        r = await self.send(request.method, request.url.path, request.url.query, headers=headers, content=body or None)
        if request.method == "POST" and request.url.path in ORDER_PATHS and r.status_code < 400:
            self._remember_order(request.headers.get("x-app-key"), body, r)
        keep = {k: v for k, v in r.headers.items() if k.lower() in ("retry-after", "x-request-id")}
        return Response(r.content, status_code=r.status_code, media_type=r.headers.get("content-type"), headers=keep)

    def _note(self, result: str, method: str, path: str, detail: Any) -> None:
        self.counters[result] = self.counters.get(result, 0) + 1
        self.last = {"at": iso_now(), "result": result, "request": f"{method} {path}", "detail": detail}
        if result != "forwarded":
            log.warning("HSP upstream %s: %s %s (%s)", result, method, path, detail)

    def _remember_order(self, app_key: str | None, raw: bytes, r: httpx.Response) -> None:
        try:
            req, res = json.loads(raw), r.json()
            if res.get("code") != 0:
                return
            data, cm = res.get("data") or {}, req["cart_mandate"]
            contents = cm["contents"]
            flow_id = data.get("flow_id") or flow_id_from_url(data.get("payment_url") or "")
        except (ValueError, KeyError, TypeError, AttributeError):
            return
        if flow_id:
            self.db.insert("upstream_flows", {
                "flow_id": flow_id, "app_key": app_key, "cart_mandate_id": contents.get("id"),
                "payment_request_id": data.get("payment_request_id"), "multi_pay": int(bool(data.get("multi_pay"))),
                "contents": dumps(contents), "merchant_authorization": cm.get("merchant_authorization") or "",
                "redirect_url": req.get("redirect_url"), "payment_url": data.get("payment_url"),
                "created_at": iso_now()}, or_replace=True)

    # ------------------------------------------------------------------ payer side
    async def flow(self, flow_id: str, *, source: str = "auto") -> dict[str, Any]:
        """Flow document for the payer side (the guard): Cart Mandate, payment options and payments.

        The Cart Mandate comes from the upstream's flow document when it has one, else from the order this bridge
        forwarded (``source="orders"`` always uses the latter). Options are derived from the Cart Mandate and the
        payments are read through the documented merchant query API, so the document has the sandbox's shape.
        """
        up = await self._upstream_flow(flow_id) if source == "auto" else None
        row = self.db.one("SELECT * FROM upstream_flows WHERE flow_id = ?", (flow_id,))
        if up is None and row is None:
            raise ApiError(10003, "flow not found (create orders through this bridge)", 404)
        doc: dict[str, Any] = {}
        if row:
            doc = {"flow_id": flow_id, "multi_pay": bool(row["multi_pay"]), "app_key": row["app_key"],
                   "cart_mandate": {"contents": loads(row["contents"], {}),
                                    "merchant_authorization": row["merchant_authorization"]},
                   "redirect_url": row["redirect_url"], "payment_url": row["payment_url"],
                   "created_at": row["created_at"]}
        if up:
            doc.update({k: v for k, v in up.items() if k not in ("options", "payments")})
        contents = doc["cart_mandate"]["contents"]
        exp = parse_iso(contents.get("cart_expiry"))
        doc.setdefault("merchant_name", contents.get("merchant_name"))
        doc.setdefault("cart_expiry", contents.get("cart_expiry"))
        doc.setdefault("facilitator", None)  # Permit2 spender: only the upstream knows it (EIP-3009 needs none)
        doc["cart_hash"] = hash_canonical(contents)
        doc["expired"] = bool(exp and exp <= now())
        doc["options"] = cart_options(contents)
        if self.credentials:
            doc["payments"] = await self.payments(flow_id, multi=bool(doc.get("multi_pay")))
        else:
            doc["payments"] = list((up or {}).get("payments") or [])
        doc["status"] = (doc["payments"][-1].get("status") if doc["payments"] else None) or doc.get("status") \
            or "payment-required"
        doc["source"] = "upstream" if up else "bridge"
        return doc

    async def _upstream_flow(self, flow_id: str) -> dict[str, Any] | None:
        r = await self.send("GET", f"/api/v1/payment/flow/{flow_id}")
        try:
            body = r.json()
        except ValueError:
            return None
        data = body.get("data") if isinstance(body, dict) and body.get("code") == 0 else None
        cm = data.get("cart_mandate") if isinstance(data, dict) else None
        if not isinstance(cm, dict) or not isinstance(cm.get("contents"), dict) or not cm.get("merchant_authorization"):
            return None
        return {**data, "flow_id": flow_id}

    async def payments(self, flow_id: str, *, multi: bool = False) -> list[dict[str, Any]]:
        """A flow's payment records via the documented merchant query API, oldest first."""
        if not self.credentials:
            return []
        if multi:
            path, query = "/api/v1/merchant/payments/reusable", urlencode({"flow_id": flow_id, "page": 1,
                                                                            "page_size": 100})
        else:
            path, query = "/api/v1/merchant/payments", urlencode({"flow_id": flow_id})
        key, secret = self.credentials
        r = await self.send("GET", path, query, headers=sign_headers(key, secret, "GET", path, query))
        try:
            body = r.json()
        except ValueError:
            return []
        if not isinstance(body, dict) or body.get("code") != 0:
            if isinstance(body, dict) and body.get("code") != 10003:  # 10003: nothing paid yet
                log.warning("HSP payment query for flow %s failed: %s %s", flow_id, body.get("code"), body.get("msg"))
            return []
        data = body.get("data")
        rows = (data.get("list") or [] if isinstance(data, dict) and "list" in data
                else data if isinstance(data, list) else [data] if isinstance(data, dict) and data else [])
        return sorted((p for p in rows if isinstance(p, dict)), key=lambda p: p.get("created_at") or "")
