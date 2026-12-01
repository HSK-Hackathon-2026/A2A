#!/usr/bin/env python3
"""AgentPort · Delego — runs the live demo scenario end to end (against the running :4000 / :4100; the Spend Guard is built into Delego).

    .venv/bin/python agent-market/scripts/demo_scenario.py            # everything (including the gemma4 chat)
    .venv/bin/python agent-market/scripts/demo_scenario.py --no-llm   # skip the gemma4 step

Each step goes through the real flow: payment request (HTTP 402 / MCP payment-required) → built-in Spend Guard →
HSP Gateway → result. Exits with code 1 if any check fails. Includes the MandatePay standard steps (MCP + OpenAI-compatible API).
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
    print(f"HSP mode: {sysinfo['hsp']['mode']} · LLM: {sysinfo['llm']['model']} (available={sysinfo['llm']['available']})")

    step("1. Price list → quote → paid call (Translation agent)")
    a = demo.get("/api/v1/agents/translator").json()
    print("   Price list:", "; ".join(f"{r['label']} ${r['total']}" for r in a["price_list"]))
    q = demo.post("/api/v1/agents/translator/quote", json={"input": {"text": "Hello, nice to meet you", "target_lang": "ko"}}).json()
    check("Quote (billed per 1,000 chars)", q["total"] == "0.011", f"base ${q['base']} + fee ${q['fee']} = ${q['total']}")
    r = call(demo, "translator", {"text": "Hello, nice to meet you", "target_lang": "ko"})
    show_events(r.get("events", []))
    check("Cart Mandate → guard signature → HSP on chain → result", r["status"] == "succeeded",
          f"{(r.get('result') or {}).get('translation')} · tx {(r.get('receipt') or {}).get('tx_hash', '')[:18]}…")

    step("2. Search and image agent calls")
    r = call(demo, "web-search", {"query": "x402 payment protocol"})
    check("Web search", r["status"] == "succeeded", f"{len((r.get('result') or {}).get('results', []))} results · ${r.get('receipt', {}).get('amount')}")
    r = call(demo, "image-gen", {"prompt": "A rocket flying over the sea at sunset", "quality": "standard"})
    check("Image generation (standard)", r["status"] == "succeeded", (r.get("result") or {}).get("image_url", ""))

    step("3. Spend Guard — blocked at signing / human approval")
    r = call(demo, "image-gen", {"prompt": "City night view poster", "quality": "ultra"})
    codes = [v["code"] for v in (r.get("decision") or {}).get("violations", [])]
    check("Poster tier $1.32 → over the $1.00 per-transaction limit, blocked", r["status"] == "blocked" and "PER_TX_LIMIT" in codes, ", ".join(codes))
    check("Blocked → nothing signed", (r.get("decision") or {}).get("signature") is None)
    job = demo.post("/api/v1/me/calls", json={"agent_id": "image-gen", "input": {"prompt": "HD cat", "quality": "hd"}}).json()
    approval = None
    for _ in range(60):
        st = demo.get(f"/api/v1/me/calls/{job['id']}").json()
        approval = next((e for e in st["events"] if e.get("status") == "approval"), None)
        if approval:
            break
        time.sleep(0.3)
    check("HD $0.088 → over the $0.08 approval threshold, awaiting approval", bool(approval))
    if approval:
        d = demo.post(f"/api/v1/me/approvals/{approval['approval_id']}/approve", json={"note": "Demo approval"}).json()
        check("Human approval → signed and paid", d.get("execution_status") == "executed", d.get("tx_hash", "")[:20])
        for _ in range(60):
            st = demo.get(f"/api/v1/me/calls/{job['id']}").json()
            if st["status"] != "running":
                break
            time.sleep(0.3)
        check("Result received after approval", st["status"] == "succeeded")
    s = demo.post("/api/v1/chat/sessions", json={"title": "Budget demo", "budget_usd": "0.05"}).json()
    r1 = call(demo, "image-gen", {"prompt": "Mountains"}, scope_id=s["scope_id"])
    r2 = call(demo, "image-gen", {"prompt": "Sea"}, scope_id=s["scope_id"])
    codes = [v["code"] for v in (r2.get("decision") or {}).get("violations", [])]
    check("Conversation budget $0.05 — second call blocked", r1["status"] == "succeeded" and "SCOPE_BUDGET" in codes, ", ".join(codes))
    # Delego › Spend Guard: when the human changes the policy or the kill switch, it applies from the very next signature
    demo.put("/api/v1/me/policy", json={"max_per_tx_usd": "0.005"})
    r = call(demo, "web-search", {"query": "Guard policy change demo"})
    codes = [v["code"] for v in (r.get("decision") or {}).get("violations", [])]
    check("Policy change (per-transaction limit $0.005) → $0.011 web search blocked at once", r["status"] == "blocked" and "PER_TX_LIMIT" in codes)
    demo.post("/api/v1/me/guard/policy/reset")
    demo.post("/api/v1/me/guard/freeze", json={"frozen": True})
    r = call(demo, "translator-lite", {"text": "Freeze", "target_lang": "ko"})
    codes = [v["code"] for v in (r.get("decision") or {}).get("violations", [])]
    demo.post("/api/v1/me/guard/freeze", json={"frozen": False})
    check("Kill switch (freeze wallet) → every signature blocked", r["status"] == "blocked" and "WALLET_FROZEN" in codes)
    ov = demo.get("/api/v1/me/guard").json()
    st = ov["stats"]
    check("Spend Guard totals (decisions · blocks · approvals)",
          st["blocked"] >= 3 and st["approved"] >= 1 and st["allowed"] + st["approvals"] + st["blocked"] == st["decisions"],
          f"decisions {st['decisions']} · allowed {st['allowed']} ({st['approved']} after approval) · blocked {st['blocked']} · "
          f"approval requests {st['approval_requests']} · spent ${st['spent_usd']}")

    step("4. User agent upload (Python code) → call → automatic refund on failure")
    code = ("def run(input):\n    if input.get('fail'):\n        raise RuntimeError('provider bug')\n"
            "    n = int(input.get('n', 10))\n    a, b = 0, 1\n    out = []\n    for _ in range(min(n, 50)):\n"
            "        out.append(a)\n        a, b = b, a + b\n    return {'fibonacci': out}\n")
    reg = prov.post("/api/v1/agents", json={"kind": "python", "name": f"Fibonacci demo {int(time.time()) % 10000}",
                                            "summary": "Fibonacci sequence (demo upload)", "category": "Data",
                                            "pricing": {"model": "per_call", "price": "0.003"}, "code": code,
                                            "sample_input": {"n": 5}})
    check("Upload + sandbox test run", reg.status_code == 201, reg.json().get("test", {}).get("sandbox", "") if reg.status_code == 201 else reg.text[:120])
    if reg.status_code == 201:
        aid = reg.json()["agent"]["id"]
        r = call(demo, aid, {"n": 8})
        check("Paid call to the uploaded agent", r["status"] == "succeeded", str((r.get("result") or {}).get("fibonacci")))
        r = call(demo, aid, {"fail": True})
        check("Run failed → original payment verified, refunded on chain", r["status"] == "agent_failed" and (r.get("refund") or {}).get("status") == "executed",
              f"refund tx {(r.get('refund') or {}).get('tx_hash', '')[:18]}…")
    r = call(demo, "unit-converter", {"value": 100, "from": "km", "to": "mi"})
    check("API-registered agent (HMAC-signed call)", r["status"] == "succeeded", str((r.get("result") or {}).get("result")))

    step("5. Provider settlement (market treasury → provider wallets, guard-checked)")
    admin = client("admin", "admin1234")  # settlement is an operator (admin) action
    blocked = demo.post("/api/v1/settlements/run")
    check("A regular user cannot run settlement (operator only)", blocked.status_code == 403)
    res = admin.post("/api/v1/settlements/run").json()
    for s_ in res:
        print(f"     · {s_['provider_name']}: ${s_['amount']} ({s_['entries']} entries) → {s_['status']} tx {str(s_.get('tx_hash'))[:18]}…")
    check("Settlement executed", all(x["status"] == "executed" for x in res))

    step("6. MandatePay — MCP payment extension (native · x402-compatible · Claude proxy)")
    asyncio.run(mandatepay_mcp_demo())
    token = demo.post("/api/v1/me/tokens", json={"label": "demo-script"}).json()["token"]
    asyncio.run(mcp_proxy_demo(token))

    step("7. MandatePay — OpenAI-compatible API (/v1)")
    openai_demo(demo)

    if not args.no_llm and sysinfo["llm"]["available"]:
        step("8. Delego chat — gemma4 (OpenAI API) delegates to AgentPort agents over A2A + x402")
        s = demo.post("/api/v1/chat/sessions", json={"title": "gemma4 demo", "budget_usd": "0.50"}).json()
        t0 = time.time()
        results: list[dict[str, Any]] = []
        answer = ""
        a2a_methods: set[str] = set()
        with demo.stream("POST", "/v1/chat/completions", json={
                "model": "delego/auto", "stream": True, "mandatepay": {"session_id": s["id"]},
                "messages": [{"role": "user", "content": "Translate 'Agents now pay each other' into Korean, "
                                                         "then draw a picture about that sentence"}]}) as r:
            for line in r.iter_lines():
                if not line.startswith("data: ") or line == "data: [DONE]":
                    continue
                ch = json.loads(line[6:])
                answer += ch["choices"][0]["delta"].get("content") or ""
                ev = (ch.get("mandatepay") or {}).get("event") or {}
                if ev.get("type") == "a2a":
                    a2a_methods.add(ev.get("method"))
                elif ev.get("type") == "tool_call":
                    print(f"     · A2A message/send {ev['tool']} {json.dumps(ev.get('arguments'), ensure_ascii=False)[:90]}")
                elif ev.get("type") == "tool_result":
                    results.append(ev)
                    print(f"     · {ev.get('title')} → {ev['status']} ${(ev.get('receipt') or {}).get('amountUsd')}")
        print("     · Answer:", answer[:300].replace("\n", " "))
        check(f"Delego delegated to {len(results)} agent(s) ({time.time() - t0:.0f}s)", any(x["status"] == "succeeded" for x in results))
        check("Via A2A Agent Cards · message/send (x402)", {"agent-cards", "message/send"} <= a2a_methods)

    print(f"\nResult: {'all checks passed' if not failures else f'{failures} failed'} · gateway explorer {GW}/ · Delego Spend Guard {BASE}/delego/guard")
    return 1 if failures else 0


async def mandatepay_mcp_demo() -> None:
    from hspkit.mandatepay import spec as mp
    from hspkit.mandatepay.client import LocalKeyPayer, MandatePayClient
    from hspkit.policy import SpendPolicy
    from mcp import Client

    payer = LocalKeyPayer.generate(policy=SpendPolicy(max_per_tx_usd="0.05", daily_limit_usd="1.00",
                                                      allowed_merchants=["AgentPort"]))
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
        check("Capability negotiation (capabilities.extensions)", mp.IDENTIFIER in (c.server_capabilities.extensions or {}))
        tools = {t.name: t for t in (await c.list_tools()).tools}
        price = (tools["skill_translator_lite"].meta or {}).get(mp.META_PRICING) or {}
        check("Price list in the tool _meta", bool(price.get("priceList")), f"skill_translator_lite ${price.get('fromUsd')}")
        r = await c.call_tool("skill_translator_lite", {"text": "Agents pay agents", "target_lang": "ko"})
        rc = (r.meta or {}).get(mp.META_RECEIPT) or {}
        check("native: payment-required → local policy + signature → server relay → result + receipt", not r.is_error and bool(rc.get("txHash")),
              f"{r.content[0].text[:40]} · ${rc.get('amountUsd')} tx {str(rc.get('txHash'))[:18]}… · {'→'.join(dict.fromkeys(steps))}")
        hd = await c.call_tool("skill_image_gen", {"prompt": "Moon", "quality": "hd"})
        check("Local policy violation ($0.088 > $0.05) → not signed", hd.is_error and (hd.structured_content or {}).get("error") == mp.Codes.POLICY_BLOCKED)
    async with Client(f"{BASE}/mcp") as c:
        r = await c.call_tool("skill_translator_lite", {"text": "Hello", "target_lang": "ko"})
        sc = r.structured_content or {}
        check("x402-compatible: client without the extension → isError PaymentRequired", r.is_error and sc.get("x402Version") == 2,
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
        check("stdio proxy for Claude Desktop → /mcp (delegated)", "market_call" in tools and "wallet_status" in tools)
        await session.call_tool("market_install", {"agent_id": "summarizer", "max_price_usd": "0.05"})
        tools = [t.name for t in (await session.list_tools()).tools]
        check("Agent install → skill_summarizer tool added", "skill_summarizer" in tools)
        r = await session.call_tool("skill_summarizer", {"text": "HSP is a payment platform: the merchant creates a Cart Mandate, the payer signs a Payment Mandate, and the gateway verifies the payment and executes it on chain. Agents use this flow to send each other small payments."})
        rc = (r.meta or {}).get(mp.META_RECEIPT) or {}
        check("Paid agent call with delegated payment (user wallet + guard)", not r.is_error and bool(rc.get("txHash")), f"${rc.get('amountUsd')}")


def openai_demo(demo: httpx.Client) -> None:
    import base64

    from hspkit.mandatepay import spec as mp

    models = httpx.get(f"{BASE}/v1/models").json()["data"]
    check("GET /v1/models — price per agent", len(models) > 5, ", ".join(m["id"] for m in models[:4]) + " …")
    body = {"model": "skill/translator-lite", "messages": [{"role": "user", "content": json.dumps(
        {"text": "Payments follow the standard", "target_lang": "ko"}, ensure_ascii=False)}]}
    r = httpx.post(f"{BASE}/v1/chat/completions", json=body, timeout=60)
    req = json.loads(base64.b64decode(r.headers.get(mp.HEADER_REQUIRED, "e30="))) if r.status_code == 402 else {}
    check("Call without a token → HTTP 402 + PAYMENT-REQUIRED", r.status_code == 402 and bool(req.get("accepts")),
          r.json().get("error", {}).get("message", "")[:70])
    d = demo.post("/v1/chat/completions", json=body)
    j = d.json() if d.status_code == 200 else {}
    rc = ((j.get("mandatepay") or {}).get("receipts") or [{}])[0]
    check("Bearer token → delegated payment → chat.completion + receipt", d.status_code == 200 and bool(rc.get("txHash")),
          f"{(j.get('choices') or [{}])[0].get('message', {}).get('content', '')[:40]} · ${rc.get('amountUsd')}")


if __name__ == "__main__":
    sys.exit(main())
