"""AgentPort core: registry, price lists, paid invocation on the HSP MCP rail, execution, refunds, settlement."""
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

from fastapi import HTTPException
from hspkit.canonical import fmt_amount, to_decimal
from hspkit.chain import ChainError
from hspkit.db import Database, dumps, loads
from hspkit.guard_client import ApprovalPending, GuardError, PaymentBlocked
from hspkit.llm import LlmClient
from hspkit.rail import DEFAULT_MERCHANT
from hspkit.runtime import HspRuntime
from hspkit.util import iso, iso_now, new_id, now, parse_iso
from hspkit.x402 import request_fingerprint

from . import pricing
from .agents import BUILTIN_AGENTS, PROVIDERS, AgentContext
from .agents.builtin import offline_mode
from .http_agent import HttpAgentError, call_http_agent, validate_endpoint
from .sandbox_runner import check_code, run_python_agent

log = logging.getLogger("agent_market")

# The team name HSP attributes the market's payments to (``HSP_MCP_MERCHANT``; this is only the default, the running
# value is ``rail.merchant``). Names the market used before are carried over in stored spend policies at start-up.
MERCHANT_NAME = DEFAULT_MERCHANT
LEGACY_MERCHANT_NAMES = ("Agent Market", "AgentPort")
MAX_INPUT_BYTES = 64_000
# A refund that is being sent, one the guard gave no answer about, or a row whose refund was never written (the
# process stopped in between) may be marked as sent by hand only once no automatic transfer for it can still arrive:
# longer than a treasury transfer's authorization lives in the Spend Guard (15 minutes plus its clock margin)
REFUND_BY_HAND_AFTER_SEC = 20 * 60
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
        self.rail: Any = None        # mcp_rail.McpRail, set by the app: every paid call is an HSP order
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
        """Settlement payouts may only go to registered provider payout addresses (treasury and receiving wallet)."""
        addrs = sorted({p["payout_address"].lower() for p in self.providers()})
        wallets = {w["id"] for w in (self.rt.treasury, self.rt.payee) if w}
        for wid in wallets:
            try:
                await self.rt.guard.set_policy(wid, {"allowed_recipients": addrs})
            except GuardError as e:
                log.warning("treasury policy sync failed: %s", e)

    @property
    def custodial(self) -> bool:
        """The guard holds the key of the rail's receiving address: refunds and payouts can go out by themselves."""
        return self.rt.custodial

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

    async def invoke(self, agent_id: str, input_: Any, payment_id: str | None, *, user: dict[str, Any] | None,
                     payer: str | None = None, consumer: str | None = None,
                     client: str = "api") -> tuple[int, dict[str, Any], dict[str, str]]:
        """One paid call on the HSP MCP rail. Without ``payment_id``: open the HSP order and answer 402 with it.
        With ``payment_id`` (the invocation id, or ``hsp-mcp:<flow_id>``): the same request again, after paying —
        the input must be the paid one; the result comes once HSP reports the payment."""
        a = self.agent(agent_id)
        if a["status"] != "active":
            raise HTTPException(409, "This agent is disabled")
        input_ = self.validate_input(a, input_)
        if not user:
            return 401, {"error": "account_required",
                         "message": "Paid calls need an account: sign in, or send a Bearer API token with the pay scope"}, {}
        if payment_id:
            inv_id = self.rail.find(payment_id)
            inv = self.db.one("SELECT agent_id FROM invocations WHERE id = ?", (inv_id,)) if inv_id else None
            if not inv or inv["agent_id"] != agent_id:
                return 402, {"error": "unknown_payment", "message": "Unknown payment ID"}, {}
            status, body = await self.rail.redeem(user, inv_id, input_hash=request_fingerprint(agent_id, input_))
            return status, body, {}
        status, body = await self.rail.create(user, agent_id, input_, payer, client=client, consumer=consumer)
        return status, body, {}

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
        """Refund payments HSP confirmed but whose result was never collected (e.g. a human approved after the
        client gave up), expire orders that were never paid, and follow refunds that were left open. Runs
        periodically from the app."""
        out = await self.rail.sweep(older_than_sec) if self.rail is not None else []
        await self.reconcile_refunds()
        return out

    # ================================================================ refunds of paid calls
    def _refund_view(self, d: dict[str, Any], order: dict[str, Any], reason: str) -> dict[str, Any]:
        return {"status": d.get("execution_status"), "tx_hash": d.get("tx_hash"), "amount": order["amount_usd"],
                "decision_id": d.get("decision_id"), "reason": reason,
                "explorer_url": d.get("explorer_url") or self.rt.rail.tx_url(d.get("tx_hash")),
                **({"error": d["error"]} if d.get("error") else {})}

    async def refund_call(self, order: dict[str, Any], *, reason: str, memo: str) -> tuple[str | None, dict[str, Any]]:
        """Send a paid call's money back to the wallet that paid it (failed run, result never collected).
        Returns (new invocation status or None to keep it, refund record). A transfer whose outcome is not known is
        recorded as such and followed by ``reconcile_refunds``; it is never sent twice. When the market does not hold
        the receiving key, or the guard cannot send, the refund is left to the operator (``manual``). When the guard
        gave no answer at all it is ``unknown``: it may have signed and sent (see ``mark_refund_sent``)."""
        manual = {"status": "manual", "amount": order["amount_usd"], "reason": reason}
        if not self.custodial:
            return None, {**manual, "note": "The money is at an address whose key the market does not hold: the "
                                            "operator refunds the payer by hand"}
        try:
            d = await self.rt.refund({"payer": order["payer"], "amount": order["amount_usd"], "flow_id": order["flow_id"],
                                      "tx_hash": order.get("tx_hash")}, memo=memo)
        except PaymentBlocked as e:
            return None, {**manual, "decision_id": e.decision.get("decision_id"),
                          "error": e.decision.get("summary") or str(e)}
        except ApprovalPending as e:  # goes out when a person approves it in the guard
            return None, {**manual, "status": "approval", "decision_id": e.decision.get("decision_id"),
                          "error": "Waiting for human approval in the Spend Guard"}
        except ValueError as e:
            return None, {**manual, "error": str(e)}
        except GuardError as e:
            body = e.body if isinstance(e.body, dict) else {}
            if body.get("decision_id") and body.get("execution_status") not in ("failed", "rejected"):
                d = body  # the guard kept a record: it is followed like any other open refund
            elif not body.get("decision_id") and (not isinstance(e.body, dict) or e.status == 0 or e.status >= 500):
                # no answer about this refund (no reply, or the guard failed while answering): whether it signed
                # and sent is not known, so this is not "nothing was sent"
                return None, {**manual, "status": "unknown", "error": str(e)}
            else:
                return None, {**manual, "decision_id": body.get("decision_id"), "error": body.get("error") or str(e)}
        status = d.get("execution_status")
        if status == "executed":
            return "refunded", self._refund_view(d, order, reason)
        if status in ("unconfirmed", "executing", "awaiting_approval"):
            return None, {**self._refund_view(d, order, reason),
                          "status": "approval" if status == "awaiting_approval" else "unconfirmed"}
        return None, {**manual, "decision_id": d.get("decision_id"), "error": d.get("error") or f"Not sent ({status})"}

    async def reconcile_refunds(self) -> int:
        """Refunds of paid calls that were sent without a receipt yet, or wait for a person: ask the guard's record
        how each ended. Done → the call is refunded. Not sent → the operator's. Still open → unchanged."""
        n = 0
        for inv in self.db.query("SELECT id, status, refund FROM invocations WHERE refund IS NOT NULL "
                                 "AND status IN ('failed', 'unredeemed')"):
            refund = loads(inv["refund"], None) or {}
            if refund.get("status") not in ("unconfirmed", "approval") or not refund.get("decision_id"):
                continue
            try:
                d = await self.rt.guard.get_decision(refund["decision_id"])
            except GuardError:
                continue
            es = d.get("execution_status")
            if es == "executed":
                upd = {"status": "refunded", "refund": dumps({**refund, "status": "executed", "tx_hash": d.get("tx_hash"),
                                                              "explorer_url": self.rt.rail.tx_url(d.get("tx_hash"))})}
            elif es in ("failed", "rejected", "blocked", "manual") or d.get("result") in ("deny", "rejected"):
                upd = {"refund": dumps({**refund, "status": "manual", "error": d.get("error") or d.get("summary")
                                        or f"The refund was not sent ({es})"})}
            else:
                continue
            self.db.update("invocations", "id", inv["id"], upd)
            n += 1
        return n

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
        treasury = self.rt.treasury
        if treasury is None or (mode == "auto" and not self.rt.rail.rpc_url):
            return []  # nothing to pay from, or no node to send through: the operator settles by hand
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
        """Did the treasury transfer of this guard decision happen? True: the payment chain shows it. False: it did
        not and will not (refused, nothing sent, or its transaction reverted with the authorization unused). None:
        not known yet. The chain is asked for the receipt itself when the guard's record does not name one."""
        status = d.get("execution_status")
        if d.get("result") in ("deny", "rejected") or status in ("rejected", "failed", "blocked", "manual"):
            return False
        if status != "executed":
            return None
        seen = (d.get("payment") or {}).get("receipt")
        if seen in ("included", "used_by_another_transaction"):
            return True
        if seen in ("reverted", "expired"):
            return False
        chain = self.rt.rail.chain()
        if not d.get("tx_hash") or chain is None:
            return None
        try:
            r = await chain.receipt(d["tx_hash"])
        except ChainError:
            return None
        if not isinstance(r, dict):
            return None
        return True if r.get("status") == "0x1" else False if r.get("status") == "0x0" else None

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
        """A sale whose money arrived at a receiving address the market holds no key for. Its entry waits ("rail")
        until the operator has moved the money to the treasury settlements are paid from, and says so."""
        async with self._settle_lock:
            entry = self.db.one("SELECT * FROM ledger WHERE invocation_id = ?", (invocation_id,))
            if not entry or entry["status"] != "rail":
                return 409, {"error": "not_a_rail_earning", "message": "This is not a sale whose money is still waiting "
                             "to be moved to the treasury"}
            self.db.update("ledger", "invocation_id", invocation_id, {"status": "unsettled"})
            return 200, {"invocation_id": invocation_id, "status": "unsettled"}

    async def mark_refund_sent(self, invocation_id: str, *, tx_hash: str | None, by: str) -> tuple[int, dict[str, Any]]:
        """The operator sent a paid call's refund by hand (the market holds no key for the receiving address, or
        the guard could not send it): the call counts as refunded and leaves the operator's queue. Once only; the
        transaction hash, when given, is shown with the call."""
        if tx_hash is not None and not re.fullmatch(r"0x[0-9a-fA-F]{64}", tx_hash):
            return 400, {"error": "bad_tx_hash", "message": "tx_hash must be 0x and 64 hex characters"}
        async with self._settle_lock:
            inv = self.invocation(invocation_id)
            order = self.rail.paid_order(invocation_id) if inv and self.rail else None
            if not inv or not order:
                return 404, {"error": "not_found", "message": "No paid HSP order for this call"}
            refund = inv.get("refund") if isinstance(inv.get("refund"), dict) else {}
            if inv["status"] == "refunded" or refund.get("status") == "executed":
                return 409, {"error": "already_refunded", "message": "This call is already refunded", "refund": refund}
            by_hand = refund.get("status") == "manual"
            if refund.get("status") in (None, "sending", "unknown"):
                ended = parse_iso(inv.get("completed_at"))
                by_hand = ended is not None and (now() - ended).total_seconds() > REFUND_BY_HAND_AFTER_SEC
            if inv["status"] not in ("failed", "unredeemed", "refund_failed") or not by_hand:
                return 409, {"error": "not_a_manual_refund", "message": "This call has no refund waiting to be sent by "
                             "hand (only a failed or uncollected paid call whose refund is manual)", "refund": refund}
            done = {**refund, "status": "executed", "manual": True, "amount": refund.get("amount") or order["amount"],
                    "tx_hash": tx_hash, "explorer_url": self.rail.cfg.tx_url(tx_hash) if tx_hash else None,
                    "sent_by": by, "sent_at": iso_now()}
            self.db.update("invocations", "id", invocation_id, {"status": "refunded", "refund": dumps(done)})
            entry = self.db.one("SELECT status FROM ledger WHERE invocation_id = ?", (invocation_id,))
            if entry and entry["status"] in ("unsettled", "rail"):  # a sale that was never paid out earns nothing
                self.db.update("ledger", "invocation_id", invocation_id, {"status": "refunded"})
            return 200, {"invocation_id": invocation_id, "status": "refunded", "refund": done}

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
        died half-way, no decision id), or refunded a payment this market cannot send back itself (its money is at
        a receiving address whose key the market does not hold).
        ``sent``: the buyer has the money. Not ``sent``: nothing went out, so refund or release is open again."""
        rep = self.reputation
        assert rep
        async with self._settle_lock:
            inv = self.invocation(invocation_id)
            entry = self.db.one("SELECT * FROM ledger WHERE invocation_id = ?", (invocation_id,))
            d = rep.dispute(invocation_id)
            open_refund = bool(d and d["decision"] == "refund" and d["status"] in ("sending", "unknown", "unconfirmed"))
            # the money was received at an address whose key the market does not hold (still there: "rail", or
            # moved by the operator to the treasury: "unsettled"): only a person can send it back. A dispute the
            # market already noted as "blocked" here never reached the guard (nothing was sent)
            off_market = bool(inv and entry and rep.bad_review(invocation_id)
                              and (entry["status"] == "rail" or not self.rt.custodial)
                              and (not d or (d["decision"] == "refund" and d["status"] == "blocked"
                                             and not d.get("decision_id") and not d.get("tx_hash"))))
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
        assert rep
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
            if entry["status"] == "rail" or (entry["status"] == "unsettled" and not self.rt.custodial and not open_refund):
                return 409, {"error": "not_refundable", "dispute": d,
                             "message": "This payment was received at an address whose key the market does not hold. "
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
                order = self.rail.paid_order(invocation_id) if self.rail is not None else None
                if not order:
                    return 409, {"error": "not_refundable", "message": "The payment is not in a state that can be refunded"}
                rep.note_dispute(invocation_id, "refund", "sending", by=by, amount=order["amount"], error=None,
                                 decision_id=None, tx_hash=None)
                try:
                    out = await self.rt.refund(order, memo=f"Refund, bad review {invocation_id}")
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
            if status == "manual":  # no sender for the payment chain: nothing went out, a person sends it
                d = rep.note_dispute(invocation_id, "refund", "unknown", decision_id=did, tx_hash=None,
                                     error="No sender is configured for the payment chain. Refund the buyer by hand, "
                                           "then resolve it as sent")
                return 202, {"dispute": d}
            if status in ("executed", "unconfirmed"):  # sent, not yet seen in a block: not done until the chain shows it
                d = rep.note_dispute(invocation_id, "refund", "unconfirmed", tx_hash=out.get("tx_hash"), decision_id=did,
                                     error="The transfer was sent but is not confirmed in a block yet")
                return 202, {"dispute": d}
            d = rep.note_dispute(invocation_id, "refund", "approval" if out.get("approval_id") else "unknown",
                                 decision_id=did, error=f"Not executed yet ({status})")
            return 202, {"dispute": d}

    def stats(self) -> dict[str, Any]:
        q = self.db.scalar
        paid = self.db.query("SELECT amount FROM invocations WHERE status IN ('succeeded','failed','refunded','unredeemed')")
        return {"agents": q("SELECT COUNT(*) FROM agents WHERE status = 'active'"),
                "providers": q("SELECT COUNT(*) FROM providers"),
                "paid_calls": len(paid), "volume_usd": fmt_amount(sum((to_decimal(p["amount"]) for p in paid), start=Decimal(0))),
                "refunds": q("SELECT COUNT(*) FROM invocations WHERE status = 'refunded'"),
                "users": q("SELECT COUNT(*) FROM users")}
