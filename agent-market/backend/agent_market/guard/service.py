"""Spend Guard engine — built into Delego.

The agent (gemma4 chat, MCP-delegated clients, the OpenAI-compatible API) never holds a key. It asks the guard to pay
an HSP order (``flow_id``) on the terms the buyer agreed to (``expected``: merchant, receiving address, amount,
network, coin — the market's 402, i.e. the buyer's own state). The guard:
  1. reads the order HSP holds (HSP Agentic Payment MCP: get_chain_config, get_order) and checks it field by field
     against the agreed terms (``hspkit.hsp_mcp_checks``), never trusting the caller's or the server's copy;
  2. evaluates the wallet's spend policy (limits, recipients, expiry, budgets, velocity, scope, sellers);
  3. only then pays through ``hspkit.hsp_mcp_pay.pay_order``: the quote is checked, the payment chain is asked
     (token contract, freeze lists, nonce, balance), the custodied key signs the object rebuilt from checked
     values, HSP submits and settles, and the guard waits for HSP's confirmation.
Denied requests never reach the signer. A payment counts as executed only after HSP confirmed it; a submitted payment
without confirmation is ``unconfirmed`` (the money may have moved) and the reconcile loop resolves it.

Treasury transfers (refunds, settlements) are EIP-3009 authorizations the custodied treasury signs and the guard
sends on the payment chain itself (``hspkit.chain``); with no node configured they are left to an operator.
"""
from __future__ import annotations

import asyncio
import inspect
import logging
import secrets
import time
import weakref
from collections.abc import Callable
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

from hspkit.auto_pay import chain_reasons
from hspkit.canonical import fmt_amount, to_decimal, to_units
from hspkit.chain import ChainError, GasKey, SendUnknown, transferred
from hspkit.db import dumps, loads
from hspkit.hsp_mcp import PAYMENT_TIMEOUT, HspMcpError
from hspkit.hsp_mcp_checks import HSP_QA_TOOL_PINS, VALIDITY_SLACK_SEC, Expected, check_order, check_tools
from hspkit.hsp_mcp_pay import CLOCK_MARGIN_SEC, PayResult, pay_order, track_payment
from hspkit.hsp_status import SUCCESS_STATES, confirmed_states, status_rank
from hspkit.mandate import checksum, new_wallet, sign_typed_data, transfer_authorization
from hspkit.networks import Token, find_token
from hspkit.policy import Check, Decision, GuardContext, PaymentIntent, ScopeState, SpendPolicy, evaluate
from hspkit.rail import RailConfig
from hspkit.util import iso, iso_now, new_id, now, parse_iso

from .custody import Custody
from .rules import RULE_NAMES, channel_label, channel_of
from .signatures import SignatureBook
from .store import open_db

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
PAYMENT_STATUS = {"allow": "executing", "deny": "blocked", "approval_required": "awaiting_approval"}
EXPECTED_FIELDS = ("merchant_name", "pay_to", "amount_usd", "network", "coin")
# what the host's item resolver may say about an order (anything else it returns is ignored)
ITEM_STR = ("agent_id", "agent_name", "category", "seller_tier", "seller_score", "seller_onchain_average",
            "listed_price_usd")
ITEM_INT = ("seller_reviews", "seller_onchain_reviews", "seller_onchain_claimed")
# transfer decisions that may move money (or already did): they hold a refund's amount and a batch id
ACTIVE_TRANSFER = ("executing", "awaiting_approval", "unconfirmed", "executed", "manual")
_OLD_DEFAULT_NETWORKS = ["hashkey-testnet"]  # the sandbox-era default every stored policy got
_OLD_DEFAULT_VALIDITY = 300
TOOL_PINS_RECHECK_SEC = 600  # a passing comparison of the QA server's tool definitions is made again after this


def _decide(checks: list[Check], allowed: str) -> Decision:
    """The same three results as ``hspkit.policy.evaluate``, over the policy checks plus the HSP order checks."""
    violations = [c for c in checks if not c.ok and c.severity != "info"]
    blocking = [c for c in violations if c.severity == "block"]
    if blocking:
        return Decision(result="deny", checks=checks, violations=violations,
                        summary="Blocked: " + "; ".join(f"{c.name} — {c.detail}" for c in blocking))
    if violations:
        return Decision(result="approval_required", checks=checks, violations=violations,
                        summary="Awaiting approval: " + "; ".join(c.detail for c in violations))
    return Decision(result="allow", checks=checks, violations=[], summary=allowed)


def _merge_checks(old: list[dict[str, Any]] | None, new: list[Check]) -> list[dict[str, Any]]:
    """Checks of a later step replace earlier checks with the same code; the rest keep their order."""
    out = [dict(c) for c in old or []]
    index = {c["code"]: i for i, c in enumerate(out)}
    for c in new:
        d = c.model_dump()
        if d["code"] in index:
            out[index[d["code"]]] = d
        else:
            index[d["code"]] = len(out)
            out.append(d)
    return out


def _violations(checks: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [c for c in checks if not c.get("ok") and c.get("severity") != "info"]


def _totals_ok(contents: dict[str, Any]) -> bool:
    """The order's display items add up to its total (no items: nothing to compare)."""
    details = ((contents.get("payment_request") or {}).get("details") or {}) if isinstance(contents, dict) else {}
    items = details.get("display_items") or []
    if not items:
        return True
    try:
        total = to_decimal(details["total"]["amount"]["value"])
        return sum((to_decimal(i["amount"]["value"]) for i in items), start=Decimal(0)) == total
    except (KeyError, TypeError, ValueError, InvalidOperation):
        return False


def _payment(res: PayResult) -> dict[str, Any] | None:
    """HSP's payment object, with HSP's status of the order kept next to it."""
    if res.payment is None and res.status is None:
        return None
    out = dict(res.payment or {})
    if res.status:
        out.setdefault("status", res.status)
    return out


def _when(v: Any) -> datetime | None:
    try:
        return parse_iso(v) if isinstance(v, str) else None
    except ValueError:
        return None


class Guard:
    receipt_timeout = 90.0       # how long a transfer waits for its receipt before it is reported unconfirmed
    receipt_poll = 2.0
    hsp_poll = 2.0               # query_payment interval while a payment waits for HSP's confirmation
    approval_timeout = 120.0     # wait for HSP after a human approved
    transfer_validity_sec = 900  # how long a treasury transfer authorization stays usable
    reconcile_every = 5.0

    def __init__(self, data_dir: Path, rail: RailConfig):
        data_dir.mkdir(parents=True, exist_ok=True)
        self.db = open_db(str(data_dir / "guard.db"))
        self.custody = Custody(data_dir)
        self.rail = rail
        self.signatures = SignatureBook(self.db)
        self._tasks: list[asyncio.Task] = []
        # one lock per wallet and event loop: a second payment of the same wallet waits, then meets the
        # one-live-signature rule (asyncio locks belong to the loop they were first awaited on)
        self._locks: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, dict[str, asyncio.Lock]] = \
            weakref.WeakKeyDictionary()
        # tool definitions of the QA server against the reviewed ones (see _tool_checks)
        self._tools_check: Check | None = None
        self._tools_checked_at = 0.0
        # decisions a request of this process is executing right now; any other "executing" decision was left by a
        # run that died (crash, cancelled request) and is finished by reconcile
        self._inflight: set[str] = set()
        # flow_id -> {"agent_id", "agent_name", "category", seller facts…}: set by the host (the market owns the
        # order → skill → seller mapping and the seller's credit)
        self.item_resolver: Callable[[str], Any] | None = None
        self._migrate_policies()
        # an approval being decided when the process stopped goes back to the queue (its decision never moved on)
        self.db.execute("UPDATE approvals SET status = 'pending' WHERE status = 'approving' AND decision_id IN "
                        "(SELECT id FROM decisions WHERE execution_status = 'awaiting_approval')")

    def _level(self, wait_for: str | None) -> str:
        """The confirmation a payment waits for: the rail's, or a stricter one the caller asks for — never looser."""
        level = self.rail.confirmation
        if wait_for in SUCCESS_STATES and status_rank(wait_for) > status_rank(level):
            level = wait_for  # type: ignore[assignment]
        return level

    def _wallet_lock(self, wallet_id: str) -> asyncio.Lock:
        loop = asyncio.get_running_loop()
        locks = self._locks.get(loop)
        if locks is None:
            locks = self._locks[loop] = {}
        lock = locks.get(wallet_id)
        if lock is None:
            lock = locks[wallet_id] = asyncio.Lock()
        return lock

    def _migrate_policies(self) -> None:
        """Policies stored by the sandbox-era guard: its default network and its five-minute signature bound would
        refuse every payment of the HSP testnet rail. The signature bound is raised once per database (``PRAGMA
        user_version``): five minutes an owner sets afterwards cannot be told from the old default by its value,
        and it is theirs."""
        once = int(self.db.scalar("PRAGMA user_version") or 0) < 1
        for w in self.db.query("SELECT id, policy FROM wallets"):
            pol = loads(w["policy"]) or {}
            changed = False
            if pol.get("allowed_networks") == _OLD_DEFAULT_NETWORKS and self.rail.token.network not in _OLD_DEFAULT_NETWORKS:
                pol["allowed_networks"], changed = [self.rail.token.network], True
            if once and pol.get("max_signature_validity_sec") == _OLD_DEFAULT_VALIDITY:
                pol["max_signature_validity_sec"], changed = SpendPolicy().max_signature_validity_sec, True
            if changed:
                try:
                    self.db.update("wallets", "id", w["id"], {"policy": SpendPolicy(**pol).model_dump_json(),
                                                             "updated_at": iso_now()})
                except ValueError:
                    log.warning("stored policy of wallet %s could not be migrated", w["id"])
        if once:
            self.db.execute("PRAGMA user_version = 1")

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
        pol = SpendPolicy(**base)
        if not pol.allowed_networks:  # "the rail's network", written down so the policy reads the same later
            pol = pol.model_copy(update={"allowed_networks": [self.rail.token.network]})
        return pol

    def _policy(self, w: dict[str, Any]) -> SpendPolicy:
        return SpendPolicy(**loads(w["policy"]))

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
        policy = loads(w["policy"]) or {}
        # stored before the field existed: shown with the value the payment checks use for it
        policy.setdefault("max_quote_fee_usd", SpendPolicy.model_fields["max_quote_fee_usd"].default)
        return {"id": w["id"], "project": w["project"], "label": w["label"], "kind": w["kind"], "owner": w["owner"],
                "address": w["address"], "frozen": bool(w["frozen"]), "policy": policy,
                "spent_24h_usd": fmt_amount(spent_24h),
                "signed_24h_usd": fmt_amount(self.signatures.spent_24h(w["address"])),
                "signature_wait_sec": self.signatures.seconds_left(w["address"]),
                "network": self.rail.network_view(w["address"]), "created_at": w["created_at"]}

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

    async def balances_with_error(self, address: str) -> tuple[list[dict[str, Any]], str | None]:
        """The rail token's balance read from the payment chain. Never raises: no answer is an error note."""
        tok = self.rail.token
        view = self.rail.chain_view()
        if view is None:
            return [], "No node for the payment chain is configured"
        raw = await view.balance(tok.contract, address)
        if raw is None:
            return [], f"The {tok.network} node did not answer"
        amount = Decimal(raw).scaleb(-tok.decimals)
        return [{"network": tok.network, "chain_id": tok.chain_id, "token": tok.coin, "contract": tok.contract,
                 "amount": fmt_amount(amount), "raw": str(raw)}], None

    async def balances(self, address: str) -> list[dict[str, Any]]:
        out, err = await self.balances_with_error(address)
        if err:
            log.info("balance of %s not read: %s", address, err)
        return out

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

    def _spend_status(self, decision_id: str) -> str | None:
        return self.db.scalar("SELECT status FROM spend WHERE decision_id = ?", (decision_id,))

    # ================================================================ merchant directory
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
        """Directory entry: manual entries plus the rail's own merchant (``rail.merchant`` → ``rail.pay_to``)."""
        m = self.db.one("SELECT * FROM merchants WHERE name = ?", (name,))
        if m:
            m["pay_to"] = loads(m["pay_to"], [])
        if name == self.rail.merchant and self.rail.pay_to:
            if not m:
                m = {"name": name, "public_key_pem": None, "pay_to": [], "app_key": None, "source": "config",
                     "updated_at": None}
            if self.rail.pay_to.lower() not in {a.lower() for a in m["pay_to"]}:
                m["pay_to"] = [*m["pay_to"], checksum(self.rail.pay_to)]
        return m

    def merchants(self) -> list[dict[str, Any]]:
        names = {r["name"] for r in self.db.query("SELECT name FROM merchants")}
        if self.rail.pay_to:
            names.add(self.rail.merchant)
        out = []
        for n in sorted(names):
            m = self.merchant(n)
            if m:
                m.pop("public_key_pem", None)
                out.append(m)
        return out

    # ================================================================ evaluation
    def _context(self, w: dict[str, Any], policy: SpendPolicy, intent: PaymentIntent) -> GuardContext:
        since = iso(now() - timedelta(seconds=policy.velocity_window_sec))
        tx_in_window = int(self.db.scalar(
            "SELECT COUNT(*) FROM decisions WHERE wallet_id = ? AND created_at >= ? AND execution_status IN "
            "('executed','executing','unconfirmed')", (w["id"], since)) or 0)
        dup = bool(intent.cart_mandate_id and self.db.one(
            "SELECT 1 FROM decisions WHERE wallet_id = ? AND cart_mandate_id = ? AND execution_status IN "
            "('executed','executing','awaiting_approval','unconfirmed')", (w["id"], intent.cart_mandate_id)))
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
                            merchant_addresses=directory, default_network=self.rail.token.network)

    async def resolve_item(self, flow_id: str) -> dict[str, Any]:
        """What an order buys and from whom (agent id, name, category, the seller's credit) from the host's
        server-side records — never from the caller. Fields of the wrong type are dropped, not trusted. The host's
        resolver may be async (the seller's on-chain review record is read from a node)."""
        if not self.item_resolver:
            return {}
        try:
            raw = self.item_resolver(flow_id)
            if inspect.isawaitable(raw):
                raw = await raw
            raw = raw or {}
        except Exception:  # noqa: BLE001 - an unknown item falls back to the default skill rule
            log.exception("item resolver failed for %s", flow_id)
            return {}
        out: dict[str, Any] = {}
        for k in ITEM_STR:
            if raw.get(k) is not None:
                out[k] = str(raw[k])
        for k in ITEM_INT:
            v = raw.get(k)
            if isinstance(v, int) and not isinstance(v, bool):
                out[k] = v
        if isinstance(raw.get("seller_exempt"), bool):
            out["seller_exempt"] = raw["seller_exempt"]
        for k in ("seller_score", "seller_onchain_average", "listed_price_usd"):
            if k in out:
                try:
                    to_decimal(out[k])
                except (InvalidOperation, ValueError, ArithmeticError):
                    del out[k]
        return out

    def context_for(self, w: dict[str, Any], policy: SpendPolicy, intent: PaymentIntent) -> GuardContext:
        """Evaluation context (spend so far, velocity, budgets, merchant directory) — also used for policy previews."""
        return self._context(w, policy, intent)

    def _expected(self, raw: Any) -> tuple[dict[str, str], Token]:
        """The terms the buyer agreed to, checked for shape (their truth is checked against HSP's order)."""
        if not isinstance(raw, dict) or any(not raw.get(k) for k in EXPECTED_FIELDS):
            raise GuardHttpError(400, {"error": "expected_required", "message": (
                "expected is required: the terms the buyer agreed to (" + ", ".join(EXPECTED_FIELDS) + ")")})
        tok = find_token(str(raw["network"]), str(raw["coin"]))
        if tok is None or not tok.testnet:
            raise GuardHttpError(400, {"error": "unsupported_token",
                                       "message": f"Unsupported payment token {raw['network']}:{raw['coin']} (testnets only)"})
        try:
            pay_to = checksum(str(raw["pay_to"]))
            amount = to_decimal(raw["amount_usd"])
        except (ValueError, TypeError, InvalidOperation, ArithmeticError):
            raise GuardHttpError(400, {"error": "invalid_expected",
                                       "message": "expected.pay_to must be an address and amount_usd an amount"}) from None
        if not amount.is_finite() or amount <= 0:
            raise GuardHttpError(400, {"error": "invalid_expected", "message": "expected.amount_usd must be above 0"})
        return {"merchant_name": str(raw["merchant_name"]), "pay_to": pay_to, "amount_usd": str(raw["amount_usd"]),
                "network": tok.network, "coin": tok.coin}, tok

    def _expected_for(self, w: dict[str, Any], exp: dict[str, str], tok: Token) -> Expected:
        return Expected(merchant_name=exp["merchant_name"], pay_to=exp["pay_to"], amount_usd=exp["amount_usd"],
                        payer=w["address"], chain_id=tok.chain_id, token=tok.contract,
                        max_fee_usd=self._policy(w).max_quote_fee_usd)

    async def _tool_checks(self, client: Any) -> list[Check]:
        """On the QA server the tool definitions are compared with the reviewed ones: at the first payment of the
        process, and again at a payment that comes more than ``TOOL_PINS_RECHECK_SEC`` after the last passing
        comparison (a definition the server changes later is noticed without a restart). A failed comparison stays:
        payments stop until a person has looked and restarted the guard."""
        if not self.rail.is_qa:
            return []
        old = (self._tools_check is not None and self._tools_check.ok
               and time.monotonic() - self._tools_checked_at > TOOL_PINS_RECHECK_SEC)
        if self._tools_check is None or old:
            (pinned,) = check_tools(await client.list_tools(), HSP_QA_TOOL_PINS)
            if not pinned.ok:
                pinned = pinned.model_copy(update={
                    "severity": "block",
                    "detail": pinned.detail + ". Payments stop until a person reviews the new definitions"})
            if self._tools_check is None or self._tools_check.ok:  # another payment's failed comparison stays
                self._tools_check, self._tools_checked_at = pinned, time.monotonic()
        return [self._tools_check]

    async def evaluate_payment(self, w: dict[str, Any], flow_id: str, expected: Any, scope_id: str | None,
                               purpose: str | None, agent: str | None = None
                               ) -> tuple[Decision, PaymentIntent, dict[str, Any]]:
        """Order checks + policy. Returns the decision, the intent and ``facts`` (expected, cart_expiry, items)."""
        exp, tok = self._expected(expected)
        channel = channel_of(agent) if agent else None
        policy = self._policy(w)
        base = {"kind": "payment", "payer": w["address"], "merchant_name": exp["merchant_name"], "pay_to": exp["pay_to"],
                "amount_usd": exp["amount_usd"], "token": tok.coin, "network": tok.network, "purpose": purpose,
                "scope_id": scope_id, "channel": channel}
        if w["frozen"]:  # the kill switch: nothing is asked of HSP and nothing is signed
            intent = PaymentIntent(**base, **(await self.resolve_item(flow_id)))
            frozen = Check(code="WALLET_FROZEN", name="Freeze wallet", ok=False,
                           detail="The wallet is frozen; every signature is blocked")
            return _decide([frozen], ""), intent, {"expected": exp, "cart_expiry": None, "items": None}
        try:
            async with self.rail.client() as client:
                extra = await self._tool_checks(client)
                cfg = await client.get_chain_config()
                order = await client.get_order(flow_id)
        except HspMcpError as e:
            if e.kind == "tool":
                raise GuardHttpError(404, {"error": "hsp_order", "message": f"HSP could not read order {flow_id}: {e}"}) from e
            raise GuardHttpError(502, {"error": "hsp_unreachable",
                                       "message": f"Could not reach the HSP MCP server ({e}); nothing was paid"}) from e
        order = order if isinstance(order, dict) else {}
        order_checks = check_order(self._expected_for(w, exp, tok), order, cfg)
        cm = order.get("cartmandate") if isinstance(order.get("cartmandate"), dict) else {}
        contents = cm.get("contents") if isinstance(cm.get("contents"), dict) else {}
        details = ((contents.get("payment_request") or {}).get("details") or {}) if contents else {}
        items = [{"label": i.get("label"), "amount": (i.get("amount") or {}).get("value")}
                 for i in details.get("display_items") or [] if isinstance(i, dict)] or None
        cart_expiry = _when(contents.get("cart_expiry"))
        blocking = any(not c.ok and c.severity == "block" for c in order_checks + extra)
        entry = self.merchant(exp["merchant_name"])
        known = bool(entry and exp["pay_to"].lower() in {a.lower() for a in entry["pay_to"]})
        intent = PaymentIntent(
            **base, cart_mandate_id=order.get("cart_mandate_id") or contents.get("id"),
            payment_request_id=order.get("payment_request_id"), cart_expiry=cart_expiry,
            merchant_signature="invalid" if blocking else "valid" if known else "unknown_merchant",
            totals_consistent=_totals_ok(contents), **(await self.resolve_item(flow_id)))
        decision = evaluate(policy, intent, self._context(w, policy, intent))
        decision = _decide(decision.checks + extra + order_checks, decision.summary)
        return decision, intent, {"expected": exp, "cart_expiry": iso(cart_expiry), "items": items}

    async def _signature_checks(self, w: dict[str, Any]) -> list[Check]:
        """One live signature per wallet. The chain is asked first: a signature it shows used no longer counts."""
        payer = w["address"]
        view = self.rail.chain_view()
        if view is not None:
            try:
                await self.signatures.refresh_spent(view, payer, self.rail.token.chain_id)
            except Exception:  # noqa: BLE001 - no answer changes nothing
                log.exception("signature refresh failed for %s", payer)
        out: list[Check] = []
        open_flows = self.signatures.paid_but_open(payer)
        if open_flows:
            out.append(Check(code="PAYMENT_UNRESOLVED", name="Unresolved earlier payment", ok=False, detail=(
                f"The signature for order {', '.join(open_flows)} was used on chain but that payment is not confirmed. "
                "The money may have left the wallet, so no new payment is made until it is resolved")))
        left = self.signatures.seconds_left(payer)
        out.append(Check(code="SIGNATURE_OUTSTANDING", name="Earlier signature", ok=left == 0, detail=(
            "No earlier signature of this wallet can still be used" if left == 0 else
            f"An earlier signature of this wallet can still be used for {left}s. One live signature per wallet keeps "
            "an order from being paid twice; this is not a policy setting, and it clears by itself once the chain "
            "shows that signature used or it expires")))
        return out

    # ================================================================ decisions
    def _record(self, project: str, w: dict[str, Any], decision: Decision, intent: PaymentIntent, *,
                kind: str, flow_id: str | None, agent: str | None, context: dict[str, Any] | None,
                execution_status: str, facts: dict[str, Any] | None = None) -> str:
        did = new_id("dec")
        facts = facts or {}
        self.db.insert("decisions", {
            "id": did, "project": project, "wallet_id": w["id"], "wallet_label": w["label"], "payer": w["address"],
            "agent": agent, "scope_id": intent.scope_id, "purpose": intent.purpose, "kind": kind,
            "flow_id": flow_id, "merchant_name": intent.merchant_name,
            "cart_mandate_id": intent.cart_mandate_id, "payment_request_id": intent.payment_request_id,
            "pay_to": intent.pay_to, "amount_usd": fmt_amount(intent.amount_usd), "token": intent.token,
            "network": intent.network, "method_index": None, "result": decision.result,
            "checks": dumps([c.model_dump() for c in decision.checks]),
            "violations": dumps([c.model_dump() for c in decision.violations]), "summary": decision.summary,
            "context": dumps(context or {}), "items": dumps(facts.get("items")), "execution_status": execution_status,
            "expected": dumps(facts.get("expected")), "cart_expiry": facts.get("cart_expiry"),
            "wait_for": facts.get("wait_for"), "created_at": iso_now(), "updated_at": iso_now(),
        })
        return did

    def decision_view(self, did: str) -> dict[str, Any]:
        d = self.db.one("SELECT * FROM decisions WHERE id = ?", (did,))
        if not d:
            raise GuardHttpError(404, "decision not found")
        for k in ("checks", "violations", "context", "items", "payment", "expected"):
            d[k] = loads(d.get(k), None)
        if d.get("signature"):
            # a treasury transfer's signed authorization can move the money until it expires, whatever became of the
            # decision (one that was never sent is still signed): it stays in the guard's file and is not handed out
            d["signature"] = "held by the guard"
        d["decision_id"] = d["id"]
        d["channel"] = channel_of(d.get("agent"))
        d["channel_label"] = channel_label(d["channel"])
        d["explorer_url"] = self.rail.tx_url(d.get("tx_hash"))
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

    def _new_approval(self, w: dict[str, Any], did: str) -> None:
        aid = new_id("apr")
        self.db.insert("approvals", {"id": aid, "decision_id": did, "project": w["project"], "wallet_id": w["id"],
                                     "status": "pending", "created_at": iso_now()})
        self.db.update("decisions", "id", did, {"approval_id": aid})

    # ================================================================ authorize payment
    async def authorize_payment(self, project: dict[str, Any], req: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        w = self.wallet_for(project, req["wallet_id"])
        self._expected(req.get("expected"))  # 400 before anything else when the agreed terms are missing
        async with self._wallet_lock(w["id"]):
            w = self.wallet_row(w["id"]) or w  # the wallet may have been frozen while this payment waited
            decision, intent, facts = await self.evaluate_payment(w, req["flow_id"], req.get("expected"),
                                                                  req.get("scope_id"), req.get("purpose"),
                                                                  req.get("agent"))
            if not w["frozen"]:
                decision = _decide(decision.checks + await self._signature_checks(w), decision.summary)
            did = self._record(w["project"], w, decision, intent, kind="payment", flow_id=req["flow_id"],
                               agent=req.get("agent"), context=req.get("context"),
                               execution_status=PAYMENT_STATUS[decision.result],
                               facts={**facts, "wait_for": self._level(req.get("wait_for"))})
            if decision.result == "deny":
                log.info("BLOCKED %s %s: %s", w["label"], intent.amount_usd, decision.summary)
                return 403, self.decision_view(did)
            if decision.result == "approval_required":
                self._new_approval(w, did)
                return 202, self.decision_view(did)
            return await self._execute_payment(did, w, float(req.get("timeout_sec") or 120))

    async def _execute_payment(self, did: str, w: dict[str, Any], timeout: float) -> tuple[int, dict[str, Any]]:
        self._inflight.add(did)
        try:
            return await self._run_payment(did, w, timeout)
        finally:
            self._inflight.discard(did)

    async def _run_payment(self, did: str, w: dict[str, Any], timeout: float) -> tuple[int, dict[str, Any]]:
        d = self.decision_view(did)
        exp, tok = self._expected(d["expected"])
        expected = self._expected_for(w, exp, tok)
        policy = self._policy(w)
        self._spend(w["id"], did, d.get("scope_id"), d["amount_usd"], "reserved")
        level = self._level(d.get("wait_for"))
        view = self.rail.chain_view()
        notes: list[Check] = []
        meta: dict[str, Any] = {}
        sig_ids: list[int] = []

        async def approve(step: str, facts: dict[str, Any]) -> bool:
            if step != "sign":
                # pay_order compared the payload to submit with what was signed (check_final). A payload it could
                # not read is only "ask a person" there, and nobody is at this step: it is not submitted
                if facts.get("final_verified") is not True:
                    notes.append(Check(code="FINAL_UNVERIFIED", name="Final payload check", ok=False, detail=(
                        "The payment HSP would submit could not be confirmed to match what the wallet signed")))
                    return False
                return True
            notes.clear()
            # checks that only ask for a person (an unreadable payload, a Permit2 signature that does not bind the
            # recipient, a long validity). The person's approval, when the policy asked for one, came before this
            # point and did not see them, so the wallet does not sign: the same answer as the buyer CLI's auto mode
            notes.extend(Check(code="PRESIGN_REVIEW", name="Pre-signature checks", ok=False, detail=(
                f"A check that needs a person's decision did not pass, so nothing was signed: {warning}"))
                for warning in facts.get("warnings") or [])
            reasons = (["No node for the payment chain is configured, so the chain cannot be asked before signing"]
                       if view is None else await chain_reasons(view, facts))
            notes.extend(Check(code="CHAIN_CHECK", name="Payment chain check", ok=False, detail=r) for r in reasons)
            valid_for = int(facts.get("valid_for_sec") or 0)
            # HSP's clock decides the deadline: a few seconds over the limit is clock difference, not a longer
            # signature (the pre-signature check TYPED_DATA_VALIDITY allows the same slack)
            if valid_for > policy.max_signature_validity_sec + VALIDITY_SLACK_SEC:
                notes.append(Check(code="SIGNATURE_VALIDITY", name="Signature validity (policy)", ok=False, detail=(
                    f"The signature would stay valid for {valid_for}s; the policy allows "
                    f"{policy.max_signature_validity_sec}s")))
            if notes:
                return False
            # The budget holds what the wallet signs. HSP's quote is a little more than the agreed price on every
            # payment (its dollar-to-token rate, and a fee when it charges one; check_quote lets it be up to the
            # policy's max_quote_fee_usd more), and that is what leaves the wallet. The limits were weighed against the
            # agreed price; the totals the next payments are weighed against count the signed amount. Written at
            # every signing step, so a second, lower quote does not leave the first one's amount held
            agreed = to_decimal(d["amount_usd"])
            try:
                signing = to_decimal(str(facts["token_amount"]).split()[0])  # units of a USD stablecoin (check_quote)
            except (KeyError, IndexError, ValueError, ArithmeticError):
                signing = agreed
            self.db.execute("UPDATE spend SET amount_usd = ? WHERE decision_id = ?",
                            (fmt_amount(max(agreed, signing)), did))
            notes.append(Check(code="CHAIN_CHECK", name="Payment chain check", ok=True, detail=(
                "Token contract, freeze lists, signature nonce and balance checked on the payment chain")))
            meta.update(nonce=facts.get("nonce"), token=facts.get("token_address"), chain_id=facts.get("chain_id"),
                        protocol=facts.get("protocol"), amount_token=str(facts.get("token_amount") or "0").split()[0])
            return True

        def on_signing(deadline: int) -> None:
            sig_ids.append(self.signatures.note_signing(wallet_id=w["id"], payer=w["address"], flow_id=d["flow_id"],
                                                        decision_id=did, deadline=deadline, meta=meta))

        def sign(to_sign: dict[str, Any]) -> str:
            key = self.custody.unseal(w["enc_key"])
            try:
                return sign_typed_data(key, to_sign)
            finally:
                del key

        try:
            async with self.rail.client() as client:
                res = await pay_order(client, d["flow_id"], expected, sign=sign, approve=approve,
                                      wait_for=confirmed_states(level), timeout=timeout, poll=self.hsp_poll,
                                      prior_signed_until=self.signatures.live_signature(w["address"]),
                                      on_signing=on_signing)
        except Exception as e:  # noqa: BLE001 - once a signature may exist, no error may read as "not paid"
            log.exception("payment %s ended with an error", did)
            res = PayResult("unknown" if sig_ids else "failed", reason=f"The payment ended with an error ({e})",
                            flow_id=d["flow_id"])
        return self._apply_result(did, w, res, notes, sig_ids[-1] if sig_ids else None)

    def _apply_result(self, did: str, w: dict[str, Any], res: PayResult, notes: list[Check],
                      sig_id: int | None) -> tuple[int, dict[str, Any]]:
        d = self.decision_view(did)
        signed_here = sig_id is not None
        if sig_id is not None:
            self.signatures.finish(sig_id, outcome=res.outcome, signed_until=res.signed_until,
                                   attribution_verified=res.attribution_verified)
        checks = _merge_checks(d["checks"], list(res.checks) + notes)
        payment = _payment(res)
        upd: dict[str, Any] = {"pay_outcome": res.outcome, "mandate_hash": res.signed_hash,
                               "signed_until": res.signed_until if signed_here else None,
                               "payment": dumps(payment), "updated_at": iso_now()}
        tx = (payment or {}).get("tx_signature") or None
        if tx:
            upd["tx_hash"] = tx
        # a signature made in this run is alive now: its budget stays reserved until reconcile sees it dead and unused
        release = not signed_here
        if res.outcome == "settled":
            if res.attribution_verified is not True:
                checks = _merge_checks(checks, [Check(code="ATTRIBUTION", name="Team attribution", ok=False,
                                                      severity="info", detail=res.reason)])
            self._spend(w["id"], did, d.get("scope_id"), d["amount_usd"], "committed")
            upd.update(execution_status="executed", error=None)
            status = 200
        elif res.outcome in ("pending", "unknown"):
            # submitted (or maybe submitted) and not confirmed: the money may have moved, the budget stays reserved
            upd.update(execution_status="unconfirmed", error=res.reason)
            status = 200
        elif res.outcome in ("blocked", "declined"):
            self._spend(w["id"], did, d.get("scope_id"), d["amount_usd"], "released" if release else "reserved")
            why = "; ".join(f"{c['name']} — {c['detail']}" for c in _violations(checks) if c.get("severity") == "block")
            prefix = ("Blocked after signing (the signature stays counted until it expires): " if signed_here
                      else "Blocked before signing: ")
            upd.update(execution_status="blocked", result="deny", error=res.reason, summary=prefix + (why or res.reason))
            status = 403
        else:
            self._spend(w["id"], did, d.get("scope_id"), d["amount_usd"], "released" if release else "reserved")
            upd.update(execution_status="failed", error=res.reason)
            status = 502
        upd.update(checks=dumps(checks), violations=dumps(_violations(checks)))
        self.db.update("decisions", "id", did, upd)
        return status, self.decision_view(did)

    async def _unused_on_chain(self, rows: list[dict[str, Any]]) -> bool | None:
        """True when none of these signatures can move money any more: each is past its deadline and the chain shows
        its EIP-3009 nonce unused in a finalized block and in the newest one. False when one was used. None when
        that cannot be told now (still alive, a newer block shows it used but not final, or no answer)."""
        view = self.rail.chain_view()
        asked = False
        for r in rows:
            if r["authorization_seen"]:
                return False
            if not self.signatures.dead(r):
                return None
            if not (r["protocol"] == "eip3009" and r["nonce"] and r["token"]):
                continue  # nothing the chain can be asked about; past its deadline it cannot be used
            if view is None or r["chain_id"] != self.rail.token.chain_id:
                return None
            try:
                if not asked:
                    if await view.chain_id() != self.rail.token.chain_id:
                        return None
                    asked = True
                final = await view.authorization_used(r["token"], r["payer"], r["nonce"], "finalized")
                if final is True:
                    self.signatures.mark_seen(r["id"], "finalized")
                    return False
                latest = await view.authorization_used(r["token"], r["payer"], r["nonce"], "latest")
            except Exception:  # noqa: BLE001 - no answer: ask again next round
                return None
            if final is None or latest is not False:
                return None
        return True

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
        d = self.decision_view(a["decision_id"])
        if not approve:
            # claimed in one statement: a reject racing an approve (or another reject) finds it no longer pending
            if not self.db.execute("UPDATE approvals SET status = 'rejected', note = ?, decided_by = ?, decided_at = ? "
                                   "WHERE id = ? AND status = 'pending'", (note, by, iso_now(), approval_id)):
                raise GuardHttpError(409, "approval already decided")
            self.db.execute("UPDATE decisions SET execution_status = 'rejected', summary = ?, updated_at = ? "
                            "WHERE id = ? AND execution_status = 'awaiting_approval'",
                            (f"Human approval rejected: {note}" if note else "Human approval rejected", iso_now(),
                             d["id"]))
            return 200, self.decision_view(d["id"])
        # claim the approval before anything is re-checked: a second approve (double click, UI and MCP at once)
        # gets 409 instead of re-evaluating an order the first one is paying
        if not self.db.execute("UPDATE approvals SET status = 'approving' WHERE id = ? AND status = 'pending'",
                               (approval_id,)):
            raise GuardHttpError(409, "approval already being decided")
        decided = False
        try:
            w = self.wallet_row(d["wallet_id"])
            assert w
            async with self._wallet_lock(w["id"]):
                w = self.wallet_row(w["id"]) or w  # frozen meanwhile? the re-check below sees it
                # HSP unreachable → 502 and the approval goes back to pending, so the person can try again
                if d["kind"] == "transfer":
                    tok = find_token(d["network"], d["token"])
                    if tok is None:
                        raise GuardHttpError(400, "unsupported token")
                    ctx = d.get("context") or {}
                    decision, _ = await self._evaluate_transfer(w, tok, d["pay_to"], d["amount_usd"], d.get("purpose"),
                                                                ctx.get("reference") or {}, ctx.get("memo"),
                                                                exclude=d["id"])
                else:
                    decision, _intent, _facts = await self.evaluate_payment(w, d["flow_id"], d["expected"],
                                                                            d["scope_id"], d["purpose"], d.get("agent"))
                    if not w["frozen"]:
                        decision = _decide(decision.checks + await self._signature_checks(w), decision.summary)
                self.db.update("approvals", "id", approval_id, {"status": "approved", "note": note, "decided_by": by,
                                                                 "decided_at": iso_now()})
                decided = True
                # the human approval satisfies every approval-severity rule (threshold, skill scope, channel, time
                # window); a payment's own pending decision is not a duplicate of itself
                remaining = [v for v in decision.violations if v.severity != "approval" and v.code != "DUPLICATE_CART"]

                def settled(c: Check) -> Check:
                    # the record must not keep listing what the approval settled as a reason for a later refusal
                    if c.ok:
                        return c
                    if c.code == "DUPLICATE_CART":
                        return c.model_copy(update={"ok": True, "detail": "This is the approved payment itself"})
                    if c.severity == "approval":
                        return c.model_copy(update={"ok": True, "detail": f"{c.detail} — approved by a person ({by})"})
                    return c

                checks = dumps([settled(c).model_dump() for c in decision.checks])
                if remaining:
                    self.db.update("decisions", "id", d["id"], {
                        "result": "deny", "execution_status": "blocked", "checks": checks,
                        "violations": dumps([c.model_dump() for c in remaining]),
                        "summary": "Blocked on re-check after approval: " + "; ".join(v.detail for v in remaining),
                        "updated_at": iso_now()})
                    return 403, self.decision_view(d["id"])
                self.db.update("decisions", "id", d["id"], {"result": "allow", "execution_status": "executing",
                                                            "checks": checks,
                                                            "summary": f"Allowed after human approval ({by})",
                                                            "updated_at": iso_now()})
                if d["kind"] == "payment":
                    return await self._execute_payment(d["id"], w, self.approval_timeout)
                self._spend(w["id"], d["id"], None, d["amount_usd"], "reserved")
                self._inflight.add(d["id"])
        finally:
            if not decided:
                self.db.execute("UPDATE approvals SET status = 'pending' WHERE id = ? AND status = 'approving'",
                                (approval_id,))
        return await self._execute_transfer_decision(d["id"], w)

    # ================================================================ transfers
    def _same_batch(self, wallet_id: str, purpose: str | None, ref: dict[str, Any],
                    exclude: str | None = None) -> dict[str, Any] | None:
        """A settlement or payout of this wallet with the same batch id that moved money or may still move it."""
        batch = ref.get("batch_id") or ref.get("id")
        if purpose not in ("settlement", "payout") or not batch:
            return None
        marks = ",".join("?" for _ in ACTIVE_TRANSFER)
        for r in self.db.query(f"SELECT id, pay_to, amount_usd, token, network, context FROM decisions WHERE "
                               f"kind = 'transfer' AND wallet_id = ? AND purpose = ? AND execution_status IN ({marks}) "
                               "ORDER BY created_at", (wallet_id, purpose, *ACTIVE_TRANSFER)):
            other = ((loads(r["context"], {}) or {}).get("reference") or {})
            if r["id"] != exclude and str(other.get("batch_id") or other.get("id") or "") == str(batch):
                return r
        return None

    async def _evaluate_transfer(self, w: dict[str, Any], tok: Token, to: str, amount: str, purpose: str | None,
                                 ref: dict[str, Any], memo: str | None, *, exclude: str | None = None
                                 ) -> tuple[Decision, PaymentIntent]:
        policy = self._policy(w)
        ref_ok, ref_detail = await self._check_reference(w, purpose, to, amount, ref, exclude=exclude)
        eval_policy = policy
        if purpose == "refund" and ref_ok:
            eval_policy = policy.model_copy(update={"allowed_recipients": [*policy.allowed_recipients, to.lower()]})
        intent = PaymentIntent(kind="transfer", payer=w["address"], merchant_name=memo, pay_to=to,
                               amount_usd=amount, token=tok.coin, network=tok.network, purpose=purpose,
                               reference_ok=ref_ok, reference_detail=ref_detail)
        return evaluate(eval_policy, intent, self._context(w, policy, intent)), intent

    async def authorize_transfer(self, project: dict[str, Any], req: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        w = self.wallet_for(project, req["wallet_id"])
        tok = find_token(req.get("network") or self.rail.token.network, req.get("token") or self.rail.token.coin)
        if not tok or not tok.testnet:
            raise GuardHttpError(400, "unsupported token (testnets only)")
        try:
            to = checksum(req["to"])
            amount = fmt_amount(req["amount_usd"])
        except (ValueError, TypeError, InvalidOperation, ArithmeticError):
            raise GuardHttpError(400, "to must be an address and amount_usd an amount") from None
        purpose = req.get("purpose")
        ref = req.get("reference") or {}
        if not isinstance(ref, dict):
            raise GuardHttpError(400, "reference must be an object")
        # the reference check and the decision that holds the amount are made under the wallet lock: a second refund
        # of the same payment (or a second payout of the same batch) sees the first one, whatever state it is in
        async with self._wallet_lock(w["id"]):
            w = self.wallet_row(w["id"]) or w
            same = self._same_batch(w["id"], purpose, ref)
            if (same and same["pay_to"].lower() == to.lower() and to_decimal(same["amount_usd"]) == to_decimal(amount)
                    and same["token"] == tok.coin and same["network"] == tok.network):
                # the same payout again (a host retrying after "unconfirmed"): the existing decision, nothing sent
                view = {**self.decision_view(same["id"]), "replayed": True}
                return (202 if view["execution_status"] == "awaiting_approval" else 200), view
            decision, intent = await self._evaluate_transfer(w, tok, to, amount, purpose, ref, req.get("memo"))
            did = self._record(w["project"], w, decision, intent, kind="transfer", flow_id=ref.get("flow_id"),
                               agent=req.get("agent"), context={"reference": ref, "memo": req.get("memo"),
                                                                "purpose": purpose},
                               execution_status=PAYMENT_STATUS[decision.result])
            if decision.result == "deny":
                return 403, self.decision_view(did)
            if decision.result == "approval_required":
                self._new_approval(w, did)
                return 202, self.decision_view(did)
            self._spend(w["id"], did, None, amount, "reserved")
            self._inflight.add(did)
        return await self._execute_transfer_decision(did, w)

    async def _check_reference(self, w: dict[str, Any], purpose: str | None, to: str, amount: str,
                               ref: dict[str, Any], *, exclude: str | None = None) -> tuple[bool, str]:
        if purpose == "refund":
            flow_id = ref.get("flow_id")
            if not flow_id:
                return False, "A refund needs the original payment's flow_id"
            ref.pop("payment_tx", None)  # the guard's own note of what it verified, never the caller's word
            try:
                async with self.rail.client() as client:
                    q = await client.query_payment(self.rail.merchant, flow_id=str(flow_id))
            except HspMcpError as e:
                if e.kind == "tool" and e.code == PAYMENT_TIMEOUT:
                    # HSP answers nothing about an order once its time is over, paid or not. A refund decided later
                    # (a bad-review dispute) is then checked against the payment transaction itself
                    return await self._check_refund_on_chain(w, to, amount, ref, exclude)
                return False, f"The original payment {flow_id} could not be looked up at HSP ({e})"
            pay = q.get("payment") if isinstance(q.get("payment"), dict) else {}
            if q.get("status") not in SUCCESS_STATES:
                return False, f"The original payment {flow_id} is not settled (HSP status {q.get('status')})"
            if q.get("attribution_verified") is not True:
                return False, f"The original payment {flow_id} is not attributed to {self.rail.merchant}"
            if (str(pay.get("to_pay_address") or "").lower() != w["address"].lower()
                    or str(pay.get("payer_address") or "").lower() != to.lower()):
                return False, "The original payment's payer and payee do not match the refund request"
            try:
                paid = to_decimal(pay.get("usd_amount") or pay.get("order_amount") or 0)
            except (InvalidOperation, ValueError, ArithmeticError):
                return False, "The original payment's amount cannot be read"
            tx = str(pay.get("tx_signature") or "").lower()
            refunded = self._refunded(str(flow_id), tx, exclude)
            if to_decimal(amount) > paid - refunded:
                return False, (f"Exceeds the refundable amount: paid ${fmt_amount(paid)}, "
                               f"already refunded or being refunded ${fmt_amount(refunded)}")
            if tx:  # kept with the decision: a later refund checked on the chain counts this one by its transaction
                ref["payment_tx"] = tx
            return True, f"Verified original payment {flow_id} (paid ${fmt_amount(paid)}) → refund to the payer"
        if purpose in ("settlement", "payout"):
            batch = ref.get("batch_id") or ref.get("id")
            if not batch:
                return False, "A settlement batch id is required"
            other = self._same_batch(w["id"], purpose, ref, exclude)
            if other:
                return False, (f"Settlement batch {batch} is already paid or being paid (decision {other['id']}, "
                               f"${fmt_amount(other['amount_usd'])} to {other['pay_to']})")
            return True, f"Settlement batch {batch}"
        return False, "Transfer purpose not allowed"

    async def _execute_transfer_decision(self, did: str, w: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        self._inflight.add(did)
        try:
            return await self._run_transfer(did, w)
        finally:
            self._inflight.discard(did)

    def _refunded(self, flow_id: str, payment_tx: str, exclude: str | None) -> Decimal:
        """Every refund of this payment that moved money or still may (sent without a receipt yet, waiting for a
        person, being sent, left to an operator): asked for under the order's flow id, or checked against the same
        payment transaction."""
        marks = ",".join("?" for _ in ACTIVE_TRANSFER)
        total = Decimal(0)
        for r in self.db.query(
                f"SELECT amount_usd, flow_id, context FROM decisions WHERE kind = 'transfer' AND purpose = 'refund' "
                f"AND execution_status IN ({marks}) AND id != ?", (*ACTIVE_TRANSFER, exclude or "")):
            kept = str(((loads(r["context"], {}) or {}).get("reference") or {}).get("payment_tx") or "").lower()
            if r["flow_id"] == flow_id or (payment_tx and kept == payment_tx):
                total += to_decimal(r["amount_usd"])
        return total

    def _untagged_refunds(self, wallet_id: str, to: str, flow_id: str, exclude: str | None) -> list[str]:
        """Refunds this wallet sent to this address (or still may) under another order, kept without their payment
        transaction: sent by a version that did not keep it, or checked when HSP named none."""
        marks = ",".join("?" for _ in ACTIVE_TRANSFER)
        return [r["id"] for r in self.db.query(
            f"SELECT id, flow_id, context FROM decisions WHERE kind = 'transfer' AND purpose = 'refund' "
            f"AND wallet_id = ? AND lower(pay_to) = ? AND execution_status IN ({marks}) AND id != ?",
            (wallet_id, to.lower(), *ACTIVE_TRANSFER, exclude or ""))
            if r["flow_id"] != flow_id
            and not ((loads(r["context"], {}) or {}).get("reference") or {}).get("payment_tx")]

    async def _check_refund_on_chain(self, w: dict[str, Any], to: str, amount: str, ref: dict[str, Any],
                                     exclude: str | None) -> tuple[bool, str]:
        """The refund check when HSP no longer answers about the order. HSP was the one who could say which payment
        belonged to which order; what is left is the payment transaction the caller names, and the chain says what
        it did. The refund is allowed when that transaction moved at least this much of the rail's token from the
        refund's recipient to this wallet in a finalized block, and no more than that has been refunded for it (by
        flow id or by transaction). So money only ever goes back to the address it came from, out of the wallet it
        came into. An earlier refund to the same address that was kept without its payment transaction may have
        been for this very payment under another order: with one on record the refund is left to a person."""
        flow_id, tx = str(ref.get("flow_id")), str(ref.get("tx_hash") or "").lower()
        why = f"HSP no longer answers about order {flow_id} (its time is over)"
        if not (tx.startswith("0x") and len(tx) == 66 and all(c in "0123456789abcdef" for c in tx[2:])):
            return False, f"{why}, and the request names no payment transaction to check on the chain"
        chain, tok = self.rail.chain(), self.rail.token
        if chain is None:
            return False, f"{why}, and no node for the payment chain is configured"
        try:
            receipt = await chain.receipt(tx)
        except ChainError as e:
            return False, f"{why}, and the payment transaction could not be read from the chain ({e})"
        if not isinstance(receipt, dict) or str(receipt.get("status")) not in ("0x1", "1"):
            return False, f"{why}, and {tx} is not a successful transaction on the payment chain"
        try:
            block, final = int(str(receipt.get("blockNumber")), 16), await chain.finalized_block()
        except (ChainError, ValueError) as e:
            return False, f"{why}, and whether the payment transaction is final could not be read from the chain ({e})"
        if block > final:
            return False, (f"{why}, and the payment transaction {tx} is not in a finalized block yet: the chain could "
                           "still take it back (ask again in a few minutes)")
        try:
            units = transferred(receipt, tok.contract, to, w["address"])
        except (ValueError, TypeError, AttributeError):
            return False, f"{why}, and the logs of transaction {tx} could not be read"
        if units <= 0:
            return False, (f"{why}, and transaction {tx} holds no {tok.coin} transfer from the refund's recipient to "
                           "this wallet")
        loose = self._untagged_refunds(w["id"], to, flow_id, exclude)
        if loose:
            return False, (f"{why}, and an earlier refund to this address ({', '.join(loose[:3])}) was kept without "
                           "its payment transaction: whether it was for this payment cannot be told, so this refund "
                           "is left to a person")
        paid = Decimal(units) / (Decimal(10) ** tok.decimals)
        refunded = self._refunded(flow_id, tx, exclude)
        if to_decimal(amount) > paid - refunded:
            return False, (f"Exceeds the refundable amount: transaction {tx} moved ${fmt_amount(paid)}, "
                           f"already refunded or being refunded ${fmt_amount(refunded)}")
        ref["payment_tx"] = tx
        return True, (f"{why}: checked on the payment chain instead. Transaction {tx} moved ${fmt_amount(paid)} from "
                      "the payer to this wallet → refund to the payer")

    async def _run_transfer(self, did: str, w: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        d = self.decision_view(did)
        tok = find_token(d["network"], d["token"])
        assert tok
        chain = self.rail.chain() if tok.network == self.rail.token.network and tok.protocol == "eip3009" else None
        if chain is None:
            self._spend(w["id"], did, None, d["amount_usd"], "released")
            self.db.update("decisions", "id", did, {
                "execution_status": "manual", "updated_at": iso_now(),
                "error": f"No sender is configured for {tok.coin} on {tok.network}: nothing was sent. "
                         "An operator has to make this transfer"})
            return 200, self.decision_view(did)
        ref = (d.get("context") or {}).get("reference") or {}
        purpose = d.get("purpose") or "transfer"
        self._spend(w["id"], did, None, d["amount_usd"], "reserved")
        auth, td = transfer_authorization(tok.to_dict(), w["address"], d["pay_to"], to_units(d["amount_usd"], tok.decimals),
                                          self.transfer_validity_sec, f"{purpose}:{dumps(ref)}:{did}")
        key = self.custody.unseal(w["enc_key"])
        try:
            sig = sign_typed_data(key, td)
        finally:
            del key
        gas_key = self.rail.gas_key() or GasKey(w["address"], lambda enc=w["enc_key"]: self.custody.unseal(enc))
        record = {"kind": "transfer", "authorization": auth, "token": tok.contract, "network": tok.network,
                  "chain_id": tok.chain_id, "sender": gas_key.address}
        # written before anything is broadcast: if this run dies from here on, reconcile still knows which
        # authorization may be on the chain and looks it up instead of anyone signing a new one
        self.db.update("decisions", "id", did, {"signature": sig, "payment": dumps(record), "updated_at": iso_now()})
        try:
            sent = await chain.relay_transfer_with_authorization(tok, auth, sig, gas_key=gas_key)
        except SendUnknown as e:
            # no answer is not a refusal: the node may have the transaction. The budget stays reserved and the
            # decision says "unconfirmed", so nobody takes this for "nothing went out" and sends again
            self.db.update("decisions", "id", did, {
                "execution_status": "unconfirmed", "tx_hash": e.tx_hash,
                "payment": dumps({**record, "tx_hash": e.tx_hash}), "updated_at": iso_now(),
                "error": f"Sent, but the node did not answer ({e}). Do not send again; the receipt is looked up later"})
            return 200, self.decision_view(did)
        except (ChainError, ValueError) as e:
            self._spend(w["id"], did, None, d["amount_usd"], "released")
            self.db.update("decisions", "id", did, {"execution_status": "failed", "updated_at": iso_now(),
                                                    "error": f"The transfer was not sent: {e}"})
            return 502, self.decision_view(did)
        tx_hash = sent["tx_hash"]
        record = {**record, "tx_hash": tx_hash}
        self.db.update("decisions", "id", did, {"tx_hash": tx_hash, "updated_at": iso_now(), "payment": dumps(record)})
        ok = await chain.wait_receipt(tx_hash, self.receipt_timeout, self.receipt_poll)
        return self._finish_transfer(did, w, await self._transfer_outcome(chain, record, ok))

    async def _transfer_outcome(self, chain: Any, record: dict[str, Any], ok: bool | None) -> str | None:
        """Receipt → outcome. A reverted transaction does not prove nothing moved: an EIP-3009 authorization is
        public once it is in the pool, and anyone may submit it first, which makes ours revert while the money
        moves under the other transaction. So the token contract is asked whether the authorization was used.

        Reverted and unused is not yet "nothing moved" either: the reverted transaction carries the signed
        authorization, and anyone may submit it again until ``validBefore`` (a balance that was short for one block,
        a pause that was lifted). While it can still be used the answer is ``reverted_live`` and the transfer stays
        open; it is ``reverted`` only once the authorization is dead."""
        if ok is True:
            return "included"
        if ok is None:
            return None
        auth = record.get("authorization") or {}
        try:
            used, dead = await self._used_and_dead(chain, record["token"], auth)
        except (ChainError, KeyError, ValueError, TypeError):
            return None  # cannot tell: stays unconfirmed, reconcile asks again
        if used:
            return "moved"
        return "reverted" if dead else "reverted_live"

    async def _used_and_dead(self, chain: Any, token: str, auth: dict[str, Any]) -> tuple[bool, bool]:
        """Whether the chain shows the authorization used, and whether nobody can use it any more: past
        ``validBefore`` by this clock (with the margin) and by a block the node itself holds. A node that lags
        behind calls an authorization unused that a newer block has used, so "dead and unused" is concluded only
        at a block whose time is past the deadline, and "used" is read at that same block: no later block can use
        the authorization, and a node that does not hold the block yet gives an error, not an older answer.
        (A reorganisation that replaces that block is not covered.)"""
        valid_before, at = int(auth["validBefore"]), "latest"  # a record without one is never called dead
        dead = valid_before + CLOCK_MARGIN_SEC < int(now().timestamp())
        if dead:
            number, stamp = await chain.latest_block()
            dead = stamp > valid_before
            at = hex(number) if dead else "latest"
        used = await chain.authorization_used(token, auth["from"], auth["nonce"], at)
        return used, dead and not used

    def _finish_transfer(self, did: str, w: dict[str, Any], outcome: str | None) -> tuple[int, dict[str, Any]]:
        """``outcome``: included | moved (the authorization was used by another transaction) | reverted_live
        (reverted, but the authorization can still be used by anyone) | reverted (reverted, and the authorization
        expired unused) | expired (never included, and the authorization can no longer be used) | None (not known
        yet). A decision another path already finished is left as it is."""
        d = self.decision_view(did)
        if d["execution_status"] not in ("executing", "unconfirmed"):
            return (502 if d["execution_status"] == "failed" else 200), d
        ref = (d.get("context") or {}).get("reference") or {}
        receipt = {"included": "included", "moved": "used_by_another_transaction", "reverted": "reverted",
                   "reverted_live": "reverted", "expired": "expired", None: None}[outcome]
        record = {**(d.get("payment") or {}), "receipt": receipt}
        if outcome is None:
            self.db.update("decisions", "id", did, {
                "execution_status": "unconfirmed", "payment": dumps(record), "updated_at": iso_now(),
                "error": "Sent; no receipt yet. Do not send again: the receipt is looked up later"})
            return 200, self.decision_view(did)
        if outcome == "reverted_live":
            # the budget stays reserved and nobody sends again: a second transfer now, and the first authorization
            # submitted by its recipient before it expires, would pay twice
            self.db.update("decisions", "id", did, {
                "execution_status": "unconfirmed", "payment": dumps(record), "updated_at": iso_now(),
                "error": "The transfer was included but reverted. Its authorization is public and stays usable until "
                         "it expires, so this is not closed and nothing is sent again before then"})
            return 200, self.decision_view(did)
        if outcome in ("reverted", "expired"):
            self._spend(w["id"], did, None, d["amount_usd"], "released")
            error = ("The transfer was included but reverted, and its authorization expired unused: nothing moved"
                     if outcome == "reverted" else
                     "The transfer was never included and its authorization expired unused: nothing moved")
            self.db.update("decisions", "id", did, {"execution_status": "failed", "payment": dumps(record),
                                                    "updated_at": iso_now(), "error": error})
            return 502, self.decision_view(did)
        self._spend(w["id"], did, None, d["amount_usd"], "committed")
        if d.get("purpose") == "refund" and ref.get("flow_id"):
            self.db.insert("refunds", {"flow_id": ref["flow_id"], "decision_id": did, "amount_usd": d["amount_usd"],
                                       "created_at": iso_now()})
            self._credit_refund(ref["flow_id"], d["pay_to"], d["amount_usd"], did,
                                d.get("tx_hash") if outcome == "included" else "")
        note = None if outcome == "included" else (
            "Our transaction reverted because the authorization had already been used by another transaction: "
            "the money moved under that transaction")
        self.db.update("decisions", "id", did, {"execution_status": "executed", "payment": dumps(record), "error": note,
                                                "updated_at": iso_now()})
        return 200, self.decision_view(did)

    def _credit_refund(self, flow_id: str, payer: str, amount: str, refund_did: str, tx_hash: str) -> None:
        """A verified refund gives the budget back to the guarded wallet that paid (daily limit + scope)."""
        orig = self.db.one("SELECT id, wallet_id, scope_id, context FROM decisions WHERE kind = 'payment' AND flow_id = ? "
                           "AND execution_status = 'executed' AND lower(payer) = lower(?) ORDER BY created_at DESC LIMIT 1",
                           (flow_id, payer))
        if not orig:
            return  # the payer is an external wallet, nothing to credit
        # dated like the payment it gives back, so the two leave the daily and monthly windows together: dated now,
        # the credit would outlive the payment in the window and make room above the limit for as long
        paid_at = self.db.scalar("SELECT created_at FROM spend WHERE decision_id = ?", (orig["id"],))
        self.db.insert("spend", {"wallet_id": orig["wallet_id"], "decision_id": f"{refund_did}:credit",
                                 "scope_id": orig["scope_id"], "amount_usd": "-" + fmt_amount(amount),
                                 "status": "committed", "created_at": paid_at or iso_now()})
        ctx = loads(orig["context"], {}) or {}
        ctx.setdefault("refunds", []).append({"amount_usd": fmt_amount(amount), "tx_hash": tx_hash,
                                              "decision_id": refund_did, "at": iso_now()})
        self.db.update("decisions", "id", orig["id"], {"context": dumps(ctx), "updated_at": iso_now()})

    # ================================================================ reconcile
    async def reconcile(self) -> None:
        """Resolve what a request could not finish: runs that died while executing, unconfirmed payments (HSP
        status), signatures the chain shows used, budgets held for signatures that can no longer be used,
        unconfirmed transfers (receipts) and expired approvals."""
        self._recover_stale()
        await self._reconcile_payments()
        await self._reconcile_signatures()
        await self._reconcile_transfers()
        self._expire_approvals()

    def _recover_stale(self) -> None:
        """Decisions left "executing" by a run that is gone (the process stopped, or the request was cancelled).
        Whatever may have left the wallet is handed to the normal unconfirmed path; a run that ended before
        anything was signed is closed and its budget released."""
        for r in self.db.query("SELECT id, kind, wallet_id, scope_id, amount_usd, payment FROM decisions "
                               "WHERE execution_status = 'executing'"):
            if r["id"] in self._inflight:
                continue
            if r["kind"] == "payment":
                may_have_left = bool(self.signatures.for_decision(r["id"]))
            else:
                may_have_left = bool((loads(r["payment"], {}) or {}).get("authorization"))
            if may_have_left:
                self.db.update("decisions", "id", r["id"], {
                    "execution_status": "unconfirmed", "updated_at": iso_now(),
                    "error": "The guard stopped while this ran; its outcome is looked up (do not pay or send again)"})
            else:
                self._spend(r["wallet_id"], r["id"], r["scope_id"] if r["kind"] == "payment" else None,
                            r["amount_usd"], "released")
                self.db.update("decisions", "id", r["id"], {
                    "execution_status": "failed", "updated_at": iso_now(),
                    "error": "The guard stopped before anything was signed: nothing was paid or sent"})

    async def _reconcile_payments(self) -> None:
        rows = self.db.query("SELECT id FROM decisions WHERE kind = 'payment' AND execution_status = 'unconfirmed'")
        for r in rows:
            if r["id"] in self._inflight:
                continue
            d = self.decision_view(r["id"])
            w = self.wallet_row(d["wallet_id"])
            if not w or not d.get("expected") or not d.get("flow_id"):
                continue
            exp, tok = self._expected(d["expected"])
            try:
                async with self.rail.client() as client:
                    res = await track_payment(client, self._expected_for(w, exp, tok), d["flow_id"],
                                              wait_for=confirmed_states(self._level(d.get("wait_for"))),
                                              timeout=0, poll=0)
            except HspMcpError as e:
                if e.kind == "tool":  # HSP is there and refuses to answer about this order: the chain decides
                    await self._close_unanswered_payment(d, w, e)
                continue  # anything else: HSP not reachable now, ask again next round
            except Exception:  # noqa: BLE001 - HSP not reachable now: ask again next round
                continue
            upd: dict[str, Any] = {"payment": dumps(_payment(res)), "pay_outcome": res.outcome, "updated_at": iso_now()}
            tx = (res.payment or {}).get("tx_signature")
            if tx:
                upd["tx_hash"] = tx
            sigs = self.signatures.for_decision(d["id"])
            if res.outcome == "settled":
                self.signatures.set_outcome(d["id"], "settled", res.attribution_verified)
                self._spend(w["id"], d["id"], d.get("scope_id"), d["amount_usd"], "committed")
                upd.update(execution_status="executed", result="allow", error=None)
            elif res.outcome == "failed":
                self.signatures.set_outcome(d["id"], "failed", res.attribution_verified)
                if any(s["authorization_seen"] for s in sigs):
                    # HSP says failed, the chain says the signature was used: the money may have moved. It stays
                    # unconfirmed with its budget reserved, for an operator (PAYMENT_UNRESOLVED holds the wallet)
                    upd["error"] = ("HSP reports the payment failed, but the chain shows its signature used: the money "
                                    "may have moved. Left for an operator")
                else:
                    # the budget is released by _reconcile_signatures once the signature is dead and unused on chain
                    upd.update(execution_status="failed", error=res.reason)
            elif await self._unused_on_chain(sigs) is True:
                # HSP never confirmed and the signature can no longer move money: nothing was paid
                self._spend(w["id"], d["id"], d.get("scope_id"), d["amount_usd"], "released")
                upd.update(execution_status="failed",
                           error="Not confirmed by HSP, and the signature expired unused on chain: nothing was paid")
            self.db.update("decisions", "id", d["id"], upd)

    async def _close_unanswered_payment(self, d: dict[str, Any], w: dict[str, Any], refusal: HspMcpError) -> None:
        """HSP QA stops answering about an order once its time is over ("gateway code 10003: payment timeout", for
        paid and unpaid orders alike), so no later round will hear how this payment ended. What could move the
        money is the wallet's signature, and the chain says what became of it:

        - used in a block the chain will not take back → exactly the signed transfer happened: the payment is
          recorded as made, its budget committed, and the wallet is no longer held (PAYMENT_UNRESOLVED);
        - past its deadline and unused → nothing was paid: closed, budget released;
        - still usable, or the chain cannot be asked now → left open and asked again."""
        unused = await self._unused_on_chain(self.signatures.for_decision(d["id"]))
        sigs = self.signatures.for_decision(d["id"])  # read again: the question above may have marked one as used
        note = f"HSP no longer answers about this order ({refusal})"
        if unused is True:
            self._spend(w["id"], d["id"], d.get("scope_id"), d["amount_usd"], "released")
            self.db.update("decisions", "id", d["id"], {
                "execution_status": "failed", "updated_at": iso_now(),
                "error": f"{note}, and the signature expired unused on chain: nothing was paid"})
        elif unused is False and sigs and any(s["authorization_seen"] == "finalized" for s in sigs):
            self.signatures.settle_spent(d["id"])
            self._spend(w["id"], d["id"], d.get("scope_id"), d["amount_usd"], "committed")
            self.db.update("decisions", "id", d["id"], {
                "execution_status": "executed", "result": "allow", "pay_outcome": "settled", "error": None,
                "payment": dumps({**(d.get("payment") or {}), "confirmed_by": "chain", "note": (
                    f"{note}; the chain shows the wallet's signed authorization used in a finalized block")}),
                "updated_at": iso_now()})

    async def _reconcile_signatures(self) -> None:
        view = self.rail.chain_view()
        if view is not None:
            for payer in self.signatures.live_payers():
                try:
                    await self.signatures.refresh_spent(view, payer, self.rail.token.chain_id)
                except Exception:  # noqa: BLE001
                    log.exception("signature refresh failed for %s", payer)
        # budgets held for signatures that left the wallet without a settled payment
        for d in self.db.query("SELECT d.id, d.wallet_id, d.scope_id, d.amount_usd FROM decisions d JOIN spend s "
                               "ON s.decision_id = d.id WHERE d.kind = 'payment' AND s.status = 'reserved' "
                               "AND d.execution_status IN ('blocked', 'failed')"):
            unused = await self._unused_on_chain(self.signatures.for_decision(d["id"]))
            if unused is True:
                self._spend(d["wallet_id"], d["id"], d["scope_id"], d["amount_usd"], "released")
            elif unused is False:
                # the chain shows the signature used: money moved after all, so HSP is asked again
                self.db.update("decisions", "id", d["id"], {
                    "execution_status": "unconfirmed", "updated_at": iso_now(),
                    "error": "The signature was used on chain after the payment had stopped; checking with HSP"})

    async def _reconcile_transfers(self) -> None:
        chain = self.rail.chain()
        if chain is None:
            return
        for r in self.db.query("SELECT id, wallet_id FROM decisions WHERE kind = 'transfer' "
                               "AND execution_status = 'unconfirmed'"):
            if r["id"] in self._inflight:
                continue
            d = self.decision_view(r["id"])
            w = self.wallet_row(r["wallet_id"])
            record = d.get("payment") or {}
            auth = record.get("authorization") or {}
            if not w or not auth:
                continue
            outcome: str | None = None
            try:
                rec = await chain.receipt(d["tx_hash"]) if d.get("tx_hash") else None
                if rec:
                    outcome = await self._transfer_outcome(chain, record, str(rec.get("status")) in ("0x1", "1"))
                else:
                    used, dead = await self._used_and_dead(chain, record["token"], auth)
                    if used:
                        outcome = "moved"  # included under another hash (e.g. sent by someone else): the money moved
                    elif dead:
                        outcome = "expired"  # never included, and it can never move money now
            except (ChainError, KeyError, ValueError, TypeError):
                continue  # no answer, or one that cannot be read: asked again next round
            if outcome == "reverted_live" and record.get("receipt") == "reverted":
                continue  # already recorded as reverted and held; asked again until the authorization is dead
            if outcome is not None:
                self._finish_transfer(d["id"], w, outcome)

    def _expire_approvals(self) -> None:
        for a in self.db.query("SELECT a.id, d.cart_expiry FROM approvals a JOIN decisions d ON d.id = a.decision_id "
                               "WHERE a.status = 'pending' AND d.kind = 'payment'"):
            exp = _when(a["cart_expiry"])
            if exp is not None and exp <= now():
                self.db.update("approvals", "id", a["id"], {"status": "expired", "decided_at": iso_now()})

    async def _loop(self) -> None:
        while True:
            try:
                await self.reconcile()
            except Exception:  # noqa: BLE001
                log.exception("reconcile failed")
            await asyncio.sleep(self.reconcile_every)

    def start(self) -> None:
        self._tasks.append(asyncio.create_task(self._loop()))

    async def stop(self) -> None:
        for t in self._tasks:
            t.cancel()
        self._tasks.clear()

    # ================================================================ stats
    def wallet_stats(self, wallet_id: str) -> dict[str, Any]:
        """Decision counts, spend and violation codes for one guarded wallet (the user's agent wallet)."""
        w = self.wallet_row(wallet_id)
        if not w:
            raise GuardHttpError(404, "wallet not found")
        policy = self._policy(w)
        rows = self.db.query("SELECT result, execution_status, amount_usd, violations, kind, agent, approval_id, context, "
                             "created_at FROM decisions WHERE wallet_id = ? ORDER BY created_at", (wallet_id,))
        zero = Decimal(0)
        # disjoint final-result buckets: allowed (auto or after a human approval) / approvals (still waiting, rejected,
        # withdrawn or expired) / blocked — plus approval_requests / approved across them
        tot = {"decisions": 0, "allowed": 0, "blocked": 0, "approvals": 0, "approval_requests": 0, "approved": 0,
               "executed": 0, "unconfirmed": 0, "failed": 0}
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
            elif r["execution_status"] == "unconfirmed":
                tot["unconfirmed"] += 1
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
                "signature_wait_sec": self.signatures.seconds_left(w["address"]),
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
                "rail": self.rail.public()}
