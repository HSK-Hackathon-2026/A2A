"""Spend Guard engine — built into Delego.

The agent (gemma4 chat, MCP-delegated clients, the OpenAI-compatible API) never holds a key. It asks the guard to
pay an HSP flow. The guard:
  1. fetches the Cart Mandate from the HSP gateway (never trusts the caller's copy),
  2. verifies the merchant's ES256K authorization and cart_hash,
  3. evaluates the wallet's spend policy (limits, recipients, expiry, budgets, velocity),
  4. only then decrypts the custodied key, signs the Payment Mandate (EIP-712) and
     submits it to the gateway, and tracks the on-chain status.
Denied requests never reach the signer — the block happens at the signing step.
"""
from __future__ import annotations

import asyncio
import logging
import secrets
import time
import weakref
from collections.abc import Callable
from datetime import timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx
from hspkit import es256k
from hspkit.canonical import fmt_amount, hash_canonical, to_decimal, to_units
from hspkit.db import Database, dumps, loads
from hspkit.mandate import (
    attach_signature,
    build_payment_mandate,
    checksum,
    new_wallet,
    sign_typed_data,
    transfer_authorization,
)
from hspkit.merchant import SUCCESS_STATES, amount_due, meets_confirmation
from hspkit.networks import find_token
from hspkit.policy import Decision, GuardContext, PaymentIntent, ScopeState, SpendPolicy, evaluate
from hspkit.util import iso, iso_now, new_id, now, parse_iso

from .custody import Custody
from .rules import RULE_NAMES, channel_label, channel_of
from .store import SCHEMA

log = logging.getLogger("agent_market.guard")


class GuardHttpError(Exception):
    def __init__(self, status: int, detail: Any):
        super().__init__(str(detail))
        self.status = status
        self.detail = detail


DEFAULT_POLICY: dict[str, dict[str, Any]] = {
    "agent": {"max_per_tx_usd": "1.00", "daily_limit_usd": "20.00"},
    "human": {"max_per_tx_usd": "100.00", "daily_limit_usd": "500.00"},
    "treasury": {"max_per_tx_usd": "500.00", "daily_limit_usd": "5000.00",
                 "allowed_purposes": ["refund", "settlement", "payout"]},
}


class Guard:
    def __init__(self, data_dir: Path, gateway_url: str, mode: str = "sandbox"):
        data_dir.mkdir(parents=True, exist_ok=True)
        self.db = Database(data_dir / "guard.db", SCHEMA)
        self.custody = Custody(data_dir)
        self.gateway_url = gateway_url.rstrip("/")
        self.mode = mode
        # sandbox: the gateway is the trust root — merchant directory, faucet, failure simulation
        self.sandbox = mode == "sandbox"
        # chain helpers (/sandbox/balances, /sandbox/chain/*: balances, relayer transfers). Also served by our live
        # bridge in front of HashKey's HSP — the app turns this on after its health check. The bridge's merchant
        # directory is never trusted in live mode (it may still list sandbox-era keys under our merchant's name).
        self.helpers = self.sandbox
        # one gateway client per event loop: the engine is reached from the server loop and, through the in-process
        # transport, from any other loop that holds a guard client (tests, scripts)
        self._http: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, httpx.AsyncClient] = weakref.WeakKeyDictionary()
        self._tasks: list[asyncio.Task] = []
        self._dir_synced = 0.0
        # flow_id -> {"agent_id", "agent_name", "category"}: set by the host (the market owns the flow → skill mapping)
        self.item_resolver: Callable[[str], dict[str, Any] | None] | None = None

    async def http(self) -> httpx.AsyncClient:
        loop = asyncio.get_running_loop()
        c = self._http.get(loop)
        if c is None or c.is_closed:
            c = self._http[loop] = httpx.AsyncClient(timeout=15)
        return c

    # ================================================================ projects
    def bootstrap_project(self, name: str, admin: bool = False) -> str:
        row = self.db.one("SELECT api_key FROM projects WHERE name = ?", (name,))
        if row:
            return row["api_key"]
        key = "gk_" + secrets.token_urlsafe(24)
        self.db.insert("projects", {"name": name, "api_key": key, "is_admin": int(admin), "created_at": iso_now()})
        return key

    def project_by_key(self, key: str) -> dict[str, Any] | None:
        return self.db.one("SELECT * FROM projects WHERE api_key = ?", (key,))

    def projects(self) -> list[dict[str, Any]]:
        return [{"name": r["name"], "created_at": r["created_at"]} for r in self.db.query("SELECT * FROM projects")]

    # ================================================================ wallets
    def _policy_for(self, kind: str, override: dict[str, Any] | None) -> SpendPolicy:
        base = dict(DEFAULT_POLICY.get(kind, DEFAULT_POLICY["agent"]))
        base.update({k: v for k, v in (override or {}).items() if v is not None})
        return SpendPolicy(**base)

    def create_wallet(self, project: str, label: str, kind: str, owner: str | None,
                      policy: dict[str, Any] | None) -> dict[str, Any]:
        if kind not in ("agent", "human", "treasury"):
            raise GuardHttpError(400, "kind must be agent | human | treasury")
        pol = self._policy_for(kind, policy)
        key, address = new_wallet()
        wid = new_id("w")
        self.db.insert("wallets", {"id": wid, "project": project, "label": label, "kind": kind, "owner": owner,
                                   "address": address, "enc_key": self.custody.seal(key), "frozen": 0,
                                   "policy": pol.model_dump_json(), "created_at": iso_now(), "updated_at": iso_now()})
        return self.wallet_view(self.wallet_row(wid))  # type: ignore[arg-type]

    def wallet_row(self, wallet_id: str) -> dict[str, Any] | None:
        return self.db.one("SELECT * FROM wallets WHERE id = ?", (wallet_id,))

    def wallet_for(self, project: dict[str, Any], wallet_id: str) -> dict[str, Any]:
        w = self.wallet_row(wallet_id)
        if not w or (not project.get("is_admin") and w["project"] != project["name"]):
            raise GuardHttpError(404, "wallet not found")
        return w

    def wallet_view(self, w: dict[str, Any]) -> dict[str, Any]:
        spent_24h = self._spent(w["id"], 24 * 3600)
        return {"id": w["id"], "project": w["project"], "label": w["label"], "kind": w["kind"], "owner": w["owner"],
                "address": w["address"], "frozen": bool(w["frozen"]), "policy": loads(w["policy"]),
                "spent_24h_usd": fmt_amount(spent_24h), "created_at": w["created_at"]}

    def list_wallets(self, project: str | None, kind: str | None = None) -> list[dict[str, Any]]:
        sql, args = "SELECT * FROM wallets WHERE 1=1", []
        if project:
            sql += " AND project = ?"
            args.append(project)
        if kind:
            sql += " AND kind = ?"
            args.append(kind)
        return [self.wallet_view(w) for w in self.db.query(sql + " ORDER BY created_at", args)]

    def set_policy(self, wallet_id: str, policy: dict[str, Any]) -> dict[str, Any]:
        w = self.wallet_row(wallet_id)
        if not w:
            raise GuardHttpError(404, "wallet not found")
        merged = {**loads(w["policy"]), **policy}
        pol = SpendPolicy(**merged)
        self.db.update("wallets", "id", wallet_id, {"policy": pol.model_dump_json(), "updated_at": iso_now()})
        return self.wallet_view(self.wallet_row(wallet_id))  # type: ignore[arg-type]

    def replace_policy(self, wallet_id: str, policy: SpendPolicy) -> dict[str, Any]:
        if not self.wallet_row(wallet_id):
            raise GuardHttpError(404, "wallet not found")
        self.db.update("wallets", "id", wallet_id, {"policy": policy.model_dump_json(), "updated_at": iso_now()})
        return self.wallet_view(self.wallet_row(wallet_id))  # type: ignore[arg-type]

    def default_policy(self, kind: str, override: dict[str, Any] | None = None) -> SpendPolicy:
        return self._policy_for(kind, override)

    def set_frozen(self, wallet_id: str, frozen: bool) -> dict[str, Any]:
        self.db.update("wallets", "id", wallet_id, {"frozen": int(frozen), "updated_at": iso_now()})
        return self.wallet_view(self.wallet_row(wallet_id))  # type: ignore[arg-type]

    async def balances(self, address: str) -> list[dict[str, Any]]:
        if not self.helpers:
            return []
        try:
            r = await (await self.http()).get(f"{self.gateway_url}/sandbox/balances/{address}")
            return r.json().get("balances", [])
        except httpx.HTTPError:
            return []

    async def faucet(self, wallet_id: str, amount: str, token: str) -> dict[str, Any]:
        if not self.sandbox:
            raise GuardHttpError(400, "faucet is only available in sandbox mode")
        w = self.wallet_row(wallet_id)
        if not w:
            raise GuardHttpError(404, "wallet not found")
        r = await (await self.http()).post(f"{self.gateway_url}/sandbox/faucet",
                                           json={"address": w["address"], "amount": amount, "token": token})
        if r.status_code >= 400:
            raise GuardHttpError(r.status_code, r.json())
        return r.json()["data"]

    # ================================================================ budgets
    def create_budget(self, project: str, wallet_id: str, scope_id: str, limit_usd: str, label: str | None,
                      ttl_sec: int | None) -> dict[str, Any]:
        to_decimal(limit_usd)
        exp = iso(now() + timedelta(seconds=ttl_sec)) if ttl_sec else None
        existing = self.db.one("SELECT * FROM budgets WHERE scope_id = ?", (scope_id,))
        if existing:
            if existing["wallet_id"] != wallet_id:
                raise GuardHttpError(409, "scope_id already bound to another wallet")
            self.db.update("budgets", "scope_id", scope_id, {"limit_usd": fmt_amount(limit_usd), "label": label,
                                                             "expires_at": exp})
        else:
            self.db.insert("budgets", {"scope_id": scope_id, "wallet_id": wallet_id, "project": project,
                                       "label": label, "limit_usd": fmt_amount(limit_usd), "expires_at": exp,
                                       "created_at": iso_now()})
        return self.budget_view(scope_id)  # type: ignore[return-value]

    def budget_view(self, scope_id: str) -> dict[str, Any] | None:
        b = self.db.one("SELECT * FROM budgets WHERE scope_id = ?", (scope_id,))
        if not b:
            return None
        spent = self._scope_spent(scope_id)
        return {**b, "spent_usd": fmt_amount(spent),
                "remaining_usd": fmt_amount(max(Decimal(0), to_decimal(b["limit_usd"]) - spent))}

    def budgets(self, wallet_id: str) -> list[dict[str, Any]]:
        rows = self.db.query("SELECT scope_id FROM budgets WHERE wallet_id = ? ORDER BY created_at DESC", (wallet_id,))
        counts = {r["scope_id"]: r["n"] for r in self.db.query(
            "SELECT scope_id, COUNT(*) AS n FROM decisions WHERE wallet_id = ? AND scope_id IS NOT NULL GROUP BY scope_id",
            (wallet_id,))}
        out = []
        for r in rows:
            b = self.budget_view(r["scope_id"])
            if b:
                b["decisions"] = int(counts.get(r["scope_id"], 0))
                out.append(b)
        return out

    def _scope_spent(self, scope_id: str) -> Decimal:
        rows = self.db.query("SELECT amount_usd FROM spend WHERE scope_id = ? AND status IN ('reserved','committed')",
                             (scope_id,))
        return sum((to_decimal(r["amount_usd"]) for r in rows), start=Decimal(0))

    def _spent(self, wallet_id: str, window_sec: int) -> Decimal:
        since = iso(now() - timedelta(seconds=window_sec))
        rows = self.db.query("SELECT amount_usd FROM spend WHERE wallet_id = ? AND status IN ('reserved','committed') "
                             "AND created_at >= ?", (wallet_id, since))
        return sum((to_decimal(r["amount_usd"]) for r in rows), start=Decimal(0))

    def _spend(self, wallet_id: str, decision_id: str, scope_id: str | None, amount: str, status: str) -> None:
        if self.db.one("SELECT 1 FROM spend WHERE decision_id = ?", (decision_id,)):
            self.db.execute("UPDATE spend SET status = ? WHERE decision_id = ?", (status, decision_id))
        else:
            self.db.insert("spend", {"wallet_id": wallet_id, "decision_id": decision_id, "scope_id": scope_id,
                                     "amount_usd": amount, "status": status, "created_at": iso_now()})

    # ================================================================ merchant directory
    async def sync_merchants(self, force: bool = False) -> int:
        if not self.sandbox or (not force and time.time() - self._dir_synced < 5):
            return 0
        try:
            r = await (await self.http()).get(f"{self.gateway_url}/sandbox/merchants")
            rows = r.json()
        except (httpx.HTTPError, ValueError):
            return 0
        for m in rows:
            self.db.insert("merchants", {"name": m["merchant_name"], "public_key_pem": m["public_key_pem"],
                                         "pay_to": dumps(m.get("pay_to") or []), "app_key": m["app_key"],
                                         "source": "sandbox", "updated_at": iso_now()}, or_replace=True)
        # a merchant renamed or removed at the gateway leaves the directory too (manual entries are kept)
        listed = [m["merchant_name"] for m in rows]
        marks = ",".join("?" for _ in listed) or "''"
        self.db.execute(f"DELETE FROM merchants WHERE source = 'sandbox' AND name NOT IN ({marks})", listed)
        self._dir_synced = time.time()
        return len(rows)

    def rename_merchant(self, old_names: list[str] | tuple[str, ...], new_name: str) -> dict[str, int]:
        """A merchant changed its display name: carry every wallet's policy over (allowed merchants), relabel its
        treasury wallets and drop the old directory entries. Idempotent; decisions keep the name they were made for."""
        old = [n for n in old_names if n and n != new_name]
        if not old:
            return {"policies": 0, "wallets": 0, "directory": 0}
        policies = 0
        for w in self.db.query("SELECT id, policy FROM wallets"):
            pol = loads(w["policy"]) or {}
            allowed = pol.get("allowed_merchants") or []
            if not any(n in old for n in allowed):
                continue
            merged: list[str] = []
            for n in allowed:
                n = new_name if n in old else n
                if n not in merged:
                    merged.append(n)
            pol["allowed_merchants"] = merged
            self.db.update("wallets", "id", w["id"], {"policy": SpendPolicy(**pol).model_dump_json(),
                                                     "updated_at": iso_now()})
            policies += 1
        wallets = 0
        for n in old:
            wallets += self.db.execute("UPDATE wallets SET label = ?, updated_at = ? WHERE label = ?",
                                       (f"{new_name} treasury", iso_now(), f"{n} treasury"))
        marks = ",".join("?" for _ in old)
        directory = self.db.execute(f"DELETE FROM merchants WHERE name IN ({marks})", old)
        return {"policies": policies, "wallets": wallets, "directory": directory}

    def add_merchant(self, name: str, public_key_pem: str | None, pay_to: list[str]) -> dict[str, Any]:
        self.db.insert("merchants", {"name": name, "public_key_pem": public_key_pem,
                                     "pay_to": dumps([checksum(a) for a in pay_to]), "app_key": None,
                                     "source": "manual", "updated_at": iso_now()}, or_replace=True)
        return self.merchant(name)  # type: ignore[return-value]

    def merchant(self, name: str) -> dict[str, Any] | None:
        m = self.db.one("SELECT * FROM merchants WHERE name = ?", (name,))
        if m:
            m["pay_to"] = loads(m["pay_to"], [])
        return m

    def merchants(self) -> list[dict[str, Any]]:
        rows = self.db.query("SELECT * FROM merchants ORDER BY name")
        for r in rows:
            r["pay_to"] = loads(r["pay_to"], [])
            r.pop("public_key_pem", None)
        return rows

    # ================================================================ gateway
    async def fetch_flow(self, flow_id: str) -> dict[str, Any]:
        try:
            r = await (await self.http()).get(f"{self.gateway_url}/api/v1/payment/flow/{flow_id}")
        except httpx.HTTPError as e:
            raise GuardHttpError(502, f"HSP gateway unreachable: {e}") from e
        body = r.json()
        if r.status_code != 200 or body.get("code") != 0:
            raise GuardHttpError(404 if r.status_code == 404 else 502, f"flow lookup failed: {body.get('msg')}")
        return body["data"]

    # ================================================================ evaluation
    def _merchant_signature(self, flow: dict[str, Any]) -> tuple[str, int | None]:
        contents = flow["cart_mandate"]["contents"]
        m = self.merchant(contents.get("merchant_name") or flow.get("merchant_name") or "")
        if not m or not m.get("public_key_pem"):
            return "unknown_merchant", None
        try:
            claims = es256k.verify_jwt(flow["cart_mandate"]["merchant_authorization"], m["public_key_pem"],
                                       leeway=10 ** 9)
        except es256k.JwtError:
            return "invalid", None
        if claims.get("cart_hash") != hash_canonical(contents):
            return "hash_mismatch", claims.get("iat")
        return "valid", claims.get("iat")

    def _totals_ok(self, flow: dict[str, Any], idx: int) -> bool:
        contents = flow["cart_mandate"]["contents"]
        try:
            d = contents["payment_request"]["details"]
            items = d.get("display_items") or []
            total = to_decimal(d["total"]["amount"]["value"])
            if items and sum((to_decimal(i["amount"]["value"]) for i in items), start=Decimal(0)) != total:
                return False
            return to_decimal(amount_due(contents, idx)) == to_decimal(flow["options"][idx]["amount_due"])
        except (KeyError, ValueError, IndexError):
            return False

    def _pick_method(self, flow: dict[str, Any], policy: SpendPolicy, method_index: int | None) -> int:
        opts = flow.get("options") or []
        if not opts:
            raise GuardHttpError(400, "flow has no payment options")
        if method_index is not None:
            if method_index < 0 or method_index >= len(opts):
                raise GuardHttpError(400, "method_index out of range")
            return method_index
        allowed_tok = {t.upper() for t in policy.allowed_tokens}
        prefs = sorted(opts, key=lambda o: (o["coin"].upper() not in allowed_tok, o["network"] not in policy.allowed_networks,
                                            o["coin"].upper() != "USDC"))
        return int(prefs[0]["index"])

    def _context(self, w: dict[str, Any], policy: SpendPolicy, intent: PaymentIntent) -> GuardContext:
        since = iso(now() - timedelta(seconds=policy.velocity_window_sec))
        tx_in_window = int(self.db.scalar(
            "SELECT COUNT(*) FROM decisions WHERE wallet_id = ? AND created_at >= ? AND execution_status IN "
            "('executed','executing','committed')", (w["id"], since)) or 0)
        dup = bool(intent.cart_mandate_id and self.db.one(
            "SELECT 1 FROM decisions WHERE wallet_id = ? AND cart_mandate_id = ? AND execution_status IN "
            "('executed','executing','awaiting_approval')", (w["id"], intent.cart_mandate_id)))
        scope = None
        missing = False
        if intent.scope_id:
            b = self.db.one("SELECT * FROM budgets WHERE scope_id = ?", (intent.scope_id,))
            if b and b["wallet_id"] == w["id"]:
                scope = ScopeState(scope_id=b["scope_id"], label=b["label"], limit_usd=b["limit_usd"],
                                   spent_usd=fmt_amount(self._scope_spent(b["scope_id"])),
                                   expires_at=parse_iso(b["expires_at"]))
            else:
                missing = True
        directory = {m["name"]: m["pay_to"] for m in (self.merchant(n) for n in policy.allowed_merchants) if m}
        return GuardContext(now=now(), wallet_frozen=bool(w["frozen"]),
                            spent_24h_usd=fmt_amount(self._spent(w["id"], 24 * 3600)),
                            spent_30d_usd=fmt_amount(self._spent(w["id"], 30 * 24 * 3600)),
                            tx_in_window=tx_in_window, duplicate_cart=dup, scope=scope, scope_missing=missing,
                            merchant_addresses=directory)

    def resolve_item(self, flow_id: str) -> dict[str, Any]:
        """What a flow buys (agent id, name, category) from the host's server-side records — never from the caller."""
        if not self.item_resolver:
            return {}
        try:
            return self.item_resolver(flow_id) or {}
        except Exception:  # noqa: BLE001 - an unknown item falls back to the default skill rule
            log.exception("item resolver failed for %s", flow_id)
            return {}

    def context_for(self, w: dict[str, Any], policy: SpendPolicy, intent: PaymentIntent) -> GuardContext:
        """Evaluation context (spend so far, velocity, budgets, merchant directory) — also used for policy previews."""
        return self._context(w, policy, intent)

    async def evaluate_payment(self, w: dict[str, Any], flow_id: str, method_index: int | None, scope_id: str | None,
                               purpose: str | None, agent: str | None = None
                               ) -> tuple[Decision, PaymentIntent, dict[str, Any], int]:
        flow = await self.fetch_flow(flow_id)
        policy = SpendPolicy(**loads(w["policy"]))
        await self.sync_merchants()
        idx = self._pick_method(flow, policy, method_index)
        opt = flow["options"][idx]
        contents = flow["cart_mandate"]["contents"]
        sig_status, iat = self._merchant_signature(flow)
        if sig_status in ("unknown_merchant", "invalid"):
            # merchant may be new or may have rotated its key in the sandbox directory
            await self.sync_merchants(force=True)
            sig_status, iat = self._merchant_signature(flow)
        intent = PaymentIntent(
            kind="payment", payer=w["address"], merchant_name=contents.get("merchant_name"), pay_to=opt["pay_to"],
            amount_usd=opt["amount_due"], token=opt["coin"], network=opt["network"], cart_mandate_id=contents["id"],
            payment_request_id=contents["payment_request"]["details"]["id"], cart_expiry=parse_iso(contents["cart_expiry"]),
            authorized_at=(now().fromtimestamp(iat, tz=now().tzinfo) if iat else None), merchant_signature=sig_status,
            totals_consistent=self._totals_ok(flow, idx), purpose=purpose, scope_id=scope_id,
            channel=channel_of(agent) if agent else None, **self.resolve_item(flow_id))
        decision = evaluate(policy, intent, self._context(w, policy, intent))
        already_paid = any(p.get("status") in SUCCESS_STATES or p.get("status") in
                           ("payment-submitted", "payment-verified", "payment-processing") for p in flow.get("payments") or [])
        if already_paid and not flow.get("multi_pay"):
            decision.checks.append(decision.checks[0].model_copy(update={
                "code": "FLOW_CONSUMED", "name": "Payment status", "ok": False, "severity": "block",
                "detail": "This Cart Mandate has already been paid"}))
            decision.violations.append(decision.checks[-1])
            decision.result = "deny"
            decision.summary = "Blocked: Cart Mandate already paid"
        return decision, intent, flow, idx

    def _record(self, project: str, w: dict[str, Any], decision: Decision, intent: PaymentIntent, *,
                kind: str, flow: dict[str, Any] | None, method_index: int | None, agent: str | None,
                context: dict[str, Any] | None, execution_status: str) -> str:
        did = new_id("dec")
        items = None
        if flow:
            d = flow["cart_mandate"]["contents"]["payment_request"]["details"]
            items = [{"label": i["label"], "amount": i["amount"]["value"]} for i in d.get("display_items") or []]
            for mod in d.get("modifiers") or []:
                items += [{"label": i["label"], "amount": i["amount"]["value"], "fee": True}
                          for i in mod.get("additional_display_items") or []]
        self.db.insert("decisions", {
            "id": did, "project": project, "wallet_id": w["id"], "wallet_label": w["label"], "payer": w["address"],
            "agent": agent, "scope_id": intent.scope_id, "purpose": intent.purpose, "kind": kind,
            "flow_id": flow["flow_id"] if flow else None, "merchant_name": intent.merchant_name,
            "cart_mandate_id": intent.cart_mandate_id, "payment_request_id": intent.payment_request_id,
            "pay_to": intent.pay_to, "amount_usd": fmt_amount(intent.amount_usd), "token": intent.token,
            "network": intent.network, "method_index": method_index, "result": decision.result,
            "checks": dumps([c.model_dump() for c in decision.checks]),
            "violations": dumps([c.model_dump() for c in decision.violations]), "summary": decision.summary,
            "context": dumps(context or {}), "items": dumps(items), "execution_status": execution_status,
            "created_at": iso_now(), "updated_at": iso_now(),
        })
        return did

    def decision_view(self, did: str) -> dict[str, Any]:
        d = self.db.one("SELECT * FROM decisions WHERE id = ?", (did,))
        if not d:
            raise GuardHttpError(404, "decision not found")
        for k in ("checks", "violations", "context", "items", "payment"):
            d[k] = loads(d.get(k), None)
        d["decision_id"] = d["id"]
        d["channel"] = channel_of(d.get("agent"))
        d["channel_label"] = channel_label(d["channel"])
        return d

    def decisions(self, project: str | None, *, wallet_id: str | None = None, result: str | None = None,
                  scope_id: str | None = None, kind: str | None = None, channel: str | None = None,
                  limit: int = 100) -> list[dict[str, Any]]:
        sql, args = "SELECT id FROM decisions WHERE 1=1", []
        for col, val in (("project", project), ("wallet_id", wallet_id), ("result", result), ("scope_id", scope_id),
                         ("kind", kind)):
            if val:
                sql += f" AND {col} = ?"
                args.append(val)
        if channel == "system":
            sql += " AND (agent IS NULL OR agent = '')"
        elif channel:
            sql += " AND agent LIKE ?"
            args.append(f"{channel}:%")
        sql += " ORDER BY created_at DESC, rowid DESC LIMIT ?"
        args.append(max(1, min(limit, 500)))
        return [self.decision_view(r["id"]) for r in self.db.query(sql, args)]

    # ================================================================ authorize payment
    async def authorize_payment(self, project: dict[str, Any], req: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        w = self.wallet_for(project, req["wallet_id"])
        decision, intent, flow, idx = await self.evaluate_payment(w, req["flow_id"], req.get("method_index"),
                                                                  req.get("scope_id"), req.get("purpose"),
                                                                  req.get("agent"))
        status = {"allow": "executing", "deny": "blocked", "approval_required": "awaiting_approval"}[decision.result]
        did = self._record(w["project"], w, decision, intent, kind="payment", flow=flow, method_index=idx,
                           agent=req.get("agent"), context=req.get("context"), execution_status=status)
        if decision.result == "deny":
            log.info("BLOCKED %s %s: %s", w["label"], intent.amount_usd, decision.summary)
            return 403, self.decision_view(did)
        if decision.result == "approval_required":
            aid = new_id("apr")
            self.db.insert("approvals", {"id": aid, "decision_id": did, "project": w["project"], "wallet_id": w["id"],
                                         "status": "pending", "created_at": iso_now()})
            self.db.update("decisions", "id", did, {"approval_id": aid})
            return 202, self.decision_view(did)
        return await self._execute_payment(did, w, flow, idx, req.get("wait_for") or "payment-included",
                                           float(req.get("timeout_sec") or 30), simulate=req.get("simulate"))

    async def _execute_payment(self, did: str, w: dict[str, Any], flow: dict[str, Any], idx: int, wait_for: str,
                               timeout: float, simulate: str | None = None) -> tuple[int, dict[str, Any]]:
        policy = SpendPolicy(**loads(w["policy"]))
        d = self.decision_view(did)
        self._spend(w["id"], did, d.get("scope_id"), d["amount_usd"], "reserved")
        unsigned = build_payment_mandate(flow, idx, w["address"], valid_seconds=policy.max_signature_validity_sec)
        key = self.custody.unseal(w["enc_key"])
        signature = sign_typed_data(key, unsigned["typed_data"])
        del key
        pm = attach_signature(unsigned, signature)
        request_id = pm["payment_mandate_contents"]["payment_response"]["request_id"]
        self.db.update("decisions", "id", did, {"mandate_hash": unsigned["mandate_hash"], "signature": signature,
                                                "updated_at": iso_now()})
        try:
            headers = {"X-Sandbox-Simulate": simulate} if (simulate and self.sandbox) else None
            r = await (await self.http()).post(f"{self.gateway_url}/api/v1/payment/pay-mandate",
                                               json={"flow_id": flow["flow_id"], "payment_mandate": pm}, headers=headers)
            body = r.json()
        except (httpx.HTTPError, ValueError) as e:
            body = {"code": 10005, "msg": str(e)}
        if body.get("code") != 0:
            self._spend(w["id"], did, d.get("scope_id"), d["amount_usd"], "released")
            self.db.update("decisions", "id", did, {"execution_status": "failed", "error": body.get("msg"),
                                                    "updated_at": iso_now()})
            return 502, self.decision_view(did)
        payment = await self._wait_payment(flow["flow_id"], request_id, wait_for, timeout)
        self._apply_payment(did, w["id"], payment)
        return 200, self.decision_view(did)

    async def _wait_payment(self, flow_id: str, request_id: str, wait_for: str, timeout: float) -> dict[str, Any] | None:
        end = time.time() + timeout
        payment = None
        while True:
            try:
                flow = await self.fetch_flow(flow_id)
                payment = next((p for p in flow.get("payments") or [] if p.get("request_id") == request_id), None)
            except GuardHttpError:
                payment = None
            st = (payment or {}).get("status")
            if wait_for == "none" or st == "payment-failed" or meets_confirmation(st, wait_for) or time.time() > end:
                return payment
            await asyncio.sleep(0.25)

    def _apply_payment(self, did: str, wallet_id: str, payment: dict[str, Any] | None) -> None:
        d = self.db.one("SELECT scope_id, amount_usd FROM decisions WHERE id = ?", (did,))
        upd: dict[str, Any] = {"payment": dumps(payment), "updated_at": iso_now(), "execution_status": "executed"}
        st = (payment or {}).get("status")
        if payment and payment.get("tx_signature"):
            upd["tx_hash"] = payment["tx_signature"]
        if st == "payment-failed":
            upd["execution_status"] = "failed"
            upd["error"] = payment.get("status_reason") if payment else None
            self._spend(wallet_id, did, d["scope_id"] if d else None, d["amount_usd"] if d else "0", "released")
        elif st in SUCCESS_STATES:
            self._spend(wallet_id, did, d["scope_id"] if d else None, d["amount_usd"] if d else "0", "committed")
        self.db.update("decisions", "id", did, upd)

    # ================================================================ approvals
    def approvals(self, project: str | None, status: str | None = "pending", *,
                  wallet_id: str | None = None) -> list[dict[str, Any]]:
        sql, args = "SELECT * FROM approvals WHERE 1=1", []
        if project:
            sql += " AND project = ?"
            args.append(project)
        if wallet_id:
            sql += " AND wallet_id = ?"
            args.append(wallet_id)
        if status:
            sql += " AND status = ?"
            args.append(status)
        out = []
        for a in self.db.query(sql + " ORDER BY created_at DESC LIMIT 200", args):
            a["decision"] = self.decision_view(a["decision_id"])
            out.append(a)
        return out

    async def decide_approval(self, project: dict[str, Any], approval_id: str, approve: bool, note: str,
                              by: str) -> tuple[int, dict[str, Any]]:
        a = self.db.one("SELECT * FROM approvals WHERE id = ?", (approval_id,))
        if not a or (not project.get("is_admin") and a["project"] != project["name"]):
            raise GuardHttpError(404, "approval not found")
        if a["status"] != "pending":
            raise GuardHttpError(409, f"approval already {a['status']}")
        self.db.update("approvals", "id", approval_id, {"status": "approved" if approve else "rejected", "note": note,
                                                         "decided_by": by, "decided_at": iso_now()})
        d = self.decision_view(a["decision_id"])
        if not approve:
            self.db.update("decisions", "id", d["id"], {"execution_status": "rejected", "updated_at": iso_now(),
                                                        "summary": f"Human approval rejected: {note}" if note
                                                        else "Human approval rejected"})
            return 200, self.decision_view(d["id"])
        w = self.wallet_row(d["wallet_id"])
        assert w
        if d["kind"] == "transfer":
            return await self._execute_transfer_decision(d["id"], w)
        decision, intent, flow, idx = await self.evaluate_payment(w, d["flow_id"], d["method_index"], d["scope_id"],
                                                                  d["purpose"], d.get("agent"))
        # the human approval satisfies every approval-severity rule (threshold, skill scope, channel, time window)
        remaining = [v for v in decision.violations if v.severity != "approval" and v.code != "DUPLICATE_CART"]
        if remaining:
            self.db.update("decisions", "id", d["id"], {"result": "deny", "execution_status": "blocked",
                                                        "summary": "Blocked on re-check after approval: "
                                                                   + "; ".join(v.detail for v in remaining),
                                                        "updated_at": iso_now()})
            return 403, self.decision_view(d["id"])
        self.db.update("decisions", "id", d["id"], {"result": "allow", "execution_status": "executing",
                                                    "summary": f"Allowed after human approval ({by})", "updated_at": iso_now()})
        return await self._execute_payment(d["id"], w, flow, idx, "payment-included", 30)

    # ================================================================ transfers
    async def authorize_transfer(self, project: dict[str, Any], req: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        if not self.helpers:
            raise GuardHttpError(501, "treasury transfers need an on-chain relayer: sandbox mode or the live bridge")
        w = self.wallet_for(project, req["wallet_id"])
        tok = find_token(req.get("network") or "hashkey-testnet", req.get("token") or "USDC")
        if not tok:
            raise GuardHttpError(400, "unsupported token")
        to = checksum(req["to"])
        amount = fmt_amount(req["amount_usd"])
        purpose = req.get("purpose")
        ref = req.get("reference") or {}
        policy = SpendPolicy(**loads(w["policy"]))
        ref_ok, ref_detail = await self._check_reference(w, purpose, to, amount, ref)
        eval_policy = policy
        if purpose == "refund" and ref_ok:
            eval_policy = policy.model_copy(update={"allowed_recipients": [*policy.allowed_recipients, to.lower()]})
        intent = PaymentIntent(kind="transfer", payer=w["address"], merchant_name=req.get("memo"), pay_to=to,
                               amount_usd=amount, token=tok.coin, network=tok.network, purpose=purpose,
                               reference_ok=ref_ok, reference_detail=ref_detail)
        decision = evaluate(eval_policy, intent, self._context(w, policy, intent))
        status = {"allow": "executing", "deny": "blocked", "approval_required": "awaiting_approval"}[decision.result]
        did = self._record(w["project"], w, decision, intent, kind="transfer", flow=None, method_index=None,
                           agent=req.get("agent"), context={"reference": ref, "memo": req.get("memo"),
                                                            "purpose": purpose}, execution_status=status)
        if decision.result == "deny":
            return 403, self.decision_view(did)
        if decision.result == "approval_required":
            aid = new_id("apr")
            self.db.insert("approvals", {"id": aid, "decision_id": did, "project": w["project"], "wallet_id": w["id"],
                                         "status": "pending", "created_at": iso_now()})
            self.db.update("decisions", "id", did, {"approval_id": aid})
            return 202, self.decision_view(did)
        return await self._execute_transfer_decision(did, w)

    async def _check_reference(self, w: dict[str, Any], purpose: str | None, to: str, amount: str,
                               ref: dict[str, Any]) -> tuple[bool, str]:
        if purpose == "refund":
            flow_id = ref.get("flow_id")
            if not flow_id:
                return False, "A refund needs the original transaction's flow_id"
            try:
                flow = await self.fetch_flow(flow_id)
            except GuardHttpError:
                return False, f"Original transaction {flow_id} not found"
            paid = [p for p in flow.get("payments") or [] if p.get("status") in SUCCESS_STATES
                    and (p.get("to_pay_address") or "").lower() == w["address"].lower()
                    and (p.get("payer_address") or "").lower() == to.lower()]
            if not paid:
                return False, "The original transaction's payer and payee do not match the refund request"
            total_paid = sum((to_decimal(p["order_amount"]) for p in paid), start=Decimal(0))
            refunded = sum((to_decimal(r["amount_usd"]) for r in self.db.query(
                "SELECT amount_usd FROM refunds WHERE flow_id = ?", (flow_id,))), start=Decimal(0))
            if to_decimal(amount) > total_paid - refunded:
                return False, (f"Exceeds the refundable amount: paid ${fmt_amount(total_paid)}, "
                               f"already refunded ${fmt_amount(refunded)}")
            return True, (f"Verified original transaction {paid[0].get('content_id')} (paid ${fmt_amount(total_paid)}) "
                          "→ refund to the payer")
        if purpose in ("settlement", "payout"):
            batch = ref.get("batch_id") or ref.get("id")
            return bool(batch), f"Settlement batch {batch}" if batch else "A settlement batch id is required"
        return False, "Transfer purpose not allowed"

    async def _execute_transfer_decision(self, did: str, w: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        d = self.decision_view(did)
        tok = find_token(d["network"], d["token"])
        assert tok
        units = to_units(d["amount_usd"], tok.decimals)
        ref = (d.get("context") or {}).get("reference") or {}
        purpose = d.get("purpose") or "transfer"
        self._spend(w["id"], did, None, d["amount_usd"], "reserved")
        auth, td = transfer_authorization(tok.to_dict(), w["address"], d["pay_to"], units, 300,
                                          f"{purpose}:{dumps(ref)}:{did}")
        key = self.custody.unseal(w["enc_key"])
        sig = sign_typed_data(key, td)
        del key
        try:
            r = await (await self.http()).post(f"{self.gateway_url}/sandbox/chain/transfer", json={
                "network": tok.network, "token": tok.coin, "authorization": auth, "signature": sig,
                "memo": (d.get("context") or {}).get("memo") or purpose, "kind": purpose, "ref": {**ref, "decision_id": did}})
            body = r.json()
        except (httpx.HTTPError, ValueError) as e:
            # no answer is not a refusal: the gateway may be sending the transfer right now. The budget stays
            # reserved and the decision says "unknown", so nobody takes this for "nothing went out" and sends again
            self.db.update("decisions", "id", did, {"execution_status": "unknown", "error": f"No answer from the gateway: {e}",
                                                    "signature": sig, "updated_at": iso_now()})
            return 502, self.decision_view(did)
        if body.get("code") != 0:
            self._spend(w["id"], did, None, d["amount_usd"], "released")
            self.db.update("decisions", "id", did, {"execution_status": "failed", "error": body.get("msg"),
                                                    "signature": sig, "updated_at": iso_now()})
            return 502, self.decision_view(did)
        tx_hash = body["data"]["tx_hash"]
        tx = await self._wait_tx(tx_hash, 15)
        ok = (tx or {}).get("status") == "included"
        self._spend(w["id"], did, None, d["amount_usd"], "committed" if ok else "reserved")
        if ok and purpose == "refund" and ref.get("flow_id"):
            self.db.insert("refunds", {"flow_id": ref["flow_id"], "decision_id": did, "amount_usd": d["amount_usd"],
                                       "created_at": iso_now()})
            self._credit_refund(ref["flow_id"], d["pay_to"], d["amount_usd"], did, tx_hash)
        self.db.update("decisions", "id", did, {"execution_status": "executed" if ok else "failed" if tx and tx.get("status") == "failed" else "executed",
                                                "tx_hash": tx_hash, "signature": sig, "payment": dumps(tx),
                                                "updated_at": iso_now()})
        return 200, self.decision_view(did)

    def _credit_refund(self, flow_id: str, payer: str, amount: str, refund_did: str, tx_hash: str) -> None:
        """A verified refund gives the budget back to the guarded wallet that paid (daily limit + scope)."""
        orig = self.db.one("SELECT id, wallet_id, scope_id, context FROM decisions WHERE kind = 'payment' AND flow_id = ? "
                           "AND execution_status = 'executed' AND lower(payer) = lower(?) ORDER BY created_at DESC LIMIT 1",
                           (flow_id, payer))
        if not orig:
            return  # the payer is an external wallet, nothing to credit
        self.db.insert("spend", {"wallet_id": orig["wallet_id"], "decision_id": f"{refund_did}:credit",
                                 "scope_id": orig["scope_id"], "amount_usd": "-" + fmt_amount(amount),
                                 "status": "committed", "created_at": iso_now()})
        ctx = loads(orig["context"], {}) or {}
        ctx.setdefault("refunds", []).append({"amount_usd": fmt_amount(amount), "tx_hash": tx_hash,
                                              "decision_id": refund_did, "at": iso_now()})
        self.db.update("decisions", "id", orig["id"], {"context": dumps(ctx), "updated_at": iso_now()})

    async def _wait_tx(self, tx_hash: str, timeout: float) -> dict[str, Any] | None:
        end = time.time() + timeout
        tx = None
        while time.time() < end:
            try:
                r = await (await self.http()).get(f"{self.gateway_url}/sandbox/chain/txs/{tx_hash}")
                if r.status_code == 200:
                    tx = r.json()
                    if tx.get("status") in ("included", "failed"):
                        return tx
            except httpx.HTTPError:
                pass
            await asyncio.sleep(0.25)
        return tx

    # ================================================================ reconcile & stats
    async def reconcile(self) -> None:
        rows = self.db.query("SELECT id, wallet_id, flow_id, payment FROM decisions WHERE kind = 'payment' AND "
                             "execution_status = 'executed' AND updated_at >= ?",
                             (iso(now() - timedelta(hours=2)),))
        for r in rows:
            p = loads(r["payment"], {}) or {}
            if p.get("status") in ("payment-finalized", "payment-failed"):
                continue
            try:
                flow = await self.fetch_flow(r["flow_id"])
            except GuardHttpError:
                continue
            req = p.get("request_id")
            pay = next((x for x in flow.get("payments") or [] if not req or x.get("request_id") == req), None)
            if pay:
                self._apply_payment(r["id"], r["wallet_id"], pay)
        # expire approvals whose cart expired
        for a in self.db.query("SELECT a.id, d.flow_id FROM approvals a JOIN decisions d ON d.id = a.decision_id "
                               "WHERE a.status = 'pending' AND d.kind = 'payment'"):
            try:
                flow = await self.fetch_flow(a["flow_id"])
            except GuardHttpError:
                continue
            if flow.get("expired"):
                self.db.update("approvals", "id", a["id"], {"status": "expired", "decided_at": iso_now()})

    async def _loop(self) -> None:
        while True:
            try:
                await self.reconcile()
                await self.sync_merchants()
            except Exception:  # noqa: BLE001
                log.exception("reconcile failed")
            await asyncio.sleep(3)

    def start(self) -> None:
        self._tasks.append(asyncio.create_task(self._loop()))

    async def stop(self) -> None:
        for t in self._tasks:
            t.cancel()
        self._tasks.clear()
        c = self._http.pop(asyncio.get_running_loop(), None)
        if c is not None:
            await c.aclose()

    def wallet_stats(self, wallet_id: str) -> dict[str, Any]:
        """Decision counts, spend and violation codes for one guarded wallet (the user's agent wallet)."""
        w = self.wallet_row(wallet_id)
        if not w:
            raise GuardHttpError(404, "wallet not found")
        policy = SpendPolicy(**loads(w["policy"]))
        rows = self.db.query("SELECT result, execution_status, amount_usd, violations, kind, agent, approval_id, context, "
                             "created_at FROM decisions WHERE wallet_id = ? ORDER BY created_at", (wallet_id,))
        zero = Decimal(0)
        # disjoint final-result buckets: allowed (auto or after a human approval) / approvals (still waiting, rejected,
        # withdrawn or expired) / blocked — plus approval_requests / approved across them
        tot = {"decisions": 0, "allowed": 0, "blocked": 0, "approvals": 0, "approval_requests": 0, "approved": 0,
               "executed": 0, "failed": 0}
        spent, blocked_usd, refunded = zero, zero, zero
        codes: dict[str, int] = {}
        chans: dict[str, dict[str, Any]] = {}
        for r in rows:
            amt = to_decimal(r["amount_usd"] or 0)
            ch = channel_of(r["agent"])
            c = chans.setdefault(ch, {"channel": ch, "label": channel_label(ch), "decisions": 0, "allowed": 0,
                                      "blocked": 0, "approvals": 0, "approval_requests": 0, "spent_usd": zero})
            tot["decisions"] += 1
            c["decisions"] += 1
            is_blocked = r["result"] == "deny" or r["execution_status"] == "blocked"
            bucket = "blocked" if is_blocked else "allowed" if r["result"] == "allow" else "approvals"
            tot[bucket] += 1
            c[bucket] += 1
            if r["approval_id"]:
                tot["approval_requests"] += 1
                c["approval_requests"] += 1
                if bucket == "allowed":
                    tot["approved"] += 1
            if is_blocked:
                blocked_usd += amt
            for v in loads(r["violations"], []) or []:
                if is_blocked or v.get("severity") == "approval":
                    codes[v["code"]] = codes.get(v["code"], 0) + 1
            if r["execution_status"] == "executed" and r["kind"] == "payment":
                tot["executed"] += 1
                spent += amt
                c["spent_usd"] += amt
                for f in (loads(r["context"], {}) or {}).get("refunds") or []:
                    refunded += to_decimal(f.get("amount_usd") or 0)
            elif r["execution_status"] == "failed":
                tot["failed"] += 1
        spent_24h = self._spent(wallet_id, 24 * 3600)
        spent_30d = self._spent(wallet_id, 30 * 24 * 3600)
        daily = to_decimal(policy.daily_limit_usd)
        monthly = to_decimal(policy.monthly_limit_usd) if policy.monthly_limit_usd else None
        pending = int(self.db.scalar("SELECT COUNT(*) FROM approvals WHERE wallet_id = ? AND status = 'pending'",
                                     (wallet_id,)) or 0)
        return {**tot, "pending_approvals": pending, "spent_usd": fmt_amount(spent), "blocked_usd": fmt_amount(blocked_usd),
                "refunded_usd": fmt_amount(refunded), "spent_24h_usd": fmt_amount(spent_24h),
                "spent_30d_usd": fmt_amount(spent_30d), "daily_limit_usd": fmt_amount(daily),
                "daily_remaining_usd": fmt_amount(max(zero, daily - spent_24h)),
                "monthly_limit_usd": fmt_amount(monthly) if monthly is not None else None,
                "monthly_remaining_usd": fmt_amount(max(zero, monthly - spent_30d)) if monthly is not None else None,
                "violation_codes": sorted(({"code": k, "name": RULE_NAMES.get(k, k), "count": n} for k, n in codes.items()),
                                          key=lambda x: (-x["count"], x["code"])),
                "channels": sorted(({**c, "spent_usd": fmt_amount(c["spent_usd"])} for c in chans.values()),
                                   key=lambda x: -x["decisions"]),
                "last_decision_at": rows[-1]["created_at"] if rows else None}

    def stats(self, project: str | None) -> dict[str, Any]:
        where, args = ("WHERE project = ?", [project]) if project else ("", [])
        rows = self.db.query(f"SELECT project, result, execution_status, amount_usd, violations, kind FROM decisions {where}", args)
        per: dict[str, dict[str, Any]] = {}
        codes: dict[str, int] = {}
        for r in rows:
            p = per.setdefault(r["project"], {"project": r["project"], "decisions": 0, "allowed": 0, "blocked": 0,
                                              "approvals": 0, "spent_usd": Decimal(0), "blocked_usd": Decimal(0)})
            p["decisions"] += 1
            if r["result"] == "deny" or r["execution_status"] == "blocked":
                p["blocked"] += 1
                p["blocked_usd"] += to_decimal(r["amount_usd"] or 0)
                for v in loads(r["violations"], []) or []:
                    codes[v["code"]] = codes.get(v["code"], 0) + 1
            elif r["result"] == "approval_required":
                p["approvals"] += 1
            else:
                p["allowed"] += 1
            if r["execution_status"] == "executed" and r["kind"] == "payment":
                p["spent_usd"] += to_decimal(r["amount_usd"] or 0)
        for p in per.values():
            p["spent_usd"] = fmt_amount(p["spent_usd"])
            p["blocked_usd"] = fmt_amount(p["blocked_usd"])
        pending = int(self.db.scalar("SELECT COUNT(*) FROM approvals WHERE status = 'pending'" +
                                     (" AND project = ?" if project else ""), args) or 0)
        return {"projects": sorted(per.values(), key=lambda x: x["project"]),
                "violation_codes": sorted(({"code": k, "count": v} for k, v in codes.items()), key=lambda x: -x["count"]),
                "pending_approvals": pending, "wallets": int(self.db.scalar(
                    "SELECT COUNT(*) FROM wallets" + (" WHERE project = ?" if project else ""), args) or 0),
                "mode": self.mode, "gateway_url": self.gateway_url}
