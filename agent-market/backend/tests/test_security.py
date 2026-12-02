"""Authority levels: API token scopes, human-only guard controls (+CSRF), token expiry/revocation, admin role.

S1 an API token (what an external agent holds) can pay and read, but never change the spend policy, approve,
   freeze or mint tokens; a cookie session must echo its CSRF token for those human-only actions.
S2 tokens always expire and can be revoked; expired/revoked tokens authenticate nobody (REST, OpenAI API, MCP).
S3 settlements are operator-only; the ledger shows everything to the operator and only owned providers otherwise.
"""
import asyncio
import json
import time

import httpx
import httpx2
from conftest import login
from hspkit.util import iso, now
from mcp import Client
from mcp.client.streamable_http import streamable_http_client


def _token(c: httpx.Client, **body) -> dict:
    r = c.post("/api/v1/me/tokens", json={"label": "pytest", **body})
    assert r.status_code == 200, r.text
    return r.json()


def _bearer(base: str, token: str) -> httpx.Client:
    return httpx.Client(base_url=base, timeout=120, headers={"Authorization": f"Bearer {token}"})


def _wait_approval(c: httpx.Client, call_id: str, timeout: float = 40) -> dict | None:
    end = time.time() + timeout
    while time.time() < end:
        j = c.get(f"/api/v1/me/calls/{call_id}").json()
        ev = next((e for e in j.get("events") or [] if e.get("status") == "approval"), None)
        if ev:
            return ev
        time.sleep(0.3)
    return None


def test_api_token_cannot_use_human_only_controls(stack):
    base = stack["market"].url
    c = login(base)
    tok = _token(c)
    assert tok["scopes"] == ["read", "pay"] and tok["status"] == "active" and tok["expires_at"]
    t = _bearer(base, tok["token"])
    assert t.get("/api/v1/me/guard").status_code == 200                                 # read
    paid = t.post("/api/v1/me/calls", json={"agent_id": "translator-lite", "wait": True,
                                            "input": {"text": "Token payment", "target_lang": "ko"}}).json()
    assert paid["status"] == "succeeded"                                                # pay
    for method, path, body in (("PUT", "/api/v1/me/policy", {"max_per_tx_usd": "50.00"}),
                               ("POST", "/api/v1/me/guard/policy/reset", {}),
                               ("POST", "/api/v1/me/guard/freeze", {"frozen": True}),
                               ("POST", "/api/v1/me/tokens", {"label": "escalate"}),
                               ("DELETE", f"/api/v1/me/tokens/{tok['id']}", None)):
        r = t.request(method, path, json=body)
        assert r.status_code == 403 and "Only a signed-in person" in r.json()["detail"], (path, r.text)
    # an over-threshold payment waits for a human: the token cannot approve it, the session can
    job = c.post("/api/v1/me/calls", json={"agent_id": "image-gen", "input": {"prompt": "a lighthouse", "quality": "hd"}}).json()
    ev = _wait_approval(c, job["id"])
    assert ev and ev["approval_id"]
    assert t.post(f"/api/v1/me/approvals/{ev['approval_id']}/approve", json={}).status_code == 403
    assert t.post(f"/api/v1/me/approvals/{ev['approval_id']}/reject", json={}).status_code == 403
    assert c.post(f"/api/v1/me/approvals/{ev['approval_id']}/reject", json={"note": "pytest"}).status_code == 200
    pol = c.get("/api/v1/me/guard").json()["wallet"]["policy"]
    assert pol["max_per_tx_usd"] == "1.00" and c.get("/api/v1/me/guard").json()["wallet"]["frozen"] is False
    me = t.get("/api/v1/auth/me").json()
    assert me["auth"]["kind"] == "api_token" and me["auth"]["human"] is False and "csrf_token" not in me


def test_read_only_token_reads_but_never_pays(stack):
    base = stack["market"].url
    c = login(base)
    tok = _token(c, scopes=["read"], ttl_days=7)
    assert tok["scopes"] == ["read"]
    t = _bearer(base, tok["token"])
    assert t.get("/api/v1/me/guard").status_code == 200
    assert t.get("/api/v1/me/decisions").status_code == 200
    r = t.post("/api/v1/me/calls", json={"agent_id": "translator-lite", "input": {"text": "x", "target_lang": "en"},
                                         "wait": True})
    assert r.status_code == 403 and "payment (pay)" in r.json()["detail"]
    assert t.post("/api/v1/chat/sessions", json={"budget_usd": "0.10"}).status_code == 403
    o = t.post("/v1/chat/completions", json={"model": "skill/translator-lite", "messages": [
        {"role": "user", "content": json.dumps({"text": "x", "target_lang": "en"})}]})
    assert o.status_code == 403 and o.json()["error"]["code"] == "insufficient_scope"

    async def mcp():
        http = httpx2.AsyncClient(headers={"Authorization": f"Bearer {tok['token']}"}, timeout=120)
        async with Client(streamable_http_client(f"{base}/mcp", http_client=http)) as m:
            names = {x.name for x in (await m.list_tools()).tools}
            ws = await m.call_tool("wallet_status", {})
            paid = await m.call_tool("skill_translator_lite", {"text": "Read only", "target_lang": "ko"})
            inst = await m.call_tool("market_install", {"agent_id": "summarizer"})
        return names, ws, paid, inst

    guard_db = stack["app"].state.guard.guard.db
    wallet_id = c.get("/api/v1/auth/me").json()["user"]["wallet_id"]
    decisions = guard_db.scalar("SELECT COUNT(*) FROM decisions WHERE wallet_id = ?", (wallet_id,))
    orders = len(stack["hsp"].orders)
    names, ws, paid, inst = asyncio.run(mcp())
    assert "wallet_status" in names and json.loads(ws.content[0].text)["policy"]["max_per_tx_usd"] == "1.00"
    # no delegated payment without the pay scope: the call is refused and nothing is paid (the x402 view of an
    # anonymous MCP client's order is the MandatePay binding's, layer C3)
    assert paid.is_error
    assert guard_db.scalar("SELECT COUNT(*) FROM decisions WHERE wallet_id = ?", (wallet_id,)) == decisions
    assert len(stack["hsp"].orders) == orders  # no HSP order was opened, the guard was never asked
    assert "payment (pay)" in inst.content[0].text


def test_token_expiry_and_revocation(stack):
    base = stack["market"].url
    c = login(base)
    for bad in ({"ttl_days": 0}, {"ttl_days": 400}, {"scopes": ["admin"]}):
        assert c.post("/api/v1/me/tokens", json={"label": "bad", **bad}).status_code == 400
    a, b = _token(c, ttl_days=1), _token(c, ttl_days=30)
    assert _bearer(base, a["token"]).get("/api/v1/me/guard").status_code == 200
    # revoke
    r = c.delete(f"/api/v1/me/tokens/{a['id']}").json()
    assert r["status"] == "revoked" and r["revoked_at"]
    assert _bearer(base, a["token"]).get("/api/v1/me/guard").status_code == 401
    assert c.delete("/api/v1/me/tokens/tok_missing").status_code == 404
    # expiry (move the clock of token b into the past)
    stack["app"].state.auth.db.execute("UPDATE api_tokens SET expires_at = ? WHERE id = ?", (iso(now()), b["id"]))
    assert _bearer(base, b["token"]).get("/api/v1/me/guard").status_code == 401
    o = httpx.post(f"{base}/v1/chat/completions", headers={"Authorization": f"Bearer {b['token']}"}, timeout=60, json={
        "model": "agent-market/auto", "messages": [{"role": "user", "content": "Hi"}]})
    assert o.status_code == 401  # an expired token is nobody
    listed = {x["id"]: x["status"] for x in c.get("/api/v1/me/tokens").json()}
    assert listed[a["id"]] == "revoked" and listed[b["id"]] == "expired"
    assert all("token" not in x for x in c.get("/api/v1/me/tokens").json())  # secrets are never listed


def test_cookie_session_needs_csrf_for_human_only_actions(stack):
    base = stack["market"].url
    with httpx.Client(base_url=base, timeout=60) as c:   # browser-style: cookies only, no Authorization header
        r = c.post("/api/v1/auth/login", json={"username": "demo", "password": "demo1234"})
        csrf = r.json()["csrf_token"]
        assert c.cookies.get("am_csrf") == csrf and c.cookies.get("am_session")
        me = c.get("/api/v1/auth/me").json()
        assert me["auth"] == {"kind": "session", "via": "cookie", "scopes": ["pay", "read"], "human": True,
                              "admin": False} and me["csrf_token"] == csrf
        assert c.get("/api/v1/me/guard").status_code == 200                              # reads need no token
        no = c.put("/api/v1/me/policy", json={"max_per_tx_usd": "2.00"})
        bad = c.put("/api/v1/me/policy", json={"max_per_tx_usd": "2.00"}, headers={"X-CSRF-Token": "forged"})
        assert no.status_code == 403 and bad.status_code == 403 and "CSRF" in no.json()["detail"]
        ok = c.put("/api/v1/me/policy", json={"max_per_tx_usd": "2.00"}, headers={"X-CSRF-Token": csrf})
        assert ok.status_code == 200 and ok.json()["policy"]["max_per_tx_usd"] == "2.00"
        assert c.post("/api/v1/me/guard/policy/reset", headers={"X-CSRF-Token": csrf}).json()["policy"]["max_per_tx_usd"] == "1.00"
        tok = c.post("/api/v1/me/tokens", json={"label": "ui"}, headers={"X-CSRF-Token": csrf})
        assert tok.status_code == 200 and tok.json()["token"].startswith("amk_")
        c.post("/api/v1/auth/logout")
        assert c.get("/api/v1/auth/me").json()["user"] is None


def test_admin_only_settlement_and_scoped_ledger(stack):
    base = stack["market"].url
    demo = login(base)
    demo.post("/api/v1/me/calls", json={"agent_id": "web-search", "input": {"query": "settlement check"}, "wait": True})
    assert httpx.get(f"{base}/api/v1/ledger", timeout=10).status_code == 401
    r = demo.post("/api/v1/settlements/run")
    assert r.status_code == 403 and "operator (admin)" in r.json()["detail"]
    tok = _token(demo)["token"]
    assert _bearer(base, tok).post("/api/v1/settlements/run").status_code == 403
    mine = demo.get("/api/v1/ledger").json()
    assert mine["scope"] == "own" and mine["providers"] == [] and mine["settlements"] == []
    prov = login(base, "provider", "provider1234").get("/api/v1/ledger").json()
    assert prov["scope"] == "own" and {p["provider_name"] for p in prov["providers"]} <= {"Community Dev"}
    admin = login(base, "admin", "admin1234")
    assert admin.get("/api/v1/auth/me").json()["auth"]["admin"] is True
    full = admin.get("/api/v1/ledger").json()
    assert full["scope"] == "all" and any(p["provider_name"] == "Market Labs" for p in full["providers"])
    res = admin.post("/api/v1/settlements/run").json()
    assert res and all(s["status"] == "executed" and s["tx_hash"] for s in res)
