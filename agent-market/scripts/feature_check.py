#!/usr/bin/env python3
"""Agent Market — 전 기능 동적 점검표 (실행 중인 HSP Gateway :4000 + Agent Market :4100 대상).

모든 기능을 실제 HTTP · MCP · OpenAI 호환 API 호출로 실행하고, 기능별 통과/실패와 근거를 남깁니다.

    .venv/bin/python agent-market/scripts/feature_check.py                       # 전체 (gemma4 대화 포함)
    .venv/bin/python agent-market/scripts/feature_check.py --no-llm              # gemma4 단계 생략
    .venv/bin/python agent-market/scripts/feature_check.py --json out.json --md out.md

점검용 사용자 두 명(가입)을 새로 만들고 결제·가드 결정 기록을 남기므로, 데모 직전에는
`bash scripts/stop-all.sh && bash scripts/reset-data.sh -y && bash scripts/dev-all.sh` 로 초기화하세요.
실패가 하나라도 있으면 종료 코드 1을 반환합니다.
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
                                                         "display_name": f"점검 {name}"}, timeout=60)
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
                                                      allowed_merchants=["Agent Market"]))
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


# ====================================================================== A. 기반·시스템
def section_a() -> None:
    area("A. 기반·시스템")

    def a01():
        h = httpx.get(f"{GW}/healthz", timeout=10)
        info = httpx.get(f"{GW}/sandbox/info", timeout=10).json()
        return h.status_code == 200 and "HashKey" in str(info.get("spec")), \
            f"{info.get('spec')} · 블록 {info.get('block_time')}s · head #{info.get('head')}"
    check("A-01", "HSP Gateway 샌드박스 상태", a01)

    def a02():
        r = httpx.get(f"{GW}/", timeout=10)
        return r.status_code == 200 and "text/html" in r.headers.get("content-type", ""), "탐색기 HTML"
    check("A-02", "Gateway 탐색기 화면", a02)

    def a03():
        h = httpx.get(f"{BASE}/healthz", timeout=10).json()
        s = httpx.get(f"{BASE}/api/v1/system", timeout=30).json()
        hsp = s["hsp"]
        ok = h.get("ok") and hsp["guard"]["embedded"] is True and hsp["guard"]["rules"] == 23 and \
            hsp["mode"] == "sandbox" and hsp["merchant"] == "Agent Market" and "guard_url" not in hsp
        return ok, f"mode {hsp['mode']} · 내장 가드 규칙 {hsp['guard']['rules']} · treasury {tx(hsp['treasury'])}", s
    STATE["system"] = check("A-03", "Agent Market 상태·시스템 정보(내장 가드)", a03) or {}

    def a04():
        llm = (STATE.get("system") or {}).get("llm") or {}
        return bool(llm.get("available")) and str(llm.get("model", "")).startswith("gemma4"), \
            f"{llm.get('model')} · available={llm.get('available')}"
    check("A-04", "로컬 LLM(gemma4) 연결", a04)

    def a05():
        card = httpx.get(f"{BASE}/.well-known/agent-card.json", timeout=10).json()
        pay = card.get("payment") or {}
        return len(card.get("skills") or []) >= 8 and pay.get("mcp", "").endswith("/mcp") and \
            pay.get("openai", "").endswith("/v1"), f"스킬 {len(card['skills'])}개 · {pay.get('protocol')}"
    check("A-05", "Agent Card(/.well-known/agent-card.json)", a05)

    def a06():
        spec = httpx.get(f"{BASE}/openapi.json", timeout=10).json()
        docs = httpx.get(f"{BASE}/docs", timeout=10)
        return docs.status_code == 200 and len(spec.get("paths") or {}) >= 40, f"OpenAPI 경로 {len(spec['paths'])}개"
    check("A-06", "API 문서(/docs, /openapi.json)", a06)

    def a07():
        routes = ["/", "/chat", "/chat/guard", "/wallet", "/integrations", "/standards/mandatepay", "/provider",
                  "/publish", "/agents/web-search", "/login"]
        bad = [r for r in routes if httpx.get(f"{BASE}{r}", timeout=10).status_code != 200]
        return not bad, f"{len(routes) - len(bad)}/{len(routes)} 화면 200" + (f" · 실패 {bad}" if bad else "")
    check("A-07", "웹 화면 라우트(SPA) 응답", a07)

    def a08():
        j = httpx.get(f"{BASE}/api/v1/standards/mandatepay", timeout=10).json()
        return j["identifier"] == "org.hsp2026/mandatepay" and len(j["markdown"]) > 10000, \
            f"{j['identifier']} v{j['version']} · {len(j['markdown']):,}자"
    check("A-08", "MandatePay 명세 API", a08)

    def a09():
        j = httpx.get(f"{BASE}/api/v1/mcp/config", timeout=10).json()
        return j["mcp_url"].endswith("/mcp") and "claude mcp add" in j["claude_code"] and \
            "agent_market.mcp_server" in json.dumps(j["claude_desktop"]), "Claude Code·Desktop·OpenAI 설정 예시"
    check("A-09", "MCP·API 연동 설정 API", a09)


# ====================================================================== B. 인증·계정
def section_b() -> None:
    area("B. 인증·계정")

    def b01():
        c = login("demo", "demo1234")
        me = c.get("/api/v1/auth/me").json()["user"]
        STATE["demo"] = c
        return me["username"] == "demo" and bool(me.get("wallet_id")), f"demo · 지갑 {tx(me.get('wallet_address'))}"
    check("B-01", "로그인(demo)·내 정보", b01)

    def b02():
        r = httpx.post(f"{BASE}/api/v1/auth/login", json={"username": "demo", "password": "wrong-pass"}, timeout=10)
        return r.status_code == 401, f"HTTP {r.status_code}"
    check("B-02", "잘못된 비밀번호 거부", b02)

    def b03():
        c, u = signup("fcmain")
        ov = c.get("/api/v1/me/guard").json()
        pol = ov["wallet"]["policy"]
        STATE["u1"], STATE["u1_user"] = c, u
        return usdc(c) == 20.0 and pol["max_per_tx_usd"] == "1.00" and pol["require_approval_over_usd"] == "0.08", \
            f"{u['username']} · 20 USDC · 건당 $1.00 · 승인 $0.08 초과"
    check("B-03", "회원가입 → 보관 지갑·기본 정책·테스트 USDC 자동 지급", b03)

    def b04():
        r1 = httpx.get(f"{BASE}/api/v1/me/guard", timeout=10)
        r2 = httpx.get(f"{BASE}/api/v1/me/wallet", headers={"Authorization": "Bearer amk_invalid"}, timeout=10)
        return r1.status_code == 401 and r2.status_code == 401, f"무인증 {r1.status_code} · 잘못된 토큰 {r2.status_code}"
    check("B-04", "미인증·잘못된 토큰 접근 거부", b04)

    def b05():
        c = STATE["u1"]
        tok = c.post("/api/v1/me/tokens", json={"label": "기능 점검"}).json()["token"]
        me = httpx.get(f"{BASE}/api/v1/auth/me", headers={"Authorization": f"Bearer {tok}"}, timeout=10).json()
        listed = c.get("/api/v1/me/tokens").json()
        STATE["u1_token"] = tok
        return tok.startswith("amk_") and me["user"]["id"] == STATE["u1_user"]["id"] and len(listed) >= 1, \
            f"{tok[:8]}… · 목록 {len(listed)}개"
    check("B-05", "API 토큰 발급·Bearer 인증", b05)

    def b06():
        with httpx.Client(base_url=BASE, timeout=10) as c:  # browser-style cookie session
            c.post("/api/v1/auth/login", json={"username": "demo", "password": "demo1234"}).raise_for_status()
            before = c.get("/api/v1/auth/me").json()["user"]
            c.post("/api/v1/auth/logout")
            after = c.get("/api/v1/auth/me").json()["user"]
        return before is not None and after is None, "쿠키 세션 → 로그아웃 후 무효"
    check("B-06", "로그아웃(쿠키 세션 무효화)", b06)

    def b07():
        t, c = client(STATE["u1_token"]), STATE["u1"]
        before = c.get("/api/v1/me/guard").json()["wallet"]
        denied = []
        for method, path, body in (("PUT", "/api/v1/me/policy", {"max_per_tx_usd": "50.00"}),
                                   ("POST", "/api/v1/me/guard/policy/reset", {}),
                                   ("POST", "/api/v1/me/guard/freeze", {"frozen": True}),
                                   ("POST", "/api/v1/me/approvals/apr_feature_check/approve", {}),
                                   ("POST", "/api/v1/me/tokens", {"label": "권한 상승 시도"})):
            r = t.request(method, path, json=body)
            denied.append(r.status_code == 403 and "로그인한 사람만" in r.json().get("detail", ""))
        after = c.get("/api/v1/me/guard").json()["wallet"]
        read = t.get("/api/v1/me/guard").status_code
        return read == 200 and all(denied) and after["policy"] == before["policy"] and not after["frozen"], \
            f"조회 {read} · 정책 변경·초기화·동결·승인·토큰 발급 {sum(denied)}/{len(denied)}건 403 · 정책·동결 상태 그대로"
    check("B-07", "API 토큰: 정책 변경·승인·동결·토큰 발급 불가(사람 전용)", b07)

    def b08():
        tok = STATE["u1"].post("/api/v1/me/tokens", json={"label": "읽기 전용 점검", "scopes": ["read"],
                                                           "ttl_days": 7}).json()
        STATE["u1_ro_token"] = tok["token"]
        t = client(tok["token"])
        read = t.get("/api/v1/me/guard").status_code
        pay = t.post("/api/v1/me/calls", json={"agent_id": "translator-lite", "wait": True,
                                               "input": {"text": "읽기 전용", "target_lang": "en"}})
        chat = t.post("/api/v1/chat/sessions", json={"budget_usd": "0.10"}).status_code
        o = t.post("/v1/chat/completions", json={"model": "skill/translator-lite", "messages": [
            {"role": "user", "content": json.dumps({"text": "x", "target_lang": "en"})}]})
        code = (o.json().get("error") or {}).get("code")
        return tok["scopes"] == ["read"] and read == 200 and pay.status_code == 403 and \
            "결제(pay)" in pay.json().get("detail", "") and chat == 403 and o.status_code == 403 and \
            code == "insufficient_scope", f"scopes {tok['scopes']} · 조회 {read} · 결제 {pay.status_code} · 채팅 {chat} · OpenAI {o.status_code} {code}"
    check("B-08", "읽기 전용 토큰: 조회만, 결제 거부(REST·채팅·OpenAI)", b08)

    def b09():
        c = STATE["u1"]
        bad = [c.post("/api/v1/me/tokens", json={"label": "bad", **b}).status_code
               for b in ({"ttl_days": 0}, {"ttl_days": 400}, {"scopes": ["admin"]})]
        tok = c.post("/api/v1/me/tokens", json={"label": "만료·폐기 점검", "ttl_days": 1}).json()
        hours = (datetime.fromisoformat(tok["expires_at"]) - datetime.fromisoformat(tok["created_at"])).total_seconds() / 3600
        t = client(tok["token"])
        before = t.get("/api/v1/me/guard").status_code
        revoked = c.delete(f"/api/v1/me/tokens/{tok['id']}").json()
        after = t.get("/api/v1/me/guard").status_code
        listed = c.get("/api/v1/me/tokens").json()
        status = next((x["status"] for x in listed if x["id"] == tok["id"]), None)
        return bad == [400, 400, 400] and abs(hours - 24) < 0.1 and before == 200 and revoked["status"] == "revoked" \
            and after == 401 and status == "revoked" and all("token" not in x for x in listed), \
            f"잘못된 기간·권한 {bad} · 유효기간 {hours:.0f}시간 · 폐기 전 {before} → 후 {after} · 목록 '{status}' · 비밀값 미노출"
    check("B-09", "토큰 만료 기한·폐기(즉시 무효)", b09)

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
            forged == 403 and good == 200, f"쿠키 세션 · 헤더 없음 {none} · 위조 {forged} · 일치 {good}"
    check("B-10", "쿠키 세션: 사람 전용 작업에 CSRF 토큰 확인", b10)

    def b11():
        STATE["admin"] = adm = login("admin", "admin1234")
        anon = httpx.get(f"{BASE}/api/v1/ledger", timeout=10).status_code
        demo_run = STATE["demo"].post("/api/v1/settlements/run")
        tok_run = client(STATE["u1_token"]).post("/api/v1/settlements/run").status_code
        mine = STATE["demo"].get("/api/v1/ledger").json()
        me = adm.get("/api/v1/auth/me").json()
        full = adm.get("/api/v1/ledger").json()
        return anon == 401 and demo_run.status_code == 403 and "운영자" in demo_run.json().get("detail", "") and \
            tok_run == 403 and mine["scope"] == "own" and me["auth"]["admin"] is True and full["scope"] == "all", \
            f"비로그인 원장 {anon} · 일반 사용자 정산 {demo_run.status_code} · 토큰 정산 {tok_run} · " \
            f"demo 원장 '{mine['scope']}' {len(mine['providers'])}곳 · 운영자 원장 '{full['scope']}' {len(full['providers'])}곳"
    check("B-11", "운영자(admin) 권한: 정산 실행·전체 원장", b11)


# ====================================================================== C. 카탈로그·가격
def section_c() -> None:
    area("C. 카탈로그·가격표·견적")

    def c01():
        agents = httpx.get(f"{BASE}/api/v1/agents", timeout=10).json()
        cats = httpx.get(f"{BASE}/api/v1/categories", timeout=10).json()
        q = [a["id"] for a in httpx.get(f"{BASE}/api/v1/agents", params={"q": "번역"}, timeout=10).json()]
        by_price = httpx.get(f"{BASE}/api/v1/agents", params={"sort": "price"}, timeout=10).json()
        seeded = {"web-search", "translator", "translator-lite", "summarizer", "image-gen", "sketch-image", "word-stats",
                  "unit-converter"}
        return seeded <= {a["id"] for a in agents} and {"translator", "translator-lite"} <= set(q) and len(cats) >= 3 \
            and by_price, f"에이전트 {len(agents)}개(기본 8종 포함) · 카테고리 {len(cats)}개 · '번역' 검색 {q}"
    check("C-01", "카탈로그·검색·카테고리·정렬", c01)

    def quote(agent_id: str, input_: dict[str, Any]) -> dict[str, Any]:
        r = httpx.post(f"{BASE}/api/v1/agents/{agent_id}/quote", json={"input": input_}, timeout=10)
        r.raise_for_status()
        return r.json()

    def c02():
        d = httpx.get(f"{BASE}/api/v1/agents/image-gen", timeout=10).json()
        totals = [quote("image-gen", {"prompt": "x", "quality": q})["total"] for q in ("standard", "hd", "ultra")]
        return totals == ["0.044", "0.088", "1.32"] and d.get("input_schema"), f"등급별 {totals} (수수료 10% 포함)"
    check("C-02", "상세·등급형(tiered) 가격표", c02)

    def c03():
        q = quote("translator-lite", {"text": "안녕", "target_lang": "en"})
        return q["total"] == "0.0044", f"호출당 base {q['base']} + fee {q['fee']} = {q['total']}"
    check("C-03", "호출당(per_call) 견적", c03)

    def c04():
        q = quote("translator", {"text": "가" * 1500, "target_lang": "en"})
        return q["total"] == "0.022", f"1,500자 → {q.get('detail')} · {q['base']} + {q['fee']} = {q['total']}"
    check("C-04", "단위형(per_unit) 견적", c04)

    def c05():
        r = httpx.post(f"{BASE}/api/v1/agents/translator/quote", json={"input": {"target_lang": "en"}}, timeout=10)
        return r.status_code in (400, 422), f"필수 입력 누락 → HTTP {r.status_code}"
    check("C-05", "입력 스키마 검증", c05)


# ====================================================================== D. x402 HTTP 결제
def section_d() -> None:
    area("D. x402 HTTP 결제·스킬 실행")
    inp = {"text": "결제는 호출마다 정산됩니다", "target_lang": "en"}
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
    check("D-01", "미결제 호출 → 402 + PAYMENT-REQUIRED + Cart Mandate", d01)

    def d02():
        p = STATE["x402"]
        r = httpx.post(url, json={"input": inp}, headers={"X-HSP-Payment": p["payment_id"]}, timeout=30)
        return r.status_code == 402, f"결제 전 재호출 → 402 {r.json().get('error')}"
    check("D-02", "결제 전 재호출 거부", d02)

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
            f"외부 지갑 결제 → 200 · '{(b.get('result') or {}).get('translation', '')[:30]}' · tx {tx((b.get('receipt') or {}).get('tx_hash'))}"
    check("D-03", "외부 지갑 결제 → X-HSP-Payment 재호출 → 결과·영수증", d03)

    def d04():
        p = STATE["x402"]
        r = httpx.post(url, json={"input": inp}, headers={"X-HSP-Payment": p["payment_id"]}, timeout=30)
        return r.status_code == 200 and r.json()["invocation_id"] == p["result"]["invocation_id"], "같은 결제 → 같은 결과(재실행 없음)"
    check("D-04", "멱등 재호출", d04)

    def d05():
        p = STATE["x402"]
        r = httpx.post(url, json={"input": {**inp, "text": "다른 입력"}}, headers={"X-HSP-Payment": p["payment_id"]},
                       timeout=30)
        return r.status_code in (402, 409) and r.json().get("error") in ("input_mismatch", "unknown_payment"), \
            f"HTTP {r.status_code} {r.json().get('error')}"
    check("D-05", "결제를 다른 입력에 재사용 거부(입력 결합)", d05)

    def d06():
        r = httpx.post(url, json={"input": inp}, headers={"X-HSP-Payment": "pw_does_not_exist"}, timeout=30)
        return r.status_code == 402 and r.json().get("error") == "unknown_payment", f"HTTP {r.status_code} unknown_payment"
    check("D-06", "알 수 없는 결제 ID 거부", d06)

    def d07():
        c = STATE["u1"]
        r = call(c, "web-search", {"query": "스테이블코인 결제"})
        steps = list(dict.fromkeys(e["step"] for e in r.get("events") or []))
        rc = r.get("receipt") or {}
        st = flow_payment_status(rc.get("flow_id")) if rc.get("flow_id") else None
        return r["status"] == "succeeded" and steps[:1] == ["mandate"] and {"guard", "sign", "hsp", "result"} <= set(steps) \
            and st in SUCCESS, f"{' → '.join(steps)} · ${rc.get('amount')} · Gateway {st} · tx {tx(rc.get('tx_hash'))}"
    check("D-07", "보관 지갑 결제 호출(가드→서명→HSP→결과)", d07)

    skills = [("D-08", "웹 검색(tiered basic)", "web-search", {"query": "HashKey", "depth": "basic"},
               lambda r: f"{len(r.get('results') or [])}건"),
              ("D-09", "번역(per_unit, gemma4)", "translator", {"text": "안녕하세요, 반갑습니다", "target_lang": "en"},
               lambda r: str(r.get("translation"))[:30]),
              ("D-10", "라이트 번역(per_call)", "translator-lite", {"text": "고맙습니다", "target_lang": "ja"},
               lambda r: str(r.get("translation"))[:30]),
              ("D-11", "문서 요약(per_unit)", "summarizer",
               {"text": "HSP 는 가맹점이 Cart Mandate 를 만들고 지불자가 Payment Mandate 에 서명하면 게이트웨이가 "
                        "온체인 결제를 검증하고 실행하는 결제 플랫폼이다. 에이전트는 이 흐름으로 서로 소액 결제를 주고받는다."},
               lambda r: str(r.get("summary"))[:30]),
              ("D-12", "이미지 생성(표준 512px)", "image-gen", {"prompt": "노을 지는 바다", "quality": "standard"},
               lambda r: str(r.get("image_url"))[-28:]),
              ("D-13", "스케치 이미지", "sketch-image", {"prompt": "고양이"}, lambda r: str(r.get("image_url"))[-28:]),
              ("D-14", "업로드 Python 에이전트(단어 통계)", "word-stats", {"text": "에이전트가 에이전트에게 결제합니다"},
               lambda r: f"단어 {r.get('words')}개"),
              ("D-15", "등록 HTTP 에이전트(단위 변환, HMAC)", "unit-converter", {"value": 100, "from": "km", "to": "mi"},
               lambda r: f"100km = {r.get('result')}mi")]
    for cid, name, agent_id, input_, show in skills:
        def run_skill(agent_id=agent_id, input_=input_, show=show):
            r = call(STATE["u1"], agent_id, input_)
            return r["status"] == "succeeded", f"{show(r.get('result') or {})} · ${(r.get('receipt') or {}).get('amount')}"
        check(cid, f"스킬 실행: {name}", run_skill)


# ====================================================================== E. 지출 정책 가드
def section_e() -> None:
    area("E. 지출 정책 가드(대화형 에이전트 내장)")
    STATE["u2"], STATE["u2_user"] = signup("fcguard")
    c = STATE["u2"]
    lite = {"text": "가드 점검", "target_lang": "en"}

    def e01():
        ov = c.get("/api/v1/me/guard").json()
        return ov["embedded"] and len(ov["rules"]) == 23 and [m["name"] for m in ov["merchants"]] == ["Agent Market"] \
            and ov["wallet"]["policy"] == ov["default_policy"], \
            f"규칙 {len(ov['rules'])}개 · 가맹점 디렉터리 {[m['name'] for m in ov['merchants']]} · 기본 정책 적용"
    check("E-01", "가드 개요(정책·규칙·가맹점 디렉터리)", e01)

    def e02():
        r = call(c, "translator-lite", lite)
        d = c.get(f"/api/v1/me/decisions/{r['decision']['decision_id']}").json() if r.get("decision") else \
            c.get("/api/v1/me/decisions", params={"result": "allow", "limit": 1}).json()[0]
        passed = sum(1 for x in d.get("checks") or [] if x["ok"])
        return r["status"] == "succeeded" and d["result"] == "allow" and bool(d.get("signature")) and d["channel"] == "web", \
            f"허용 · 검사 {passed}/{len(d.get('checks') or [])} 통과 · 서명 {tx(d.get('signature'))} · 채널 {d['channel_label']}"
    check("E-02", "정책 통과 → 서명·실행(결정 기록)", e02)

    def e03():
        r = call(c, "image-gen", {"prompt": "포스터", "quality": "ultra"})
        d = r.get("decision") or {}
        return r["status"] == "blocked" and "PER_TX_LIMIT" in codes(d) and d.get("signature") is None, \
            f"$1.32 > 건당 $1.00 → {sorted(codes(d))} · 서명 없음"
    check("E-03", "건당 한도 초과 → 서명 단계 차단", e03)

    def e04():
        job = start(c, "image-gen", {"prompt": "밤하늘", "quality": "hd"})
        ev = wait_approval(c, job["id"])
        if not ev:
            return False, "승인 대기 이벤트 없음"
        pend = c.get("/api/v1/me/approvals").json()
        ok_pending = any(a["id"] == ev["approval_id"] for a in pend)
        d = c.post(f"/api/v1/me/approvals/{ev['approval_id']}/approve", json={"note": "점검 승인"}).json()
        done = wait_job(c, job["id"])
        STATE["approved_id"] = ev["approval_id"]
        return ok_pending and d.get("execution_status") == "executed" and done["status"] == "succeeded", \
            f"$0.088 > 승인 기준 $0.08 → 승인 대기 → 사람 승인 → 실행 tx {tx(d.get('tx_hash'))} → 결과 수신"
    check("E-04", "승인 기준 초과 → 사람 승인 → 서명·실행", e04)

    def e05():
        job = start(c, "image-gen", {"prompt": "등대", "quality": "hd"})
        ev = wait_approval(c, job["id"])
        if not ev:
            return False, "승인 대기 이벤트 없음"
        d = c.post(f"/api/v1/me/approvals/{ev['approval_id']}/reject", json={"note": "점검 거절"}).json()
        done = wait_job(c, job["id"])
        again = c.post(f"/api/v1/me/approvals/{ev['approval_id']}/approve", json={})
        STATE["rejected_id"] = ev["approval_id"]
        return d.get("execution_status") == "rejected" and done["status"] == "blocked" and again.status_code == 409, \
            f"거절 → 호출 {done['status']} · 서명 없음 · 재승인 시도 HTTP {again.status_code}"
    check("E-05", "사람 거절 → 서명 없음·재승인 불가", e05)

    def e06():
        r = call(c, "image-gen", {"prompt": "나중에 승인", "quality": "hd"})  # wait=true: returns without waiting
        did = (r.get("decision") or {}).get("decision_id")
        pend = [a for a in c.get("/api/v1/me/approvals").json() if a["decision_id"] == did]
        rej = c.post(f"/api/v1/me/approvals/{pend[0]['id']}/reject", json={"note": "점검 정리"}) if pend else None
        return r["status"] == "approval_pending" and bool(pend) and rej is not None and rej.status_code == 200, \
            "동기 호출 → approval_pending 즉시 반환 · 승인 요청은 대기로 유지(나중에 승인·거절 가능) → 거절로 정리"
    check("E-06", "동기 호출의 승인 대기 → 승인 요청 유지(나중에 처리)", e06)

    def e07():
        s = c.post("/api/v1/chat/sessions", json={"title": "예산 점검", "budget_usd": "0.05"}).json()
        r1 = call(c, "image-gen", {"prompt": "산"}, scope_id=s["scope_id"])
        r2 = call(c, "image-gen", {"prompt": "바다"}, scope_id=s["scope_id"])
        return r1["status"] == "succeeded" and "SCOPE_BUDGET" in codes(r2.get("decision")), \
            f"세션 예산 $0.05: 1회 $0.044 허용 → 2회 {sorted(codes(r2.get('decision')))}"
    check("E-07", "대화별 세션 예산(scope) 초과 차단", e07)

    def policy_case(update: dict[str, Any], agent_id: str, input_: dict[str, Any], expect: str) -> tuple[bool, str]:
        w = c.put("/api/v1/me/policy", json=update)
        r = call(c, agent_id, input_)
        c.post("/api/v1/me/guard/policy/reset")
        return w.status_code == 200 and expect in codes(r.get("decision")), f"{update} → {sorted(codes(r.get('decision')))}"

    check("E-08", "정책 변경 즉시 반영(건당 한도 $0.001)",
          lambda: policy_case({"max_per_tx_usd": "0.001"}, "translator-lite", lite, "PER_TX_LIMIT"))
    check("E-09", "허용 가맹점 제거 → 수신자 차단",
          lambda: policy_case({"allowed_merchants": []}, "translator-lite", lite, "RECIPIENT_NOT_ALLOWED"))
    check("E-10", "일일 한도(24시간 누적) 초과 차단",
          lambda: policy_case({"daily_limit_usd": "0.005"}, "translator-lite", lite, "DAILY_LIMIT"))

    def e11():
        call(c, "translator-lite", lite)  # one executed payment inside the window
        return policy_case({"velocity_max_tx": 1, "velocity_window_sec": 120}, "translator-lite", lite, "VELOCITY")
    check("E-11", "결제 빈도(velocity) 초과 차단", e11)

    check("E-12", "허용 토큰 정책(카트에 없는 토큰만 허용 → 차단)",
          lambda: policy_case({"allowed_tokens": ["HSK"]}, "translator-lite", lite, "TOKEN_NOT_ALLOWED"))

    def e13():
        c.put("/api/v1/me/policy", json={"require_approval_over_usd": None})
        r = call(c, "image-gen", {"prompt": "승인 해제", "quality": "hd"})
        c.post("/api/v1/me/guard/policy/reset")
        return r["status"] == "succeeded", f"승인 기준 해제(null) → HD $0.088 자동 허용 · {r['status']}"
    check("E-13", "선택 한도 해제(null) → 자동 허용", e13)

    def e14():
        c.post("/api/v1/me/guard/freeze", json={"frozen": True})
        r1 = call(c, "translator-lite", lite)
        c.post("/api/v1/me/guard/freeze", json={"frozen": False})
        r2 = call(c, "translator-lite", lite)
        return "WALLET_FROZEN" in codes(r1.get("decision")) and r2["status"] == "succeeded", \
            f"동결 → {sorted(codes(r1.get('decision')))} · 해제 → {r2['status']}"
    check("E-14", "킬 스위치(지갑 동결·해제)", e14)

    def e15():
        a = c.put("/api/v1/me/policy", json={"daily_limit_usd": "-1"}).status_code
        b = c.put("/api/v1/me/policy", json={"velocity_max_tx": 0}).status_code
        e = c.put("/api/v1/me/policy", json={}).status_code
        reset = c.post("/api/v1/me/guard/policy/reset").json()["policy"]
        return (a, b, e) == (400, 400, 400) and reset == c.get("/api/v1/me/guard").json()["default_policy"], \
            f"음수 {a} · 0건 {b} · 빈 요청 {e} → 기본값 복원 OK"
    check("E-15", "잘못된 정책 값 거부·기본값 복원", e15)

    def e16():
        deny = c.get("/api/v1/me/decisions", params={"result": "deny"}).json()
        web = c.get("/api/v1/me/decisions", params={"channel": "web"}).json()
        d = c.get(f"/api/v1/me/decisions/{deny[0]['decision_id']}").json()
        return len(deny) >= 6 and all(x["channel"] == "web" for x in web) and len(d["checks"]) >= 15 and \
            d["signature"] is None, f"차단 {len(deny)}건 · 상세 검사 항목 {len(d['checks'])}개 · 채널 필터"
    check("E-16", "결정 로그·필터·상세(검사 항목)", e16)

    def e17():
        allr = {a["id"]: a for a in c.get("/api/v1/me/approvals", params={"status": "all"}).json()}
        a, r = allr.get(STATE.get("approved_id")), allr.get(STATE.get("rejected_id"))
        me = STATE["u2_user"]["username"]
        return bool(a and r) and a["status"] == "approved" and r["status"] == "rejected" and a["decided_by"] == me, \
            f"승인·거절 이력 {len(allr)}건 · 처리자 {me}"
    check("E-17", "승인 이력·처리자 기록", e17)

    def e18():
        st = c.get("/api/v1/me/guard").json()["stats"]
        ok = st["allowed"] + st["approvals"] + st["blocked"] == st["decisions"] and st["approved"] >= 1 and \
            st["approval_requests"] >= 3 and st["violation_codes"]
        return ok, f"결정 {st['decisions']} = 허용 {st['allowed']} + 승인 필요 {st['approvals']} + 차단 {st['blocked']} · " \
                   f"위반 코드 {len(st['violation_codes'])}종 · 집행 ${st['spent_usd']}"
    check("E-18", "가드 집계(분포·위반 코드·채널)", e18)

    def e19():
        own = c.get("/api/v1/me/decisions", params={"limit": 1}).json()[0]["decision_id"]
        other = STATE["u1"].get(f"/api/v1/me/decisions/{own}")
        appr = STATE["u1"].post(f"/api/v1/me/approvals/{STATE.get('approved_id')}/approve", json={})
        return other.status_code == 404 and appr.status_code == 404, f"다른 사용자 결정 조회 {other.status_code} · 승인 {appr.status_code}"
    check("E-19", "사용자 간 격리(타인 결정·승인 접근 불가)", e19)


# ====================================================================== F. 환불·정산
def section_f() -> None:
    area("F. 환불·미수령 정리·공급자 정산")
    prov = login("provider", "provider1234")
    STATE["prov"] = prov

    def f01():
        code = ("def run(input):\n    if input.get('fail'):\n        raise RuntimeError('provider bug')\n"
                "    n = int(input.get('n', 10))\n    a, b = 0, 1\n    out = []\n    for _ in range(min(n, 30)):\n"
                "        out.append(a)\n        a, b = b, a + b\n    return {'fibonacci': out}\n")
        reg = prov.post("/api/v1/agents", json={"kind": "python", "name": f"피보나치 점검 {secrets.token_hex(2)}",
                                                "summary": "점검용 업로드 에이전트", "category": "데이터",
                                                "pricing": {"model": "per_call", "price": "0.003"}, "code": code,
                                                "sample_input": {"n": 5}})
        if reg.status_code != 201:
            return False, f"등록 실패 {reg.status_code} {reg.text[:120]}"
        aid = reg.json()["agent"]["id"]
        STATE["py_agent"] = aid
        r = call(STATE["u1"], aid, {"fail": True})
        rf = r.get("refund") or {}
        return r["status"] == "agent_failed" and rf.get("status") == "executed" and bool(rf.get("tx_hash")), \
            f"실행 실패 → 원거래 검증 후 treasury 환불 ${rf.get('amount')} · tx {tx(rf.get('tx_hash'))}"
    check("F-01", "실행 실패 → 자동 온체인 환불", f01)

    def f02():
        r = httpx.post(f"{BASE}/api/v1/agents/translator-lite/invoke",
                       json={"input": {"text": "결과를 안 받아가는 호출", "target_lang": "en"}}, timeout=30).json()
        flow_id, inv = r["accepts"][0]["extra"]["flow_id"], r["invocation_id"]
        dev_wallet_pay(flow_id)
        st = wait_flow_paid(flow_id)
        time.sleep(1.5)  # webhook / poll marks the paywall order paid
        out = httpx.post(f"{BASE}/api/v1/admin/sweep-unredeemed", params={"older_than_sec": 0}, timeout=120).json()
        mine = next((x for x in out.get("refunded") or [] if x["invocation_id"] == inv), None)
        rf = (mine or {}).get("refund") or {}
        return st in SUCCESS and rf.get("status") == "executed", \
            f"결제 {st} · 결과 미수령 → 환불 {rf.get('status')} tx {tx(rf.get('tx_hash'))}"
    check("F-02", "결제 후 결과 미수령 → 자동 환불(sweeper)", f02)

    def f03():
        res = (STATE.get("admin") or login("admin", "admin1234")).post("/api/v1/settlements/run").json()
        ex = [s for s in res if s.get("status") == "executed"]
        return bool(ex) and all(s.get("tx_hash") for s in ex), \
            "; ".join(f"{s['provider_name']} ${s['amount']}" for s in ex[:4]) + (" …" if len(ex) > 4 else "")
    check("F-03", "공급자 정산(운영자 실행, treasury → 공급자 지급 주소, 가드 검사)", f03)

    def f04():
        led = (STATE.get("admin") or login("admin", "admin1234")).get("/api/v1/ledger").json()
        settled = [s for s in led.get("settlements") or [] if s.get("status") == "executed"]
        own = prov.get("/api/v1/ledger").json()
        ids = {p["provider_id"] for p in own["providers"]}
        return led.get("scope") == "all" and bool(led.get("providers")) and bool(settled) and own["scope"] == "own" \
            and len(own["providers"]) < len(led["providers"]) and all(s["provider_id"] in ids for s in own["settlements"]), \
            f"운영자 전체: 공급자 {len(led['providers'])}곳 · 정산 {len(settled)}건 / 공급자 본인: {len(own['providers'])}곳"
    check("F-04", "원장(gross·fee·net)·정산 내역(운영자 전체 · 공급자 본인 것만)", f04)

    def f05():
        d = prov.get("/api/v1/provider/dashboard").json()
        return any(a["id"] == "word-stats" for a in d["agents"]), f"내 에이전트 {len(d['agents'])}개"
    check("F-05", "공급자 대시보드", f05)


# ====================================================================== G. 에이전트 등록
def section_g() -> None:
    area("G. 에이전트 등록(Python 코드·HTTP API)")
    prov = STATE["prov"]

    def g01():
        t = httpx.get(f"{BASE}/api/v1/agents-template/python", timeout=10).json()
        return "def run" in t["code"] and t["limits"]["network"] is False, f"허용 모듈 {len(t['allowed_modules'])}개 · CPU {t['limits']['cpu_seconds']}s"
    check("G-01", "Python 템플릿·제한 정보", g01)

    def g02():
        r = prov.post("/api/v1/agents/test-code", json={"code": "def run(input):\n    return {'echo': input.get('x')}\n",
                                                        "input": {"x": 7}}).json()
        return r.get("ok") and (r.get("result") or {}).get("echo") == 7, f"샌드박스 {r.get('sandbox')} · {r.get('duration_ms')} ms"
    check("G-02", "샌드박스 테스트 실행", g02)

    def g03():
        r = prov.post("/api/v1/agents/test-code", json={"code": "import os\ndef run(input):\n    return os.listdir('/')\n",
                                                        "input": {}}).json()
        net = prov.post("/api/v1/agents/test-code", json={"code": "import socket\ndef run(input):\n    return 1\n",
                                                          "input": {}}).json()
        return r.get("ok") is False and net.get("ok") is False, f"import os → {r.get('issues') or r.get('error')}"
    check("G-03", "위험 코드 거부(os·socket)", g03)

    def g04():
        aid = STATE.get("py_agent")
        if not aid:
            return False, "F-01 에서 등록한 에이전트 없음"
        listed = any(a["id"] == aid for a in httpx.get(f"{BASE}/api/v1/agents", timeout=10).json())
        r = call(STATE["u1"], aid, {"n": 8})
        return listed and r["status"] == "succeeded", f"마켓 노출 · 유료 호출 {(r.get('result') or {}).get('fibonacci')}"
    check("G-04", "Python 에이전트 등록 → 마켓 노출 → 유료 호출", g04)

    def g05():
        reg = prov.post("/api/v1/agents", json={
            "kind": "http", "name": f"단위 변환 점검 {secrets.token_hex(2)}", "summary": "점검용 HTTP 에이전트",
            "category": "유틸리티", "pricing": {"model": "per_call", "price": "0.002"},
            "endpoint": f"{BASE}/examples/agents/unit-convert", "endpoint_secret": "demo-endpoint-secret",
            "sample_input": {"value": 1, "from": "kg", "to": "lb"},
            "input_schema": {"type": "object", "required": ["value", "from", "to"],
                             "properties": {"value": {"type": "number"}, "from": {"type": "string"}, "to": {"type": "string"}}}})
        if reg.status_code != 201:
            return False, f"등록 실패 {reg.status_code} {reg.text[:120]}"
        aid = reg.json()["agent"]["id"]
        STATE["http_agent"] = aid
        r = call(STATE["u1"], aid, {"value": 10, "from": "kg", "to": "lb"})
        return r["status"] == "succeeded", f"헬스체크 통과 · 10kg = {(r.get('result') or {}).get('result')}lb"
    check("G-05", "HTTP 에이전트 등록(헬스체크) → 유료 호출(HMAC 서명)", g05)

    def g06():
        r = httpx.post(f"{BASE}/examples/agents/unit-convert", json={"input": {"value": 1, "from": "m", "to": "cm"}}, timeout=10)
        return r.status_code == 401, f"서명 없는 요청 → HTTP {r.status_code}"
    check("G-06", "공급자 쪽 HMAC 서명 검증", g06)

    def g07():
        aid = STATE.get("http_agent")
        off = prov.patch(f"/api/v1/agents/{aid}", json={"status": "disabled"})
        inv = httpx.post(f"{BASE}/api/v1/agents/{aid}/invoke", json={"input": {"value": 1, "from": "m", "to": "cm"}}, timeout=10)
        on = prov.patch(f"/api/v1/agents/{aid}", json={"status": "active", "pricing": {"model": "per_call", "price": "0.003"}})
        other = STATE["u1"].patch(f"/api/v1/agents/{aid}", json={"status": "disabled"})
        return off.status_code == 200 and inv.status_code == 409 and on.status_code == 200 and other.status_code == 403, \
            f"비활성 → 호출 {inv.status_code} · 재활성·가격 변경 {on.status_code} · 타인 수정 {other.status_code}"
    check("G-07", "에이전트 수정(비활성화·가격·소유자 권한)", g07)


# ====================================================================== H. MCP
def section_h() -> None:
    area("H. MCP(Streamable HTTP /mcp, MandatePay 확장)")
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
            out["search"] = await c.call_tool("market_search", {"query": "번역"})
            out["info"] = await c.call_tool("market_agent_info", {"agent_id": "image-gen"})
            out["quote"] = await c.call_tool("market_quote", {"agent_id": "translator-lite",
                                                              "input": {"text": "안녕", "target_lang": "en"}})
            out["paid"] = await c.call_tool("skill_translator_lite", {"text": "에이전트가 에이전트에게 결제합니다",
                                                                      "target_lang": "en"})
            out["steps"] = list(dict.fromkeys(steps))
            out["hd"] = await c.call_tool("skill_image_gen", {"prompt": "달", "quality": "hd"})
        return out

    native = check("H-00", "MCP 세션(native 클라이언트) 실행", lambda: _wrap(h_native()))
    n = native or {}

    def h01():
        ext = n.get("ext") or {}
        return bool(ext) and "native" in json.dumps(ext), f"capabilities.extensions['{mp.IDENTIFIER}'] = {json.dumps(ext, ensure_ascii=False)[:90]}"
    check("H-01", "initialize 확장 협상", h01)

    def h02():
        tools = n.get("tools") or {}
        skills = [t for name, t in tools.items() if name.startswith("skill_")]
        priced = [t for t in skills if ((t.meta or {}).get(mp.META_PRICING) or {}).get("priceList")]
        hidden = not ({"wallet_status", "market_install"} & set(tools))
        return len(skills) >= 8 and len(priced) == len(skills) and hidden, \
            f"유료 skill_* {len(skills)}개(모두 _meta 가격표) · 익명에는 위임 전용 도구 숨김"
    check("H-02", "tools/list 가격표(_meta)·도구 노출 제어", h02)

    def h03():
        texts = [((n.get(k).content or [None])[0]).text for k in ("search", "info", "quote")]
        return all(texts) and "0.0044" in texts[2], "market_search · market_agent_info · market_quote(0.0044)"
    check("H-03", "무료 도구(검색·정보·견적)", h03)

    def h04():
        r = n.get("paid")
        rc = (r.meta or {}).get(mp.META_RECEIPT) or {}
        return not r.is_error and bool(rc.get("txHash")), \
            f"payment-required → 자기 키 서명(EIP-712) → 서버 중계 → {r.content[0].text[:30]} · ${rc.get('amountUsd')} · {'→'.join(n.get('steps') or [])}"
    check("H-04", "native 결제(자기 지갑·로컬 정책) → 결과·영수증", h04)

    def h05():
        r = n.get("hd")
        return r.is_error and (r.structured_content or {}).get("error") == mp.Codes.POLICY_BLOCKED, \
            "$0.088 > 로컬 정책 $0.05 → spend_policy_blocked(서명 없음)"
    check("H-05", "native 로컬 정책 위반 → 서명 안 함", h05)

    async def h06():
        from mcp import Client

        payer = await local_payer("0.05")
        async with Client(f"{BASE}/mcp") as c:
            args = {"text": "x402 호환 확인", "target_lang": "en"}
            r1 = await c.call_tool("skill_translator_lite", args)
            req = r1.structured_content or {}
            paid = await payer.pay(req, call=None, emit=None)
            r2 = await c.call_tool("skill_translator_lite", args, meta={mp.X402_META_PAYMENT: paid.payload})
        rc = (r2.meta or {}).get(mp.META_RECEIPT) or {}
        return r1.is_error and req.get("x402Version") == 2 and not r2.is_error and bool(rc.get("txHash")), \
            f"isError PaymentRequired(x402 v2, {req.get('accepts', [{}])[0].get('scheme')}) → _meta['x402/payment'] 재호출 → tx {tx(rc.get('txHash'))}"
    check("H-06", "x402 모드(확장 없는 클라이언트) 결제·재호출", h06)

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
            out["paid"] = await c.call_tool("skill_summarizer", {"text": "에이전트 결제는 MCP 호출 안에서 처리된다. " * 4})
            hd = await c.call_tool("skill_image_gen", {"prompt": "등대", "quality": "hd"})
            out["hd"] = hd
            st = (hd.meta or {}).get(mp.META_STATUS) or {}
            out["status"] = st
            if st.get("approvalId"):
                ok = STATE["u1"].post(f"/api/v1/me/approvals/{st['approvalId']}/approve", json={"note": "MCP 점검"}).json()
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

    d = check("H-07", "위임(delegated) 세션: Bearer 토큰 → 위임 도구 노출", lambda: _wrap(h_delegated(), lambda o: (
        o["delegated_tools"], "wallet_status·spending_report·pending_approvals·market_install"))) or {}

    def h08():
        w = d.get("wallet") or {}
        return w.get("policy", {}).get("max_per_tx_usd") == "1.00", f"잔액·24h 지출·정책 조회 (건당 ${w.get('policy', {}).get('max_per_tx_usd')})"
    check("H-08", "wallet_status(가드 정책 조회)", h08)

    def h09():
        r = d.get("paid")
        rc = (r.meta or {}).get(mp.META_RECEIPT) or {} if r else {}
        return bool(d.get("installed")) and r is not None and not r.is_error and bool(rc.get("txHash")), \
            f"market_install → skill_summarizer 추가(list_changed) → 위임 결제 ${rc.get('amountUsd')}"
    check("H-09", "스킬 설치 → 위임 결제 호출", h09)

    def h10():
        st, res = d.get("status") or {}, d.get("resumed")
        rc = ((res.meta or {}).get(mp.META_RECEIPT) or {}) if res else {}
        has_img = res is not None and any(getattr(x, "type", "") == "image" for x in res.content or [])
        return "/chat/guard?approval=" in str(st.get("approvalUrl")) and bool(rc.get("txHash")) and has_img, \
            f"approval_required → 승인 링크 {str(st.get('approvalUrl'))[-38:]} → 사람 승인 → payment_status 재개 → 이미지+영수증"
    check("H-10", "위임 승인 흐름(승인 링크 → payment_status 재개)", h10)

    def h11():
        rep = d.get("report") or {}
        return bool(rep.get("calls")) and isinstance(d.get("pending"), list), f"최근 결제 {len(rep.get('calls') or [])}건 · 승인 대기 {len(d.get('pending') or [])}건"
    check("H-11", "spending_report·pending_approvals", h11)

    async def h12():
        from mcp import ClientSession
        from mcp.client.stdio import StdioServerParameters, stdio_client

        params = StdioServerParameters(command=sys.executable, args=["-m", "agent_market.mcp_server"],
                                       env={**os.environ, "AGENT_MARKET_URL": BASE, "AGENT_MARKET_TOKEN": STATE["u1_token"]})
        async with stdio_client(params) as (read, write), ClientSession(read, write) as session:
            await session.initialize()
            names = [t.name for t in (await session.list_tools()).tools]
            r = await session.call_tool("skill_translator_lite", {"text": "stdio 프록시", "target_lang": "en"})
        rc = (r.meta or {}).get(mp.META_RECEIPT) or {}
        return "market_call" in names and not r.is_error and bool(rc.get("txHash")), \
            f"stdio → /mcp 프록시 · 도구 {len(names)}개 · 위임 결제 tx {tx(rc.get('txHash'))}"
    check("H-12", "Claude Desktop용 stdio 프록시", h12)

    async def h13():
        async with bearer_mcp(STATE["u1_ro_token"]) as c:
            names = {t.name for t in (await c.list_tools()).tools}
            ws = await c.call_tool("wallet_status", {})
            paid = await c.call_tool("skill_translator_lite", {"text": "읽기 전용 토큰", "target_lang": "en"})
            inst = await c.call_tool("market_install", {"agent_id": "summarizer"})
        pol = json.loads(ws.content[0].text).get("policy") or {}
        req = paid.structured_content or {}
        return "wallet_status" in names and pol.get("max_per_tx_usd") == "1.00" and paid.is_error and \
            req.get("x402Version") == 2 and "결제(pay)" in inst.content[0].text, \
            "wallet_status 조회 가능 · 유료 스킬은 위임 결제 없이 PaymentRequired(x402) · market_install 거부"
    check("H-13", "읽기 전용 토큰(MCP): 조회만, 위임 결제 없음", h13)


def _wrap(coro: Any, judge: Callable[[dict[str, Any]], tuple[bool, str]] | None = None) -> Any:
    async def run():
        out = await coro
        ok, detail = judge(out) if judge else (True, "")
        return ok, detail, out
    return run()


# ====================================================================== I. OpenAI 호환 API
def section_i(no_llm: bool) -> None:
    area("I. OpenAI 호환 API(/v1, MandatePay API 바인딩)")
    from hspkit.mandatepay import spec as mp

    body = {"model": "skill/translator-lite", "messages": [{"role": "user", "content": json.dumps(
        {"text": "결제는 표준을 따릅니다", "target_lang": "en"}, ensure_ascii=False)}]}

    def i01():
        models = httpx.get(f"{BASE}/v1/models", timeout=10).json()["data"]
        one = httpx.get(f"{BASE}/v1/models/skill/web-search", timeout=10).json()
        priced = [m for m in models if (m.get(mp.OPENAI_FIELD) or {}).get("pricing")]
        return len(models) >= 9 and one["id"] == "skill/web-search" and len(priced) == len(models) - 1, \
            f"모델 {len(models)}개(agent-market/auto + skill/* {len(models) - 1}) · 가격 확장 {len(priced)}개"
    check("I-01", "GET /v1/models(가격 확장)", i01)

    def i02():
        r = httpx.post(f"{BASE}/v1/chat/completions", json=body, timeout=60)
        req = json.loads(base64.b64decode(r.headers.get(mp.HEADER_REQUIRED, "e30=")))
        return r.status_code == 402 and req.get("x402Version") == 2 and r.json().get("error", {}).get("code"), \
            f"402 · PAYMENT-REQUIRED(x402 v2 {req.get('accepts', [{}])[0].get('scheme')}) · OpenAI 오류 객체"
    check("I-02", "토큰 없이 호출 → HTTP 402 + PAYMENT-REQUIRED", i02)

    async def i03():
        from hspkit.mandatepay.openai_binding import MandatePayTransport

        payer = await local_payer("0.05")
        async with httpx.AsyncClient(transport=MandatePayTransport(payer), timeout=120) as http:
            r = await http.post(f"{BASE}/v1/chat/completions", json=body)
        settle = json.loads(base64.b64decode(r.headers.get(mp.HEADER_RESPONSE, "e30=")))
        rc = ((r.json().get(mp.OPENAI_FIELD) or {}).get("receipts") or [{}])[0] if r.status_code == 200 else {}
        return r.status_code == 200 and settle.get("success") is True and bool(rc.get("txHash")), \
            f"402 → 결제 → PAYMENT-SIGNATURE 재요청 → 200 · PAYMENT-RESPONSE success · tx {tx(rc.get('txHash'))}"
    check("I-03", "MandatePayTransport(자기 지갑) 자동 결제·재요청", i03)

    def i04():
        r = client(STATE["u1_token"]).post("/v1/chat/completions", json=body)
        j = r.json()
        rc = ((j.get(mp.OPENAI_FIELD) or {}).get("receipts") or [{}])[0]
        return r.status_code == 200 and j["object"] == "chat.completion" and bool(rc.get("txHash")), \
            f"Bearer → 위임 결제 → '{j['choices'][0]['message']['content'][:30]}' · ${rc.get('amountUsd')}"
    check("I-04", "Bearer 토큰 위임 결제", i04)

    def i05():
        ultra = {"model": "skill/image-gen", "messages": [{"role": "user", "content": json.dumps(
            {"prompt": "포스터", "quality": "ultra"}, ensure_ascii=False)}]}
        r = client(STATE["u1_token"]).post("/v1/chat/completions", json=ultra)
        e = r.json().get("error") or {}
        dec = json.dumps(r.json(), ensure_ascii=False)
        return r.status_code == 403 and "PER_TX_LIMIT" in dec, f"HTTP {r.status_code} · {e.get('code')} · 결정 포함"
    check("I-05", "가드 차단 → 403 오류 객체(결정 포함)", i05)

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
    check("I-06", "공식 OpenAI Python SDK 호환", i06)

    def i07():
        chunks, done = 0, False
        with client(STATE["u1_token"]).stream("POST", "/v1/chat/completions", json={**body, "stream": True}) as r:
            for line in r.iter_lines():
                if line.startswith("data: "):
                    if line.strip() == "data: [DONE]":
                        done = True
                    else:
                        chunks += 1
        return chunks >= 2 and done, f"SSE chat.completion.chunk {chunks}개 + [DONE]"
    check("I-07", "스킬 모델 스트리밍(SSE)", i07)

    def i08():
        r = httpx.post(f"{BASE}/v1/chat/completions", json={"model": "agent-market/auto", "messages": [
            {"role": "user", "content": "안녕"}]}, timeout=30)
        return r.status_code == 401, f"토큰 없음 → HTTP {r.status_code}"
    check("I-08", "에이전트 모델은 인증 필요", i08)

    def i09():
        events, answer, summary = [], "", None
        req = {"model": "agent-market/auto", "stream": True, "mandatepay": {"budget_usd": "0.30"},
               "messages": [{"role": "user", "content": "'좋은 하루 보내세요'를 영어로 번역해줘"}]}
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
        return {"mcp", "tool_call", "tool_result"} <= set(events) and bool(answer) and summary is not None, \
            f"이벤트 {len(events)}개 · 결제 ${(summary or {}).get('totalUsd')} · '{answer[:40]}'"
    check("I-09", "agent-market/auto 스트리밍(gemma4 → MCP 구매)", i09, skip="--no-llm" if no_llm else None)


# ====================================================================== J. 대화형 에이전트
def section_j(no_llm: bool) -> None:
    area("J. 대화형 에이전트(채팅·가드 연동)")
    c = STATE["demo"]
    llm_skip = "--no-llm" if no_llm else None

    def j01():
        s = c.post("/api/v1/chat/sessions", json={"title": "기능 점검", "budget_usd": "0.50"}).json()
        listed = any(x["id"] == s["id"] for x in c.get("/api/v1/chat/sessions").json())
        got = c.get(f"/api/v1/chat/sessions/{s['id']}").json()
        STATE["session"] = s
        return listed and got["budget"]["limit_usd"] == "0.50" and s["scope_id"] == f"chat:{s['id']}", \
            f"세션 예산 $0.50 → 가드 scope {s['scope_id']}"
    check("J-01", "대화 세션 생성·조회(세션 예산 scope)", j01)

    def j02():
        s = STATE["session"]
        run = c.post(f"/api/v1/chat/sessions/{s['id']}/messages", json={"text": "'안녕하세요'를 영어로 번역해줘"}).json()
        r = wait_run(c, run["run_id"])
        STATE["run"] = run
        types = [e["type"] for e in r["events"]]
        res = [e for e in r["events"] if e["type"] == "tool_result"]
        mcp_methods = {e.get("method") for e in r["events"] if e["type"] == "mcp"}
        return {"initialize", "tools/list", "tools/call"} <= mcp_methods and res and res[0]["status"] == "succeeded" \
            and "spend" in types and "budget" in types, \
            f"{r.get('mode') or '-'} · MCP {sorted(m for m in mcp_methods if m)} · {res[0].get('title') if res else '-'} " \
            f"${((res[0].get('receipt') or {}) if res else {}).get('amountUsd')} · '{answer_of(r)[:30]}'"
    check("J-02", "대화 실행 → 스킬 구매(MCP·MandatePay)·답변", j02, skip=llm_skip)

    def j03():
        run = STATE.get("run")
        if not run:
            return False, "J-02 실행 없음"
        full = c.get(f"/api/v1/chat/runs/{run['run_id']}").json()
        part = c.get(f"/api/v1/chat/runs/{run['run_id']}", params={"after": 5}).json()
        return len(part["events"]) == max(0, len(full["events"]) - 5), f"이벤트 {len(full['events'])}개 · after=5 → {len(part['events'])}개"
    check("J-03", "실행 이벤트 폴링(재접속용)", j03, skip=llm_skip)

    def j04():
        msgs = c.get(f"/api/v1/chat/sessions/{STATE['session']['id']}").json()["messages"]
        roles = [m["role"] for m in msgs]
        return "user" in roles and "assistant" in roles, f"저장된 메시지 {len(msgs)}개(대화·도구·MCP·LLM 기록)"
    check("J-04", "대화 기록 저장·재생", j04, skip=llm_skip)

    def j05():
        s = STATE["session"]
        run = c.post(f"/api/v1/chat/sessions/{s['id']}/messages",
                     json={"text": "내 건당 결제 한도와 이번 대화의 남은 예산을 지출 가드에서 확인해줘"}).json()
        r = wait_run(c, run["run_id"])
        tools = [tc["name"] for e in r["events"] if e["type"] == "llm" for tc in e.get("tool_calls") or []]
        paid = [e for e in r["events"] if e["type"] == "tool_call"]
        return "spend_guard_status" in tools and not paid, f"spend_guard_status 사용 · 유료 호출 0 · '{answer_of(r)[:50]}'"
    check("J-05", "가드 질문 → 읽기 전용 도구로 답변(결제 없음)", j05, skip=llm_skip)

    def j06():
        s = STATE["session"]
        run = c.post(f"/api/v1/chat/sessions/{s['id']}/messages", json={"text": "HD 고화질로 고양이 그림 그려줘"}).json()
        end, appr = time.time() + 180, None
        while time.time() < end and not appr:
            appr = next((a for a in c.get("/api/v1/me/approvals").json() if a["decision"].get("session_id") == s["id"]), None)
            time.sleep(1)
        if not appr:
            wait_run(c, run["run_id"])
            return False, "승인 대기 없음(모델이 다른 선택을 함)"
        c.post(f"/api/v1/me/approvals/{appr['id']}/approve", json={"note": "대화 점검 승인"})
        r = wait_run(c, run["run_id"])
        res = [e for e in r["events"] if e["type"] == "tool_result"]
        return any(x["status"] == "succeeded" for x in res), \
            f"승인 대기({appr['decision']['channel_label']}·{appr['decision']['session_title']}) → 가드 승인 → 이미지 생성"
    check("J-06", "대화 중 승인 필요 결제 → 가드에서 승인 → 완료", j06, skip=llm_skip)

    def j07():
        sid = STATE["session"]["id"]
        dec = c.get("/api/v1/me/decisions", params={"session_id": sid}).json()
        bud = next((b for b in c.get("/api/v1/me/guard").json()["budgets"] if b["session_id"] == sid), None)
        return bud is not None and bud["kind"] == "chat" and all(d["session_id"] == sid for d in dec), \
            f"이 대화의 가드 결정 {len(dec)}건 · 예산 사용 ${bud['spent_usd'] if bud else '-'} / ${bud['limit_usd'] if bud else '-'}"
    check("J-07", "대화별 가드 결정·예산 조회", j07)

    def j09():
        from hspkit.mandatepay import spec as mp

        req = {"model": "agent-market/auto", "stream": True,
               "mandatepay": {"budget_usd": "0.30", "approval_wait_sec": 3},
               "messages": [{"role": "user", "content": "HD 고화질로 강아지 그림 그려줘"}]}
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
            f"3초 안에 승인 없음 → {[x.get('status') for x in results]} · 승인 요청 철회 · 늦은 승인 HTTP {late.status_code if late else '-'}"
    check("J-09", "에이전트 승인 대기 시간 초과 → 승인 요청 자동 철회", j09, skip=llm_skip)

    def j08():
        r = c.delete(f"/api/v1/chat/sessions/{STATE['session']['id']}")
        gone = c.get(f"/api/v1/chat/sessions/{STATE['session']['id']}").status_code
        return r.status_code == 200 and gone == 404, f"삭제 → 조회 {gone}"
    check("J-08", "대화 삭제", j08)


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
        lines = [f"# 기능 점검 결과 ({summary['started_at']}, {summary['duration_sec']}초)", "",
                 f"통과 {summary['pass']} · 실패 {summary['fail']} · 생략 {summary['skip']}", "",
                 "| ID | 영역 | 점검 항목 | 결과 | 근거 |", "| --- | --- | --- | --- | --- |"]
        for r in RESULTS:
            mark = {"PASS": "통과", "FAIL": "실패", "SKIP": "생략"}[r["status"]]
            lines.append(f"| {r['id']} | {r['area']} | {r['name']} | {mark} | {r['detail'].replace('|', '/')} |")
        with open(md_path, "w", encoding="utf-8") as f:
            f.write("\n".join(lines) + "\n")


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--no-llm", action="store_true", help="gemma4 가 필요한 단계 생략")
    ap.add_argument("--json", help="결과 JSON 저장 경로")
    ap.add_argument("--md", help="결과 Markdown 표 저장 경로")
    args = ap.parse_args()
    started = time.time()
    print(f"Agent Market 기능 점검 · {BASE} · Gateway {GW}")
    for fn in (section_a, section_b, section_c, section_d, section_e, section_f, section_g, section_h):
        try:
            fn()
        except Exception as e:  # noqa: BLE001 - a broken prerequisite must not hide the remaining areas
            check(f"{fn.__name__}", "영역 준비", lambda e=e: (False, f"{type(e).__name__}: {e}"))
    for fn in (section_i, section_j):
        try:
            fn(args.no_llm)
        except Exception as e:  # noqa: BLE001
            check(f"{fn.__name__}", "영역 준비", lambda e=e: (False, f"{type(e).__name__}: {e}"))
    write_reports(args.json, args.md, started)
    p = sum(r["status"] == "PASS" for r in RESULTS)
    f = sum(r["status"] == "FAIL" for r in RESULTS)
    s = sum(r["status"] == "SKIP" for r in RESULTS)
    print(f"\n결과: 통과 {p} · 실패 {f} · 생략 {s} · {time.time() - started:.0f}초")
    return 1 if f else 0


if __name__ == "__main__":
    sys.exit(main())
