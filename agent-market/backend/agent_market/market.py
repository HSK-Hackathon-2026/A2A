"""AgentPort core: registry, price lists, x402/HSP paid invocation, execution, refunds, settlement."""
from __future__ import annotations

import asyncio
import hashlib
import logging
import re
import time
from datetime import timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx
from fastapi import HTTPException
from hspkit.canonical import fmt_amount, to_decimal
from hspkit.db import Database, dumps, loads
from hspkit.guard_client import ApprovalPending, GuardError, PaymentBlocked
from hspkit.llm import LlmClient
from hspkit.runtime import HspRuntime
from hspkit.util import iso, iso_now, new_id, now, parse_iso
from hspkit.x402 import request_fingerprint

from . import pricing
from .agents import BUILTIN_AGENTS, PROVIDERS, AgentContext
from .agents.builtin import AgentInputError, offline_mode
from .http_agent import HttpAgentError, call_http_agent, validate_endpoint
from .sandbox_runner import check_code, run_python_agent

log = logging.getLogger("agent_market")

MERCHANT_KEY = "market"                    # internal id: treasury wallet, webhook path (never changes)
# HSP merchant (display) name on Cart Mandates, receipts and spend policies. Live mode can follow the name onboarded at
# HashKey with HSP_MERCHANT_NAME. Earlier names are migrated: the gateway record is renamed, policies carried over.
MERCHANT_NAME = "AgentPort"
LEGACY_MERCHANT_NAMES = ("Agent Market",)
MERCHANT_PREFIX = "AP"                     # Cart Mandate / payment request ids: AP-…, payment ids: ap_…
MAX_INPUT_BYTES = 64_000
DEFAULT_FEE_RATE = "0.10"


class AgentRunError(RuntimeError):
    pass


def slugify(name: str) -> str:
    s = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")
    return s or "agent"


class Market:
    def __init__(self, db: Database, rt: HspRuntime, llm: LlmClient, media_dir: Path, public_url: str):
        self.db = db
        self.rt = rt
        self.llm = llm
        self.media_dir = media_dir
        self.public_url = public_url.rstrip("/")
        self.handlers = {a["id"]: a["handler"] for a in BUILTIN_AGENTS}
        self._locks: dict[str, asyncio.Lock] = {}
        self._settle_lock = asyncio.Lock()  # manual (admin) and automatic runs never settle the same entries twice
        self.reputation: Any = None  # reputation_service.Reputation, set by the app: price ceiling and payout hold
        if "mode" not in {c["name"] for c in db.query("PRAGMA table_info(settlements)")}:
            db.execute("ALTER TABLE settlements ADD COLUMN mode TEXT")  # auto | manual

    # ================================================================ providers
    def provider(self, pid: str) -> dict[str, Any] | None:
        return self.db.one("SELECT * FROM providers WHERE id = ?", (pid,))

    def providers(self) -> list[dict[str, Any]]:
        return self.db.query("SELECT * FROM providers ORDER BY created_at")

    async def ensure_provider(self, pid: str, name: str, *, description: str = "", owner_user_id: str | None = None,
                              payout_address: str | None = None) -> dict[str, Any]:
        p = self.provider(pid)
        if p:
            return p
        if not payout_address:
            w = await self.rt.agent_wallet(f"provider:{pid}", f"{name} payout wallet", kind="treasury")
            payout_address = w["address"]
        self.db.insert("providers", {"id": pid, "name": name, "owner_user_id": owner_user_id,
                                     "payout_address": payout_address, "description": description,
                                     "created_at": iso_now()})
        await self.sync_treasury_policy()
        return self.provider(pid)  # type: ignore[return-value]

    async def sync_treasury_policy(self) -> None:
        """Settlement payouts may only go to registered provider payout addresses."""
        if not self.rt.guard or MERCHANT_KEY not in self.rt.treasuries:
            return
        addrs = sorted({p["payout_address"].lower() for p in self.providers()})
        try:
            await self.rt.guard.set_policy(self.rt.treasuries[MERCHANT_KEY]["id"], {"allowed_recipients": addrs})
        except GuardError as e:
            log.warning("treasury policy sync failed: %s", e)

    # ================================================================ agents
    async def seed(self) -> None:
        for p in PROVIDERS:
            await self.ensure_provider(p["id"], p["name"], description=p["description"])
        for a in BUILTIN_AGENTS:
            row = {k: v for k, v in a.items() if k != "handler"}
            existing = self.db.one("SELECT id FROM agents WHERE id = ?", (a["id"],))
            values = {
                "name": row["name"], "provider_id": row["provider_id"], "kind": "builtin", "category": row["category"],
                "tags": dumps(row["tags"]), "summary": row["summary"], "description": row["description"],
                "pricing": dumps(pricing.validate_pricing(row["pricing"])), "fee_rate": DEFAULT_FEE_RATE,
                "input_schema": dumps(row["input_schema"]), "sample_input": dumps(row["sample_input"]),
                "icon": row["icon"], "featured": row.get("featured", 0), "status": "active", "updated_at": iso_now(),
            }
            if existing:
                self.db.update("agents", "id", a["id"], values)
            else:
                self.db.insert("agents", {"id": a["id"], "created_at": iso_now(), **values})

    def agent_row(self, agent_id: str) -> dict[str, Any] | None:
        return self.db.one("SELECT * FROM agents WHERE id = ?", (agent_id,))

    def agent(self, agent_id: str) -> dict[str, Any]:
        a = self.agent_row(agent_id)
        if not a:
            raise HTTPException(404, f"Agent '{agent_id}' not found")
        return a

    def view(self, a: dict[str, Any], detail: bool = False) -> dict[str, Any]:
        p = loads(a["pricing"])
        prov = self.provider(a["provider_id"]) or {}
        calls = int(a["calls"] or 0)
        out = {
            "id": a["id"], "name": a["name"], "kind": a["kind"], "category": a["category"], "icon": a["icon"] or "🤖",
            "tags": loads(a["tags"], []), "summary": a["summary"], "status": a["status"],
            "provider": {"id": a["provider_id"], "name": prov.get("name"), "payout_address": prov.get("payout_address")},
            "pricing": p, "price_summary": pricing.summary(p), "fee_rate": a["fee_rate"],
            "price_list": pricing.price_list(p, a["fee_rate"]),
            "stats": {"calls": calls, "successes": int(a["successes"] or 0), "failures": int(a["failures"] or 0),
                      "success_rate": round(int(a["successes"] or 0) / calls * 100, 1) if calls else None,
                      "avg_ms": int((a["total_ms"] or 0) / calls) if calls else None,
                      "revenue_usd": fmt_amount(a["revenue_usd"] or 0)},
            "featured": bool(a["featured"]), "created_at": a["created_at"], "version": a["version"],
            "owner_user_id": a["owner_user_id"],
        }
        if detail:
            out.update({"description": a["description"], "input_schema": loads(a["input_schema"], {}),
                        "sample_input": loads(a["sample_input"], {}), "endpoint": a["endpoint"] if a["kind"] == "http" else None,
                        "code": a["code"] if a["kind"] == "python" else None, "code_sha256": a["code_sha256"],
                        "invoke_url": f"{self.public_url}/api/v1/agents/{a['id']}/invoke"})
        return out

    def list_agents(self, q: str | None = None, category: str | None = None, sort: str = "featured") -> list[dict]:
        rows = self.db.query("SELECT * FROM agents WHERE status = 'active'")
        if category:
            rows = [r for r in rows if r["category"] == category]
        if q:
            ql = q.lower()
            rows = [r for r in rows if ql in (r["name"] + " " + (r["summary"] or "") + " " + (r["tags"] or "") + " "
                                              + (r["category"] or "") + " " + r["id"]).lower()]
        key = {"featured": lambda r: (-int(r["featured"] or 0), -int(r["calls"] or 0)),
               "popular": lambda r: -int(r["calls"] or 0),
               "new": lambda r: r["created_at"] or "",
               "price": lambda r: pricing.quote(loads(r["pricing"]), r["fee_rate"], {})["total"]
               if loads(r["pricing"])["model"] != "per_unit" else loads(r["pricing"])["min"]}.get(sort)
        if key:
            rows.sort(key=key, reverse=(sort == "new"))
        return [self.view(r) for r in rows]

    def categories(self) -> list[dict[str, Any]]:
        return self.db.query("SELECT category, COUNT(*) AS count FROM agents WHERE status = 'active' GROUP BY category "
                             "ORDER BY count DESC")

    def validate_input(self, a: dict[str, Any], input_: Any) -> dict[str, Any]:
        if not isinstance(input_, dict):
            raise HTTPException(422, "input must be a JSON object")
        if len(dumps(input_).encode()) > MAX_INPUT_BYTES:
            raise HTTPException(413, "input is too large (max 64 KB)")
        schema = loads(a["input_schema"], {}) or {}
        missing = [k for k in schema.get("required", []) if input_.get(k) in (None, "")]
        if missing:
            raise HTTPException(422, f"Missing required input: {', '.join(missing)}")
        for k, spec in (schema.get("properties") or {}).items():
            if k in input_ and spec.get("enum") and input_[k] not in spec["enum"]:
                raise HTTPException(422, f"{k} must be one of {spec['enum']}")
        return input_

    def quote(self, a: dict[str, Any], input_: dict[str, Any]) -> dict[str, Any]:
        try:
            return pricing.quote(loads(a["pricing"]), a["fee_rate"], input_)
        except pricing.PricingError as e:
            raise HTTPException(422, str(e)) from e

    # ================================================================ registration
    async def register(self, user: dict[str, Any], body: dict[str, Any]) -> dict[str, Any]:
        kind = body.get("kind")
        name = (body.get("name") or "").strip()
        if kind not in ("python", "http"):
            raise HTTPException(400, "kind must be python or http")
        if not (2 <= len(name) <= 60):
            raise HTTPException(400, "Name must be 2–60 characters")
        try:
            price = pricing.validate_pricing(body.get("pricing") or {})
        except (pricing.PricingError, ValueError) as e:
            raise HTTPException(400, f"Invalid price list: {e}") from e
        sample = body.get("sample_input") or {}
        if not isinstance(sample, dict):
            raise HTTPException(400, "sample_input must be a JSON object")
        aid = slugify(body.get("id") or name)
        if not re.search(r"[a-z]", aid):
            aid = "agent-" + hashlib.sha256(name.encode()).hexdigest()[:6]
        base, n = aid, 1
        while self.agent_row(aid):
            n += 1
            aid = f"{base}-{n}"
        test: dict[str, Any]
        code = endpoint = secret = None
        if kind == "python":
            code = body.get("code") or ""
            issues = check_code(code)
            if issues:
                raise HTTPException(400, {"message": "Code policy violation", "issues": issues})
            test = await run_python_agent(code, sample)
            if not test.get("ok"):
                raise HTTPException(400, {"message": "Test run with the sample input failed", "test": test})
        else:
            try:
                endpoint = validate_endpoint(body.get("endpoint") or "", self.public_url)
                secret = body.get("endpoint_secret") or None
                t0 = time.time()
                out = await call_http_agent(endpoint, secret, agent_id=aid, invocation_id="healthcheck", input_=sample,
                                            own_origin=self.public_url)
                test = {"ok": True, "result": out, "duration_ms": int((time.time() - t0) * 1000)}
            except HttpAgentError as e:
                raise HTTPException(400, {"message": "Endpoint health check failed", "error": str(e)}) from e
        prov_name = (body.get("provider_name") or user.get("display_name") or user["username"]).strip()
        pid = "u-" + user["id"].split("_", 1)[-1][-10:]
        payout = body.get("payout_address") or user.get("wallet_address")
        if payout and self.db.one("SELECT 1 FROM providers WHERE lower(payout_address) = lower(?) AND id != ?", (payout, pid)):
            # reviews are recorded on-chain under the seller's payout address: two providers must not share one
            raise HTTPException(400, "Another provider already uses this payout address")
        await self.ensure_provider(pid, prov_name if not self.db.one("SELECT 1 FROM providers WHERE name = ? AND id != ?",
                                                                      (prov_name, pid)) else f"{prov_name} ({user['username']})",
                                   owner_user_id=user["id"], payout_address=body.get("payout_address") or user.get("wallet_address"),
                                   description=f"Provider run by {user['username']}")
        schema = body.get("input_schema") or {"type": "object", "properties": {k: {"type": "string"} for k in sample}}
        self.db.insert("agents", {
            "id": aid, "name": name, "provider_id": pid, "owner_user_id": user["id"], "kind": kind,
            "category": body.get("category") or "Other", "tags": dumps(body.get("tags") or []),
            "summary": (body.get("summary") or body.get("description") or "")[:140], "description": body.get("description") or "",
            "pricing": dumps(price), "fee_rate": DEFAULT_FEE_RATE, "input_schema": dumps(schema),
            "sample_input": dumps(sample), "endpoint": endpoint, "endpoint_secret": secret, "code": code,
            "code_sha256": hashlib.sha256(code.encode()).hexdigest() if code else None, "status": "active",
            "icon": body.get("icon") or ("🐍" if kind == "python" else "🔌"), "created_at": iso_now(), "updated_at": iso_now(),
        })
        return {"agent": self.view(self.agent(aid), detail=True), "test": test}

    # ================================================================ invocation (x402 / HSP)
    def invocation(self, inv_id: str) -> dict[str, Any] | None:
        r = self.db.one("SELECT * FROM invocations WHERE id = ?", (inv_id,))
        if r:
            for k in ("input", "quote", "result", "receipt", "refund"):
                r[k] = loads(r.get(k), None)
        return r

    async def invoke(self, agent_id: str, input_: Any, payment_id: str | None, *, consumer: str | None = None,
                     client: str = "api") -> tuple[int, dict[str, Any], dict[str, str]]:
        a = self.agent(agent_id)
        if a["status"] != "active":
            raise HTTPException(409, "This agent is disabled")
        input_ = self.validate_input(a, input_)
        resource = f"/api/v1/agents/{agent_id}/invoke"
        fp = request_fingerprint(agent_id, input_)
        pw = self.rt.paywalls[MERCHANT_KEY]
        if payment_id:
            inv = self.db.one("SELECT * FROM invocations WHERE payment_id = ?", (payment_id,))
            if not inv or inv["agent_id"] != agent_id:
                return 402, {"error": "unknown_payment", "message": "Unknown payment ID"}, {}
            order, reason = await pw.verify(payment_id, request_hash=fp, resource=resource)
            if reason == "payment_request_mismatch":
                return 409, {"error": "input_mismatch", "message": "The input differs from the input fixed at payment",
                             "invocation_id": inv["id"]}, {}
            if reason != "paid":
                body = {"error": reason, "invocation_id": inv["id"],
                        "hsp_status": order.get("hsp_status") if order else None}
                if order and reason in ("payment_pending",):
                    body.update(pw.requirement(order))
                    body["error"] = reason
                return 402, body, {}
            lock = self._locks.setdefault(inv["id"], asyncio.Lock())
            async with lock:
                return await self._serve_paid(a, inv["id"], order)
        q = self.quote(a, input_)
        if self.reputation:  # a seller cannot ask more per call than its credit tier allows
            # the ceiling is on the seller's own price, the number it lists; the platform fee comes on top
            cap = self.reputation.price_check(a["provider_id"], q["base"])
            if cap is not None and not cap.ok:
                return 403, {"error": "over_credit_cap", "code": cap.code,
                             "message": f"The price is over the ceiling for the seller's credit tier ({cap.detail})",
                             "credit": self.reputation.credit_view(a["provider_id"])}, {}
        inv_id = new_id("inv")
        fee_pct = fmt_amount(to_decimal(a["fee_rate"]) * 100, 0, 2)
        order = await pw.create(resource=resource, sku=agent_id, request_hash=fp,
                                items=[{"label": f"{a['name']} — 1 call ({q['detail']})", "amount": q["base"]}],
                                fees=[{"label": f"Platform fee {fee_pct}%", "amount": q["fee"]}],
                                description=f"{a['name']} pay-per-call", meta={"invocation_id": inv_id, "agent_id": agent_id},
                                ttl=1800)
        self.db.insert("invocations", {
            "id": inv_id, "agent_id": agent_id, "consumer": consumer, "client": client, "input": dumps(input_),
            "input_hash": fp, "quote": dumps(q), "amount": order["amount"], "payment_id": order["id"],
            "flow_id": order["flow_id"], "status": "payment_required", "created_at": iso_now(),
        })
        body = pw.requirement(order)
        body.update({"invocation_id": inv_id, "agent": {"id": agent_id, "name": a["name"]}, "quote": q})
        return 402, body, {"PAYMENT-REQUIRED": pw.requirement_header(order)}

    async def _serve_paid(self, a: dict[str, Any], inv_id: str, order: dict[str, Any]) -> tuple[int, dict, dict]:
        inv = self.invocation(inv_id)
        assert inv
        if inv["status"] == "succeeded":
            return 200, self._result_body(a, inv), {}
        if inv["status"] in ("failed", "refunded", "refund_failed"):
            return 502, {"error": "agent_failed", "message": inv["error"], "invocation_id": inv_id,
                         "refund": inv["refund"], "receipt": inv["receipt"]}, {}
        pw = self.rt.paywalls[MERCHANT_KEY]
        user = self.db.one("SELECT id FROM users WHERE lower(wallet_address) = lower(?)", (order.get("payer") or "",))
        self.db.update("invocations", "id", inv_id, {"status": "running", "paid_at": inv.get("paid_at") or iso_now(),
                                                     "user_id": user["id"] if user else None})
        t0 = time.time()
        try:
            result = await self._execute(a, inv_id, inv["input"])
        except (AgentRunError, AgentInputError, HttpAgentError) as e:
            return await self._fail(a, inv_id, order, str(e), int((time.time() - t0) * 1000))
        except Exception as e:  # noqa: BLE001
            log.exception("agent %s crashed", a["id"])
            return await self._fail(a, inv_id, order, f"Internal error: {e}", int((time.time() - t0) * 1000))
        ms = int((time.time() - t0) * 1000)
        receipt = pw.receipt(order)
        q = inv["quote"] or {}
        self.db.update("invocations", "id", inv_id, {"status": "succeeded", "result": dumps(result), "duration_ms": ms,
                                                     "receipt": dumps(receipt), "completed_at": iso_now()})
        self.db.execute("UPDATE agents SET calls = calls + 1, successes = successes + 1, total_ms = total_ms + ?, "
                        "revenue_usd = ? WHERE id = ?",
                        (ms, fmt_amount(to_decimal(a["revenue_usd"] or 0) + to_decimal(q.get("base", "0"))), a["id"]))
        self.db.insert("ledger", {"invocation_id": inv_id, "provider_id": a["provider_id"], "agent_id": a["id"],
                                  "gross": order["amount"], "fee": q.get("fee", "0"), "net": q.get("base", order["amount"]),
                                  "status": "unsettled", "created_at": iso_now()})
        pw.consume(order["id"])
        return 200, self._result_body(a, self.invocation(inv_id)), {}  # type: ignore[arg-type]

    def _result_body(self, a: dict[str, Any], inv: dict[str, Any]) -> dict[str, Any]:
        return {"invocation_id": inv["id"], "agent": {"id": a["id"], "name": a["name"]}, "result": inv["result"],
                "quote": inv["quote"], "duration_ms": inv["duration_ms"], "receipt": inv["receipt"],
                "status": inv["status"]}

    async def _execute(self, a: dict[str, Any], inv_id: str, input_: dict[str, Any]) -> Any:
        if a["kind"] == "builtin":
            handler = self.handlers.get(a["id"])
            if not handler:
                raise AgentRunError("No handler for this agent")
            ctx = AgentContext(llm=self.llm, media_dir=self.media_dir, public_url=self.public_url,
                               invocation_id=inv_id, offline_search=offline_mode())
            return await handler(input_, ctx)
        if a["kind"] == "python":
            r = await run_python_agent(a["code"], input_)
            if not r.get("ok"):
                raise AgentRunError(r.get("error") or "Execution failed")
            return r["result"]
        if a["kind"] == "http":
            return await call_http_agent(a["endpoint"], a["endpoint_secret"], agent_id=a["id"], invocation_id=inv_id,
                                         input_=input_, own_origin=self.public_url)
        raise AgentRunError(f"unknown agent kind {a['kind']}")

    async def _fail(self, a: dict[str, Any], inv_id: str, order: dict[str, Any], error: str,
                    ms: int) -> tuple[int, dict, dict]:
        pw = self.rt.paywalls[MERCHANT_KEY]
        self.db.update("invocations", "id", inv_id, {"status": "failed", "error": error, "duration_ms": ms,
                                                     "receipt": dumps(pw.receipt(order)), "completed_at": iso_now()})
        self.db.execute("UPDATE agents SET calls = calls + 1, failures = failures + 1, total_ms = total_ms + ? WHERE id = ?",
                        (ms, a["id"]))
        refund: dict[str, Any]
        status = "refunded"
        try:
            r = await self.rt.refund(MERCHANT_KEY, order, memo=f"Automatic refund, agent failed {inv_id}")
            refund = {"status": r.get("execution_status"), "tx_hash": r.get("tx_hash"), "amount": order["amount"],
                      "decision_id": r.get("decision_id")}
        except (GuardError, ValueError) as e:
            refund = {"status": "failed", "error": str(e)}
            status = "refund_failed"
        self.db.update("invocations", "id", inv_id, {"status": status, "refund": dumps(refund)})
        pw.consume(order["id"])
        return 502, {"error": "agent_failed", "message": error, "invocation_id": inv_id, "refund": refund,
                     "receipt": pw.receipt(order)}, {}

    # ================================================================ history, ledger, settlement
    def invocations(self, *, user_id: str | None = None, agent_id: str | None = None, limit: int = 50) -> list[dict]:
        sql, args = "SELECT * FROM invocations WHERE status NOT IN ('payment_required', 'expired')", []
        if user_id:
            sql += " AND user_id = ?"
            args.append(user_id)
        if agent_id:
            sql += " AND agent_id = ?"
            args.append(agent_id)
        rows = self.db.query(sql + " ORDER BY created_at DESC LIMIT ?", [*args, limit])
        out = []
        for r in rows:
            for k in ("input", "quote", "result", "receipt", "refund"):
                r[k] = loads(r.get(k), None)
            a = self.agent_row(r["agent_id"])
            r["agent_name"] = a["name"] if a else r["agent_id"]
            r["agent_icon"] = a["icon"] if a else "🤖"
            out.append(r)
        return out

    def ledger_summary(self, provider_id: str | None = None) -> dict[str, Any]:
        sql, args = "SELECT * FROM ledger WHERE status != 'refunded'", []  # a refunded sale earned nothing
        if provider_id:
            sql += " AND provider_id = ?"
            args.append(provider_id)
        rows = self.db.query(sql, args)
        per: dict[str, dict[str, Any]] = {}
        for r in rows:
            p = per.setdefault(r["provider_id"], {"provider_id": r["provider_id"], "calls": 0, "gross": Decimal(0),
                                                  "fees": Decimal(0), "net": Decimal(0), "unsettled": Decimal(0),
                                                  "settled": Decimal(0)})
            p["calls"] += 1
            p["gross"] += to_decimal(r["gross"])
            p["fees"] += to_decimal(r["fee"])
            p["net"] += to_decimal(r["net"])
            p["unsettled" if r["status"] in ("unsettled", "settling", "rail") else "settled"] += to_decimal(r["net"])
        out = []
        for p in per.values():
            prov = self.provider(p["provider_id"]) or {}
            out.append({**{k: fmt_amount(v) if isinstance(v, Decimal) else v for k, v in p.items()},
                        "provider_name": prov.get("name"), "payout_address": prov.get("payout_address")})
        totals = {"calls": sum(p["calls"] for p in per.values()),
                  "gross": fmt_amount(sum((p["gross"] for p in per.values()), start=Decimal(0))),
                  "fees": fmt_amount(sum((p["fees"] for p in per.values()), start=Decimal(0))),
                  "unsettled": fmt_amount(sum((p["unsettled"] for p in per.values()), start=Decimal(0)))}
        return {"providers": sorted(out, key=lambda x: x["provider_name"] or ""), "totals": totals,
                "settlements": self.db.query("SELECT s.*, p.name AS provider_name FROM settlements s LEFT JOIN providers p "
                                             "ON p.id = s.provider_id ORDER BY s.created_at DESC LIMIT 50")}

    async def sweep_unredeemed(self, older_than_sec: int = 900) -> list[dict[str, Any]]:
        """Refund payments that settled but whose result was never collected (e.g. a human approved after the
        client gave up), and expire challenges that were never paid. Runs periodically from the app."""
        pw = self.rt.paywalls[MERCHANT_KEY]
        cutoff = iso(now() - timedelta(seconds=older_than_sec))
        out: list[dict[str, Any]] = []
        # orders of the HSP MCP rail are not the paywall's: left in, fifty stale ones would fill this window for good
        rows = self.db.query("SELECT * FROM invocations WHERE status = 'payment_required' AND created_at <= ? "
                             "AND COALESCE(client, '') != 'hsp-mcp' ORDER BY created_at LIMIT 50", (cutoff,))
        for inv in rows:
            order = await pw.refresh(inv["payment_id"])
            if not order:
                continue
            if order["status"] == "paid" and not order.get("consumed"):
                try:
                    r = await self.rt.refund(MERCHANT_KEY, order, memo=f"Automatic refund, result not collected {inv['id']}")
                    refund = {"status": r.get("execution_status"), "tx_hash": r.get("tx_hash"), "amount": order["amount"],
                              "decision_id": r.get("decision_id"), "reason": "unredeemed"}
                    status = "refunded"
                except (GuardError, ValueError) as e:
                    refund = {"status": "failed", "error": str(e), "reason": "unredeemed"}
                    status = "refund_failed"
                pw.consume(order["id"])
                self.db.update("invocations", "id", inv["id"], {
                    "status": status, "refund": dumps(refund), "error": "Refunded automatically: the result was not collected after payment",
                    "receipt": dumps(pw.receipt(order)), "completed_at": iso_now()})
                out.append({"invocation_id": inv["id"], "refund": refund})
            elif order["status"] == "failed" or (
                    order["status"] != "paid" and (parse_iso(order.get("cart_expiry")) or now()) < now()):
                self.db.update("invocations", "id", inv["id"], {"status": "expired", "completed_at": iso_now()})
        return out

    async def run_settlement(self, *, mode: str = "manual", min_usd: str | Decimal | None = None,
                             max_age_sec: int | None = None) -> list[dict[str, Any]]:
        """Pay each provider's unsettled net from the treasury to its payout address (guard-checked transfer).

        ``mode="manual"`` (operator) settles every provider owed at least $0.01. ``mode="auto"`` (background loop)
        settles a provider only when it is owed at least ``min_usd``, or when its oldest unsettled entry is older
        than ``max_age_sec`` (a periodic payout), so tiny balances are not paid out one by one.
        """
        async with self._settle_lock:
            return await self._run_settlement(mode, min_usd, max_age_sec)

    async def _run_settlement(self, mode: str, min_usd: str | Decimal | None,
                              max_age_sec: int | None) -> list[dict[str, Any]]:
        assert self.rt.guard
        treasury = self.rt.treasuries[MERCHANT_KEY]
        threshold = to_decimal(min_usd) if min_usd is not None else None
        cutoff = iso(now() - timedelta(seconds=max_age_sec)) if max_age_sec else None
        results = []
        await self._reconcile_settlements()
        rows = self.db.query("SELECT provider_id, COUNT(*) AS n, MIN(created_at) AS oldest FROM ledger "
                             "WHERE status = 'unsettled' GROUP BY provider_id")
        for r in rows:
            entries = self.db.query("SELECT id, net, invocation_id, created_at FROM ledger WHERE provider_id = ? "
                                    "AND status = 'unsettled'", (r["provider_id"],))
            if self.reputation:  # payout hold: earnings still held or disputed for this seller's tier stay unsettled
                entries = self.reputation.payable(r["provider_id"], entries)
            amount = sum((to_decimal(e["net"]) for e in entries), start=Decimal(0))
            prov = self.provider(r["provider_id"])
            if not prov or amount < Decimal("0.01"):
                continue
            if mode == "auto":
                due_amount = threshold is not None and amount >= threshold
                # age of what can be paid now: an entry that is held or disputed must not make every later
                # small amount count as overdue
                oldest = min((e["created_at"] for e in entries), default=r["oldest"])
                due_age = cutoff is not None and bool(oldest) and oldest <= cutoff
                if not (due_amount or due_age):
                    continue
            sid = new_id("stl")
            rec = {"id": sid, "provider_id": prov["id"], "amount": fmt_amount(amount), "entries": len(entries),
                   "created_at": iso_now(), "mode": mode}
            ids = [e["id"] for e in entries]
            marks = ",".join("?" * len(ids))
            in_flight = False  # the transfer may still go out: its entries must not be paid or refunded meanwhile
            try:
                d = await self.rt.guard.transfer(treasury["id"], prov["payout_address"], fmt_amount(amount),
                                                 purpose="settlement", reference={"batch_id": sid},
                                                 memo=f"Settlement to {prov['name']}")
                seen = await self._transfer_outcome(d)
                rec.update({"status": {True: "executed", False: "failed", None: "unconfirmed"}[seen]
                            if d.get("execution_status") == "executed" else d.get("execution_status"),
                            "tx_hash": d.get("tx_hash"), "decision_id": d.get("decision_id")})
                if seen is True:
                    self.db.execute(f"UPDATE ledger SET status = 'settled', settlement_id = ? WHERE id IN ({marks})",
                                    [sid, *ids])
                else:
                    in_flight = seen is None and d.get("execution_status") not in ("failed", "rejected")
            except PaymentBlocked as e:
                rec.update({"status": "blocked", "error": e.decision.get("summary"), "decision_id": e.decision.get("decision_id")})
            except ApprovalPending as e:  # it goes out when a person approves it in the guard
                rec.update({"status": "approval", "error": "Waiting for human approval in the Spend Guard",
                            "decision_id": e.decision.get("decision_id")})
                in_flight = True
            except GuardError as e:  # the guard said it failed, or said nothing: only the first is "not sent"
                body = e.body if isinstance(e.body, dict) else {}
                failed = body.get("execution_status") in ("failed", "rejected")
                rec.update({"status": "failed" if failed else "unknown", "error": str(e), "decision_id": body.get("decision_id")})
                in_flight = not failed
            if in_flight:
                self.db.execute(f"UPDATE ledger SET status = 'settling', settlement_id = ? WHERE id IN ({marks})",
                                [sid, *ids])
            self.db.insert("settlements", rec)
            results.append({**rec, "provider_name": prov["name"]})
        return results

    async def _transfer_outcome(self, d: dict[str, Any]) -> bool | None:
        """Did the treasury transfer of this guard decision happen? True: the chain shows it. False: it did not
        and will not (refused, or its transaction failed). None: not known yet. The guard says "executed" as soon
        as the transaction is out, so that word alone is not taken for "paid"."""
        status = d.get("execution_status")
        if d.get("result") in ("deny", "rejected") or status in ("rejected", "failed"):
            return False
        if status != "executed":
            return None
        seen = (d.get("payment") or {}).get("status")
        if seen not in ("included", "failed") and d.get("tx_hash"):
            try:  # the guard stopped watching after a few seconds: ask the chain's own record
                async with httpx.AsyncClient(timeout=10) as c:
                    r = await c.get(f"{self.rt.gateway_url}/sandbox/chain/txs/{d['tx_hash']}")
                seen = r.json().get("status") if r.status_code == 200 else None
            except (httpx.HTTPError, ValueError):
                seen = None
        return True if seen == "included" else False if seen == "failed" else None

    async def _reconcile_settlements(self) -> None:
        """Settlements whose transfer was left open (waiting for a person, no answer, not yet in a block): ask how
        each ended. Paid → its entries are settled. Not paid → they are owed again. Still open → nothing changes."""
        assert self.rt.guard
        for st in self.db.query("SELECT * FROM settlements WHERE status IN ('approval', 'unknown', 'unconfirmed') "
                                "AND decision_id IS NOT NULL"):
            try:
                d = await self.rt.guard.get_decision(st["decision_id"])
            except GuardError:
                continue
            self._close_settlement(st["id"], await self._transfer_outcome(d), d.get("tx_hash"))

    def _close_settlement(self, sid: str, paid: bool | None, tx_hash: str | None = None) -> None:
        if paid is True:
            self.db.execute("UPDATE ledger SET status = 'settled' WHERE settlement_id = ? AND status = 'settling'", (sid,))
            self.db.update("settlements", "id", sid, {"status": "executed", "tx_hash": tx_hash, "error": None})
        elif paid is False:
            self.db.execute("UPDATE ledger SET status = 'unsettled', settlement_id = NULL WHERE settlement_id = ? "
                            "AND status = 'settling'", (sid,))
            self.db.update("settlements", "id", sid, {"status": "rejected"})

    async def resolve_settlement(self, settlement_id: str, sent: bool) -> tuple[int, dict[str, Any]]:
        """The operator looked for themselves at a settlement the market could not follow (no decision to ask
        about): the seller has the money, or nothing went out and it is owed again."""
        async with self._settle_lock:
            st = self.db.one("SELECT * FROM settlements WHERE id = ?", (settlement_id,))
            if not st or st["status"] not in ("approval", "unknown", "unconfirmed") or (st["status"] == "approval" and not sent):
                # a transfer waiting for a person's approval can still go out: "not sent" cannot be asserted yet
                return 409, {"error": "nothing_to_resolve",
                             "message": "This is not a settlement for the operator to resolve by hand"}
            if not sent and (st.get("tx_hash") or st["status"] == "unconfirmed"):
                # a transaction for this payout exists: calling it "not sent" would make its entries owed again
                # and pay the seller twice. It can only be followed, or confirmed as sent
                return 409, {"error": "settlement_has_transaction", "settlement": st,
                             "message": "A transaction for this settlement is already out. Wait for it to be included "
                                        "in a block, or resolve it as sent"}
            if not sent and st.get("decision_id"):
                # the guard has a record of this transfer: "not sent" is the guard's to say, not the operator's
                assert self.rt.guard
                try:
                    d = await self.rt.guard.get_decision(st["decision_id"])
                    seen = await self._transfer_outcome(d)
                except GuardError:
                    d, seen = {}, None
                if seen is not False:
                    self._close_settlement(settlement_id, seen, d.get("tx_hash"))  # paid: settled. Unknown: unchanged
                    return 409, {"error": "settlement_not_refused",
                                 "settlement": self.db.one("SELECT * FROM settlements WHERE id = ?", (settlement_id,)),
                                 "message": "The Spend Guard's record does not show this transfer as refused or "
                                            "failed. It may have gone out, so it cannot be resolved as not-sent"}
            self._close_settlement(settlement_id, sent, st.get("tx_hash"))
            return 200, self.db.one("SELECT * FROM settlements WHERE id = ?", (settlement_id,))  # type: ignore[return-value]

    async def fund_rail_earning(self, invocation_id: str) -> tuple[int, dict[str, Any]]:
        """A sale paid through the HSP MCP rail put its money at our address on another chain, not in the treasury
        settlements are paid from. Its entry waits ("rail") until the operator has moved the money and says so."""
        async with self._settle_lock:
            entry = self.db.one("SELECT * FROM ledger WHERE invocation_id = ?", (invocation_id,))
            if not entry or entry["status"] != "rail":
                return 409, {"error": "not_a_rail_earning", "message": "This is not a sale received through the HSP rail "
                             "whose money has not been moved yet"}
            self.db.update("ledger", "invocation_id", invocation_id, {"status": "unsettled"})
            return 200, {"invocation_id": invocation_id, "status": "unsettled"}

    def _finish_refund(self, inv: dict[str, Any], entry: dict[str, Any], d: dict[str, Any]) -> dict[str, Any]:
        """The buyer has the money back: void the seller's entry and mark the call. Safe to run again."""
        refund = {"status": "executed", "tx_hash": d.get("tx_hash"), "amount": d.get("amount") or entry["gross"],
                  "decision_id": d.get("decision_id"), "reason": "bad_review"}
        if entry["status"] != "refunded":
            self.db.update("ledger", "invocation_id", inv["id"], {"status": "refunded"})
            self.db.execute("UPDATE agents SET revenue_usd = ? WHERE id = ?", (fmt_amount(max(
                Decimal(0), to_decimal(self.agent(inv["agent_id"])["revenue_usd"] or 0) - to_decimal(entry["net"]))),
                inv["agent_id"]))
        if inv["status"] != "refunded":
            self.db.update("invocations", "id", inv["id"], {"status": "refunded", "refund": dumps(refund),
                                                            "error": "Refunded by the operator after a bad review"})
        return refund

    async def release_disputed(self, invocation_id: str, by: str) -> tuple[int, dict[str, Any]]:
        """The operator finds for the seller. Under the same lock as refunds and settlements."""
        assert self.reputation
        async with self._settle_lock:
            return self.reputation.release_dispute(invocation_id, by)

    async def resolve_refund(self, invocation_id: str, sent: bool, by: str) -> tuple[int, dict[str, Any]]:
        """The operator looked for themselves at a refund whose outcome the market could not learn (the request
        died half-way, no decision id), or refunded a payment this market cannot send back itself (HSP MCP rail).
        ``sent``: the buyer has the money. Not ``sent``: nothing went out, so refund or release is open again."""
        rep = self.reputation
        assert rep
        async with self._settle_lock:
            inv = self.invocation(invocation_id)
            entry = self.db.one("SELECT * FROM ledger WHERE invocation_id = ?", (invocation_id,))
            d = rep.dispute(invocation_id)
            open_refund = bool(d and d["decision"] == "refund" and d["status"] in ("sending", "unknown", "unconfirmed"))
            off_market = bool(inv and not d and rep.bad_review(invocation_id)
                              and str(inv.get("payment_id") or "").startswith("hsp-mcp:"))
            if (not inv or not entry or entry["status"] not in ("unsettled", "rail")
                    or not (open_refund or (sent and off_market))):
                return 409, {"error": "nothing_to_resolve", "dispute": d,
                             "message": "There is no refund for the operator to check and resolve by hand"}
            if not sent and (d.get("tx_hash") or d["status"] == "unconfirmed"):
                # a transaction for this refund exists: it cannot be declared "not sent", only followed or confirmed
                return 409, {"error": "refund_has_transaction", "dispute": d,
                             "message": "A transaction for this refund is already out. Wait for it to be included in "
                                        "a block, or resolve it as sent"}
            if not sent:
                return 200, {"dispute": rep.note_dispute(invocation_id, "refund", "blocked", by=by,
                                                         error="Confirmed by the operator: the transfer did not go out")}
            d = rep.note_dispute(invocation_id, "refund", "done", by=by, amount=(d or {}).get("amount") or entry["gross"],
                                 error="Confirmed by the operator: the buyer was refunded")
            return 200, {"dispute": d, "refund": self._finish_refund(inv, entry, d)}

    async def refund_disputed(self, invocation_id: str, by: str) -> tuple[int, dict[str, Any]]:
        """The operator finds for the buyer of a badly reviewed call: the whole payment goes back from the treasury
        and the seller's ledger entry is void. Runs under the settlement lock, so the same money cannot be paid
        out to the seller meanwhile. The decision is written before the transfer is asked for, and a transfer
        whose outcome is not known is looked up, never sent a second time."""
        rep = self.reputation
        assert rep and self.rt.guard
        async with self._settle_lock:
            inv = self.invocation(invocation_id)
            entry = self.db.one("SELECT * FROM ledger WHERE invocation_id = ?", (invocation_id,))
            d = rep.dispute(invocation_id)
            # a refund that is out is followed to its end even if the review was dropped meanwhile
            open_refund = bool(d and d["decision"] == "refund" and d["status"] != "blocked")
            if not inv or not entry or not (open_refund or rep.bad_review(invocation_id)):
                return 404, {"error": "no_dispute", "message": "This payment is not held back by a bad review"}
            if d and d["decision"] == "release":
                return 409, {"error": "released", "message": "This payment has already been released to the seller", "dispute": d}
            if entry["status"] == "refunded" or (d and d["decision"] == "refund" and d["status"] == "done"):
                return 200, {"dispute": d, "refund": self._finish_refund(inv, entry, d or {})}
            if entry["status"] == "rail":
                return 409, {"error": "not_refundable", "dispute": d,
                             "message": "A payment received through the HSP rail is not in the market's treasury. "
                                        "Refund it by hand, then resolve it as sent"}
            if entry["status"] != "unsettled":
                return 409, {"error": "already_settled",
                             "message": "This payment has been paid out to the seller, or its payout is in progress"}
            if open_refund:  # sending | approval | unknown | unconfirmed: a transfer may exist
                if not d.get("decision_id"):
                    return 409, {"error": "refund_unknown", "dispute": d,
                                 "message": "The outcome of the earlier refund request is not known. Check the Spend "
                                            "Guard's record, then resolve it as sent or not-sent"}
                try:
                    out = await self.rt.guard.get_decision(d["decision_id"])
                except GuardError as e:
                    return 502, {"error": "guard_unreachable", "message": str(e), "dispute": d}
            else:
                order = await self.rt.paywalls[MERCHANT_KEY].refresh(inv["payment_id"])
                if not order or order.get("status") != "paid":
                    return 409, {"error": "not_refundable", "message": "The payment is not in a state that can be refunded"}
                rep.note_dispute(invocation_id, "refund", "sending", by=by, amount=order["amount"], error=None,
                                 decision_id=None, tx_hash=None)
                try:
                    out = await self.rt.refund(MERCHANT_KEY, order, memo=f"Refund, bad review {invocation_id}")
                except PaymentBlocked as e:  # policy said no: nothing was sent, the operator may try again
                    d = rep.note_dispute(invocation_id, "refund", "blocked", error=e.decision.get("summary") or str(e),
                                         decision_id=e.decision.get("decision_id"))
                    return 403, {"error": "refund_blocked", "message": d["error"], "dispute": d}
                except ApprovalPending as e:  # it goes out when a person approves it in the guard
                    d = rep.note_dispute(invocation_id, "refund", "approval", decision_id=e.decision.get("decision_id"),
                                         error="Waiting for human approval in the Spend Guard")
                    return 202, {"dispute": d}
                except ValueError as e:  # refused before anything was asked for (the order names no payer)
                    d = rep.note_dispute(invocation_id, "refund", "blocked", error=str(e))
                    return 409, {"error": "not_refundable", "message": str(e), "dispute": d}
                except GuardError as e:  # the guard's "it failed" carries the decision; silence carries nothing
                    body = e.body if isinstance(e.body, dict) else {}
                    if not body.get("decision_id"):
                        d = rep.note_dispute(invocation_id, "refund", "unknown", error=str(e))
                        return 502, {"error": "refund_unknown", "message": str(e), "dispute": d}
                    out = body
            d = rep.dispute(invocation_id) or {}
            did, status = out.get("decision_id") or d.get("decision_id"), out.get("execution_status")
            if out.get("result") in ("deny", "rejected") or status in ("rejected", "failed"):
                d = rep.note_dispute(invocation_id, "refund", "blocked", decision_id=did,
                                     error=out.get("summary") or out.get("error") or str(status))
                return 403, {"error": "refund_blocked", "message": d["error"], "dispute": d}
            seen = await self._transfer_outcome(out) if status == "executed" else None
            if seen is True:
                d = rep.note_dispute(invocation_id, "refund", "done", tx_hash=out.get("tx_hash"), error=None, decision_id=did)
                return 200, {"dispute": d, "refund": self._finish_refund(inv, entry, d)}
            if status == "executed" and seen is False:  # its transaction failed on-chain: nothing reached the buyer
                d = rep.note_dispute(invocation_id, "refund", "blocked", tx_hash=None, decision_id=did,
                                     error=f"The refund transaction failed: {out.get('tx_hash')}")
                return 403, {"error": "refund_blocked", "message": d["error"], "dispute": d}
            if status == "executed":  # broadcast, not yet seen in a block: not done until the chain shows it
                d = rep.note_dispute(invocation_id, "refund", "unconfirmed", tx_hash=out.get("tx_hash"), decision_id=did,
                                     error="The transfer was sent but is not confirmed in a block yet")
                return 202, {"dispute": d}
            d = rep.note_dispute(invocation_id, "refund", "approval" if out.get("approval_id") else "unknown",
                                 decision_id=did, error=f"Not executed yet ({status})")
            return 202, {"dispute": d}

    def stats(self) -> dict[str, Any]:
        q = self.db.scalar
        paid = self.db.query("SELECT amount FROM invocations WHERE status IN ('succeeded','failed','refunded')")
        return {"agents": q("SELECT COUNT(*) FROM agents WHERE status = 'active'"),
                "providers": q("SELECT COUNT(*) FROM providers"),
                "paid_calls": len(paid), "volume_usd": fmt_amount(sum((to_decimal(p["amount"]) for p in paid), start=Decimal(0))),
                "refunds": q("SELECT COUNT(*) FROM invocations WHERE status = 'refunded'"),
                "users": q("SELECT COUNT(*) FROM users")}
