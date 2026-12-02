"""Gateway sandbox core: order validation, payment-mandate execution, chain (simulated or HashKey Chain), webhooks.

``chain_mode="simulated"`` (default) keeps balances and blocks in SQLite. ``chain_mode="hashkey-testnet"`` relays the
payer's EIP-3009 authorization to the real USDC contract on HashKey Chain testnet (see ``onchain.py``).
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import secrets
import threading
import time
import uuid
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx
from eth_utils import is_address
from hspkit import es256k
from hspkit.canonical import amounts_equal, fmt_amount, from_units, hash_canonical, to_decimal, to_units
from hspkit.db import Database, dumps, loads
from hspkit.hmac_auth import MAX_SKEW_SECONDS, body_hash, build_message, hmac_hex, safe_equal, sign_webhook
from hspkit.mandate import (
    MandateError,
    attach_signature,
    build_payment_mandate,
    checksum,
    new_wallet,
    recover_typed_data,
    sign_typed_data,
    verify_payment_mandate,
)
from hspkit.merchant import STATUS_FLOW, amount_due
from hspkit.networks import TOKENS, X402_METHOD, find_token, find_token_by_contract
from hspkit.util import iso, iso_now, now, parse_iso

from .onchain import (
    CHAINS,
    ChainClient,
    ChainConfig,
    ChainError,
    erc20_transfer_data,
    load_relayer_key,
    transfer_with_authorization_data,
)
from .store import SCHEMA

log = logging.getLogger("hsp_gateway")


class ApiError(Exception):
    def __init__(self, code: int, msg: str, http: int = 400):
        super().__init__(msg)
        self.code = code
        self.msg = msg
        self.http = http


def bad(msg: str) -> ApiError:
    return ApiError(10001, msg, 400)


@dataclass
class GatewayConfig:
    data_dir: Path
    public_url: str = "http://localhost:4000"
    block_time: float = 1.0
    safe_depth: int = 3
    final_depth: int = 6
    webhook_base_delay: float = 1.0
    webhook_max_retries: int = 6
    dev_wallet_funding: str = "1000"
    # ---- on-chain mode (CHAIN_MODE=hashkey-testnet); "simulated" keeps everything in SQLite
    chain_mode: str = "simulated"
    rpc_url: str | None = None
    explorer_url: str | None = None
    relayer_key_file: Path | None = None
    faucet_cap: str = "1"            # on-chain faucet: max tokens per request, sent from the relayer ("0" = off)
    confirmations: str = "tags"      # on-chain: "tags" (RPC safe/finalized heads) or "depth" (safe_depth/final_depth)
    poll_interval: float = 1.5
    tx_timeout_sec: int = 600
    rpc_transport: Any = None        # tests: httpx transport serving a fake JSON-RPC


def _norm_method(m: str) -> str:
    return (m or "").strip().rstrip("/")


def cart_options(contents: dict[str, Any]) -> list[dict[str, Any]]:
    """Payment options of a Cart Mandate (one per method_data entry), as the payer side needs them."""
    out = []
    for i, md in enumerate(contents["payment_request"]["method_data"]):
        d = md["data"]
        tok = find_token(d["network"], d["coin"])
        if not tok:
            raise bad(f"method_data[{i}]: unsupported token {d.get('coin')} on {d.get('network')}")
        out.append({"index": i, "network": tok.network, "chain_id": tok.chain_id, "caip2": tok.caip2,
                    "coin": tok.coin, "contract": checksum(tok.contract), "decimals": tok.decimals,
                    "protocol": tok.protocol, "pay_to": checksum(d["pay_to"]), "amount_due": amount_due(contents, i),
                    "eip712": {"name": tok.eip712_name, "version": tok.eip712_version}})
    return out


class Gateway:
    def __init__(self, cfg: GatewayConfig):
        self.cfg = cfg
        cfg.data_dir.mkdir(parents=True, exist_ok=True)
        self.chain: ChainClient | None = None
        if cfg.chain_mode != "simulated":
            chain_cfg = ChainConfig.for_network(cfg.chain_mode, rpc_url=cfg.rpc_url, explorer_url=cfg.explorer_url)
            # a separate DB per chain so simulated balances/txs never mix with real ones
            self.db = Database(cfg.data_dir / f"gateway-{cfg.chain_mode}.db", SCHEMA)
            key = load_relayer_key(cfg.relayer_key_file)
            self.chain = ChainClient(chain_cfg, key, transport=cfg.rpc_transport)
            self.facilitator_key, self.facilitator = key, self.chain.address
        else:
            self.db = Database(cfg.data_dir / "gateway.db", SCHEMA)
            self.facilitator_key, self.facilitator = self._key("facilitator")
        self.dev_key, self.dev_wallet = self._key("dev_wallet")
        self._tasks: list[asyncio.Task] = []
        self.lock = threading.RLock()
        self._http: httpx.AsyncClient | None = None
        self._chain_head = 0
        self._safe_head: int | None = None
        self._final_head: int | None = None
        self._tags_at = 0.0
        self._chain_error: str | None = None
        self._balance_cache: dict[tuple[str, str], tuple[float, int]] = {}
        self._relayer_cache: tuple[float, dict[str, Any]] | None = None
        if not self.chain and self.db.scalar("SELECT COUNT(*) FROM chain_blocks") == 0:
            self.db.insert("chain_blocks", {"number": 0, "hash": "0x" + "00" * 32, "parent_hash": None,
                                            "timestamp": iso_now(), "tx_count": 0})
            for coin in ("USDC", "USDT"):
                tok = find_token("hashkey-testnet", coin)
                assert tok
                self.mint(self.dev_wallet, tok.network, tok.coin, cfg.dev_wallet_funding, memo="dev wallet genesis",
                          instant=True)

    # ---------------------------------------------------------------- helpers
    def _key(self, name: str) -> tuple[str, str]:
        row = self.db.one("SELECT v FROM kv WHERE k = ?", (f"key:{name}",))
        if row:
            d = json.loads(row["v"])
            return d["key"], d["address"]
        key, addr = new_wallet()
        self.db.insert("kv", {"k": f"key:{name}", "v": json.dumps({"key": key, "address": addr})})
        return key, addr

    @property
    def head(self) -> int:
        if self.chain:
            return self._chain_head
        return int(self.db.scalar("SELECT MAX(number) FROM chain_blocks") or 0)

    # ---------------------------------------------------------------- merchants
    def register_merchant(self, name: str, public_key_pem: str, webhook_url: str | None,
                          pay_to: list[str] | None, replace: bool = False) -> dict[str, Any]:
        if not name or not name.strip():
            raise bad("merchant_name required")
        try:
            es256k._load_public(public_key_pem)  # noqa: SLF001
        except Exception as e:  # noqa: BLE001
            raise bad(f"public_key_pem must be a secp256k1 public key: {e}") from e
        addrs = []
        for a in pay_to or []:
            if not is_address(a):
                raise bad(f"invalid pay_to address {a}")
            addrs.append(checksum(a))
        existing = self.db.one("SELECT app_key FROM merchants WHERE merchant_name = ?", (name,))
        if existing:
            if not replace:
                raise ApiError(50001, "App name exists", 409)
            # sandbox only: rotate credentials but keep app_key so earlier flows stay queryable
            secret = secrets.token_hex(32)
            self.db.update("merchants", "app_key", existing["app_key"], {
                "app_secret": secret, "public_key_pem": public_key_pem, "webhook_url": webhook_url,
                "pay_to": dumps(addrs), "enabled": 1})
            return {"app_key": existing["app_key"], "app_secret": secret, "rotated": True}
        app_key = "ak_" + secrets.token_hex(8)
        app_secret = secrets.token_hex(32)
        self.db.insert("merchants", {"app_key": app_key, "app_secret": app_secret, "merchant_name": name,
                                     "public_key_pem": public_key_pem, "webhook_url": webhook_url,
                                     "pay_to": dumps(addrs), "created_at": iso_now()})
        return {"app_key": app_key, "app_secret": app_secret}

    def merchant(self, app_key: str) -> dict[str, Any] | None:
        m = self.db.one("SELECT * FROM merchants WHERE app_key = ?", (app_key,))
        if m:
            m["pay_to"] = loads(m["pay_to"], [])
        return m

    def merchant_public(self, m: dict[str, Any]) -> dict[str, Any]:
        return {"app_key": m["app_key"], "merchant_name": m["merchant_name"], "public_key_pem": m["public_key_pem"],
                "webhook_url": m["webhook_url"], "pay_to": m["pay_to"], "created_at": m["created_at"],
                "enabled": bool(m["enabled"])}

    def list_merchants(self) -> list[dict[str, Any]]:
        rows = self.db.query("SELECT * FROM merchants ORDER BY created_at")
        for r in rows:
            r["pay_to"] = loads(r["pay_to"], [])
        return [self.merchant_public(r) for r in rows]

    def update_merchant(self, app_key: str, webhook_url: str | None = None, pay_to: list[str] | None = None,
                        merchant_name: str | None = None) -> dict:
        m = self.merchant(app_key)
        if not m:
            raise ApiError(50002, "App missing", 404)
        upd: dict[str, Any] = {}
        if webhook_url is not None:
            upd["webhook_url"] = webhook_url
        if pay_to is not None:
            upd["pay_to"] = dumps([checksum(a) for a in pay_to])
        if merchant_name is not None and merchant_name != m["merchant_name"]:
            # sandbox rename: the app_key, credentials and earlier flows stay; earlier Cart Mandates keep the name
            # they were signed with
            name = merchant_name.strip()
            if not name:
                raise bad("merchant_name required")
            if self.db.one("SELECT 1 FROM merchants WHERE merchant_name = ? AND app_key != ?", (name, app_key)):
                raise ApiError(50001, "App name exists", 409)
            upd["merchant_name"] = name
        if upd:
            self.db.update("merchants", "app_key", app_key, upd)
        return self.merchant_public(self.merchant(app_key))  # type: ignore[arg-type]

    # ---------------------------------------------------------------- HMAC
    def authenticate(self, method: str, path: str, query: str, headers: dict[str, str], body: Any | None) -> dict:
        app_key = headers.get("x-app-key")
        sig = headers.get("x-signature")
        ts = headers.get("x-timestamp")
        nonce = headers.get("x-nonce")
        if not (app_key and sig and ts and nonce):
            raise ApiError(10002, "missing authentication headers", 401)
        m = self.merchant(app_key)
        if not m or not m["enabled"]:
            raise ApiError(10002, "unknown app_key", 401)
        try:
            ts_i = int(ts)
        except ValueError as e:
            raise ApiError(10002, "invalid timestamp", 401) from e
        if abs(int(time.time()) - ts_i) > MAX_SKEW_SECONDS:
            raise ApiError(10002, "timestamp outside allowed window", 401)
        if not (8 <= len(nonce) <= 64):
            raise ApiError(10002, "invalid nonce", 401)
        expected = hmac_hex(m["app_secret"], build_message(method, path, query, body_hash(body), ts, nonce))
        if not safe_equal(expected, sig):
            raise ApiError(10002, "signature mismatch", 401)
        self.db.execute("DELETE FROM nonces WHERE ts < ?", (int(time.time()) - 2 * MAX_SKEW_SECONDS,))
        try:
            self.db.insert("nonces", {"app_key": app_key, "nonce": nonce, "ts": ts_i})
        except Exception as e:  # sqlite IntegrityError
            raise ApiError(10002, "nonce already used", 401) from e
        return m

    # ---------------------------------------------------------------- orders
    def _validate_cart(self, m: dict[str, Any], body: dict[str, Any]) -> tuple[dict, str, dict]:
        cm = body.get("cart_mandate")
        if not isinstance(cm, dict):
            raise bad("cart_mandate required")
        contents = cm.get("contents")
        jwt = cm.get("merchant_authorization")
        if not isinstance(contents, dict) or not isinstance(jwt, str):
            raise bad("cart_mandate.contents and merchant_authorization required")
        for k in ("id", "payment_request", "cart_expiry", "merchant_name"):
            if not contents.get(k):
                raise bad(f"contents.{k} required")
        if not isinstance(contents.get("user_cart_confirmation_required"), bool):
            raise bad("contents.user_cart_confirmation_required must be bool")
        pr = contents["payment_request"]
        methods = pr.get("method_data")
        details = pr.get("details")
        if not isinstance(methods, list) or not methods:
            raise bad("payment_request.method_data required")
        if not isinstance(details, dict) or not details.get("id"):
            raise bad("details.id required")
        for i, md in enumerate(methods):
            if _norm_method(md.get("supported_methods")) != _norm_method(X402_METHOD):
                raise bad(f"method_data[{i}].supported_methods must be {X402_METHOD}")
            d = md.get("data") or {}
            if d.get("x402Version") != 2:
                raise bad(f"method_data[{i}].data.x402Version must be 2")
            tok = find_token(str(d.get("network")), str(d.get("coin")))
            if tok is None:
                raise bad(f"method_data[{i}]: unsupported network/coin {d.get('network')}/{d.get('coin')}")
            if int(d.get("chain_id", -1)) != tok.chain_id:
                raise bad(f"method_data[{i}].chain_id mismatch")
            if str(d.get("contract_address", "")).lower() != tok.contract.lower():
                raise bad(f"method_data[{i}].contract_address mismatch")
            if not is_address(str(d.get("pay_to", ""))):
                raise bad(f"method_data[{i}].pay_to invalid")
            if m["pay_to"] and checksum(d["pay_to"]) not in m["pay_to"]:
                raise bad(f"method_data[{i}].pay_to is not registered for this merchant")
        total = details.get("total") or {}
        amt = total.get("amount") or {}
        if amt.get("currency") != "USD":
            raise bad("details.total currency must be USD")
        try:
            total_v = to_decimal(amt.get("value"))
        except ValueError as e:
            raise bad("details.total value invalid") from e
        if total_v <= 0:
            raise bad("details.total must be > 0")
        items = details.get("display_items") or []
        if items:
            s = Decimal(0)
            for it in items:
                a = it.get("amount") or {}
                if a.get("currency") != "USD":
                    raise bad("display_items currency must be USD")
                s += to_decimal(a.get("value"))
            if s != total_v:
                raise bad(f"sum(display_items)={s} != total={total_v}")
        matched: set[int] = set()
        for j, mod in enumerate(details.get("modifiers") or []):
            sm = _norm_method(mod.get("supported_methods"))
            if sm != _norm_method(X402_METHOD):
                raise bad(f"modifiers[{j}].supported_methods unsupported")
            adds = mod.get("additional_display_items")
            if not isinstance(adds, list) or not adds:
                raise bad(f"modifiers[{j}].additional_display_items must be non-empty")
            extra = Decimal(0)
            for a in adds:
                am = a.get("amount") or {}
                if am.get("currency") != "USD":
                    raise bad("additional_display_items currency must be USD")
                extra += to_decimal(am.get("value"))
            if mod.get("total") is not None:
                mt = mod["total"].get("amount") or {}
                if mt.get("currency") != "USD":
                    raise bad("modifier total currency must be USD")
                mv = to_decimal(mt.get("value"))
                if mv <= 0 or mv != total_v + extra:
                    raise bad(f"modifiers[{j}].total must equal details.total + additional items")
            idx = (mod.get("data") or {}).get("method_data_indexes")
            targets = list(range(len(methods))) if idx is None else idx
            for ix in targets:
                if not isinstance(ix, int) or ix < 0 or ix >= len(methods):
                    raise bad(f"modifiers[{j}].method_data_indexes out of range")
                if ix in matched:
                    raise bad(f"method_data index {ix} matched by two modifiers")
                matched.add(ix)
        exp = parse_iso(contents["cart_expiry"])
        if exp is None or exp <= now():
            raise bad("cart_expiry must be a future RFC 3339 time")
        cart_hash = hash_canonical(contents)
        try:
            claims = es256k.verify_jwt(jwt, m["public_key_pem"])
        except es256k.JwtError as e:
            raise ApiError(10002, f"merchant_authorization invalid: {e}", 401) from e
        if claims.get("cart_hash") != cart_hash:
            raise ApiError(10002, "merchant_authorization cart_hash mismatch", 401)
        for c in ("iss", "sub", "iat", "exp", "jti"):
            if c not in claims:
                raise ApiError(10002, f"merchant_authorization missing claim {c}", 401)
        return contents, cart_hash, claims

    def _options(self, contents: dict[str, Any]) -> list[dict[str, Any]]:
        return cart_options(contents)

    def create_order(self, m: dict[str, Any], body: dict[str, Any], reusable: bool) -> dict[str, Any]:
        with self.lock:
            return self._create_order(m, body, reusable)

    def _create_order(self, m: dict[str, Any], body: dict[str, Any], reusable: bool) -> dict[str, Any]:
        contents, cart_hash, claims = self._validate_cart(m, body)
        cid = contents["id"]
        prid = contents["payment_request"]["details"]["id"]
        if self.db.one("SELECT 1 FROM flows WHERE app_key = ? AND cart_mandate_id = ?", (m["app_key"], cid)):
            raise ApiError(40001, "cart_mandate_id already used (invalid mandate state)", 400)
        if self.db.one("SELECT 1 FROM flows WHERE app_key = ? AND payment_request_id = ?", (m["app_key"], prid)):
            raise ApiError(10004, "duplicate payment_request_id", 409)
        flow_id = str(uuid.uuid4())
        self.db.insert("flows", {
            "flow_id": flow_id, "app_key": m["app_key"], "merchant_name": contents["merchant_name"],
            "kind": "reusable" if reusable else "one_time", "cart_mandate_id": cid, "payment_request_id": prid,
            "contents": dumps(contents), "merchant_authorization": body["cart_mandate"]["merchant_authorization"],
            "jwt_claims": dumps(claims), "cart_hash": cart_hash, "cart_expiry": contents["cart_expiry"],
            "redirect_url": body.get("redirect_url"), "options": dumps(self._options(contents)),
            "status": "payment-required", "created_at": iso_now(), "updated_at": iso_now(),
        })
        return {"payment_request_id": prid, "payment_url": f"{self.cfg.public_url}/flow/{flow_id}",
                "multi_pay": reusable, "flow_id": flow_id}

    def flow(self, flow_id: str) -> dict[str, Any] | None:
        f = self.db.one("SELECT * FROM flows WHERE flow_id = ?", (flow_id,))
        if not f:
            return None
        f["contents"] = loads(f["contents"])
        f["options"] = loads(f["options"])
        f["jwt_claims"] = loads(f["jwt_claims"], {})
        return f

    def flow_document(self, f: dict[str, Any], include_payments: bool = True) -> dict[str, Any]:
        exp = parse_iso(f["cart_expiry"])
        doc = {
            "flow_id": f["flow_id"], "status": f["status"], "multi_pay": f["kind"] == "reusable",
            "merchant_name": f["merchant_name"], "app_key": f["app_key"],
            "cart_mandate": {"contents": f["contents"], "merchant_authorization": f["merchant_authorization"]},
            "cart_hash": f["cart_hash"], "cart_expiry": f["cart_expiry"],
            "expired": bool(exp and exp <= now()), "redirect_url": f["redirect_url"],
            "options": f["options"], "facilitator": self.facilitator, "created_at": f["created_at"],
            "payment_url": f"{self.cfg.public_url}/flow/{f['flow_id']}",
        }
        if include_payments:
            doc["payments"] = [self.payment_item(p) for p in self.db.query(
                "SELECT * FROM payments WHERE flow_id = ? ORDER BY created_at", (f["flow_id"],))]
        return doc

    # ---------------------------------------------------------------- payments
    def payment_item(self, p: dict[str, Any]) -> dict[str, Any]:
        item = self._payment_item(p)
        if self.chain and p.get("tx_hash") and not p.get("simulate"):
            item["tx_explorer_url"] = self.chain.tx_url(p["tx_hash"])
        return item

    def _payment_item(self, p: dict[str, Any]) -> dict[str, Any]:
        tok = find_token(p["network"], p["token"]) if p.get("network") else None
        return {
            "app_key": p["app_key"], "base_fee": "0.00", "broadcast_at": p.get("broadcast_at"),
            "chain": f"eip155:{p['chain_id']}" if p.get("chain_id") else None,
            "completed_at": p.get("completed_at"), "content_id": p["cart_mandate_id"],
            "created_at": p.get("created_at"), "deadline_time": p.get("deadline_time"),
            "extra_protocol": p.get("protocol"), "flow_id": p["flow_id"], "gas_fee": "0.00",
            "gas_fee_advanced": True, "gas_fee_amount": "0.000021", "gas_limit": 100000,
            "included_at": p.get("included_at"), "network": p.get("network"), "network_fee": "0.00",
            "pay_amount": p.get("pay_amount"), "payer_address": p.get("payer_address"),
            "payment_request_id": p["payment_request_id"], "order_amount": p.get("order_amount"),
            "product_amount": p.get("product_amount"), "request_id": p["request_id"], "status": p["status"],
            "status_reason": p.get("status_reason"), "to_pay_address": p.get("to_pay_address"), "token": p.get("token"),
            "token_address": tok.contract if tok else p.get("token_address"), "tx_signature": p.get("tx_hash"),
            "updated_at": p.get("updated_at"), "usd_additional_amount": p.get("additional_amount"),
            "usd_amount": p.get("order_amount"), "usd_amount_rate": "1", "usd_pay_amount": p.get("pay_amount"),
            "usd_product_amount": p.get("product_amount"), "block_number": p.get("block_number"),
            "history": loads(p.get("history"), []),
        }

    def query_payments(self, app_key: str, *, cart_mandate_id: str | None, payment_request_id: str | None,
                       flow_id: str | None) -> Any:
        if sum(1 for v in (cart_mandate_id, payment_request_id, flow_id) if v) != 1:
            raise bad("exactly one of cart_mandate_id, payment_request_id, flow_id is required")
        if cart_mandate_id:
            f = self.db.one("SELECT * FROM flows WHERE app_key = ? AND cart_mandate_id = ?", (app_key, cart_mandate_id))
            if not f:
                raise ApiError(10003, "cart mandate not found", 404)
            if f["kind"] == "reusable":
                raise ApiError(40002, "type mismatch: use /merchant/payments/reusable", 400)
            rows = self.db.query("SELECT * FROM payments WHERE flow_id = ? ORDER BY created_at", (f["flow_id"],))
            return [self.payment_item(r) for r in rows]
        if payment_request_id:
            f = self.db.one("SELECT * FROM flows WHERE app_key = ? AND payment_request_id = ?", (app_key, payment_request_id))
        else:
            f = self.db.one("SELECT * FROM flows WHERE app_key = ? AND flow_id = ?", (app_key, flow_id))
        if not f:
            raise ApiError(10003, "payment not found", 404)
        row = self.db.one("SELECT * FROM payments WHERE flow_id = ? ORDER BY created_at DESC LIMIT 1", (f["flow_id"],))
        if not row:
            raise ApiError(10003, "payment not found", 404)
        return self.payment_item(row)

    def query_reusable(self, app_key: str, cart_mandate_id: str, page: int, page_size: int) -> dict[str, Any]:
        f = self.db.one("SELECT * FROM flows WHERE app_key = ? AND cart_mandate_id = ?", (app_key, cart_mandate_id))
        if not f:
            raise ApiError(10003, "cart mandate not found", 404)
        if f["kind"] != "reusable":
            raise ApiError(40002, "type mismatch: one-time order", 400)
        total = int(self.db.scalar("SELECT COUNT(*) FROM payments WHERE flow_id = ?", (f["flow_id"],)) or 0)
        rows = self.db.query("SELECT * FROM payments WHERE flow_id = ? ORDER BY created_at DESC LIMIT ? OFFSET ?",
                             (f["flow_id"], page_size, (page - 1) * page_size))
        return {"items": [self.payment_item(r) for r in rows], "total": total, "page": page, "page_size": page_size}

    def _set_payment_status(self, payment_id: str, status: str, reason: str | None = None, **extra: Any) -> None:
        p = self.db.one("SELECT history, flow_id FROM payments WHERE payment_id = ?", (payment_id,))
        if not p:
            return
        hist = loads(p["history"], [])
        hist.append({"status": status, "at": iso_now(), "reason": reason})
        upd = {"status": status, "history": dumps(hist), "updated_at": iso_now(), **extra}
        if reason is not None:
            upd["status_reason"] = reason
        self.db.update("payments", "payment_id", payment_id, upd)
        self.db.update("flows", "flow_id", p["flow_id"], {"status": status, "updated_at": iso_now()})
        if status in ("payment-included", "payment-safe", "payment-finalized", "payment-failed"):
            self._enqueue_webhook(payment_id)

    def submit_payment_mandate(self, flow_id: str, payment_mandate: dict[str, Any], simulate: str | None = None) -> dict:
        with self.lock:
            return self._submit_payment_mandate(flow_id, payment_mandate, simulate)

    def _submit_payment_mandate(self, flow_id: str, payment_mandate: dict[str, Any], simulate: str | None) -> dict:
        f = self.flow(flow_id)
        if not f:
            raise ApiError(10003, "flow not found", 404)
        exp = parse_iso(f["cart_expiry"])
        if exp is None or exp <= now():
            raise ApiError(40001, "cart mandate expired", 400)
        if f["kind"] == "one_time":
            live = self.db.one("SELECT payment_id FROM payments WHERE flow_id = ? AND status != 'payment-failed'", (flow_id,))
            if live:
                raise ApiError(40001, "cart mandate already consumed", 400)
        doc = self.flow_document(f, include_payments=False)
        try:
            core = verify_payment_mandate(doc, payment_mandate)
        except MandateError as e:
            raise bad(f"payment mandate rejected: {e}") from e
        pm = payment_mandate["payment_mandate_contents"]
        method_index = int(pm["payment_response"]["details"].get("method_index", 0))
        opt = f["options"][method_index]
        if self.chain and (opt["network"] != self.chain.cfg.network or opt["protocol"] != "eip3009"):
            raise bad(f"on-chain mode ({self.chain.cfg.network}) executes USDC payments only "
                      f"(EIP-3009 transferWithAuthorization); choose the {self.chain.cfg.network} USDC option instead "
                      f"of {opt['network']} {opt['coin']}")
        if self.db.one("SELECT 1 FROM payments WHERE request_id = ?", (core["request_id"],)):
            raise ApiError(10004, "duplicate request_id", 409)
        nonce = "0x" + hash_canonical(core)
        if self.db.one("SELECT 1 FROM used_nonces WHERE token_address = ? AND authorizer = ? AND nonce = ?",
                       (core["token"].lower(), core["payer"].lower(), nonce)):
            raise ApiError(10004, "authorization nonce already used", 409)
        details = f["contents"]["payment_request"]["details"]
        product = fmt_amount(details["total"]["amount"]["value"])
        order_amt = fmt_amount(opt["amount_due"])
        additional = fmt_amount(to_decimal(order_amt) - to_decimal(product))
        pid = "pay_" + uuid.uuid4().hex[:16]
        self.db.insert("payments", {
            "payment_id": pid, "flow_id": flow_id, "app_key": f["app_key"], "cart_mandate_id": f["cart_mandate_id"],
            "payment_request_id": f["payment_request_id"], "request_id": core["request_id"],
            "payer_address": core["payer"], "to_pay_address": core["pay_to"], "token": opt["coin"],
            "token_address": opt["contract"], "network": opt["network"], "chain_id": opt["chain_id"],
            "protocol": opt["protocol"], "product_amount": product, "additional_amount": additional,
            "order_amount": order_amt, "pay_amount": order_amt, "value_units": core["value"],
            "status": "payment-submitted", "history": dumps([{"status": "payment-submitted", "at": iso_now()}]),
            "mandate": dumps(payment_mandate), "simulate": simulate,
            "deadline_time": iso(parse_iso(f["cart_expiry"])), "created_at": iso_now(), "updated_at": iso_now(),
        })
        self.db.update("flows", "flow_id", flow_id, {"status": "payment-submitted", "updated_at": iso_now()})
        self.db.insert("used_nonces", {"token_address": core["token"].lower(), "authorizer": core["payer"].lower(),
                                       "nonce": nonce, "created_at": iso_now()})
        self._set_payment_status(pid, "payment-verified", "EIP-712 signature and mandate verified")
        try:
            bal = self.balance_units(core["payer"], core["token"], fresh=True)
        except ChainError as e:
            self._set_payment_status(pid, "payment-failed", f"HSK Chain RPC unavailable: {e}")
            return self._submit_result(pid)
        if bal < int(core["value"]):
            self._set_payment_status(pid, "payment-failed",
                                     f"insufficient {opt['coin']} balance: have {fmt_amount(from_units(bal))}, "
                                     f"need {order_amt}")
            return self._submit_result(pid)
        if self.chain and simulate not in ("fail", "fail-onchain"):
            return self._broadcast_payment(pid, f, opt, core, payment_mandate)
        tx = self._new_tx("payment", opt["network"], opt["chain_id"], core["token"], opt["coin"], core["payer"],
                          core["pay_to"], int(core["value"]), memo=f"HSP {f['cart_mandate_id']}",
                          ref={"payment_id": pid, "flow_id": flow_id}, simulate=simulate)
        self._set_payment_status(pid, "payment-processing", "transaction broadcast", tx_hash=tx,
                                 broadcast_at=iso_now())
        return self._submit_result(pid)

    def _submit_result(self, pid: str) -> dict[str, Any]:
        p = self.db.one("SELECT * FROM payments WHERE payment_id = ?", (pid,))
        assert p
        out = {"flow_id": p["flow_id"], "payment_request_id": p["payment_request_id"], "request_id": p["request_id"],
               "status": p["status"], "status_reason": p.get("status_reason"), "tx_signature": p.get("tx_hash")}
        if self.chain and p.get("tx_hash") and not p.get("simulate"):
            out["tx_explorer_url"] = self.chain.tx_url(p["tx_hash"])
        return out

    def _broadcast_payment(self, pid: str, f: dict[str, Any], opt: dict[str, Any], core: dict[str, Any],
                           payment_mandate: dict[str, Any]) -> dict[str, Any]:
        """On-chain mode: relay the payer's signed EIP-3009 authorization to the token contract (relayer pays gas).

        The authorization is rebuilt from the verified mandate core, so only what the gateway checked goes on-chain.
        """
        assert self.chain
        pm = payment_mandate["payment_mandate_contents"]
        signature = pm["payment_response"]["details"]["payload"].get("signature") or payment_mandate.get("user_authorization")
        auth = {"from": core["payer"], "to": core["pay_to"], "value": core["value"], "validAfter": core["valid_after"],
                "validBefore": core["valid_before"], "nonce": "0x" + hash_canonical(core)}
        try:
            data = transfer_with_authorization_data(auth, signature)
            reason = self.chain.simulate(core["token"], data)
            if reason:
                self._set_payment_status(pid, "payment-failed", f"on-chain simulation reverted: {reason}")
                return self._submit_result(pid)
            tx = self.chain.send(core["token"], data)
        except (ChainError, ValueError) as e:
            self._set_payment_status(pid, "payment-failed", f"HSK Chain broadcast failed: {e}")
            return self._submit_result(pid)
        self._new_tx("payment", opt["network"], opt["chain_id"], core["token"], opt["coin"], core["payer"],
                     core["pay_to"], int(core["value"]), memo=f"HSP {f['cart_mandate_id']}",
                     ref={"payment_id": pid, "flow_id": f["flow_id"], "relayer": self.facilitator}, tx_hash=tx)
        self._set_payment_status(pid, "payment-processing",
                                 f"transferWithAuthorization broadcast to {self.chain.cfg.network} by relayer",
                                 tx_hash=tx, broadcast_at=iso_now())
        log.info("payment %s relayed on %s: %s", pid, self.chain.cfg.network, tx)
        return self._submit_result(pid)

    def dev_wallet_pay(self, flow_id: str, method_index: int, simulate: str | None) -> dict[str, Any]:
        f = self.flow(flow_id)
        if not f:
            raise ApiError(10003, "flow not found", 404)
        doc = self.flow_document(f, include_payments=False)
        unsigned = build_payment_mandate(doc, method_index, self.dev_wallet, valid_seconds=300)
        pm = attach_signature(unsigned, sign_typed_data(self.dev_key, unsigned["typed_data"]))
        return self.submit_payment_mandate(flow_id, pm, simulate)

    # ---------------------------------------------------------------- chain
    def balance_units(self, address: str, token_address: str, *, fresh: bool = False) -> int:
        if self.chain:
            key = (address.lower(), token_address.lower())
            hit = self._balance_cache.get(key)
            if hit and not fresh and time.time() - hit[0] < 3:
                return hit[1]
            units = self.chain.erc20_balance(token_address, address)
            self._balance_cache[key] = (time.time(), units)
            return units
        v = self.db.scalar("SELECT units FROM balances WHERE address = ? AND token_address = ?",
                           (address.lower(), token_address.lower()))
        return int(v or 0)

    def _credit(self, address: str, token_address: str, delta: int) -> None:
        cur = self.balance_units(address, token_address)
        self.db.insert("balances", {"address": address.lower(), "token_address": token_address.lower(),
                                    "units": str(cur + delta)}, or_replace=True)

    def balances(self, address: str) -> list[dict[str, Any]]:
        if self.chain:  # read from the token contracts
            out = []
            for tok in TOKENS:
                if tok.network != self.chain.cfg.network:
                    continue
                units = self.balance_units(address, tok.contract)
                out.append({"token_address": tok.contract.lower(), "coin": tok.coin, "network": tok.network,
                            "units": str(units), "balance": fmt_amount(from_units(units, tok.decimals))})
            return out
        rows = self.db.query("SELECT * FROM balances WHERE address = ?", (address.lower(),))
        out = []
        for r in rows:
            tok = next((t for t in TOKENS if t.contract.lower() == r["token_address"]), None)
            out.append({"token_address": r["token_address"], "coin": tok.coin if tok else "?",
                        "network": tok.network if tok else "?", "units": r["units"],
                        "balance": fmt_amount(from_units(int(r["units"]), tok.decimals if tok else 6))})
        return out

    def _new_tx(self, kind: str, network: str, chain_id: int, token_address: str, coin: str, frm: str | None,
                to: str, value: int, *, memo: str = "", ref: dict | None = None, simulate: str | None = None,
                tx_hash: str | None = None) -> str:
        """Record a tx: a real hash in on-chain mode (``tx_hash``), otherwise a simulated one mined by the block loop."""
        h = tx_hash or "0x" + hashlib.sha256(f"{kind}{frm}{to}{value}{time.time_ns()}{secrets.token_hex(8)}".encode()).hexdigest()
        self.db.insert("chain_txs", {"hash": h, "kind": kind, "network": network, "chain_id": chain_id,
                                     "token_address": token_address.lower(), "coin": coin,
                                     "from_addr": frm.lower() if frm else None, "to_addr": to.lower(),
                                     "value_units": str(value), "status": "pending", "memo": memo,
                                     "ref": dumps(ref or {}), "simulate": simulate, "created_at": iso_now()})
        return h

    def mint(self, address: str, network: str, coin: str, amount: str, *, memo: str = "faucet",
             instant: bool = False) -> str:
        tok = find_token(network, coin)
        if not tok:
            raise bad(f"unsupported token {network}/{coin}")
        if not is_address(address):
            raise bad("invalid address")
        units = to_units(amount, tok.decimals)
        if units <= 0 or units > to_units("100000", tok.decimals):
            raise bad("faucet amount must be between 0 and 100000")
        h = self._new_tx("faucet", tok.network, tok.chain_id, tok.contract, tok.coin, None, address, units, memo=memo)
        if instant:
            self._credit(address, tok.contract, units)
            self.db.update("chain_txs", "hash", h, {"status": "included", "block_number": 0, "included_at": iso_now()})
        return h

    def faucet(self, address: str, network: str, coin: str, amount: str) -> dict[str, Any]:
        """Test funds. Simulated: mint. On-chain: an ERC-20 transfer from the relayer, capped at ``faucet_cap``.

        On-chain the faucet never fails a caller (wallet provisioning funds new wallets): when the relayer cannot
        pay, the result says ``skipped`` with the reason instead.
        """
        if not self.chain:
            with self.lock:
                return {"tx_hash": self.mint(address, network, coin, amount)}
        tok = find_token(network, coin)
        if not tok or tok.network != self.chain.cfg.network:
            raise bad(f"on-chain faucet supports {self.chain.cfg.network} tokens only")
        if not is_address(address):
            raise bad("invalid address")
        try:
            want = to_units(amount, tok.decimals)
        except ValueError as e:
            raise bad("invalid amount") from e
        units = min(want, to_units(self.cfg.faucet_cap, tok.decimals))

        def skipped(reason: str) -> dict[str, Any]:
            log.warning("on-chain faucet skipped for %s: %s", address, reason)
            return {"tx_hash": None, "skipped": True, "reason": reason, "amount": "0"}

        if units <= 0:
            return skipped("on-chain faucet is off (CHAIN_FAUCET_AMOUNT=0)")
        try:
            have = self.chain.erc20_balance(tok.contract, self.facilitator)
            if have < units:
                return skipped(f"relayer {self.facilitator} holds {fmt_amount(from_units(have, tok.decimals))} "
                               f"{tok.coin}; send test {tok.coin} to it to enable the on-chain faucet")
            data = erc20_transfer_data(address, units)
            reason = self.chain.simulate(tok.contract, data)
            if reason:
                return skipped(f"transfer would revert: {reason}")
            h = self.chain.send(tok.contract, data)
        except ChainError as e:
            return skipped(str(e))
        with self.lock:
            self._new_tx("faucet", tok.network, tok.chain_id, tok.contract, tok.coin, self.facilitator, address, units,
                         memo="faucet (relayer → wallet)", ref={"relayer": self.facilitator}, tx_hash=h)
        return {"tx_hash": h, "amount": fmt_amount(from_units(units, tok.decimals)), "capped": units < want,
                "explorer_url": self.chain.tx_url(h)}

    def transfer_with_authorization(self, network: str, coin: str, authorization: dict[str, Any], signature: str,
                                    memo: str = "", ref: dict | None = None, kind: str = "transfer") -> str:
        with self.lock:
            return self._transfer_with_authorization(network, coin, authorization, signature, memo, ref, kind)

    def _transfer_with_authorization(self, network: str, coin: str, authorization: dict[str, Any], signature: str,
                                     memo: str, ref: dict | None, kind: str) -> str:
        tok = find_token(network, coin)
        if not tok:
            raise bad("unsupported token")
        a = authorization
        try:
            frm, to = checksum(a["from"]), checksum(a["to"])
            value = int(a["value"])
            valid_after, valid_before = int(a["validAfter"]), int(a["validBefore"])
            nonce = str(a["nonce"])
        except (KeyError, ValueError, TypeError) as e:
            raise bad(f"invalid authorization: {e}") from e
        t = int(time.time())
        if not (valid_after <= t < valid_before):
            raise bad("authorization outside validity window")
        td = {
            "types": {
                "EIP712Domain": [
                    {"name": "name", "type": "string"}, {"name": "version", "type": "string"},
                    {"name": "chainId", "type": "uint256"}, {"name": "verifyingContract", "type": "address"},
                ],
                "TransferWithAuthorization": [
                    {"name": "from", "type": "address"}, {"name": "to", "type": "address"},
                    {"name": "value", "type": "uint256"}, {"name": "validAfter", "type": "uint256"},
                    {"name": "validBefore", "type": "uint256"}, {"name": "nonce", "type": "bytes32"},
                ],
            },
            "primaryType": "TransferWithAuthorization",
            "domain": {"name": tok.eip712_name or tok.coin, "version": tok.eip712_version or "1",
                       "chainId": str(tok.chain_id), "verifyingContract": checksum(tok.contract)},
            "message": {"from": frm, "to": to, "value": str(value), "validAfter": str(valid_after),
                        "validBefore": str(valid_before), "nonce": nonce},
        }
        try:
            signer = recover_typed_data(td, signature)
        except Exception as e:  # noqa: BLE001
            raise bad(f"bad signature: {e}") from e
        if signer.lower() != frm.lower():
            raise ApiError(10002, "authorization signer mismatch", 401)
        if self.db.one("SELECT 1 FROM used_nonces WHERE token_address = ? AND authorizer = ? AND nonce = ?",
                       (tok.contract.lower(), frm.lower(), nonce)):
            raise ApiError(10004, "authorization nonce already used", 409)
        if self.balance_units(frm, tok.contract, fresh=True) < value:
            raise bad("insufficient balance")
        tx_hash = None
        if self.chain:  # relay the treasury's EIP-3009 authorization to the token contract
            if tok.network != self.chain.cfg.network or tok.protocol != "eip3009":
                raise bad(f"on-chain mode relays {self.chain.cfg.network} USDC (EIP-3009) transfers only")
            data = transfer_with_authorization_data(
                {"from": frm, "to": to, "value": value, "validAfter": valid_after, "validBefore": valid_before,
                 "nonce": nonce}, signature)
            reason = self.chain.simulate(tok.contract, data)
            if reason:
                raise bad(f"on-chain simulation reverted: {reason}")
            tx_hash = self.chain.send(tok.contract, data)
            ref = {**(ref or {}), "relayer": self.facilitator}
        self.db.insert("used_nonces", {"token_address": tok.contract.lower(), "authorizer": frm.lower(),
                                       "nonce": nonce, "created_at": iso_now()})
        return self._new_tx(kind, tok.network, tok.chain_id, tok.contract, tok.coin, frm, to, value, memo=memo, ref=ref,
                            tx_hash=tx_hash)

    def tx(self, h: str) -> dict[str, Any] | None:
        t = self.db.one("SELECT * FROM chain_txs WHERE hash = ?", (h,))
        if t:
            t = self._tx_view(t)
        return t

    def _tx_view(self, t: dict[str, Any]) -> dict[str, Any]:
        t = dict(t)
        t["ref"] = loads(t.get("ref"), {})
        t["value"] = fmt_amount(from_units(int(t["value_units"])))
        head = self.head
        t["confirmations"] = (head - int(t["block_number"]) + 1) if t.get("block_number") is not None and t["status"] == "included" else 0
        if self.chain:
            t["onchain"] = not t.get("simulate")
            if t["onchain"]:
                t["explorer_url"] = self.chain.tx_url(t["hash"])
        return t

    def produce_block(self) -> int:
        """Mine one block: include pending txs, advance payment confirmations."""
        with self.lock:
            return self._produce_block()

    def _produce_block(self) -> int:
        parent = self.db.one("SELECT * FROM chain_blocks ORDER BY number DESC LIMIT 1")
        n = int(parent["number"]) + 1 if parent else 0
        pending = self.db.query("SELECT * FROM chain_txs WHERE status = 'pending' ORDER BY created_at")
        included = 0
        for t in pending:
            value = int(t["value_units"])
            fail = None
            if t.get("simulate") in ("fail", "fail-onchain"):
                fail = "execution reverted (simulated)"
            elif t["from_addr"] and self.balance_units(t["from_addr"], t["token_address"]) < value:
                fail = "insufficient balance at execution"
            if fail:
                self.db.update("chain_txs", "hash", t["hash"], {"status": "failed", "fail_reason": fail,
                                                                 "block_number": n, "included_at": iso_now()})
            else:
                if t["from_addr"]:
                    self._credit(t["from_addr"], t["token_address"], -value)
                self._credit(t["to_addr"], t["token_address"], value)
                self.db.update("chain_txs", "hash", t["hash"], {"status": "included", "block_number": n,
                                                                 "included_at": iso_now()})
                included += 1
        bh = "0x" + hashlib.sha256(f"{n}{parent['hash'] if parent else ''}{time.time_ns()}".encode()).hexdigest()
        self.db.insert("chain_blocks", {"number": n, "hash": bh, "parent_hash": parent["hash"] if parent else None,
                                        "timestamp": iso_now(), "tx_count": len(pending)})
        self._advance_payments(n)
        return included

    def _advance_payments(self, head: int) -> None:
        rows = self.db.query("SELECT p.payment_id, p.status, p.tx_hash, t.status AS tx_status, t.block_number, "
                             "t.fail_reason FROM payments p JOIN chain_txs t ON t.hash = p.tx_hash "
                             "WHERE p.status IN ('payment-processing','payment-included','payment-safe')")
        for r in rows:
            if r["tx_status"] == "failed":
                self._set_payment_status(r["payment_id"], "payment-failed", r["fail_reason"])
                continue
            if r["tx_status"] != "included":
                continue
            n = int(r["block_number"])
            depth = head - n
            if r["status"] == "payment-processing":
                self._set_payment_status(r["payment_id"], "payment-included", f"included in block {r['block_number']}",
                                         block_number=r["block_number"], included_at=iso_now())
            elif r["status"] == "payment-included" and self._confirmed(n, depth, "safe"):
                self._set_payment_status(r["payment_id"], "payment-safe", self._confirm_reason(n, depth, "safe"))
            elif r["status"] == "payment-safe" and self._confirmed(n, depth, "finalized"):
                self._set_payment_status(r["payment_id"], "payment-finalized", self._confirm_reason(n, depth, "finalized"),
                                         completed_at=iso_now())

    def _uses_tags(self) -> bool:
        return bool(self.chain) and self.cfg.confirmations == "tags"

    def _confirmed(self, n: int, depth: int, level: str) -> bool:
        """safe/finalized: the node's L2 safe/finalized head in on-chain "tags" mode, otherwise confirmation depth."""
        if self._uses_tags():
            tag_head = self._safe_head if level == "safe" else self._final_head
            if tag_head is not None:
                return n <= tag_head
        return depth >= (self.cfg.safe_depth if level == "safe" else self.cfg.final_depth)

    def _confirm_reason(self, n: int, depth: int, level: str) -> str:
        tag_head = self._safe_head if level == "safe" else self._final_head
        if self._uses_tags() and tag_head is not None:
            return f"block {n} ≤ {self.chain.cfg.network if self.chain else ''} {level} head #{tag_head}"
        return f"{depth} confirmations" if level == "safe" else f"finalized at depth {depth}"

    # ---------------------------------------------------------------- on-chain follower
    def poll_chain(self) -> int:
        """On-chain mode: follow receipts of relayed txs, then advance payments (included → safe → finalized).

        RPC calls run without the gateway lock; only the DB updates take it.
        """
        assert self.chain
        head = self.chain.block_number()
        self._chain_head = head
        if self._uses_tags() and time.time() - self._tags_at > 10:
            self._safe_head = self.chain.tag_number("safe")
            self._final_head = self.chain.tag_number("finalized")
            self._tags_at = time.time()
        changed = 0
        for t in self.db.query("SELECT * FROM chain_txs WHERE status = 'pending' ORDER BY created_at"):
            upd: dict[str, Any]
            if t.get("simulate") in ("fail", "fail-onchain"):  # sandbox failure injection: never broadcast
                upd = {"status": "failed", "fail_reason": "execution reverted (simulated)", "block_number": head,
                       "included_at": iso_now()}
            else:
                rc = self.chain.receipt(t["hash"])
                if not rc or rc.get("blockNumber") is None:
                    age = time.time() - (parse_iso(t["created_at"]) or now()).timestamp()
                    if age < self.cfg.tx_timeout_sec or self.chain.transaction(t["hash"]):
                        continue
                    upd = {"status": "failed", "fail_reason": f"transaction dropped (no receipt after {int(age)} s)",
                           "included_at": iso_now()}
                else:
                    n = int(rc["blockNumber"], 16)
                    ok = int(rc.get("status") or "0x0", 16) == 1
                    upd = {"status": "included" if ok else "failed", "block_number": n, "included_at": iso_now()}
                    if not ok:
                        upd["fail_reason"] = "execution reverted on-chain (receipt status 0)"
                    with self.lock:
                        self._observe_block(n, rc.get("blockHash"))
            with self.lock:
                self.db.update("chain_txs", "hash", t["hash"], upd)
                self._balance_cache.clear()
            changed += 1
        with self.lock:
            self._advance_payments(head)
        return changed

    def _observe_block(self, n: int, block_hash: str | None) -> None:
        """Remember real blocks that contain our txs (the explorer's block list in on-chain mode)."""
        row = self.db.one("SELECT tx_count FROM chain_blocks WHERE number = ?", (n,))
        if row:
            self.db.update("chain_blocks", "number", n, {"tx_count": int(row["tx_count"] or 0) + 1})
        else:
            self.db.insert("chain_blocks", {"number": n, "hash": block_hash or "", "parent_hash": None,
                                            "timestamp": iso_now(), "tx_count": 1})

    def chain_info(self, *, balances: bool = False) -> dict[str, Any]:
        if not self.chain:
            return {"mode": "simulated", "network": "hashkey-testnet", "label": "Simulated chain (SQLite)",
                    "onchain": False}
        spec = CHAINS[self.chain.cfg.network]
        info: dict[str, Any] = {
            "mode": self.cfg.chain_mode, "onchain": True, "network": self.chain.cfg.network, "label": spec["label"],
            "chain_id": self.chain.cfg.chain_id, "rpc_url": self.chain.cfg.rpc_url,
            "explorer_url": self.chain.cfg.explorer_url, "faucet_url": spec["faucet_url"],
            "relayer": self.facilitator, "relayer_explorer_url": self.chain.address_url(self.facilitator),
            "head": self._chain_head, "safe_head": self._safe_head, "finalized_head": self._final_head,
            "confirmations": self.cfg.confirmations, "faucet_cap": self.cfg.faucet_cap,
            "executes": "USDC — EIP-3009 transferWithAuthorization (relayer pays gas)", "rpc_error": self._chain_error,
        }
        if balances:
            info["relayer_balances"] = self.relayer_balances()
        return info

    def relayer_balances(self) -> dict[str, Any]:
        """Relayer gas (HSK) and token balances, cached for 10 s."""
        assert self.chain
        if self._relayer_cache and time.time() - self._relayer_cache[0] < 10:
            return self._relayer_cache[1]
        try:
            hsk = self.chain.native_balance(self.facilitator)
            out: dict[str, Any] = {"HSK": f"{hsk / 1e18:.6f}"}
            for tok in TOKENS:
                if tok.network == self.chain.cfg.network:
                    out[tok.coin] = fmt_amount(from_units(self.chain.erc20_balance(tok.contract, self.facilitator),
                                                          tok.decimals))
            out["ready_for_gas"] = hsk >= 10**15  # ≥ 0.001 HSK ≈ 10+ relayed transfers at 1 gwei
        except ChainError as e:
            return {"error": str(e)}
        self._relayer_cache = (time.time(), out)
        return out

    # ---------------------------------------------------------------- webhooks
    def _enqueue_webhook(self, payment_id: str) -> None:
        p = self.db.one("SELECT * FROM payments WHERE payment_id = ?", (payment_id,))
        if not p:
            return
        m = self.merchant(p["app_key"])
        if not m or not m.get("webhook_url"):
            return
        item = self.payment_item(p)
        payload = {
            "event_type": "payment", "payment_request_id": p["payment_request_id"], "request_id": p["request_id"],
            "cart_mandate_id": p["cart_mandate_id"], "payer_address": p["payer_address"],
            "to_pay_address": p["to_pay_address"], "amount": p["pay_amount"], "order_amount": p["order_amount"],
            "product_amount": p["product_amount"], "pay_amount": p["pay_amount"], "usd_amount": p["order_amount"],
            "gas_fee": "0.00", "gas_fee_amount": "0.000021", "gas_fee_advanced": True, "network_fee": "0.00",
            "service_fee": "0.00", "base_fee": "0.00", "token": p["token"], "token_address": item["token_address"],
            "chain": item["chain"], "network": p["network"], "status": p["status"], "created_at": p["created_at"],
            "status_reason": p.get("status_reason"), "flow_id": p["flow_id"],
        }
        if p["status"] in ("payment-included", "payment-safe", "payment-finalized"):
            payload["tx_signature"] = p["tx_hash"]
            payload["included_at"] = p.get("included_at")
            if p["status"] == "payment-finalized":
                payload["completed_at"] = p.get("completed_at")
        try:
            self.db.insert("webhooks", {"app_key": p["app_key"], "url": m["webhook_url"],
                                        "event_key": f"{payment_id}:{p['status']}", "payload": dumps(payload),
                                        "status": "pending", "attempts": 0, "next_at": time.time(),
                                        "created_at": iso_now()})
        except Exception:  # noqa: BLE001 - duplicate event
            pass

    async def deliver_webhooks(self) -> int:
        due = self.db.query("SELECT * FROM webhooks WHERE status = 'pending' AND next_at <= ? ORDER BY id LIMIT 20",
                            (time.time(),))
        if not due:
            return 0
        if self._http is None:
            self._http = httpx.AsyncClient(timeout=5)
        sent = 0
        for w in due:
            m = self.merchant(w["app_key"])
            if not m:
                continue
            raw = w["payload"].encode()
            headers = {"Content-Type": "application/json", "X-Signature": sign_webhook(m["app_secret"], raw)}
            code, err = None, None
            try:
                r = await self._http.post(w["url"], content=raw, headers=headers)
                code = r.status_code
            except httpx.HTTPError as e:
                err = str(e)
            attempts = int(w["attempts"]) + 1
            if code is not None and 200 <= code < 300:
                self.db.update("webhooks", "id", w["id"], {"status": "delivered", "attempts": attempts,
                                                           "last_status_code": code, "delivered_at": iso_now()})
                sent += 1
            elif attempts > self.cfg.webhook_max_retries:
                self.db.update("webhooks", "id", w["id"], {"status": "failed", "attempts": attempts,
                                                           "last_status_code": code, "last_error": err})
            else:
                delay = min(60.0, self.cfg.webhook_base_delay * (2 ** (attempts - 1)))
                self.db.update("webhooks", "id", w["id"], {"attempts": attempts, "next_at": time.time() + delay,
                                                           "last_status_code": code, "last_error": err})
        return sent

    # ---------------------------------------------------------------- background
    async def _block_loop(self) -> None:
        while True:
            try:
                if self.chain:
                    await asyncio.to_thread(self.poll_chain)
                    self._chain_error = None
                else:
                    self.produce_block()
            except ChainError as e:  # RPC hiccup: keep following, log once per distinct error
                if str(e) != self._chain_error:
                    log.warning("HSK Chain RPC error: %s", e)
                self._chain_error = str(e)
            except Exception:  # noqa: BLE001
                log.exception("block production failed")
            await asyncio.sleep(self.cfg.poll_interval if self.chain else self.cfg.block_time)

    async def _webhook_loop(self) -> None:
        while True:
            try:
                await self.deliver_webhooks()
            except Exception:  # noqa: BLE001
                log.exception("webhook delivery failed")
            await asyncio.sleep(0.3)

    def start(self) -> None:
        self._tasks = [asyncio.create_task(self._block_loop()), asyncio.create_task(self._webhook_loop())]

    async def stop(self) -> None:
        for t in self._tasks:
            t.cancel()
        if self._http:
            await self._http.aclose()
        if self.chain:
            self.chain.close()

    # ---------------------------------------------------------------- explorer
    def stats(self) -> dict[str, Any]:
        q = self.db.scalar
        return {
            "head": self.head, "block_time": self.cfg.block_time, "safe_depth": self.cfg.safe_depth,
            "final_depth": self.cfg.final_depth, "merchants": q("SELECT COUNT(*) FROM merchants"),
            "flows": q("SELECT COUNT(*) FROM flows"), "payments": q("SELECT COUNT(*) FROM payments"),
            "payments_finalized": q("SELECT COUNT(*) FROM payments WHERE status = 'payment-finalized'"),
            "payments_failed": q("SELECT COUNT(*) FROM payments WHERE status = 'payment-failed'"),
            "volume_usd": fmt_amount(sum((to_decimal(r["pay_amount"]) for r in self.db.query(
                "SELECT pay_amount FROM payments WHERE status IN ('payment-included','payment-safe','payment-finalized')")),
                start=Decimal(0))),
            "txs": q("SELECT COUNT(*) FROM chain_txs"),
            "webhooks_delivered": q("SELECT COUNT(*) FROM webhooks WHERE status = 'delivered'"),
            "webhooks_pending": q("SELECT COUNT(*) FROM webhooks WHERE status = 'pending'"),
            "facilitator": self.facilitator, "dev_wallet": self.dev_wallet,
            "status_flow": STATUS_FLOW + ["payment-failed"], "chain": self.chain_info(),
        }

    def recent_flows(self, limit: int = 50, app_key: str | None = None) -> list[dict[str, Any]]:
        sql = "SELECT * FROM flows" + (" WHERE app_key = ?" if app_key else "") + " ORDER BY created_at DESC LIMIT ?"
        rows = self.db.query(sql, (app_key, limit) if app_key else (limit,))
        out = []
        for f in rows:
            contents = loads(f["contents"])
            opts = loads(f["options"])
            out.append({"flow_id": f["flow_id"], "merchant_name": f["merchant_name"], "kind": f["kind"],
                        "cart_mandate_id": f["cart_mandate_id"], "payment_request_id": f["payment_request_id"],
                        "status": f["status"], "amount": opts[0]["amount_due"] if opts else None,
                        "items": [i["label"] for i in contents["payment_request"]["details"].get("display_items", [])],
                        "cart_expiry": f["cart_expiry"], "created_at": f["created_at"],
                        "expired": bool(parse_iso(f["cart_expiry"]) <= now())})
        return out

    def recent_payments(self, limit: int = 50) -> list[dict[str, Any]]:
        rows = self.db.query("SELECT p.*, f.merchant_name FROM payments p JOIN flows f ON f.flow_id = p.flow_id "
                             "ORDER BY p.created_at DESC LIMIT ?", (limit,))
        out = []
        for r in rows:
            item = self.payment_item(r)
            item["merchant_name"] = r["merchant_name"]
            out.append(item)
        return out

    def recent_txs(self, limit: int = 50, address: str | None = None) -> list[dict[str, Any]]:
        if address:
            a = address.lower()
            rows = self.db.query("SELECT * FROM chain_txs WHERE from_addr = ? OR to_addr = ? ORDER BY created_at DESC "
                                 "LIMIT ?", (a, a, limit))
        else:
            rows = self.db.query("SELECT * FROM chain_txs ORDER BY created_at DESC LIMIT ?", (limit,))
        return [self._tx_view(r) for r in rows]

    def recent_blocks(self, limit: int = 20) -> list[dict[str, Any]]:
        return self.db.query("SELECT * FROM chain_blocks ORDER BY number DESC LIMIT ?", (limit,))

    def recent_webhooks(self, limit: int = 50) -> list[dict[str, Any]]:
        rows = self.db.query("SELECT w.*, m.merchant_name FROM webhooks w LEFT JOIN merchants m ON m.app_key = w.app_key "
                             "ORDER BY w.id DESC LIMIT ?", (limit,))
        for r in rows:
            r["payload"] = loads(r["payload"], {})
        return rows

    def token_for(self, chain_id: int, contract: str) -> Any:
        return find_token_by_contract(chain_id, contract)


def amounts_match(a: str, b: str) -> bool:
    return amounts_equal(a, b)
