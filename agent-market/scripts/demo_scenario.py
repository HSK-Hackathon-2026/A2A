#!/usr/bin/env python3
"""Agent Market — 라이브 데모 시나리오 자동 실행 (실행 중인 :4000 / :4100 대상, Spend Guard 는 마켓에 내장).

    .venv/bin/python agent-market/scripts/demo_scenario.py            # 전체 (gemma4 대화 포함)
    .venv/bin/python agent-market/scripts/demo_scenario.py --no-llm   # gemma4 단계 생략

각 단계는 실제 결제 요구(HTTP 402 / MCP payment-required) → 내장 Spend Guard → HSP Gateway → 결과 흐름을 거치며,
실패하면 종료 코드 1을 반환합니다. MandatePay 표준(MCP + OpenAI 호환 API) 단계를 포함합니다.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import sys
import time
from typing import Any

import httpx

logging.getLogger("httpx").setLevel(logging.WARNING)
BASE = os.environ.get("AGENT_MARKET_URL", "http://localhost:4100")
GW = os.environ.get("HSP_GATEWAY_URL", "http://localhost:4000")
OK, BAD = "\033[32m✔\033[0m", "\033[31m✖\033[0m"
failures = 0


def step(title: str) -> None:
    print(f"\n\033[1m■ {title}\033[0m")


def check(label: str, cond: bool, detail: str = "") -> None:
    global failures
    print(f"  {OK if cond else BAD} {label}" + (f"  — {detail}" if detail else ""))
    if not cond:
        failures += 1


def client(user: str, pw: str) -> httpx.Client:
    c = httpx.Client(base_url=BASE, timeout=300)
    r = c.post("/api/v1/auth/login", json={"username": user, "password": pw})
    r.raise_for_status()
    c.headers["Authorization"] = f"Bearer {r.json()['token']}"
    return c


def show_events(events: list[dict[str, Any]]) -> None:
    for e in events:
        extra = e.get("tx_hash") or e.get("detail") or e.get("amount") or ""
        print(f"     · [{e.get('step')}/{e.get('status')}] {e.get('title')} {str(extra)[:90]}")


def call(c: httpx.Client, agent_id: str, input_: dict, **kw: Any) -> dict:
    return c.post("/api/v1/me/calls", json={"agent_id": agent_id, "input": input_, "wait": True, **kw}).json()


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--no-llm", action="store_true")
    args = ap.parse_args()
    demo = client("demo", "demo1234")
    prov = client("provider", "provider1234")
    sysinfo = demo.get("/api/v1/system").json()
    print(f"HSP 모드: {sysinfo['hsp']['mode']} · LLM: {sysinfo['llm']['model']} (available={sysinfo['llm']['available']})")

    step("1. 가격표 확인 → 견적 → 결제 호출 (번역 에이전트)")
    a = demo.get("/api/v1/agents/translator").json()
    print("   가격표:", "; ".join(f"{r['label']} ${r['total']}" for r in a["price_list"]))
    q = demo.post("/api/v1/agents/translator/quote", json={"input": {"text": "안녕하세요, 만나서 반갑습니다", "target_lang": "en"}}).json()
    check("견적 (1,000자 단위 과금)", q["total"] == "0.011", f"base ${q['base']} + fee ${q['fee']} = ${q['total']}")
    r = call(demo, "translator", {"text": "안녕하세요, 만나서 반갑습니다", "target_lang": "en"})
    show_events(r.get("events", []))
    check("Cart Mandate→가드 서명→HSP 온체인→결과", r["status"] == "succeeded",
          f"{(r.get('result') or {}).get('translation')} · tx {(r.get('receipt') or {}).get('tx_hash', '')[:18]}…")

    step("2. 검색·이미지 에이전트 호출")
    r = call(demo, "web-search", {"query": "x402 결제 프로토콜"})
    check("웹 검색", r["status"] == "succeeded", f"{len((r.get('result') or {}).get('results', []))}건 · ${r.get('receipt', {}).get('amount')}")
    r = call(demo, "image-gen", {"prompt": "노을 지는 바다 위를 나는 로켓", "quality": "standard"})
    check("이미지 생성(표준)", r["status"] == "succeeded", (r.get("result") or {}).get("image_url", ""))

    step("3. 지출 정책 가드 — 서명 단계 차단 / 사람 승인")
    r = call(demo, "image-gen", {"prompt": "도시 야경 포스터", "quality": "ultra"})
    codes = [v["code"] for v in (r.get("decision") or {}).get("violations", [])]
    check("포스터 등급 $1.32 → 건당 한도 $1.00 초과 차단", r["status"] == "blocked" and "PER_TX_LIMIT" in codes, ", ".join(codes))
    check("차단 시 서명 없음", (r.get("decision") or {}).get("signature") is None)
    job = demo.post("/api/v1/me/calls", json={"agent_id": "image-gen", "input": {"prompt": "HD 고양이", "quality": "hd"}}).json()
    approval = None
    for _ in range(60):
        st = demo.get(f"/api/v1/me/calls/{job['id']}").json()
        approval = next((e for e in st["events"] if e.get("status") == "approval"), None)
        if approval:
            break
        time.sleep(0.3)
    check("HD $0.088 → 승인 기준 $0.08 초과로 승인 대기", bool(approval))
    if approval:
        d = demo.post(f"/api/v1/me/approvals/{approval['approval_id']}/approve", json={"note": "데모 승인"}).json()
        check("사람 승인 후 서명·결제 실행", d.get("execution_status") == "executed", d.get("tx_hash", "")[:20])
        for _ in range(60):
            st = demo.get(f"/api/v1/me/calls/{job['id']}").json()
            if st["status"] != "running":
                break
            time.sleep(0.3)
        check("승인 후 결과 수신", st["status"] == "succeeded")
    s = demo.post("/api/v1/chat/sessions", json={"title": "예산 데모", "budget_usd": "0.05"}).json()
    r1 = call(demo, "image-gen", {"prompt": "산"}, scope_id=s["scope_id"])
    r2 = call(demo, "image-gen", {"prompt": "바다"}, scope_id=s["scope_id"])
    codes = [v["code"] for v in (r2.get("decision") or {}).get("violations", [])]
    check("세션 예산 $0.05 — 두 번째 호출 차단", r1["status"] == "succeeded" and "SCOPE_BUDGET" in codes, ", ".join(codes))
    # 대화형 에이전트 › 지출 가드: 사람이 정책·킬 스위치를 바꾸면 다음 서명부터 바로 적용
    demo.put("/api/v1/me/policy", json={"max_per_tx_usd": "0.005"})
    r = call(demo, "web-search", {"query": "가드 정책 변경 데모"})
    codes = [v["code"] for v in (r.get("decision") or {}).get("violations", [])]
    check("정책 변경(건당 한도 $0.005) → 웹 검색 $0.011 즉시 차단", r["status"] == "blocked" and "PER_TX_LIMIT" in codes)
    demo.post("/api/v1/me/guard/policy/reset")
    demo.post("/api/v1/me/guard/freeze", json={"frozen": True})
    r = call(demo, "translator-lite", {"text": "동결", "target_lang": "en"})
    codes = [v["code"] for v in (r.get("decision") or {}).get("violations", [])]
    demo.post("/api/v1/me/guard/freeze", json={"frozen": False})
    check("킬 스위치(지갑 동결) → 모든 서명 차단", r["status"] == "blocked" and "WALLET_FROZEN" in codes)
    ov = demo.get("/api/v1/me/guard").json()
    st = ov["stats"]
    check("지출 가드 집계 (결정·차단·승인)",
          st["blocked"] >= 3 and st["approved"] >= 1 and st["allowed"] + st["approvals"] + st["blocked"] == st["decisions"],
          f"결정 {st['decisions']} · 허용 {st['allowed']}(승인 후 {st['approved']}) · 차단 {st['blocked']} · "
          f"승인 요청 {st['approval_requests']} · 집행 ${st['spent_usd']}")

    step("4. 사용자 에이전트 업로드 (Python 코드) → 호출 → 실패 시 자동 환불")
    code = ("def run(input):\n    if input.get('fail'):\n        raise RuntimeError('provider bug')\n"
            "    n = int(input.get('n', 10))\n    a, b = 0, 1\n    out = []\n    for _ in range(min(n, 50)):\n"
            "        out.append(a)\n        a, b = b, a + b\n    return {'fibonacci': out}\n")
    reg = prov.post("/api/v1/agents", json={"kind": "python", "name": f"피보나치 데모 {int(time.time()) % 10000}",
                                            "summary": "피보나치 수열 (데모 업로드)", "category": "데이터",
                                            "pricing": {"model": "per_call", "price": "0.003"}, "code": code,
                                            "sample_input": {"n": 5}})
    check("업로드 + 샌드박스 테스트", reg.status_code == 201, reg.json().get("test", {}).get("sandbox", "") if reg.status_code == 201 else reg.text[:120])
    if reg.status_code == 201:
        aid = reg.json()["agent"]["id"]
        r = call(demo, aid, {"n": 8})
        check("업로드 에이전트 유료 호출", r["status"] == "succeeded", str((r.get("result") or {}).get("fibonacci")))
        r = call(demo, aid, {"fail": True})
        check("실행 실패 → 원거래 검증 후 온체인 환불", r["status"] == "agent_failed" and (r.get("refund") or {}).get("status") == "executed",
              f"refund tx {(r.get('refund') or {}).get('tx_hash', '')[:18]}…")
    r = call(demo, "unit-converter", {"value": 100, "from": "km", "to": "mi"})
    check("API 등록 에이전트(HMAC 서명 호출)", r["status"] == "succeeded", str((r.get("result") or {}).get("result")))

    step("5. 공급자 정산 (마켓 treasury → 공급자 지갑, 가드 검증)")
    admin = client("admin", "admin1234")  # settlement is an operator (admin) action
    blocked = demo.post("/api/v1/settlements/run")
    check("일반 사용자는 정산 실행 불가(운영자 전용)", blocked.status_code == 403)
    res = admin.post("/api/v1/settlements/run").json()
    for s_ in res:
        print(f"     · {s_['provider_name']}: ${s_['amount']} ({s_['entries']}건) → {s_['status']} tx {str(s_.get('tx_hash'))[:18]}…")
    check("정산 실행", all(x["status"] == "executed" for x in res))

    step("6. MandatePay — MCP 결제 확장 (native · x402 호환 · Claude 프록시)")
    asyncio.run(mandatepay_mcp_demo())
    token = demo.post("/api/v1/me/tokens", json={"label": "demo-script"}).json()["token"]
    asyncio.run(mcp_proxy_demo(token))

    step("7. MandatePay — OpenAI 호환 API (/v1)")
    openai_demo(demo)

    if not args.no_llm and sysinfo["llm"]["available"]:
        step("8. 데모 AI 채팅 — gemma4(OpenAI API) 가 MCP + MandatePay 로 스킬 구매")
        s = demo.post("/api/v1/chat/sessions", json={"title": "gemma4 데모", "budget_usd": "0.50"}).json()
        t0 = time.time()
        results: list[dict[str, Any]] = []
        answer = ""
        mcp_methods: set[str] = set()
        with demo.stream("POST", "/v1/chat/completions", json={
                "model": "agent-market/auto", "stream": True, "mandatepay": {"session_id": s["id"]},
                "messages": [{"role": "user", "content": "'에이전트끼리 결제하는 시대가 왔습니다' 를 영어로 번역하고, "
                                                         "그 문장을 주제로 그림도 그려줘"}]}) as r:
            for line in r.iter_lines():
                if not line.startswith("data: ") or line == "data: [DONE]":
                    continue
                ch = json.loads(line[6:])
                answer += ch["choices"][0]["delta"].get("content") or ""
                ev = (ch.get("mandatepay") or {}).get("event") or {}
                if ev.get("type") == "mcp":
                    mcp_methods.add(ev.get("method"))
                elif ev.get("type") == "tool_call":
                    print(f"     · MCP tools/call {ev['tool']} {json.dumps(ev.get('arguments'), ensure_ascii=False)[:90]}")
                elif ev.get("type") == "tool_result":
                    results.append(ev)
                    print(f"     · {ev.get('title')} → {ev['status']} ${(ev.get('receipt') or {}).get('amountUsd')}")
        print("     · 답변:", answer[:300].replace("\n", " "))
        check(f"gemma4 가 스킬 {len(results)}개 구매 ({time.time() - t0:.0f}s)", any(x["status"] == "succeeded" for x in results))
        check("MCP initialize · tools/list · tools/call 경유", {"initialize", "tools/list", "tools/call"} <= mcp_methods)

    print(f"\n결과: {'모든 단계 통과' if not failures else f'{failures}개 실패'} · 게이트웨이 탐색기 {GW}/ · 지출 가드 {BASE}/chat/guard")
    return 1 if failures else 0


async def mandatepay_mcp_demo() -> None:
    from hspkit.mandatepay import spec as mp
    from hspkit.mandatepay.client import LocalKeyPayer, MandatePayClient
    from hspkit.policy import SpendPolicy
    from mcp import Client

    payer = LocalKeyPayer.generate(policy=SpendPolicy(max_per_tx_usd="0.05", daily_limit_usd="1.00",
                                                      allowed_merchants=["Agent Market"]))
    payer.trusted = await LocalKeyPayer.sandbox_directory(GW)
    async with httpx.AsyncClient(timeout=20) as http:       # sandbox faucet → wait until the funding block lands
        await http.post(f"{GW}/sandbox/faucet", json={"address": payer.address, "amount": "2", "token": "USDC"})
        for _ in range(40):
            bal = (await http.get(f"{GW}/sandbox/balances/{payer.address}")).json().get("balances") or []
            if any(b["coin"] == "USDC" and float(b["balance"]) > 0 for b in bal):
                break
            await asyncio.sleep(0.25)
    steps: list[str] = []
    async with Client(f"{BASE}/mcp", extensions=[MandatePayClient(payer, on_event=lambda e: steps.append(e["step"]))]) as c:
        check("능력 협상 (capabilities.extensions)", mp.IDENTIFIER in (c.server_capabilities.extensions or {}))
        tools = {t.name: t for t in (await c.list_tools()).tools}
        price = (tools["skill_translator_lite"].meta or {}).get(mp.META_PRICING) or {}
        check("도구 _meta 가격표", bool(price.get("priceList")), f"skill_translator_lite ${price.get('fromUsd')}")
        r = await c.call_tool("skill_translator_lite", {"text": "에이전트가 에이전트에게 결제합니다", "target_lang": "en"})
        rc = (r.meta or {}).get(mp.META_RECEIPT) or {}
        check("native: payment-required → 로컬 정책·서명 → 서버 중계 → 결과+영수증", not r.is_error and bool(rc.get("txHash")),
              f"{r.content[0].text[:40]} · ${rc.get('amountUsd')} tx {str(rc.get('txHash'))[:18]}… · {'→'.join(dict.fromkeys(steps))}")
        hd = await c.call_tool("skill_image_gen", {"prompt": "달", "quality": "hd"})
        check("로컬 정책 위반($0.088 > $0.05) → 서명하지 않음", hd.is_error and (hd.structured_content or {}).get("error") == mp.Codes.POLICY_BLOCKED)
    async with Client(f"{BASE}/mcp") as c:
        r = await c.call_tool("skill_translator_lite", {"text": "안녕", "target_lang": "en"})
        sc = r.structured_content or {}
        check("x402 호환: 확장 없는 클라이언트 → isError PaymentRequired", r.is_error and sc.get("x402Version") == 2,
              f"scheme {sc.get('accepts', [{}])[0].get('scheme')} amount {sc.get('accepts', [{}])[0].get('amount')}")


async def mcp_proxy_demo(token: str) -> None:
    from hspkit.mandatepay import spec as mp
    from mcp import ClientSession
    from mcp.client.stdio import StdioServerParameters, stdio_client

    params = StdioServerParameters(command=sys.executable, args=["-m", "agent_market.mcp_server"],
                                   env={**os.environ, "AGENT_MARKET_URL": BASE, "AGENT_MARKET_TOKEN": token})
    async with stdio_client(params) as (read, write), ClientSession(read, write) as session:
        await session.initialize()
        tools = [t.name for t in (await session.list_tools()).tools]
        check("Claude Desktop용 stdio 프록시 → /mcp (delegated)", "market_call" in tools and "wallet_status" in tools)
        await session.call_tool("market_install", {"agent_id": "summarizer", "max_price_usd": "0.05"})
        tools = [t.name for t in (await session.list_tools()).tools]
        check("스킬 설치 → skill_summarizer 도구 추가", "skill_summarizer" in tools)
        r = await session.call_tool("skill_summarizer", {"text": "HSP 는 가맹점이 Cart Mandate 를 만들고 지불자가 Payment Mandate 에 서명하면 게이트웨이가 온체인 결제를 검증하고 실행하는 결제 플랫폼이다. 에이전트는 이 흐름으로 서로 소액 결제를 주고받는다."})
        rc = (r.meta or {}).get(mp.META_RECEIPT) or {}
        check("위임 결제로 유료 스킬 호출 (사용자 지갑·가드)", not r.is_error and bool(rc.get("txHash")), f"${rc.get('amountUsd')}")


def openai_demo(demo: httpx.Client) -> None:
    import base64

    from hspkit.mandatepay import spec as mp

    models = httpx.get(f"{BASE}/v1/models").json()["data"]
    check("GET /v1/models — 스킬별 가격", len(models) > 5, ", ".join(m["id"] for m in models[:4]) + " …")
    body = {"model": "skill/translator-lite", "messages": [{"role": "user", "content": json.dumps(
        {"text": "결제는 표준을 따릅니다", "target_lang": "en"}, ensure_ascii=False)}]}
    r = httpx.post(f"{BASE}/v1/chat/completions", json=body, timeout=60)
    req = json.loads(base64.b64decode(r.headers.get(mp.HEADER_REQUIRED, "e30="))) if r.status_code == 402 else {}
    check("토큰 없이 호출 → HTTP 402 + PAYMENT-REQUIRED", r.status_code == 402 and bool(req.get("accepts")),
          r.json().get("error", {}).get("message", "")[:70])
    d = demo.post("/v1/chat/completions", json=body)
    j = d.json() if d.status_code == 200 else {}
    rc = ((j.get("mandatepay") or {}).get("receipts") or [{}])[0]
    check("Bearer 토큰 → 위임 결제 → chat.completion + 영수증", d.status_code == 200 and bool(rc.get("txHash")),
          f"{(j.get('choices') or [{}])[0].get('message', {}).get('content', '')[:40]} · ${rc.get('amountUsd')}")


if __name__ == "__main__":
    sys.exit(main())
