"""Spend policy studio: natural-language drafts, previews, and scope/method rules enforced on real payments.

* 범위 (scope): skill / category rules — allow, human approval, or block; per-skill caps
* 방식 (method): payment channel rules (chat · mcp · openai · web · api) and an allowed time window
The channel comes from how the caller authenticated (never from the request body), the skill from the market's own
flow → invocation records (never from the paying client).
"""
import asyncio
import time
from datetime import UTC, datetime, timedelta

import httpx
import httpx2
from conftest import login, wait_call
from hspkit.mandatepay import spec as mp
from mcp import Client
from mcp.client.streamable_http import streamable_http_client

TEXT = "하루 3달러, 건당 0.5달러까지. 이미지는 매번 승인 받고 외부 MCP 에이전트는 결제 금지. USDC로만 결제"


def _call(c: httpx.Client, agent_id: str, input_: dict) -> dict:
    return c.post("/api/v1/me/calls", json={"agent_id": agent_id, "input": input_, "wait": True}).json()


def _codes(r: dict) -> set[str]:
    return {v.get("code") for v in ((r.get("decision") or {}).get("violations") or [])}


def _reset(c: httpx.Client) -> None:
    assert c.post("/api/v1/me/guard/policy/reset").status_code == 200


def test_studio_bootstrap_and_natural_language_draft(stack):
    base = stack["market"].url
    c = login(base)
    st = c.get("/api/v1/me/policy/studio").json()
    ids = {a["id"] for a in st["catalog"]["agents"]}
    assert {"image-gen", "web-search", "translator"} <= ids
    assert {"이미지", "언어", "검색"} <= {x["name"] for x in st["catalog"]["categories"]}
    img = next(a for a in st["catalog"]["agents"] if a["id"] == "image-gen")
    assert [s["amount"] for s in img["samples"]] == ["0.044", "0.088", "1.32"]
    assert [ch["id"] for ch in st["channels"]] == ["chat", "mcp", "openai", "web", "api"]
    assert st["llm"]["available"] is False and st["examples"]
    before = c.get("/api/v1/me/guard").json()["wallet"]["policy"]

    d = c.post("/api/v1/me/policy/draft", json={"text": TEXT}).json()
    p = d["policy"]
    assert d["source"] == "rules"
    assert p["daily_limit_usd"] == "3.00" and p["max_per_tx_usd"] == "0.50" and p["allowed_tokens"] == ["USDC"]
    assert {"match": "category", "value": "이미지", "action": "approval", "max_per_tx_usd": None} in p["skill_rules"]
    assert p["channel_rules"] == {"mcp": "block"}
    assert {x["label"] for x in d["changes"]} >= {"일일 한도", "건당 한도", "스킬·카테고리 규칙", "결제 경로", "결제 토큰"}
    # a draft never changes the saved policy
    assert c.get("/api/v1/me/guard").json()["wallet"]["policy"] == before
    # drafting builds on the page's unsaved draft, and reports what it could not use
    d2 = c.post("/api/v1/me/policy/draft", json={"text": "평일 9시부터 18시까지만 결제하고 그 외 시간은 승인 받아",
                                                 "base": p}).json()
    assert d2["policy"]["time_window"]["outside"] == "approval" and d2["policy"]["daily_limit_usd"] == "3.00"
    weekend = c.post("/api/v1/me/policy/draft", json={"text": "주말에는 결제 금지"}).json()["policy"]["time_window"]
    assert weekend["weekdays"] == [0, 1, 2, 3, 4] and (weekend["start_hour"], weekend["end_hour"]) == (0, 24)
    only = c.post("/api/v1/me/policy/draft", json={"text": "평일에만 결제해"}).json()["policy"]["time_window"]
    assert only["weekdays"] == [0, 1, 2, 3, 4]
    d3 = c.post("/api/v1/me/policy/draft", json={"text": "1000원까지만"}).json()
    assert d3["changes"] == [] and any("원화" in n for n in d3["notes"])
    # policy authoring is for people: an API token cannot draft
    tok = c.post("/api/v1/me/tokens", json={"label": "studio"}).json()["token"]
    r = httpx.post(f"{base}/api/v1/me/policy/draft", json={"text": TEXT}, headers={"Authorization": f"Bearer {tok}"})
    assert r.status_code == 403


def test_simulation_matrix(stack):
    c = login(stack["market"].url)
    sim = c.post("/api/v1/me/policy/simulate", json={"policy": {
        "skill_rules": [{"match": "category", "value": "이미지", "action": "approval"},
                        {"match": "agent", "value": "sketch-image", "action": "block"}],
        "channel_rules": {"mcp": "block"}}}).json()
    rows = {(r["agent_id"], r["label"]): r["cells"] for r in sim["rows"]}
    std = rows[("image-gen", "표준 512px")]
    assert std["chat"]["result"] == "approval_required" and "SKILL_RULE" in std["chat"]["codes"]
    assert std["mcp"]["result"] == "deny" and "CHANNEL_RULE" in std["mcp"]["codes"]
    assert rows[("image-gen", "포스터 2048px")]["chat"]["result"] == "deny"           # $1.32 > $1.00 per payment
    assert rows[("sketch-image", "예시 입력 1회")]["web"]["result"] == "deny"
    assert next(v for k, v in rows.items() if k[0] == "web-search")["chat"]["result"] == "allow"
    assert sum(sim["totals"].values()) == len(sim["rows"]) * len(sim["channels"])
    assert c.post("/api/v1/me/policy/simulate", json={"policy": {"channel_rules": {"fax": "block"}}}).status_code == 400


def test_scope_rules_are_enforced_on_real_payments(stack):
    c = login(stack["market"].url)
    _reset(c)
    bad = c.put("/api/v1/me/policy", json={"skill_rules": [{"match": "category", "value": "없는카테고리", "action": "block"}]})
    assert bad.status_code == 400 and "카테고리" in bad.json()["detail"]
    r = c.put("/api/v1/me/policy", json={"skill_rules": [
        {"match": "category", "value": "이미지", "action": "approval"},
        {"match": "agent", "value": "sketch-image", "action": "block"}]})
    assert r.status_code == 200 and len(r.json()["policy"]["skill_rules"]) == 2
    try:
        ok = _call(c, "web-search", {"query": "정책 범위"})
        assert ok["status"] == "succeeded"
        blocked = _call(c, "sketch-image", {"prompt": "고양이"})
        assert blocked["status"] == "blocked" and "SKILL_RULE" in _codes(blocked)
        # the image category needs a person: the call waits, the approval satisfies the rule, the payment executes
        job = c.post("/api/v1/me/calls", json={"agent_id": "image-gen", "input": {"prompt": "등대", "quality": "standard"}}).json()
        end, appr = time.time() + 30, None
        while time.time() < end and not appr:
            appr = next((a for a in c.get("/api/v1/me/approvals").json()
                         if "SKILL_RULE" in {v["code"] for v in a["decision"]["violations"]}), None)
            time.sleep(0.3)
        assert appr and appr["decision"]["channel"] == "web"
        assert c.post(f"/api/v1/me/approvals/{appr['id']}/approve", json={"note": "범위 규칙 승인"}).status_code == 200
        assert wait_call(c, job["id"])["status"] == "succeeded"
    finally:
        _reset(c)


def test_channel_rules_follow_authentication_not_the_request_body(stack):
    base = stack["market"].url
    c = login(base)
    _reset(c)
    tok = c.post("/api/v1/me/tokens", json={"label": "channel"}).json()["token"]
    t = httpx.Client(base_url=base, timeout=120, headers={"Authorization": f"Bearer {tok}"})
    assert c.put("/api/v1/me/policy", json={"channel_rules": {"mcp": "block", "api": "block"}}).status_code == 200
    try:
        # a person in the web UI is the "web" channel even if the body claims otherwise
        web = c.post("/api/v1/me/calls", json={"agent_id": "translator-lite", "wait": True, "client": "mcp",
                                               "input": {"text": "채널", "target_lang": "en"}}).json()
        assert web["status"] == "succeeded"
        # a token holder is the "api" channel and cannot pretend to be the web UI
        api = t.post("/api/v1/me/calls", json={"agent_id": "translator-lite", "wait": True, "client": "web",
                                               "input": {"text": "채널", "target_lang": "en"}}).json()
        assert api["status"] == "blocked" and "CHANNEL_RULE" in _codes(api)

        async def mcp():  # MCP delegated payment → "mcp" channel
            http = httpx2.AsyncClient(headers={"Authorization": f"Bearer {tok}"}, timeout=120)
            async with Client(streamable_http_client(f"{base}/mcp", http_client=http)) as m:
                return await m.call_tool("skill_translator_lite", {"text": "MCP 채널", "target_lang": "en"})

        res = asyncio.run(mcp())
        assert res.is_error and (res.structured_content or {}).get("error") == mp.Codes.POLICY_BLOCKED
        log = c.get("/api/v1/me/decisions", params={"result": "deny"}).json()
        assert {"mcp", "api"} <= {d["channel"] for d in log if "CHANNEL_RULE" in {v["code"] for v in d["violations"]}}
    finally:
        _reset(c)


def test_time_window_blocks_outside_hours(stack):
    c = login(stack["market"].url)
    _reset(c)
    h = (datetime.now(UTC) + timedelta(hours=9)).hour  # KST hour now
    start = (h + 2) % 24
    end = (h + 4) % 24 or 24
    assert c.put("/api/v1/me/policy", json={"time_window": {"start_hour": start, "end_hour": end,
                                                             "weekdays": [0, 1, 2, 3, 4, 5, 6]}}).status_code == 200
    try:
        r = _call(c, "translator-lite", {"text": "시간대", "target_lang": "en"})
        assert r["status"] == "blocked" and "TIME_WINDOW" in _codes(r)
        assert c.put("/api/v1/me/policy", json={"time_window": None}).json()["policy"]["time_window"] is None
        assert _call(c, "translator-lite", {"text": "시간대 해제", "target_lang": "en"})["status"] == "succeeded"
    finally:
        _reset(c)
