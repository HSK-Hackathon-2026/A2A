"""Accounts, sessions and API tokens — with three authority levels.

* **API token** (``amk_…``, ``Authorization: Bearer``) — what external agents get (Claude over MCP, OpenAI SDK
  clients). Scoped (``read`` = look at the wallet and guard, ``pay`` = pay and run skills) and always expiring
  (1–365 days, default 30). It can never change the spend policy, approve a payment, freeze the wallet or mint
  tokens: those are human-only.
* **Login session** (password login → ``am_session`` cookie, or the same token as Bearer) — the human. Human-only
  actions need a session; a cookie-authenticated request must also echo the session's CSRF token in
  ``X-CSRF-Token`` (double submit: the token is also handed out in the readable ``am_csrf`` cookie).
* **Admin** (``users.role = 'admin'``) — a human session of an operator: runs settlements, sees the whole ledger.
* **Call token** (``amc_…``, in memory only) — what the market's own paying client carries when it calls the public
  invoke endpoint for an account (web console, delegated MCP / OpenAI calls). It has the ``read`` and ``pay`` scopes,
  lives for one call and never reaches a browser or a database.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import secrets
import time
from dataclasses import dataclass, field
from datetime import timedelta
from typing import Any

from fastapi import HTTPException, Request
from hspkit.db import Database
from hspkit.util import iso, iso_now, new_id, now, parse_iso

SESSION_COOKIE = "am_session"
CSRF_COOKIE = "am_csrf"
CSRF_HEADER = "x-csrf-token"
SESSION_DAYS = 7
SCOPES = ("read", "pay")
DEFAULT_SCOPES = ["read", "pay"]
TOKEN_TTL_DAYS = 30
TOKEN_TTL_MAX = 365
HUMAN_ONLY = ("Only a signed-in person can do this. An API token cannot change the spend policy, approve payments, "
              "freeze the wallet or issue tokens.")


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    dk = hashlib.scrypt(password.encode(), salt=salt, n=2 ** 14, r=8, p=1, dklen=32)
    return f"scrypt${salt.hex()}${dk.hex()}"


def verify_password(password: str, stored: str) -> bool:
    try:
        _, salt_hex, dk_hex = stored.split("$")
    except ValueError:
        return False
    dk = hashlib.scrypt(password.encode(), salt=bytes.fromhex(salt_hex), n=2 ** 14, r=8, p=1, dklen=32)
    return hmac.compare_digest(dk.hex(), dk_hex)


def _token_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


@dataclass
class AuthContext:
    user: dict[str, Any]
    kind: str                         # "session" (a human logged in) | "api_token" | "call_token"
    via: str                          # "cookie" | "bearer"
    scopes: frozenset[str] = field(default_factory=frozenset)
    csrf: str | None = None           # the session's CSRF token (sessions only)
    token_id: str | None = None

    @property
    def human(self) -> bool:
        return self.kind == "session"

    def can(self, scope: str) -> bool:
        return self.human or scope in self.scopes


class Auth:
    def __init__(self, db: Database):
        self.db = db
        self._call_tokens: dict[str, tuple[str, float]] = {}  # hash → (user id, monotonic expiry)
        self._migrate()

    def _migrate(self) -> None:
        """Older databases: add the token scope/expiry/revocation and session CSRF columns."""
        for table, cols in (("api_tokens", ("id", "scopes", "expires_at", "revoked_at")), ("sessions", ("csrf",))):
            have = {r["name"] for r in self.db.query(f"PRAGMA table_info({table})")}
            for c in cols:
                if c not in have:
                    self.db.execute(f"ALTER TABLE {table} ADD COLUMN {c} TEXT")
        for r in self.db.query("SELECT token_hash, created_at FROM api_tokens WHERE id IS NULL OR expires_at IS NULL"):
            born = parse_iso(r["created_at"]) or now()
            self.db.execute("UPDATE api_tokens SET id = COALESCE(id, ?), scopes = COALESCE(scopes, ?), "
                            "expires_at = COALESCE(expires_at, ?) WHERE token_hash = ?",
                            (new_id("tok"), json.dumps(DEFAULT_SCOPES), iso(born + timedelta(days=TOKEN_TTL_DAYS)),
                             r["token_hash"]))

    # ------------------------------------------------------------------ accounts
    def create_user(self, username: str, password: str, display_name: str | None = None, role: str = "user") -> dict:
        username = username.strip().lower()
        if not (3 <= len(username) <= 32) or not username.replace("_", "").replace("-", "").isalnum():
            raise HTTPException(400, "Username must be 3–32 characters and use only letters, digits, - and _")
        if len(password) < 6:
            raise HTTPException(400, "Password must be at least 6 characters")
        if self.db.one("SELECT 1 FROM users WHERE username = ?", (username,)):
            raise HTTPException(409, "That username is already taken")
        uid = new_id("u")
        self.db.insert("users", {"id": uid, "username": username, "display_name": display_name or username,
                                 "pw_hash": hash_password(password), "role": role, "created_at": iso_now()})
        return self.user(uid)  # type: ignore[return-value]

    def user(self, uid: str) -> dict[str, Any] | None:
        return self.db.one("SELECT id, username, display_name, role, wallet_id, wallet_address, created_at "
                           "FROM users WHERE id = ?", (uid,))

    def by_username(self, username: str) -> dict[str, Any] | None:
        return self.db.one("SELECT * FROM users WHERE username = ?", (username.strip().lower(),))

    def login(self, username: str, password: str) -> tuple[str, dict]:
        token, _csrf, u = self.login_session(username, password)
        return token, u

    def login_session(self, username: str, password: str) -> tuple[str, str, dict]:
        """Password login → (session token, CSRF token, user)."""
        u = self.by_username(username)
        if not u or not verify_password(password, u["pw_hash"]):
            raise HTTPException(401, "Incorrect username or password")
        token, csrf = secrets.token_urlsafe(32), secrets.token_urlsafe(24)
        self.db.insert("sessions", {"token": token, "user_id": u["id"], "created_at": iso_now(),
                                    "expires_at": iso(now() + timedelta(days=SESSION_DAYS)), "csrf": csrf})
        return token, csrf, self.user(u["id"])  # type: ignore[return-value]

    def logout(self, token: str) -> None:
        self.db.execute("DELETE FROM sessions WHERE token = ?", (token,))

    # ------------------------------------------------------------------ API tokens
    def create_api_token(self, uid: str, label: str = "MCP", scopes: list[str] | None = None,
                         ttl_days: int = TOKEN_TTL_DAYS) -> str:
        return self.issue_api_token(uid, label, scopes, ttl_days)["token"]

    def issue_api_token(self, uid: str, label: str = "MCP", scopes: list[str] | None = None,
                        ttl_days: int = TOKEN_TTL_DAYS) -> dict[str, Any]:
        wanted = list(dict.fromkeys(scopes or DEFAULT_SCOPES))
        bad = [s for s in wanted if s not in SCOPES]
        if bad:
            raise HTTPException(400, f"Unknown scope: {', '.join(bad)} (allowed: {', '.join(SCOPES)})")
        if "read" not in wanted:
            wanted.insert(0, "read")  # every token may at least look at what it is paying from
        if not 1 <= int(ttl_days) <= TOKEN_TTL_MAX:
            raise HTTPException(400, f"Expiry must be 1–{TOKEN_TTL_MAX} days")
        token = "amk_" + secrets.token_urlsafe(32)
        row = {"token_hash": _token_hash(token), "user_id": uid, "label": (label or "MCP")[:40], "prefix": token[:10],
               "created_at": iso_now(), "id": new_id("tok"), "scopes": json.dumps(wanted),
               "expires_at": iso(now() + timedelta(days=int(ttl_days)))}
        self.db.insert("api_tokens", row)
        return {"token": token, **self._token_view(row)}

    def _token_view(self, r: dict[str, Any]) -> dict[str, Any]:
        exp = parse_iso(r.get("expires_at"))
        status = "revoked" if r.get("revoked_at") else "expired" if exp and exp <= now() else "active"
        return {"id": r.get("id"), "prefix": r.get("prefix"), "label": r.get("label"),
                "scopes": json.loads(r.get("scopes") or "[]") or DEFAULT_SCOPES, "created_at": r.get("created_at"),
                "expires_at": r.get("expires_at"), "last_used_at": r.get("last_used_at"),
                "revoked_at": r.get("revoked_at"), "status": status}

    def list_api_tokens(self, uid: str) -> list[dict]:
        return [self._token_view(r) for r in self.db.query(
            "SELECT * FROM api_tokens WHERE user_id = ? ORDER BY created_at DESC", (uid,))]

    def revoke_api_token(self, uid: str, token_id: str) -> dict[str, Any]:
        r = self.db.one("SELECT * FROM api_tokens WHERE id = ? AND user_id = ?", (token_id, uid))
        if not r:
            raise HTTPException(404, "Token not found")
        if not r.get("revoked_at"):
            self.db.execute("UPDATE api_tokens SET revoked_at = ? WHERE id = ?", (iso_now(), token_id))
        return self._token_view(self.db.one("SELECT * FROM api_tokens WHERE id = ?", (token_id,)))  # type: ignore[arg-type]

    def call_token(self, uid: str, ttl_sec: float = 900) -> str:
        """A short-lived bearer token for one paid call the market makes on the account's behalf (never stored)."""
        now_m = time.monotonic()
        for h, (_uid, exp) in list(self._call_tokens.items()):
            if exp <= now_m:
                self._call_tokens.pop(h, None)
        token = "amc_" + secrets.token_urlsafe(32)
        self._call_tokens[_token_hash(token)] = (uid, now_m + ttl_sec)
        return token

    def drop_call_token(self, token: str) -> None:
        self._call_tokens.pop(_token_hash(token), None)

    # ------------------------------------------------------------------ resolution
    def inspect_token(self, token: str | None, via: str = "bearer") -> AuthContext | None:
        """API token (``amk_…``, not revoked, not expired), call token (``amc_…``) or login session token → who
        and with what authority."""
        if not token:
            return None
        if token.startswith("amc_"):
            entry = self._call_tokens.get(_token_hash(token))
            if not entry or entry[1] <= time.monotonic():
                return None
            user = self.user(entry[0])
            return AuthContext(user, "call_token", via, frozenset(SCOPES)) if user else None
        if token.startswith("amk_"):
            h = _token_hash(token)
            row = self.db.one("SELECT * FROM api_tokens WHERE token_hash = ?", (h,))
            exp = parse_iso((row or {}).get("expires_at"))
            if not row or row.get("revoked_at") or not exp or exp <= now():
                return None
            user = self.user(row["user_id"])
            if not user:
                return None
            self.db.execute("UPDATE api_tokens SET last_used_at = ? WHERE token_hash = ?", (iso_now(), h))
            return AuthContext(user, "api_token", via, frozenset(json.loads(row.get("scopes") or "[]") or DEFAULT_SCOPES),
                               token_id=row.get("id"))
        s = self.db.one("SELECT * FROM sessions WHERE token = ?", (token,))
        if not s or (parse_iso(s["expires_at"]) or now()) < now():
            return None
        user = self.user(s["user_id"])
        return AuthContext(user, "session", via, frozenset(SCOPES), csrf=s.get("csrf")) if user else None

    def context(self, request: Request) -> AuthContext | None:
        cached = getattr(request.state, "auth_ctx", False)
        if cached is not False:
            return cached
        authz = request.headers.get("authorization", "")
        if authz.lower().startswith("bearer "):
            ctx = self.inspect_token(authz[7:].strip(), "bearer")
        else:
            token = request.cookies.get(SESSION_COOKIE)
            ctx = self.inspect_token(token, "cookie") if token else None
        request.state.auth_ctx = ctx
        return ctx

    def resolve(self, request: Request) -> dict[str, Any] | None:
        ctx = self.context(request)
        return ctx.user if ctx else None

    def resolve_token(self, token: str | None) -> dict[str, Any] | None:
        """Resolve an API token (``amk_…``) or a login session token to a user."""
        ctx = self.inspect_token(token)
        return ctx.user if ctx else None

    # ------------------------------------------------------------------ guards (FastAPI dependencies call these)
    def require(self, request: Request) -> dict[str, Any]:
        ctx = self.context(request)
        if not ctx:
            raise HTTPException(401, "Sign-in required (the token may have expired or been revoked)")
        return ctx.user

    def require_scope(self, request: Request, scope: str) -> dict[str, Any]:
        user = self.require(request)
        ctx = self.context(request)
        assert ctx
        if not ctx.can(scope):
            label = {"read": "view (read)", "pay": "payment (pay)"}.get(scope, scope)
            raise HTTPException(403, f"This API token does not have {label} permission")
        return user

    def require_human(self, request: Request) -> dict[str, Any]:
        user = self.require(request)
        ctx = self.context(request)
        assert ctx
        if not ctx.human:
            raise HTTPException(403, HUMAN_ONLY)
        if ctx.via == "cookie":
            sent = request.headers.get(CSRF_HEADER, "")
            if not ctx.csrf or not sent or not hmac.compare_digest(sent, ctx.csrf):
                raise HTTPException(403, "The CSRF token is missing or does not match. Refresh the page and try again.")
        return user

    def require_admin(self, request: Request) -> dict[str, Any]:
        user = self.require_human(request)
        if user.get("role") != "admin":
            raise HTTPException(403, "Only an operator (admin) can do this")
        return user
