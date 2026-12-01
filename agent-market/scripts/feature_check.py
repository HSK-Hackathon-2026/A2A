#!/usr/bin/env python3
"""AgentPort · Delego — dynamic checklist of every feature (against a running HSP Gateway :4000 + AgentPort/Delego :4100).

Runs every feature through real HTTP · A2A · MCP · OpenAI-compatible API calls and records pass/fail with evidence for each.

    .venv/bin/python agent-market/scripts/feature_check.py                       # everything (incl. gemma4 conversations)
    .venv/bin/python agent-market/scripts/feature_check.py --no-llm              # skip the gemma4 steps
    .venv/bin/python agent-market/scripts/feature_check.py --json out.json --md out.md

It signs up two new check users and leaves payment and guard decision records behind, so reset the data right before a
demo with `bash scripts/stop-all.sh && bash scripts/reset-data.sh -y && bash scripts/dev-all.sh`.
Exits with code 1 if any check fails.
"""
from __future__ import annotations

import argparse
import asyncio
import base64
import inspect
import json
import logging
import os
import secrets
import sys
import time
from collections.abc import Callable
from datetime import datetime
from typing import Any

import httpx

logging.getLogger("httpx").setLevel(logging.WARNING)
BASE = os.environ.get("AGENT_MARKET_URL", "http://localhost:4100").rstrip("/")
GW = os.environ.get("HSP_GATEWAY_URL", "http://localhost:4000").rstrip("/")
OK, BAD, SKIP = "\033[32m✔\033[0m", "\033[31m✖\033[0m", "\033[33m–\033[0m"
SUCCESS = ("payment-included", "payment-safe", "payment-finalized")
RESULTS: list[dict[str, Any]] = []
STATE: dict[str, Any] = {"area": ""}


# ====================================================================== harness
def area(title: str) -> None:
    STATE["area"] = title
    print(f"\n\033[1m■ {title}\033[0m")


def check(cid: str, name: str, fn: Callable[[], Any], *, skip: str | None = None) -> Any:
    """Run one check. ``fn`` returns ``(ok, detail[, value])`` (sync or coroutine); exceptions fail the check."""
    if skip:
        RESULTS.append({"id": cid, "area": STATE["area"], "name": name, "status": "SKIP", "detail": skip, "ms": 0})
        print(f"  {SKIP} {cid} {name} — {skip}")
        return None
    t0, value = time.time(), None
    try:
        out = fn()
        if inspect.iscoroutine(out):
            out = asyncio.run(out)
        if isinstance(out, tuple):
            ok, detail = bool(out[0]), (str(out[1]) if len(out) > 1 and out[1] is not None else "")
            value = out[2] if len(out) > 2 else None
        else:
            ok, detail = bool(out), ""
    except Exception as e:  # noqa: BLE001 - a crash is a failed check, never an aborted run
        ok, detail = False, f"{type(e).__name__}: {e}"[:400]
    ms = int((time.time() - t0) * 1000)
    RESULTS.append({"id": cid, "area": STATE["area"], "name": name, "status": "PASS" if ok else "FAIL",
                    "detail": detail, "ms": ms})
    print(f"  {OK if ok else BAD} {cid} {name}" + (f" — {detail}" if detail else "") + f"  ({ms} ms)")
    return value


# ====================================================================== helpers
def client(token: str | None = None) -> httpx.Client:
    c = httpx.Client(base_url=BASE, timeout=180)
    if token:
        c.headers["Authorization"] = f"Bearer {token}"
    return c


def login(username: str, password: str) -> httpx.Client:
    r = httpx.post(f"{BASE}/api/v1/auth/login", json={"username": username, "password": password}, timeout=30)
    r.raise_for_status()
    return client(r.json()["token"])


def usdc(c: httpx.Client) -> float:
    w = c.get("/api/v1/me/wallet").json()["wallet"]
    return next((float(b["balance"]) for b in w.get("balances") or [] if b["coin"] == "USDC"), 0.0)


def signup(prefix: str) -> tuple[httpx.Client, dict[str, Any]]:
    name = f"{prefix}{secrets.token_hex(3)}"
    r = httpx.post(f"{BASE}/api/v1/auth/signup", json={"username": name, "password": "check1234",
                                                         "display_name": f"Check {name}"}, timeout=60)
    r.raise_for_status()
    c = client(r.json()["token"])
    end = time.time() + 20  # the sandbox faucet credits when its block is produced
    while time.time() < end and usdc(c) <= 0:
        time.sleep(0.3)
    return c, r.json()["user"]


def call(c: httpx.Client, agent_id: str, input_: dict[str, Any], **kw: Any) -> dict[str, Any]:
    return c.post("/api/v1/me/calls", json={"agent_id": agent_id, "input": input_, "wait": True, **kw}).json()


def start(c: httpx.Client, agent_id: str, input_: dict[str, Any], **kw: Any) -> dict[str, Any]:
    return c.post("/api/v1/me/calls", json={"agent_id": agent_id, "input": input_, **kw}).json()


def wait_job(c: httpx.Client, call_id: str, timeout: float = 120) -> dict[str, Any]:
    end = time.time() + timeout
    while time.time() < end:
        j = c.get(f"/api/v1/me/calls/{call_id}").json()
        if j["status"] != "running":
            return j
        time.sleep(0.3)
    raise TimeoutError(f"call {call_id} did not finish")


def wait_approval(c: httpx.Client, call_id: str, timeout: float = 45) -> dict[str, Any] | None:
    end = time.time() + timeout
    while time.time() < end:
        j = c.get(f"/api/v1/me/calls/{call_id}").json()
        ev = next((e for e in j.get("events") or [] if e.get("status") == "approval"), None)
        if ev or j["status"] != "running":
            return ev
        time.sleep(0.3)
    return None


def codes(d: dict[str, Any] | None) -> set[str]:
    return {v.get("code") for v in ((d or {}).get("violations") or [])}


def flow_payment_status(flow_id: str) -> str | None:
    pays = httpx.get(f"{GW}/api/v1/payment/flow/{flow_id}", timeout=20).json()["data"].get("payments") or []
    return next((p.get("status") for p in pays), None)


def tx(h: Any) -> str:
    return f"{str(h)[:14]}…" if h else "-"


def wait_run(c: httpx.Client, run_id: str, timeout: float = 360) -> dict[str, Any]:
    end = time.time() + timeout
    while time.time() < end:
        r = c.get(f"/api/v1/chat/runs/{run_id}").json()
        if r["status"] != "running":
            return r
        time.sleep(1)
    raise TimeoutError("chat run did not finish")


def answer_of(run: dict[str, Any]) -> str:
    return next((e.get("content") or "" for e in run["events"] if e["type"] == "assistant"), "")


async def local_payer(limit: str = "0.05") -> Any:
    """Self-custody payer (own key + local spend policy) funded from the sandbox faucet."""
    from hspkit.mandatepay.client import LocalKeyPayer
    from hspkit.policy import SpendPolicy

    payer = LocalKeyPayer.generate(policy=SpendPolicy(max_per_tx_usd=limit, daily_limit_usd="1.00",
                                                      allowed_merchants=["AgentPort"]))
    payer.trusted = await LocalKeyPayer.sandbox_directory(GW)
    async with httpx.AsyncClient(timeout=20) as http:
        await http.post(f"{GW}/sandbox/faucet", json={"address": payer.address, "amount": "2", "token": "USDC"})
        for _ in range(80):
            bal = (await http.get(f"{GW}/sandbox/balances/{payer.address}")).json().get("balances") or []
            if any(b["coin"] == "USDC" and float(b["balance"]) > 0 for b in bal):
                break
            await asyncio.sleep(0.25)
    return payer


def bearer_mcp(token: str) -> Any:
    import httpx2
    from mcp import Client
    from mcp.client.streamable_http import streamable_http_client

    http = httpx2.AsyncClient(headers={"Authorization": f"Bearer {token}"}, timeout=180)
    return Client(streamable_http_client(f"{BASE}/mcp", http_client=http))


def dev_wallet_pay(flow_id: str) -> dict[str, Any]:
    r = httpx.post(f"{GW}/sandbox/dev-wallet/pay", json={"flow_id": flow_id, "method_index": 0}, timeout=30)
    r.raise_for_status()
    return r.json()


def wait_flow_paid(flow_id: str, timeout: float = 30) -> str | None:
    end, st = time.time() + timeout, None
    while time.time() < end:
        st = flow_payment_status(flow_id)
        if st in SUCCESS:
            return st
        time.sleep(0.4)
    return st


# ====================================================================== A. Platform and system
def section_a() -> None:
    area("A. Platform and system")

    def a01():
        h = httpx.get(f"{GW}/healthz", timeout=10)
        info = httpx.get(f"{GW}/sandbox/info", timeout=10).json()
        return h.status_code == 200 and "HashKey" in str(info.get("spec")), \
            f"{info.get('spec')} · block {info.get('block_time')}s · head #{info.get('head')}"
    check("A-01", "HSP Gateway sandbox status", a01)

    def a02():
        r = httpx.get(f"{GW}/", timeout=10)
        return r.status_code == 200 and "text/html" in r.headers.get("content-type", ""), "explorer HTML"
    check("A-02", "Gateway explorer page", a02)

    def a03():
        h = httpx.get(f"{BASE}/healthz", timeout=10).json()
        s = httpx.get(f"{BASE}/api/v1/system", timeout=30).json()
        hsp = s["hsp"]
        ok = h.get("ok") and hsp["guard"]["embedded"] is True and hsp["guard"]["rules"] >= 23 and \
            hsp["mode"] == "sandbox" and hsp["merchant"] == "AgentPort" and "guard_url" not in hsp
        return ok, f"mode {hsp['mode']} · embedded guard rules {hsp['guard']['rules']} · treasury {tx(hsp['treasury'])}", s
    STATE["system"] = check("A-03", "AgentPort health and system info (embedded guard)", a03) or {}

    def a04():
        llm = (STATE.get("system") or {}).get("llm") or {}
        return bool(llm.get("available")) and str(llm.get("model", "")).startswith("gemma4"), \
            f"{llm.get('model')} · available={llm.get('available')}"
    check("A-04", "Local LLM (gemma4) connection", a04)

    def a05():
        card = httpx.get(f"{BASE}/.well-known/agent-card.json", timeout=10).json()
        pay = card.get("payment") or {}
        return len(card.get("skills") or []) >= 8 and pay.get("mcp", "").endswith("/mcp") and \
            pay.get("openai", "").endswith("/v1") and card.get("name") == "AgentPort" and card.get("url", "").endswith("/a2a"), \
            f"{card.get('name')} · {len(card['skills'])} skills · {pay.get('protocol')}"
    check("A-05", "AgentPort Agent Card(/.well-known/agent-card.json)", a05)

    def a06():
        spec = httpx.get(f"{BASE}/openapi.json", timeout=10).json()
        docs = httpx.get(f"{BASE}/docs", timeout=10)
        return docs.status_code == 200 and len(spec.get("paths") or {}) >= 40, f"{len(spec['paths'])} OpenAPI paths"
    check("A-06", "API docs (/docs, /openapi.json)", a06)

    def a07():
        routes = ["/", "/agents/web-search", "/publish", "/integrations", "/standards/mandatepay", "/provider", "/wallet",
                  "/login", "/delego", "/delego/chat", "/delego/policy", "/delego/guard", "/delego/wallet",
                  "/delego/history", "/delego/connect", "/delego/login"]
        bad = [r for r in routes if httpx.get(f"{BASE}{r}", timeout=10).status_code != 200]
        return not bad, f"{len(routes) - len(bad)}/{len(routes)} pages 200" + (f" · failed {bad}" if bad else "")
    check("A-07", "Web page routes (SPA) respond — AgentPort · Delego", a07)

    def a08():
        j = httpx.get(f"{BASE}/api/v1/standards/mandatepay", timeout=10).json()
        return j["identifier"] == "org.hsp2026/mandatepay" and len(j["markdown"]) > 10000, \
            f"{j['identifier']} v{j['version']} · {len(j['markdown']):,} chars"
    check("A-08", "MandatePay spec API", a08)

    def a09():
        j = httpx.get(f"{BASE}/api/v1/mcp/config", timeout=10).json()
        return j["mcp_url"].endswith("/mcp") and "claude mcp add" in j["claude_code"] and \
            "agent_market.mcp_server" in json.dumps(j["claude_desktop"]), "Claude Code · Desktop · OpenAI config examples"
    check("A-09", "MCP and API integration config API", a09)


# ====================================================================== B. Authentication and accounts
def section_b() -> None:
    area("B. Authentication and accounts")

    def b01():
        c = login("demo", "demo1234")
        me = c.get("/api/v1/auth/me").json()["user"]
        STATE["demo"] = c
        return me["username"] == "demo" and bool(me.get("wallet_id")), f"demo · wallet {tx(me.get('wallet_address'))}"
    check("B-01", "Sign in (demo) and profile", b01)

    def b02():
        r = httpx.post(f"{BASE}/api/v1/auth/login", json={"username": "demo", "password": "wrong-pass"}, timeout=10)
        return r.status_code == 401, f"HTTP {r.status_code}"
    check("B-02", "Wrong password rejected", b02)

    def b03():
        c, u = signup("fcmain")
        ov = c.get("/api/v1/me/guard").json()
        pol = ov["wallet"]["policy"]
        STATE["u1"], STATE["u1_user"] = c, u
        return usdc(c) == 20.0 and pol["max_per_tx_usd"] == "1.00" and pol["require_approval_over_usd"] == "0.08", \
            f"{u['username']} · 20 USDC · per-transaction $1.00 · approval above $0.08"
    check("B-03", "Sign up → custodial wallet, default policy and test USDC granted automatically", b03)

    def b04():
        r1 = httpx.get(f"{BASE}/api/v1/me/guard", timeout=10)
        r2 = httpx.get(f"{BASE}/api/v1/me/wallet", headers={"Authorization": "Bearer amk_invalid"}, timeout=10)
        return r1.status_code == 401 and r2.status_code == 401, f"no auth {r1.status_code} · invalid token {r2.status_code}"
    check("B-04", "Unauthenticated and invalid-token access rejected", b04)

    def b05():
        c = STATE["u1"]
        tok = c.post("/api/v1/me/tokens", json={"label": "Feature check"}).json()["token"]
        me = httpx.get(f"{BASE}/api/v1/auth/me", headers={"Authorization": f"Bearer {tok}"}, timeout=10).json()
        listed = c.get("/api/v1/me/tokens").json()
        STATE["u1_token"] = tok
        return tok.startswith("amk_") and me["user"]["id"] == STATE["u1_user"]["id"] and len(listed) >= 1, \
            f"{tok[:8]}… · {len(listed)} listed"
    check("B-05", "Issue API token and Bearer auth", b05)

    def b06():
        with httpx.Client(base_url=BASE, timeout=10) as c:  # browser-style cookie session
            c.post("/api/v1/auth/login", json={"username": "demo", "password": "demo1234"}).raise_for_status()
            before = c.get("/api/v1/auth/me").json()["user"]
            c.post("/api/v1/auth/logout")
            after = c.get("/api/v1/auth/me").json()["user"]
        return before is not None and after is None, "cookie session → invalid after sign-out"
    check("B-06", "Sign out (cookie session invalidated)", b06)

    def b07():
        t, c = client(STATE["u1_token"]), STATE["u1"]
        before = c.get("/api/v1/me/guard").json()["wallet"]
        denied = []
        for method, path, body in (("PUT", "/api/v1/me/policy", {"max_per_tx_usd": "50.00"}),
                                   ("POST", "/api/v1/me/guard/policy/reset", {}),
                                   ("POST", "/api/v1/me/guard/freeze", {"frozen": True}),
                                   ("POST", "/api/v1/me/approvals/apr_feature_check/approve", {}),
                                   ("POST", "/api/v1/me/tokens", {"label": "Privilege escalation attempt"})):
            r = t.request(method, path, json=body)
            denied.append(r.status_code == 403 and "Only a signed-in person" in r.json().get("detail", ""))
        after = c.get("/api/v1/me/guard").json()["wallet"]
        read = t.get("/api/v1/me/guard").status_code
        return read == 200 and all(denied) and after["policy"] == before["policy"] and not after["frozen"], \
            f"read {read} · change policy, reset, freeze, approve, issue token: {sum(denied)}/{len(denied)} got 403 · policy and freeze state unchanged"
    check("B-07", "API token cannot change policy, approve, freeze or issue tokens (human only)", b07)

    def b08():
        tok = STATE["u1"].post("/api/v1/me/tokens", json={"label": "Read-only check", "scopes": ["read"],
                                                           "ttl_days": 7}).json()
        STATE["u1_ro_token"] = tok["token"]
        t = client(tok["token"])
        read = t.get("/api/v1/me/guard").status_code
        pay = t.post("/api/v1/me/calls", json={"agent_id": "translator-lite", "wait": True,
                                               "input": {"text": "Read only", "target_lang": "ko"}})
        chat = t.post("/api/v1/chat/sessions", json={"budget_usd": "0.10"}).status_code
        o = t.post("/v1/chat/completions", json={"model": "skill/translator-lite", "messages": [
            {"role": "user", "content": json.dumps({"text": "x", "target_lang": "en"})}]})
        code = (o.json().get("error") or {}).get("code")
        return tok["scopes"] == ["read"] and read == 200 and pay.status_code == 403 and \
            "payment (pay)" in pay.json().get("detail", "") and chat == 403 and o.status_code == 403 and \
            code == "insufficient_scope", f"scopes {tok['scopes']} · read {read} · pay {pay.status_code} · chat {chat} · OpenAI {o.status_code} {code}"
    check("B-08", "Read-only token: view only, payments refused (REST · chat · OpenAI)", b08)

    def b09():
        c = STATE["u1"]
        bad = [c.post("/api/v1/me/tokens", json={"label": "bad", **b}).status_code
               for b in ({"ttl_days": 0}, {"ttl_days": 400}, {"scopes": ["admin"]})]
        tok = c.post("/api/v1/me/tokens", json={"label": "Expiry and revoke check", "ttl_days": 1}).json()
        hours = (datetime.fromisoformat(tok["expires_at"]) - datetime.fromisoformat(tok["created_at"])).total_seconds() / 3600
        t = client(tok["token"])
        before = t.get("/api/v1/me/guard").status_code
        revoked = c.delete(f"/api/v1/me/tokens/{tok['id']}").json()
        after = t.get("/api/v1/me/guard").status_code
        listed = c.get("/api/v1/me/tokens").json()
        status = next((x["status"] for x in listed if x["id"] == tok["id"]), None)
        return bad == [400, 400, 400] and abs(hours - 24) < 0.1 and before == 200 and revoked["status"] == "revoked" \
            and after == 401 and status == "revoked" and all("token" not in x for x in listed), \
            f"invalid expiry/scope {bad} · valid for {hours:.0f} h · before revoke {before} → after {after} · listed '{status}' · secret not exposed"
    check("B-09", "Token expiry and revoke (invalid at once)", b09)

    def b10():
        with httpx.Client(base_url=BASE, timeout=30) as c:  # browser-style: cookies only, no Authorization header
            r = c.post("/api/v1/auth/login", json={"username": STATE["u1_user"]["username"], "password": "check1234"})
            csrf = r.json()["csrf_token"]
            cookies = c.cookies.get("am_csrf") == csrf and bool(c.cookies.get("am_session"))
            auth = c.get("/api/v1/auth/me").json().get("auth") or {}
            body = {"max_per_tx_usd": c.get("/api/v1/me/guard").json()["wallet"]["policy"]["max_per_tx_usd"]}
            none = c.put("/api/v1/me/policy", json=body).status_code
            forged = c.put("/api/v1/me/policy", json=body, headers={"X-CSRF-Token": "forged"}).status_code
            good = c.put("/api/v1/me/policy", json=body, headers={"X-CSRF-Token": csrf}).status_code
            c.post("/api/v1/auth/logout")
        return cookies and auth.get("kind") == "session" and auth.get("via") == "cookie" and none == 403 and \
            forged == 403 and good == 200, f"cookie session · no header {none} · forged {forged} · matching {good}"
    check("B-10", "Cookie session: CSRF token checked on human-only actions", b10)

    def b11():
        STATE["admin"] = adm = login("admin", "admin1234")
        anon = httpx.get(f"{BASE}/api/v1/ledger", timeout=10).status_code
        demo_run = STATE["demo"].post("/api/v1/settlements/run")
        tok_run = client(STATE["u1_token"]).post("/api/v1/settlements/run").status_code
        mine = STATE["demo"].get("/api/v1/ledger").json()
        me = adm.get("/api/v1/auth/me").json()
        full = adm.get("/api/v1/ledger").json()
        return anon == 401 and demo_run.status_code == 403 and "Only an operator" in demo_run.json().get("detail", "") and \
            tok_run == 403 and mine["scope"] == "own" and me["auth"]["admin"] is True and full["scope"] == "all", \
            f"signed-out ledger {anon} · user settlement {demo_run.status_code} · token settlement {tok_run} · " \
            f"demo ledger '{mine['scope']}' {len(mine['providers'])} providers · operator ledger '{full['scope']}' {len(full['providers'])} providers"
    check("B-11", "Operator (admin) rights: run settlement, full ledger", b11)


# ====================================================================== C. Catalog and pricing
def section_c() -> None:
    area("C. Catalog, price lists and quotes")

    def c01():
        agents = httpx.get(f"{BASE}/api/v1/agents", timeout=10).json()
        cats = httpx.get(f"{BASE}/api/v1/categories", timeout=10).json()
        q = [a["id"] for a in httpx.get(f"{BASE}/api/v1/agents", params={"q": "translation"}, timeout=10).json()]
        by_price = httpx.get(f"{BASE}/api/v1/agents", params={"sort": "price"}, timeout=10).json()
        seeded = {"web-search", "translator", "translator-lite", "summarizer", "image-gen", "sketch-image", "word-stats",
                  "unit-converter"}
        return seeded <= {a["id"] for a in agents} and {"translator", "translator-lite"} <= set(q) and len(cats) >= 3 \
            and by_price, f"{len(agents)} agents (incl. the 8 defaults) · {len(cats)} categories · search 'translation' {q}"
    check("C-01", "Catalog, search, categories and sorting", c01)

    def quote(agent_id: str, input_: dict[str, Any]) -> dict[str, Any]:
        r = httpx.post(f"{BASE}/api/v1/agents/{agent_id}/quote", json={"input": input_}, timeout=10)
        r.raise_for_status()
        return r.json()

    def c02():
        d = httpx.get(f"{BASE}/api/v1/agents/image-gen", timeout=10).json()
        totals = [quote("image-gen", {"prompt": "x", "quality": q})["total"] for q in ("standard", "hd", "ultra")]
        return totals == ["0.044", "0.088", "1.32"] and d.get("input_schema"), f"per tier {totals} (incl. 10% fee)"
    check("C-02", "Agent detail and tiered price list", c02)

    def c03():
        q = quote("translator-lite", {"text": "Hello", "target_lang": "ko"})
        return q["total"] == "0.0044", f"per call: base {q['base']} + fee {q['fee']} = {q['total']}"
    check("C-03", "Per-call (per_call) quote", c03)

    def c04():
        q = quote("translator", {"text": "a" * 1500, "target_lang": "ko"})
        return q["total"] == "0.022", f"{q.get('detail')} · {q['base']} + {q['fee']} = {q['total']}"
    check("C-04", "Per-unit (per_unit) quote", c04)

    def c05():
        r = httpx.post(f"{BASE}/api/v1/agents/translator/quote", json={"input": {"target_lang": "en"}}, timeout=10)
        return r.status_code in (400, 422), f"missing required input → HTTP {r.status_code}"
    check("C-05", "Input schema validation", c05)


# ====================================================================== D. x402 HTTP payments
def section_d() -> None:
    area("D. x402 HTTP payments and agent runs")
    inp = {"text": "Payments are settled per call", "target_lang": "ko"}
    url = f"{BASE}/api/v1/agents/translator-lite/invoke"

    def d01():
        r = httpx.post(url, json={"input": inp}, timeout=30)
        b = r.json()
        acc = (b.get("accepts") or [{}])[0]
        flow = httpx.get(f"{GW}/api/v1/payment/flow/{acc['extra']['flow_id']}", timeout=10).json()["data"]
        jwt = (flow.get("cart_mandate") or {}).get("merchant_authorization", "")
        STATE["x402"] = {"payment_id": b["payment_id"], "flow_id": acc["extra"]["flow_id"]}
        return r.status_code == 402 and bool(r.headers.get("PAYMENT-REQUIRED")) and jwt.count(".") == 2, \
            f"402 · {acc.get('scheme')} ${acc.get('amount')} {acc.get('asset')} · Cart Mandate JWT(ES256K)"
    check("D-01", "Unpaid call → 402 + PAYMENT-REQUIRED + Cart Mandate", d01)

    def d02():
        p = STATE["x402"]
        r = httpx.post(url, json={"input": inp}, headers={"X-HSP-Payment": p["payment_id"]}, timeout=30)
        return r.status_code == 402, f"retry before payment → 402 {r.json().get('error')}"
    check("D-02", "Retry before payment refused", d02)

    def d03():
        p = STATE["x402"]
        dev_wallet_pay(p["flow_id"])
        end, r = time.time() + 40, None
        while time.time() < end:
            r = httpx.post(url, json={"input": inp}, headers={"X-HSP-Payment": p["payment_id"]}, timeout=60)
            if r.status_code != 402:
                break
            time.sleep(0.5)
        b = r.json() if r is not None else {}
        STATE["x402"]["result"] = b
        return r is not None and r.status_code == 200 and bool((b.get("receipt") or {}).get("tx_hash")), \
            f"external wallet paid → 200 · '{(b.get('result') or {}).get('translation', '')[:30]}' · tx {tx((b.get('receipt') or {}).get('tx_hash'))}"
    check("D-03", "External wallet payment → retry with X-HSP-Payment → result and receipt", d03)

    def d04():
        p = STATE["x402"]
        r = httpx.post(url, json={"input": inp}, headers={"X-HSP-Payment": p["payment_id"]}, timeout=30)
        return r.status_code == 200 and r.json()["invocation_id"] == p["result"]["invocation_id"], "same payment → same result (not run again)"
    check("D-04", "Idempotent retry", d04)

    def d05():
        p = STATE["x402"]
        r = httpx.post(url, json={"input": {**inp, "text": "A different input"}}, headers={"X-HSP-Payment": p["payment_id"]},
                       timeout=30)
        return r.status_code in (402, 409) and r.json().get("error") in ("input_mismatch", "unknown_payment"), \
            f"HTTP {r.status_code} {r.json().get('error')}"
    check("D-05", "Payment reused for a different input refused (input binding)", d05)

    def d06():
        r = httpx.post(url, json={"input": inp}, headers={"X-HSP-Payment": "pw_does_not_exist"}, timeout=30)
        return r.status_code == 402 and r.json().get("error") == "unknown_payment", f"HTTP {r.status_code} unknown_payment"
    check("D-06", "Unknown payment ID refused", d06)

    def d07():
        c = STATE["u1"]
        r = call(c, "web-search", {"query": "stablecoin payments"})
        steps = list(dict.fromkeys(e["step"] for e in r.get("events") or []))
        rc = r.get("receipt") or {}
        st = flow_payment_status(rc.get("flow_id")) if rc.get("flow_id") else None
        return r["status"] == "succeeded" and steps[:1] == ["mandate"] and {"guard", "sign", "hsp", "result"} <= set(steps) \
            and st in SUCCESS, f"{' → '.join(steps)} · ${rc.get('amount')} · Gateway {st} · tx {tx(rc.get('tx_hash'))}"
    check("D-07", "Paid call from the custodial wallet (guard → signature → HSP → result)", d07)

    skills = [("D-08", "Web search (tiered, basic)", "web-search", {"query": "HashKey", "depth": "basic"},
               lambda r: f"{len(r.get('results') or [])} results"),
              ("D-09", "Translation (per_unit, gemma4)", "translator", {"text": "Hello, nice to meet you", "target_lang": "ko"},
               lambda r: str(r.get("translation"))[:30]),
              ("D-10", "Translator Lite (per_call)", "translator-lite", {"text": "Thank you", "target_lang": "ja"},
               lambda r: str(r.get("translation"))[:30]),
              ("D-11", "Document summary (per_unit)", "summarizer",
               {"text": "HSP is a payment platform: the merchant creates a Cart Mandate, the payer signs a Payment Mandate "
                        "and the gateway verifies and executes the payment on chain. Agents use this flow to send each other "
                        "small payments."},
               lambda r: str(r.get("summary"))[:30]),
              ("D-12", "Image generation (Standard 512px)", "image-gen", {"prompt": "The sea at sunset", "quality": "standard"},
               lambda r: str(r.get("image_url"))[-28:]),
              ("D-13", "Sketch image", "sketch-image", {"prompt": "A cat"}, lambda r: str(r.get("image_url"))[-28:]),
              ("D-14", "Uploaded Python agent (word stats)", "word-stats", {"text": "Agents pay other agents"},
               lambda r: f"{r.get('words')} words"),
              ("D-15", "Registered HTTP agent (unit conversion, HMAC)", "unit-converter", {"value": 100, "from": "km", "to": "mi"},
               lambda r: f"100km = {r.get('result')}mi")]
    for cid, name, agent_id, input_, show in skills:
        def run_skill(agent_id=agent_id, input_=input_, show=show):
            r = call(STATE["u1"], agent_id, input_)
            return r["status"] == "succeeded", f"{show(r.get('result') or {})} · ${(r.get('receipt') or {}).get('amount')}"
        check(cid, f"Run agent: {name}", run_skill)


# ====================================================================== E. Spend Guard
def section_e() -> None:
    area("E. Spend Guard (built into Delego · custodial account wallet)")
    STATE["u2"], STATE["u2_user"] = signup("fcguard")
    c = STATE["u2"]
    lite = {"text": "Guard check", "target_lang": "ko"}

    def e01():
        ov = c.get("/api/v1/me/guard").json()
        expected = ((STATE.get("system") or {}).get("hsp") or {}).get("guard", {}).get("rules") or len(ov["rules"])
        names = [m["name"] for m in ov["merchants"]]
        return ov["embedded"] and len(ov["rules"]) == expected >= 23 and "AgentPort" in names and "Agent Market" not in names \
            and ov["wallet"]["policy"] == ov["default_policy"], \
            f"{len(ov['rules'])} rules · merchant directory {[m['name'] for m in ov['merchants']]} · default policy applied"
    check("E-01", "Guard overview (policy, rules, merchant directory)", e01)

    def e02():
        r = call(c, "translator-lite", lite)
        d = c.get(f"/api/v1/me/decisions/{r['decision']['decision_id']}").json() if r.get("decision") else \
            c.get("/api/v1/me/decisions", params={"result": "allow", "limit": 1}).json()[0]
        passed = sum(1 for x in d.get("checks") or [] if x["ok"])
        return r["status"] == "succeeded" and d["result"] == "allow" and bool(d.get("signature")) and d["channel"] == "web", \
            f"allowed · {passed}/{len(d.get('checks') or [])} checks passed · signature {tx(d.get('signature'))} · channel {d['channel_label']}"
    check("E-02", "Policy passed → signed and executed (decision recorded)", e02)

    def e03():
        r = call(c, "image-gen", {"prompt": "Poster", "quality": "ultra"})
        d = r.get("decision") or {}
        return r["status"] == "blocked" and "PER_TX_LIMIT" in codes(d) and d.get("signature") is None, \
            f"$1.32 > per-transaction $1.00 → {sorted(codes(d))} · not signed"
    check("E-03", "Over the per-transaction limit → blocked before signing", e03)

    def e04():
        job = start(c, "image-gen", {"prompt": "Night sky", "quality": "hd"})
        ev = wait_approval(c, job["id"])
        if not ev:
            return False, "no approval-pending event"
        pend = c.get("/api/v1/me/approvals").json()
        ok_pending = any(a["id"] == ev["approval_id"] for a in pend)
        d = c.post(f"/api/v1/me/approvals/{ev['approval_id']}/approve", json={"note": "Approved by the feature check"}).json()
        done = wait_job(c, job["id"])
        STATE["approved_id"] = ev["approval_id"]
        return ok_pending and d.get("execution_status") == "executed" and done["status"] == "succeeded", \
            f"$0.088 > approval threshold $0.08 → awaiting approval → human approval → executed tx {tx(d.get('tx_hash'))} → result received"
    check("E-04", "Over the approval threshold → human approval → signed and executed", e04)

    def e05():
        job = start(c, "image-gen", {"prompt": "Lighthouse", "quality": "hd"})
        ev = wait_approval(c, job["id"])
        if not ev:
            return False, "no approval-pending event"
        d = c.post(f"/api/v1/me/approvals/{ev['approval_id']}/reject", json={"note": "Rejected by the feature check"}).json()
        done = wait_job(c, job["id"])
        again = c.post(f"/api/v1/me/approvals/{ev['approval_id']}/approve", json={})
        STATE["rejected_id"] = ev["approval_id"]
        return d.get("execution_status") == "rejected" and done["status"] == "blocked" and again.status_code == 409, \
            f"rejected → call {done['status']} · not signed · approve again → HTTP {again.status_code}"
    check("E-05", "Human rejection → not signed, cannot be approved later", e05)

    def e06():
        r = call(c, "image-gen", {"prompt": "Approve later", "quality": "hd"})  # wait=true: returns without waiting
        did = (r.get("decision") or {}).get("decision_id")
        pend = [a for a in c.get("/api/v1/me/approvals").json() if a["decision_id"] == did]
        rej = c.post(f"/api/v1/me/approvals/{pend[0]['id']}/reject", json={"note": "Feature check cleanup"}) if pend else None
        return r["status"] == "approval_pending" and bool(pend) and rej is not None and rej.status_code == 200, \
            "sync call → approval_pending returned at once · approval request stays pending (approve or reject later) → cleaned up by rejecting"
    check("E-06", "Approval pending on a synchronous call → request kept (handled later)", e06)

    def e07():
        s = c.post("/api/v1/chat/sessions", json={"title": "Budget check", "budget_usd": "0.05"}).json()
        r1 = call(c, "image-gen", {"prompt": "Mountains"}, scope_id=s["scope_id"])
        r2 = call(c, "image-gen", {"prompt": "The sea"}, scope_id=s["scope_id"])
        return r1["status"] == "succeeded" and "SCOPE_BUDGET" in codes(r2.get("decision")), \
            f"conversation budget $0.05: 1st call $0.044 allowed → 2nd {sorted(codes(r2.get('decision')))}"
    check("E-07", "Conversation budget (scope) exceeded → blocked", e07)

    def policy_case(update: dict[str, Any], agent_id: str, input_: dict[str, Any], expect: str) -> tuple[bool, str]:
        w = c.put("/api/v1/me/policy", json=update)
        r = call(c, agent_id, input_)
        c.post("/api/v1/me/guard/policy/reset")
        return w.status_code == 200 and expect in codes(r.get("decision")), f"{update} → {sorted(codes(r.get('decision')))}"

    check("E-08", "Policy change applies immediately (per-transaction limit $0.001)",
          lambda: policy_case({"max_per_tx_usd": "0.001"}, "translator-lite", lite, "PER_TX_LIMIT"))
    check("E-09", "Allowed merchants cleared → recipient blocked",
          lambda: policy_case({"allowed_merchants": []}, "translator-lite", lite, "RECIPIENT_NOT_ALLOWED"))
    check("E-10", "Daily limit (rolling 24 h) exceeded → blocked",
          lambda: policy_case({"daily_limit_usd": "0.005"}, "translator-lite", lite, "DAILY_LIMIT"))

    def e11():
        call(c, "translator-lite", lite)  # one executed payment inside the window
        return policy_case({"velocity_max_tx": 1, "velocity_window_sec": 120}, "translator-lite", lite, "VELOCITY")
    check("E-11", "Payment frequency (velocity) exceeded → blocked", e11)

    check("E-12", "Allowed-token policy (allow only a token the cart does not offer → blocked)",
          lambda: policy_case({"allowed_tokens": ["HSK"]}, "translator-lite", lite, "TOKEN_NOT_ALLOWED"))

    def e13():
        c.put("/api/v1/me/policy", json={"require_approval_over_usd": None})
        r = call(c, "image-gen", {"prompt": "Approval threshold off", "quality": "hd"})
        c.post("/api/v1/me/guard/policy/reset")
        return r["status"] == "succeeded", f"approval threshold cleared (null) → HD $0.088 allowed automatically · {r['status']}"
    check("E-13", "Optional limit cleared (null) → allowed automatically", e13)

    def e14():
        c.post("/api/v1/me/guard/freeze", json={"frozen": True})
        r1 = call(c, "translator-lite", lite)
        c.post("/api/v1/me/guard/freeze", json={"frozen": False})
        r2 = call(c, "translator-lite", lite)
        return "WALLET_FROZEN" in codes(r1.get("decision")) and r2["status"] == "succeeded", \
            f"frozen → {sorted(codes(r1.get('decision')))} · unfrozen → {r2['status']}"
    check("E-14", "Kill switch (freeze and unfreeze the wallet)", e14)

    def e15():
        a = c.put("/api/v1/me/policy", json={"daily_limit_usd": "-1"}).status_code
        b = c.put("/api/v1/me/policy", json={"velocity_max_tx": 0}).status_code
        e = c.put("/api/v1/me/policy", json={}).status_code
        reset = c.post("/api/v1/me/guard/policy/reset").json()["policy"]
        return (a, b, e) == (400, 400, 400) and reset == c.get("/api/v1/me/guard").json()["default_policy"], \
            f"negative {a} · zero transactions {b} · empty request {e} → defaults restored OK"
    check("E-15", "Invalid policy values rejected, defaults restored", e15)

    def e16():
        deny = c.get("/api/v1/me/decisions", params={"result": "deny"}).json()
        web = c.get("/api/v1/me/decisions", params={"channel": "web"}).json()
        d = c.get(f"/api/v1/me/decisions/{deny[0]['decision_id']}").json()
        return len(deny) >= 6 and all(x["channel"] == "web" for x in web) and len(d["checks"]) >= 15 and \
            d["signature"] is None, f"{len(deny)} blocked · {len(d['checks'])} checks in the detail · channel filter"
    check("E-16", "Decision log, filters and detail (checks)", e16)

    def e17():
        allr = {a["id"]: a for a in c.get("/api/v1/me/approvals", params={"status": "all"}).json()}
        a, r = allr.get(STATE.get("approved_id")), allr.get(STATE.get("rejected_id"))
        me = STATE["u2_user"]["username"]
        return bool(a and r) and a["status"] == "approved" and r["status"] == "rejected" and a["decided_by"] == me, \
            f"{len(allr)} approvals and rejections in history · decided by {me}"
    check("E-17", "Approval history and who decided", e17)

    def e18():
        st = c.get("/api/v1/me/guard").json()["stats"]
        ok = st["allowed"] + st["approvals"] + st["blocked"] == st["decisions"] and st["approved"] >= 1 and \
            st["approval_requests"] >= 3 and st["violation_codes"]
        return ok, f"decisions {st['decisions']} = allowed {st['allowed']} + approval {st['approvals']} + blocked {st['blocked']} · " \
                   f"{len(st['violation_codes'])} violation codes · spent ${st['spent_usd']}"
    check("E-18", "Guard stats (distribution, violation codes, channels)", e18)

    def e19():
        own = c.get("/api/v1/me/decisions", params={"limit": 1}).json()[0]["decision_id"]
        other = STATE["u1"].get(f"/api/v1/me/decisions/{own}")
        appr = STATE["u1"].post(f"/api/v1/me/approvals/{STATE.get('approved_id')}/approve", json={})
        return other.status_code == 404 and appr.status_code == 404, f"another user's decision {other.status_code} · approve {appr.status_code}"
    check("E-19", "Isolation between users (no access to others' decisions or approvals)", e19)


# ====================================================================== F. Refunds and settlement
def section_f() -> None:
    area("F. Refunds, unredeemed-result sweep and provider settlement")
    prov = login("provider", "provider1234")
    STATE["prov"] = prov

    def f01():
        code = ("def run(input):\n    if input.get('fail'):\n        raise RuntimeError('provider bug')\n"
                "    n = int(input.get('n', 10))\n    a, b = 0, 1\n    out = []\n    for _ in range(min(n, 30)):\n"
                "        out.append(a)\n        a, b = b, a + b\n    return {'fibonacci': out}\n")
        reg = prov.post("/api/v1/agents", json={"kind": "python", "name": f"Fibonacci check {secrets.token_hex(2)}",
                                                "summary": "Uploaded agent for the feature check", "category": "Data",
                                                "pricing": {"model": "per_call", "price": "0.003"}, "code": code,
                                                "sample_input": {"n": 5}})
        if reg.status_code != 201:
            return False, f"publish failed {reg.status_code} {reg.text[:120]}"
        aid = reg.json()["agent"]["id"]
        STATE["py_agent"] = aid
        r = call(STATE["u1"], aid, {"fail": True})
        rf = r.get("refund") or {}
        return r["status"] == "agent_failed" and rf.get("status") == "executed" and bool(rf.get("tx_hash")), \
            f"run failed → original payment verified → treasury refund ${rf.get('amount')} · tx {tx(rf.get('tx_hash'))}"
    check("F-01", "Run failure → automatic on-chain refund", f01)

    def f02():
        r = httpx.post(f"{BASE}/api/v1/agents/translator-lite/invoke",
                       json={"input": {"text": "A call whose result is never collected", "target_lang": "ko"}}, timeout=30).json()
        flow_id, inv = r["accepts"][0]["extra"]["flow_id"], r["invocation_id"]
        dev_wallet_pay(flow_id)
        st = wait_flow_paid(flow_id)
        time.sleep(1.5)  # webhook / poll marks the paywall order paid
        out = httpx.post(f"{BASE}/api/v1/admin/sweep-unredeemed", params={"older_than_sec": 0}, timeout=120).json()
        mine = next((x for x in out.get("refunded") or [] if x["invocation_id"] == inv), None)
        rf = (mine or {}).get("refund") or {}
        return st in SUCCESS and rf.get("status") == "executed", \
            f"payment {st} · result not collected → refund {rf.get('status')} tx {tx(rf.get('tx_hash'))}"
    check("F-02", "Paid but result never collected → automatic refund (sweeper)", f02)

    def f03():
        res = (STATE.get("admin") or login("admin", "admin1234")).post("/api/v1/settlements/run").json()
        ex = [s for s in res if s.get("status") == "executed"]
        return bool(ex) and all(s.get("tx_hash") for s in ex), \
            "; ".join(f"{s['provider_name']} ${s['amount']}" for s in ex[:4]) + (" …" if len(ex) > 4 else "")
    check("F-03", "Provider settlement (run by the operator, treasury → provider payout address, guard checked)", f03)

    def f04():
        led = (STATE.get("admin") or login("admin", "admin1234")).get("/api/v1/ledger").json()
        settled = [s for s in led.get("settlements") or [] if s.get("status") == "executed"]
        own = prov.get("/api/v1/ledger").json()
        ids = {p["provider_id"] for p in own["providers"]}
        return led.get("scope") == "all" and bool(led.get("providers")) and bool(settled) and own["scope"] == "own" \
            and len(own["providers"]) < len(led["providers"]) and all(s["provider_id"] in ids for s in own["settlements"]), \
            f"operator (all): {len(led['providers'])} providers · {len(settled)} settlements / provider (own): {len(own['providers'])}"
    check("F-04", "Ledger (gross · fee · net) and settlements (operator: all · provider: own only)", f04)

    def f05():
        d = prov.get("/api/v1/provider/dashboard").json()
        return any(a["id"] == "word-stats" for a in d["agents"]), f"{len(d['agents'])} own agents"
    check("F-05", "Provider dashboard", f05)


# ====================================================================== G. Publish agents
def section_g() -> None:
    area("G. Publish agents (Python code · HTTP API)")
    prov = STATE["prov"]

    def g01():
        t = httpx.get(f"{BASE}/api/v1/agents-template/python", timeout=10).json()
        return "def run" in t["code"] and t["limits"]["network"] is False, f"{len(t['allowed_modules'])} allowed modules · CPU {t['limits']['cpu_seconds']}s"
    check("G-01", "Python template and limits", g01)

    def g02():
        r = prov.post("/api/v1/agents/test-code", json={"code": "def run(input):\n    return {'echo': input.get('x')}\n",
                                                        "input": {"x": 7}}).json()
        return r.get("ok") and (r.get("result") or {}).get("echo") == 7, f"sandbox {r.get('sandbox')} · {r.get('duration_ms')} ms"
    check("G-02", "Sandbox test run", g02)

    def g03():
        r = prov.post("/api/v1/agents/test-code", json={"code": "import os\ndef run(input):\n    return os.listdir('/')\n",
                                                        "input": {}}).json()
        net = prov.post("/api/v1/agents/test-code", json={"code": "import socket\ndef run(input):\n    return 1\n",
                                                          "input": {}}).json()
        return r.get("ok") is False and net.get("ok") is False, f"import os → {r.get('issues') or r.get('error')}"
    check("G-03", "Unsafe code rejected (os · socket)", g03)

    def g04():
        aid = STATE.get("py_agent")
        if not aid:
            return False, "no agent published in F-01"
        listed = any(a["id"] == aid for a in httpx.get(f"{BASE}/api/v1/agents", timeout=10).json())
        r = call(STATE["u1"], aid, {"n": 8})
        return listed and r["status"] == "succeeded", f"listed on the market · paid call {(r.get('result') or {}).get('fibonacci')}"
    check("G-04", "Publish Python agent → listed on the market → paid call", g04)

    def g05():
        reg = prov.post("/api/v1/agents", json={
            "kind": "http", "name": f"Unit conversion check {secrets.token_hex(2)}",
            "summary": "HTTP agent for the feature check", "category": "Utility", "pricing": {"model": "per_call", "price": "0.002"},
            "endpoint": f"{BASE}/examples/agents/unit-convert", "endpoint_secret": "demo-endpoint-secret",
            "sample_input": {"value": 1, "from": "kg", "to": "lb"},
            "input_schema": {"type": "object", "required": ["value", "from", "to"],
                             "properties": {"value": {"type": "number"}, "from": {"type": "string"}, "to": {"type": "string"}}}})
        if reg.status_code != 201:
            return False, f"publish failed {reg.status_code} {reg.text[:120]}"
        aid = reg.json()["agent"]["id"]
        STATE["http_agent"] = aid
        r = call(STATE["u1"], aid, {"value": 10, "from": "kg", "to": "lb"})
        return r["status"] == "succeeded", f"health check passed · 10kg = {(r.get('result') or {}).get('result')}lb"
    check("G-05", "Publish HTTP agent (health check) → paid call (HMAC signed)", g05)

    def g06():
        r = httpx.post(f"{BASE}/examples/agents/unit-convert", json={"input": {"value": 1, "from": "m", "to": "cm"}}, timeout=10)
        return r.status_code == 401, f"unsigned request → HTTP {r.status_code}"
    check("G-06", "Provider-side HMAC signature check", g06)

    def g07():
        aid = STATE.get("http_agent")
        off = prov.patch(f"/api/v1/agents/{aid}", json={"status": "disabled"})
        inv = httpx.post(f"{BASE}/api/v1/agents/{aid}/invoke", json={"input": {"value": 1, "from": "m", "to": "cm"}}, timeout=10)
        on = prov.patch(f"/api/v1/agents/{aid}", json={"status": "active", "pricing": {"model": "per_call", "price": "0.003"}})
        other = STATE["u1"].patch(f"/api/v1/agents/{aid}", json={"status": "disabled"})
        return off.status_code == 200 and inv.status_code == 409 and on.status_code == 200 and other.status_code == 403, \
            f"disabled → call {inv.status_code} · re-enabled with a new price {on.status_code} · edit by another user {other.status_code}"
    check("G-07", "Edit agent (disable, price, owner rights)", g07)


# ====================================================================== H. MCP
def section_h() -> None:
    area("H. MCP (Streamable HTTP /mcp, MandatePay extension)")
    from hspkit.mandatepay import spec as mp

    async def h_native():
        from hspkit.mandatepay.client import MandatePayClient
        from mcp import Client

        payer = await local_payer("0.05")
        steps: list[str] = []
        out: dict[str, Any] = {}
        async with Client(f"{BASE}/mcp", extensions=[MandatePayClient(payer, on_event=lambda e: steps.append(e["step"]))]) as c:
            out["ext"] = (c.server_capabilities.extensions or {}).get(mp.IDENTIFIER)
            tools = {t.name: t for t in (await c.list_tools()).tools}
            out["tools"] = tools
            out["search"] = await c.call_tool("market_search", {"query": "translation"})
            out["info"] = await c.call_tool("market_agent_info", {"agent_id": "image-gen"})
            out["quote"] = await c.call_tool("market_quote", {"agent_id": "translator-lite",
                                                              "input": {"text": "Hello", "target_lang": "ko"}})
            out["paid"] = await c.call_tool("skill_translator_lite", {"text": "Agents pay other agents",
                                                                      "target_lang": "ko"})
            out["steps"] = list(dict.fromkeys(steps))
            out["hd"] = await c.call_tool("skill_image_gen", {"prompt": "The moon", "quality": "hd"})
        return out

    native = check("H-00", "MCP session (native client)", lambda: _wrap(h_native()))
    n = native or {}

    def h01():
        ext = n.get("ext") or {}
        return bool(ext) and "native" in json.dumps(ext), f"capabilities.extensions['{mp.IDENTIFIER}'] = {json.dumps(ext, ensure_ascii=False)[:90]}"
    check("H-01", "initialize: extension negotiation", h01)

    def h02():
        tools = n.get("tools") or {}
        skills = [t for name, t in tools.items() if name.startswith("skill_")]
        priced = [t for t in skills if ((t.meta or {}).get(mp.META_PRICING) or {}).get("priceList")]
        hidden = not ({"wallet_status", "market_install"} & set(tools))
        return len(skills) >= 8 and len(priced) == len(skills) and hidden, \
            f"{len(skills)} paid skill_* tools (all with a _meta price list) · delegated-only tools hidden from anonymous clients"
    check("H-02", "tools/list price lists (_meta) and tool visibility", h02)

    def h03():
        texts = [((n.get(k).content or [None])[0]).text for k in ("search", "info", "quote")]
        return all(texts) and "0.0044" in texts[2], "market_search · market_agent_info · market_quote(0.0044)"
    check("H-03", "Free tools (search, info, quote)", h03)

    def h04():
        r = n.get("paid")
        rc = (r.meta or {}).get(mp.META_RECEIPT) or {}
        return not r.is_error and bool(rc.get("txHash")), \
            f"payment-required → signed with own key (EIP-712) → relayed by the server → {r.content[0].text[:30]} · ${rc.get('amountUsd')} · {'→'.join(n.get('steps') or [])}"
    check("H-04", "Native payment (own wallet, local policy) → result and receipt", h04)

    def h05():
        r = n.get("hd")
        return r.is_error and (r.structured_content or {}).get("error") == mp.Codes.POLICY_BLOCKED, \
            "$0.088 > local policy $0.05 → spend_policy_blocked (not signed)"
    check("H-05", "Native local policy violation → not signed", h05)

    async def h06():
        from mcp import Client

        payer = await local_payer("0.05")
        async with Client(f"{BASE}/mcp") as c:
            args = {"text": "x402 compatibility check", "target_lang": "ko"}
            r1 = await c.call_tool("skill_translator_lite", args)
            req = r1.structured_content or {}
            paid = await payer.pay(req, call=None, emit=None)
            r2 = await c.call_tool("skill_translator_lite", args, meta={mp.X402_META_PAYMENT: paid.payload})
        rc = (r2.meta or {}).get(mp.META_RECEIPT) or {}
        return r1.is_error and req.get("x402Version") == 2 and not r2.is_error and bool(rc.get("txHash")), \
            f"isError PaymentRequired (x402 v2, {req.get('accepts', [{}])[0].get('scheme')}) → retry with _meta['x402/payment'] → tx {tx(rc.get('txHash'))}"
    check("H-06", "x402 mode (client without the extension): pay and retry", h06)

    async def h_delegated():
        token = STATE["u1_token"]
        out: dict[str, Any] = {}
        async with bearer_mcp(token) as c:
            names = {t.name for t in (await c.list_tools()).tools}
            out["delegated_tools"] = {"wallet_status", "spending_report", "pending_approvals", "market_install"} <= names
            ws = await c.call_tool("wallet_status", {})
            out["wallet"] = json.loads(ws.content[0].text)
            await c.call_tool("market_install", {"agent_id": "summarizer", "max_price_usd": "0.05"})
            out["installed"] = "skill_summarizer" in {t.name for t in (await c.list_tools()).tools}
            out["paid"] = await c.call_tool("skill_summarizer", {"text": "Agent payments are handled inside the MCP call. " * 4})
            hd = await c.call_tool("skill_image_gen", {"prompt": "Lighthouse", "quality": "hd"})
            out["hd"] = hd
            st = (hd.meta or {}).get(mp.META_STATUS) or {}
            out["status"] = st
            if st.get("approvalId"):
                ok = STATE["u1"].post(f"/api/v1/me/approvals/{st['approvalId']}/approve", json={"note": "MCP check"}).json()
                out["approve"] = ok
                end = time.time() + 60
                res = None
                while time.time() < end:
                    res = await c.call_tool("payment_status", {"call_id": st.get("callId")})
                    if not res.is_error and (res.meta or {}).get(mp.META_RECEIPT):
                        break
                    await asyncio.sleep(1)
                out["resumed"] = res
            out["report"] = json.loads((await c.call_tool("spending_report", {"limit": 5})).content[0].text)
            out["pending"] = json.loads((await c.call_tool("pending_approvals", {})).content[0].text)
        return out

    d = check("H-07", "Delegated session: Bearer token → delegated tools listed", lambda: _wrap(h_delegated(), lambda o: (
        o["delegated_tools"], "wallet_status·spending_report·pending_approvals·market_install"))) or {}

    def h08():
        w = d.get("wallet") or {}
        return w.get("policy", {}).get("max_per_tx_usd") == "1.00", f"balance, 24 h spend and policy (per-transaction ${w.get('policy', {}).get('max_per_tx_usd')})"
    check("H-08", "wallet_status (guard policy view)", h08)

    def h09():
        r = d.get("paid")
        rc = (r.meta or {}).get(mp.META_RECEIPT) or {} if r else {}
        return bool(d.get("installed")) and r is not None and not r.is_error and bool(rc.get("txHash")), \
            f"market_install → skill_summarizer added (list_changed) → delegated payment ${rc.get('amountUsd')}"
    check("H-09", "Install agent → delegated paid call", h09)

    def h10():
        st, res = d.get("status") or {}, d.get("resumed")
        rc = ((res.meta or {}).get(mp.META_RECEIPT) or {}) if res else {}
        has_img = res is not None and any(getattr(x, "type", "") == "image" for x in res.content or [])
        return "/delego/guard?approval=" in str(st.get("approvalUrl")) and bool(rc.get("txHash")) and has_img, \
            f"approval_required → approval link {str(st.get('approvalUrl'))[-38:]} → human approval → resumed with payment_status → image + receipt"
    check("H-10", "Delegated approval flow (approval link → resume with payment_status)", h10)

    def h11():
        rep = d.get("report") or {}
        return bool(rep.get("calls")) and isinstance(d.get("pending"), list), f"{len(rep.get('calls') or [])} recent payments · {len(d.get('pending') or [])} awaiting approval"
    check("H-11", "spending_report·pending_approvals", h11)

    async def h12():
        from mcp import ClientSession
        from mcp.client.stdio import StdioServerParameters, stdio_client

        params = StdioServerParameters(command=sys.executable, args=["-m", "agent_market.mcp_server"],
                                       env={**os.environ, "AGENT_MARKET_URL": BASE, "AGENT_MARKET_TOKEN": STATE["u1_token"]})
        async with stdio_client(params) as (read, write), ClientSession(read, write) as session:
            await session.initialize()
            names = [t.name for t in (await session.list_tools()).tools]
            r = await session.call_tool("skill_translator_lite", {"text": "stdio proxy", "target_lang": "ko"})
        rc = (r.meta or {}).get(mp.META_RECEIPT) or {}
        return "market_call" in names and not r.is_error and bool(rc.get("txHash")), \
            f"stdio → /mcp proxy · {len(names)} tools · delegated payment tx {tx(rc.get('txHash'))}"
    check("H-12", "stdio proxy for Claude Desktop", h12)

    async def h13():
        async with bearer_mcp(STATE["u1_ro_token"]) as c:
            names = {t.name for t in (await c.list_tools()).tools}
            ws = await c.call_tool("wallet_status", {})
            paid = await c.call_tool("skill_translator_lite", {"text": "Read-only token", "target_lang": "ko"})
            inst = await c.call_tool("market_install", {"agent_id": "summarizer"})
        pol = json.loads(ws.content[0].text).get("policy") or {}
        req = paid.structured_content or {}
        return "wallet_status" in names and pol.get("max_per_tx_usd") == "1.00" and paid.is_error and \
            req.get("x402Version") == 2 and "payment (pay)" in inst.content[0].text, \
            "wallet_status readable · paid agents answer PaymentRequired (x402), no delegated payment · market_install refused"
    check("H-13", "Read-only token (MCP): view only, no delegated payment", h13)


def _wrap(coro: Any, judge: Callable[[dict[str, Any]], tuple[bool, str]] | None = None) -> Any:
    async def run():
        out = await coro
        ok, detail = judge(out) if judge else (True, "")
        return ok, detail, out
    return run()


# ====================================================================== I. OpenAI-compatible API
def section_i(no_llm: bool) -> None:
    area("I. OpenAI-compatible API (/v1, MandatePay API binding)")
    from hspkit.mandatepay import spec as mp

    body = {"model": "skill/translator-lite", "messages": [{"role": "user", "content": json.dumps(
        {"text": "Payments follow the standard", "target_lang": "ko"}, ensure_ascii=False)}]}

    def i01():
        models = httpx.get(f"{BASE}/v1/models", timeout=10).json()["data"]
        one = httpx.get(f"{BASE}/v1/models/skill/web-search", timeout=10).json()
        priced = [m for m in models if (m.get(mp.OPENAI_FIELD) or {}).get("pricing")]
        return len(models) >= 9 and one["id"] == "skill/web-search" and len(priced) == len(models) - 1, \
            f"{len(models)} models (delego/auto + {len(models) - 1} skill/*) · {len(priced)} with the pricing extension"
    check("I-01", "GET /v1/models (pricing extension)", i01)

    def i02():
        r = httpx.post(f"{BASE}/v1/chat/completions", json=body, timeout=60)
        req = json.loads(base64.b64decode(r.headers.get(mp.HEADER_REQUIRED, "e30=")))
        return r.status_code == 402 and req.get("x402Version") == 2 and r.json().get("error", {}).get("code"), \
            f"402 · PAYMENT-REQUIRED (x402 v2 {req.get('accepts', [{}])[0].get('scheme')}) · OpenAI error object"
    check("I-02", "Call without a token → HTTP 402 + PAYMENT-REQUIRED", i02)

    async def i03():
        from hspkit.mandatepay.openai_binding import MandatePayTransport

        payer = await local_payer("0.05")
        async with httpx.AsyncClient(transport=MandatePayTransport(payer), timeout=120) as http:
            r = await http.post(f"{BASE}/v1/chat/completions", json=body)
        settle = json.loads(base64.b64decode(r.headers.get(mp.HEADER_RESPONSE, "e30=")))
        rc = ((r.json().get(mp.OPENAI_FIELD) or {}).get("receipts") or [{}])[0] if r.status_code == 200 else {}
        return r.status_code == 200 and settle.get("success") is True and bool(rc.get("txHash")), \
            f"402 → pay → retry with PAYMENT-SIGNATURE → 200 · PAYMENT-RESPONSE success · tx {tx(rc.get('txHash'))}"
    check("I-03", "MandatePayTransport (own wallet): automatic payment and retry", i03)

    def i04():
        r = client(STATE["u1_token"]).post("/v1/chat/completions", json=body)
        j = r.json()
        rc = ((j.get(mp.OPENAI_FIELD) or {}).get("receipts") or [{}])[0]
        return r.status_code == 200 and j["object"] == "chat.completion" and bool(rc.get("txHash")), \
            f"Bearer → delegated payment → '{j['choices'][0]['message']['content'][:30]}' · ${rc.get('amountUsd')}"
    check("I-04", "Delegated payment with a Bearer token", i04)

    def i05():
        ultra = {"model": "skill/image-gen", "messages": [{"role": "user", "content": json.dumps(
            {"prompt": "Poster", "quality": "ultra"}, ensure_ascii=False)}]}
        r = client(STATE["u1_token"]).post("/v1/chat/completions", json=ultra)
        e = r.json().get("error") or {}
        dec = json.dumps(r.json(), ensure_ascii=False)
        return r.status_code == 403 and "PER_TX_LIMIT" in dec, f"HTTP {r.status_code} · {e.get('code')} · decision included"
    check("I-05", "Guard block → 403 error object (with the decision)", i05)

    async def i06():
        import openai
        from hspkit.mandatepay.openai_binding import MandatePayTransport

        payer = await local_payer("0.05")
        sdk = openai.AsyncOpenAI(base_url=f"{BASE}/v1", api_key="unused",
                                 http_client=httpx.AsyncClient(transport=MandatePayTransport(payer), timeout=120))
        r = await sdk.chat.completions.create(model="skill/translator-lite", messages=body["messages"])
        ext = (r.model_extra or {}).get(mp.OPENAI_FIELD) or {}
        return bool(r.choices[0].message.content) and bool(ext.get("receipts")), \
            f"openai {openai.__version__} · '{r.choices[0].message.content[:30]}'"
    check("I-06", "Official OpenAI Python SDK compatibility", i06)

    def i07():
        chunks, done = 0, False
        with client(STATE["u1_token"]).stream("POST", "/v1/chat/completions", json={**body, "stream": True}) as r:
            for line in r.iter_lines():
                if line.startswith("data: "):
                    if line.strip() == "data: [DONE]":
                        done = True
                    else:
                        chunks += 1
        return chunks >= 2 and done, f"SSE {chunks} chat.completion.chunk + [DONE]"
    check("I-07", "Skill model streaming (SSE)", i07)

    def i08():
        r = httpx.post(f"{BASE}/v1/chat/completions", json={"model": "agent-market/auto", "messages": [
            {"role": "user", "content": "Hello"}]}, timeout=30)
        return r.status_code == 401, f"no token → HTTP {r.status_code}"
    check("I-08", "Agent model requires auth", i08)

    def i09():
        events, answer, summary = [], "", None
        req = {"model": "delego/auto", "stream": True, "mandatepay": {"budget_usd": "0.30"},
               "messages": [{"role": "user", "content": "Translate 'Have a nice day' into Korean"}]}
        with client(STATE["u1_token"]).stream("POST", "/v1/chat/completions", json=req) as r:
            for line in r.iter_lines():
                if not line.startswith("data: ") or line.strip() == "data: [DONE]":
                    continue
                ch = json.loads(line[6:])
                answer += (ch.get("choices") or [{}])[0].get("delta", {}).get("content") or ""
                ext = ch.get(mp.OPENAI_FIELD) or {}
                if ext.get("event"):
                    events.append(ext["event"]["type"])
                summary = ext.get("summary") or summary
        return {"a2a", "tool_call", "tool_result"} <= set(events) and bool(answer) and summary is not None, \
            f"{len(events)} events · paid ${(summary or {}).get('totalUsd')} · '{answer[:40]}'"
    check("I-09", "delego/auto streaming (gemma4 → A2A delegation)", i09, skip="--no-llm" if no_llm else None)


# ====================================================================== J. Delego conversations
def section_j(no_llm: bool) -> None:
    area("J. Delego conversations (chat · guard integration)")
    c = STATE["demo"]
    llm_skip = "--no-llm" if no_llm else None

    def j01():
        s = c.post("/api/v1/chat/sessions", json={"title": "Feature check", "budget_usd": "0.50"}).json()
        listed = any(x["id"] == s["id"] for x in c.get("/api/v1/chat/sessions").json())
        got = c.get(f"/api/v1/chat/sessions/{s['id']}").json()
        STATE["session"] = s
        return listed and got["budget"]["limit_usd"] == "0.50" and s["scope_id"] == f"chat:{s['id']}", \
            f"conversation budget $0.50 → guard scope {s['scope_id']}"
    check("J-01", "Create and get a conversation (conversation budget scope)", j01)

    def j02():
        s = STATE["session"]
        run = c.post(f"/api/v1/chat/sessions/{s['id']}/messages", json={"text": "Translate 'Hello' into Korean"}).json()
        r = wait_run(c, run["run_id"])
        STATE["run"] = run
        types = [e["type"] for e in r["events"]]
        res = [e for e in r["events"] if e["type"] == "tool_result"]
        a2a_methods = {e.get("method") for e in r["events"] if e["type"] == "a2a"}
        return {"agent-cards", "message/send"} <= a2a_methods and res and res[0]["status"] == "succeeded" \
            and (res[0].get("a2a") or {}).get("paymentStatus") == "payment-completed" and "spend" in types and "budget" in types, \
            f"{r.get('mode') or '-'} · A2A {sorted(m for m in a2a_methods if m)} · {res[0].get('title') if res else '-'} " \
            f"${((res[0].get('receipt') or {}) if res else {}).get('amountUsd')} · '{answer_of(r)[:30]}'"
    check("J-02", "Conversation run → A2A delegation (x402 · MandatePay) and answer", j02, skip=llm_skip)

    def j03():
        run = STATE.get("run")
        if not run:
            return False, "no J-02 run"
        full = c.get(f"/api/v1/chat/runs/{run['run_id']}").json()
        part = c.get(f"/api/v1/chat/runs/{run['run_id']}", params={"after": 5}).json()
        return len(part["events"]) == max(0, len(full["events"]) - 5), f"{len(full['events'])} events · after=5 → {len(part['events'])}"
    check("J-03", "Run event polling (for reconnects)", j03, skip=llm_skip)

    def j04():
        msgs = c.get(f"/api/v1/chat/sessions/{STATE['session']['id']}").json()["messages"]
        roles = [m["role"] for m in msgs]
        return "user" in roles and "assistant" in roles, f"{len(msgs)} saved messages (chat, tool, MCP and LLM records)"
    check("J-04", "Conversation history saved and replayed", j04, skip=llm_skip)

    def j05():
        s = STATE["session"]
        run = c.post(f"/api/v1/chat/sessions/{s['id']}/messages",
                     json={"text": "Check my per-transaction limit and this conversation's remaining budget in the Spend Guard"}).json()
        r = wait_run(c, run["run_id"])
        tools = [tc["name"] for e in r["events"] if e["type"] == "llm" for tc in e.get("tool_calls") or []]
        paid = [e for e in r["events"] if e["type"] == "tool_call"]
        return "spend_guard_status" in tools and not paid, f"used spend_guard_status · 0 paid calls · '{answer_of(r)[:50]}'"
    check("J-05", "Guard question → answered with the read-only tool (no payment)", j05, skip=llm_skip)

    def j06():
        s = STATE["session"]
        run = c.post(f"/api/v1/chat/sessions/{s['id']}/messages", json={"text": "Draw a cat in HD quality"}).json()
        end, appr = time.time() + 180, None
        while time.time() < end and not appr:
            appr = next((a for a in c.get("/api/v1/me/approvals").json() if a["decision"].get("session_id") == s["id"]), None)
            time.sleep(1)
        if not appr:
            wait_run(c, run["run_id"])
            return False, "no pending approval (the model chose differently)"
        c.post(f"/api/v1/me/approvals/{appr['id']}/approve", json={"note": "Approved by the conversation check"})
        r = wait_run(c, run["run_id"])
        res = [e for e in r["events"] if e["type"] == "tool_result"]
        return any(x["status"] == "succeeded" for x in res), \
            f"awaiting approval ({appr['decision']['channel_label']} · {appr['decision']['session_title']}) → approved in the guard → image generated"
    check("J-06", "Payment needing approval mid-conversation → approved in the guard → done", j06, skip=llm_skip)

    def j07():
        sid = STATE["session"]["id"]
        dec = c.get("/api/v1/me/decisions", params={"session_id": sid}).json()
        bud = next((b for b in c.get("/api/v1/me/guard").json()["budgets"] if b["session_id"] == sid), None)
        return bud is not None and bud["kind"] == "chat" and all(d["session_id"] == sid for d in dec), \
            f"{len(dec)} guard decisions in this conversation · budget used ${bud['spent_usd'] if bud else '-'} / ${bud['limit_usd'] if bud else '-'}"
    check("J-07", "Guard decisions and budget per conversation", j07)

    def j09():
        from hspkit.mandatepay import spec as mp

        req = {"model": "agent-market/auto", "stream": True,
               "mandatepay": {"budget_usd": "0.30", "approval_wait_sec": 3},
               "messages": [{"role": "user", "content": "Draw a dog in HD quality"}]}
        results: list[dict[str, Any]] = []
        with c.stream("POST", "/v1/chat/completions", json=req) as r:
            for line in r.iter_lines():
                if line.startswith("data: ") and line.strip() != "data: [DONE]":
                    ev = (json.loads(line[6:]).get(mp.OPENAI_FIELD) or {}).get("event") or {}
                    if ev.get("type") == "tool_result":
                        results.append(ev)
        to = [x for x in results if x.get("status") == mp.Codes.APPROVAL_TIMEOUT]
        aid = (to[0].get("approval_id") or (to[0].get("decision") or {}).get("approval_id")) if to else None
        late = c.post(f"/api/v1/me/approvals/{aid}/approve", json={}) if aid else None
        hist = {a["id"]: a for a in c.get("/api/v1/me/approvals", params={"status": "all"}).json()}
        return bool(to) and late is not None and late.status_code == 409 and hist.get(aid, {}).get("status") == "rejected", \
            f"no approval within 3 s → {[x.get('status') for x in results]} · approval request withdrawn · late approval HTTP {late.status_code if late else '-'}"
    check("J-09", "Agent approval wait timed out → approval request withdrawn automatically", j09, skip=llm_skip)

    def j08():
        r = c.delete(f"/api/v1/chat/sessions/{STATE['session']['id']}")
        gone = c.get(f"/api/v1/chat/sessions/{STATE['session']['id']}").status_code
        return r.status_code == 200 and gone == 404, f"deleted → get {gone}"
    check("J-08", "Delete conversation", j08)


# ====================================================================== K. A2A (AgentPort gateway · Delego)
def section_k(no_llm: bool) -> None:
    area("K. A2A (AgentPort agent gateway · Delego)")
    from agent_market import a2a
    from hspkit.mandatepay import spec as mp

    def rpc(url: str, method: str, params: dict[str, Any], token: str | None = None) -> dict[str, Any]:
        h = {"Authorization": f"Bearer {token}"} if token else {}
        return httpx.post(url, json={"jsonrpc": "2.0", "id": secrets.token_hex(4), "method": method, "params": params},
                          headers=h, timeout=200).json()

    def msg(parts: list[dict[str, Any]], **kw: Any) -> dict[str, Any]:
        return {"kind": "message", "role": "user", "messageId": secrets.token_hex(6), "parts": parts, **kw}

    def k01():
        reg = httpx.get(f"{BASE}/a2a/agents", timeout=20).json()
        cards = [x["card"] for x in reg["agents"]]
        ok = all(any(e["uri"] == a2a.X402_EXTENSION and e.get("required") for e in c["capabilities"]["extensions"])
                 and a2a.card_extension(c, a2a.PRICING_EXTENSION).get("priceList") for c in cards)
        STATE["a2a_cards"] = {c["skills"][0]["id"]: c for c in cards}
        return reg["registry"] == "AgentPort" and len(cards) >= 8 and ok, \
            f"{len(cards)} agent cards · all with the x402 extension (required) and a price list · A2A {reg['protocolVersion']}"
    check("K-01", "A2A registry (/a2a/agents) and agent cards", k01)

    def k02():
        card = httpx.get(f"{BASE}/a2a/agents/web-search/.well-known/agent-card.json", timeout=10).json()
        root = httpx.get(f"{BASE}/.well-known/agent-card.json", timeout=10).json()
        missing = httpx.get(f"{BASE}/a2a/agents/nope/.well-known/agent-card.json", timeout=10).status_code
        return card["url"] == f"{BASE}/a2a/agents/web-search" and root["name"] == "AgentPort" and \
            root["registry"] == f"{BASE}/a2a/agents" and missing == 404, \
            f"{card['name']} → {card['url']} · gateway card {root['name']} · unknown agent {missing}"
    check("K-02", "Per-agent Agent Card and gateway card", k02)

    def k03():
        url = f"{BASE}/a2a/agents/web-search"
        t = rpc(url, "message/send", {"message": msg([{"kind": "data", "data": {"query": "A2A x402"}}])})["result"]
        meta = a2a.status_metadata(t)
        req = meta.get(a2a.X402_REQUIRED) or {}
        got = rpc(url, "tasks/get", {"id": t["id"]})["result"]
        cancel = rpc(url, "tasks/cancel", {"id": t["id"]})["result"]
        return t["status"]["state"] == "input-required" and meta.get(a2a.X402_STATUS) == a2a.PAYMENT_REQUIRED and \
            req.get("x402Version") == mp.X402_VERSION and req["accepts"][0]["scheme"] == mp.SCHEME and \
            got["status"]["state"] == "input-required" and cancel["status"]["state"] == "canceled", \
            f"input-required · payment-required ${mp.requirement_amount_usd(req)} ({req['accepts'][0]['scheme']}) → tasks/get → tasks/cancel canceled"
    check("K-03", "message/send → input-required(x402 payment-required) · tasks/get · tasks/cancel", k03)

    def k04():
        url = f"{BASE}/a2a/agents/translator-lite"
        bad_input = rpc(url, "message/send", {"message": msg([{"kind": "data", "data": {"text": "x"}}])})
        unknown = rpc(url, "tasks/nope", {})
        no_task = rpc(url, "tasks/get", {"id": "task_none"})
        stream = rpc(url, "message/stream", {"message": msg([{"kind": "text", "text": "x"}])})
        codes = (bad_input["error"]["code"], unknown["error"]["code"], no_task["error"]["code"], stream["error"]["code"])
        return codes == (a2a.INVALID_PARAMS, a2a.METHOD_NOT_FOUND, a2a.TASK_NOT_FOUND, a2a.UNSUPPORTED_OPERATION), \
            f"missing input {codes[0]} · unknown method {codes[1]} · unknown task {codes[2]} · streaming {codes[3]}"
    check("K-04", "JSON-RPC error codes (input, method, task, unsupported)", k04)

    async def k05():
        payer = await local_payer("0.05")
        card = STATE["a2a_cards"]["translator-lite"]
        out = await a2a.A2AClient(BASE).delegate(card, {"text": "Agent-to-agent payment", "target_lang": "ko"}, payer)
        t = out["task"]
        meta = a2a.status_metadata(t)
        rc = meta.get(a2a.META_RECEIPT) or {}
        result = (a2a.artifact_data(t) or {}).get("result") or {}
        return t["status"]["state"] == "completed" and meta.get(a2a.X402_STATUS) == a2a.PAYMENT_COMPLETED and \
            bool(rc.get("txHash")) and bool(result.get("translation")), \
            f"external agent (own key, local policy) → signed-mandate → completed · ${rc.get('amountUsd')} tx {str(rc.get('txHash'))[:12]}… · '{result.get('translation')}'"
    check("K-05", "External A2A client payment round trip (payment-submitted → completed + receipt)", k05)

    def k06():
        card = httpx.get(f"{BASE}/a2a/delego/.well-known/agent-card.json", timeout=10).json()
        r = httpx.post(f"{BASE}/a2a/delego", json={"jsonrpc": "2.0", "id": 1, "method": "message/send",
                                                   "params": {"message": msg([{"kind": "text", "text": "hi"}])}}, timeout=20)
        return card["name"] == "Delego" and card["security"] == [{"bearer": []}] and r.status_code == 401 and \
            r.json()["error"]["code"] == a2a.UNAUTHORIZED, f"Delego card {card['url']} · no auth {r.status_code}"
    check("K-06", "Delego Agent Card and Bearer auth", k06)

    def k07():
        tok = STATE["u1_token"]
        m = msg([{"kind": "text", "text": "Translate 'Good morning' into Korean"}], metadata={a2a.META_BUDGET: "0.30"})
        t = rpc(f"{BASE}/a2a/delego", "message/send", {"message": m}, tok)["result"]
        end = time.time() + 300
        while t["status"]["state"] == "working" and time.time() < end:
            time.sleep(1.5)
            t = rpc(f"{BASE}/a2a/delego", "tasks/get", {"id": t["id"]}, tok)["result"]
        data = a2a.artifact_data(t) or {}
        dl = data.get("delegations") or []
        STATE["delego_task"] = t
        return t["status"]["state"] == "completed" and dl and dl[0]["status"] == "succeeded" and float(data["totalUsd"]) > 0, \
            f"external agent → Delego → {dl[0]['agent'] if dl else '-'} (A2A) · ${data.get('totalUsd')} · {data.get('model')}"
    check("K-07", "External agent → Delego (A2A) → AgentPort agent (A2A) delegation chain", k07)

    def k08():
        u = STATE["u1"]
        t = STATE.get("delego_task") or {}
        hist = u.get("/api/v1/delego/history").json()
        sess = u.get(f"/api/v1/chat/sessions/{t.get('contextId')}").json().get("session") or {}
        a2a_dec = u.get("/api/v1/me/decisions", params={"channel": "a2a"}).json()
        inv = [i for i in u.get("/api/v1/me/invocations").json() if i.get("client") == "a2a"]
        return any(i["task_id"] == t.get("id") for i in hist["inbound"]) and sess.get("budget_usd") == "0.30" and \
            bool(a2a_dec) and bool(inv) and any(i["task_id"] for i in hist["items"]), \
            f"Delego history (inbound {hist['stats']['inbound']} · delegations {hist['stats']['delegations']}) · " \
            f"conversation budget $0.30 · guard decisions (a2a channel) {len(a2a_dec)} · account history (A2A) {len(inv)}"
    check("K-08", "Delego history, conversation budget, A2A payment channel and account call history", k08)


# ====================================================================== report
def write_reports(json_path: str | None, md_path: str | None, started: float) -> None:
    summary = {"base": BASE, "gateway": GW, "started_at": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(started)),
               "duration_sec": round(time.time() - started, 1),
               "pass": sum(r["status"] == "PASS" for r in RESULTS), "fail": sum(r["status"] == "FAIL" for r in RESULTS),
               "skip": sum(r["status"] == "SKIP" for r in RESULTS), "results": RESULTS}
    if json_path:
        with open(json_path, "w", encoding="utf-8") as f:
            json.dump(summary, f, ensure_ascii=False, indent=1)
    if md_path:
        lines = [f"# Feature check results ({summary['started_at']}, {summary['duration_sec']} s)", "",
                 f"{summary['pass']} passed · {summary['fail']} failed · {summary['skip']} skipped", "",
                 "| ID | Area | Check | Result | Evidence |", "| --- | --- | --- | --- | --- |"]
        for r in RESULTS:
            mark = {"PASS": "Pass", "FAIL": "Fail", "SKIP": "Skip"}[r["status"]]
            lines.append(f"| {r['id']} | {r['area']} | {r['name']} | {mark} | {r['detail'].replace('|', '/')} |")
        with open(md_path, "w", encoding="utf-8") as f:
            f.write("\n".join(lines) + "\n")


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--no-llm", action="store_true", help="skip the steps that need gemma4")
    ap.add_argument("--json", help="write the results as JSON to this path")
    ap.add_argument("--md", help="write the results as a Markdown table to this path")
    args = ap.parse_args()
    started = time.time()
    print(f"AgentPort · Delego feature check · {BASE} · Gateway {GW}")
    for fn in (section_a, section_b, section_c, section_d, section_e, section_f, section_g, section_h):
        try:
            fn()
        except Exception as e:  # noqa: BLE001 - a broken prerequisite must not hide the remaining areas
            check(f"{fn.__name__}", "Area setup", lambda e=e: (False, f"{type(e).__name__}: {e}"))
    for fn in (section_i, section_j, section_k):
        try:
            fn(args.no_llm)
        except Exception as e:  # noqa: BLE001
            check(f"{fn.__name__}", "Area setup", lambda e=e: (False, f"{type(e).__name__}: {e}"))
    write_reports(args.json, args.md, started)
    p = sum(r["status"] == "PASS" for r in RESULTS)
    f = sum(r["status"] == "FAIL" for r in RESULTS)
    s = sum(r["status"] == "SKIP" for r in RESULTS)
    print(f"\nResult: {p} passed · {f} failed · {s} skipped · {time.time() - started:.0f} s")
    return 1 if f else 0


if __name__ == "__main__":
    sys.exit(main())
