"""Spend policy studio: natural-language drafts, previews, and scope/method rules enforced on real payments.

* scope: agent / category rules — allow, human approval, or block; per-agent caps
* method: payment channel rules (chat · a2a · mcp · openai · web · api) and an allowed time window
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

TEXT = ("$3 a day, $0.50 per transaction. Ask me before any image generation and block external MCP agents. "
        "Pay only with USDC")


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
    assert {"Image", "Language", "Search"} <= {x["name"] for x in st["catalog"]["categories"]}
    img = next(a for a in st["catalog"]["agents"] if a["id"] == "image-gen")
    assert [s["amount"] for s in img["samples"]] == ["0.044", "0.088", "1.32"]
    assert [ch["id"] for ch in st["channels"]] == ["chat", "a2a", "mcp", "openai", "web", "api"]
    assert st["llm"]["available"] is False and st["examples"]
    before = c.get("/api/v1/me/guard").json()["wallet"]["policy"]

    d = c.post("/api/v1/me/policy/draft", json={"text": TEXT}).json()
    p = d["policy"]
    assert d["source"] == "rules"
    assert p["daily_limit_usd"] == "3.00" and p["max_per_tx_usd"] == "0.50" and p["allowed_tokens"] == ["USDC"]
    assert {"match": "category", "value": "Image", "action": "approval", "max_per_tx_usd": None} in p["skill_rules"]
    assert p["channel_rules"] == {"mcp": "block"}
    assert {x["label"] for x in d["changes"]} >= {"Daily limit", "Per-transaction limit", "Agent & category rules",
                                                   "Payment channels", "Payment tokens"}
    # a draft never changes the saved policy
    assert c.get("/api/v1/me/guard").json()["wallet"]["policy"] == before
    # drafting builds on the page's unsaved draft, and reports what it could not use
    d2 = c.post("/api/v1/me/policy/draft", json={"text": "Only pay on weekdays from 9 to 18 and ask for approval "
                                                         "outside those hours", "base": p}).json()
    assert d2["policy"]["time_window"]["outside"] == "approval" and d2["policy"]["daily_limit_usd"] == "3.00"
    weekend = c.post("/api/v1/me/policy/draft", json={"text": "No payments on weekends"}).json()["policy"]["time_window"]
    assert weekend["weekdays"] == [0, 1, 2, 3, 4] and (weekend["start_hour"], weekend["end_hour"]) == (0, 24)
    only = c.post("/api/v1/me/policy/draft", json={"text": "Only pay on weekdays"}).json()["policy"]["time_window"]
    assert only["weekdays"] == [0, 1, 2, 3, 4]
    d3 = c.post("/api/v1/me/policy/draft", json={"text": "Up to 1000 won"}).json()
    assert d3["changes"] == [] and any("KRW" in n for n in d3["notes"])
    # policy authoring is for people: an API token cannot draft
    tok = c.post("/api/v1/me/tokens", json={"label": "studio"}).json()["token"]
    r = httpx.post(f"{base}/api/v1/me/policy/draft", json={"text": TEXT}, headers={"Authorization": f"Bearer {tok}"})
    assert r.status_code == 403


def test_simulation_matrix(stack):
    c = login(stack["market"].url)
    sim = c.post("/api/v1/me/policy/simulate", json={"policy": {
        "skill_rules": [{"match": "category", "value": "Image", "action": "approval"},
                        {"match": "agent", "value": "sketch-image", "action": "block"}],
        "channel_rules": {"mcp": "block"}}}).json()
    rows = {(r["agent_id"], r["label"]): r["cells"] for r in sim["rows"]}
    std = rows[("image-gen", "Standard 512px")]
    assert std["chat"]["result"] == "approval_required" and "SKILL_RULE" in std["chat"]["codes"]
    assert std["mcp"]["result"] == "deny" and "CHANNEL_RULE" in std["mcp"]["codes"]
    assert rows[("image-gen", "Poster 2048px")]["chat"]["result"] == "deny"          # $1.32 > $1.00 per payment
    assert rows[("sketch-image", "Sample input, 1 call")]["web"]["result"] == "deny"
    assert next(v for k, v in rows.items() if k[0] == "web-search")["chat"]["result"] == "allow"
    assert sum(sim["totals"].values()) == len(sim["rows"]) * len(sim["channels"])
    assert c.post("/api/v1/me/policy/simulate", json={"policy": {"channel_rules": {"fax": "block"}}}).status_code == 400


def test_scope_rules_are_enforced_on_real_payments(stack):
    c = login(stack["market"].url)
    _reset(c)
    bad = c.put("/api/v1/me/policy", json={"skill_rules": [{"match": "category", "value": "NoSuchCategory", "action": "block"}]})
    assert bad.status_code == 400 and "category" in bad.json()["detail"].lower()
    r = c.put("/api/v1/me/policy", json={"skill_rules": [
        {"match": "category", "value": "Image", "action": "approval"},
        {"match": "agent", "value": "sketch-image", "action": "block"}]})
    assert r.status_code == 200 and len(r.json()["policy"]["skill_rules"]) == 2
    try:
        ok = _call(c, "web-search", {"query": "policy scope"})
        assert ok["status"] == "succeeded"
        blocked = _call(c, "sketch-image", {"prompt": "a cat"})
        assert blocked["status"] == "blocked" and "SKILL_RULE" in _codes(blocked)
        # the image category needs a person: the call waits, the approval satisfies the rule, the payment executes
        job = c.post("/api/v1/me/calls", json={"agent_id": "image-gen", "input": {"prompt": "a lighthouse", "quality": "standard"}}).json()
        end, appr = time.time() + 30, None
        while time.time() < end and not appr:
            appr = next((a for a in c.get("/api/v1/me/approvals").json()
                         if "SKILL_RULE" in {v["code"] for v in a["decision"]["violations"]}), None)
            time.sleep(0.3)
        assert appr and appr["decision"]["channel"] == "web"
        assert c.post(f"/api/v1/me/approvals/{appr['id']}/approve", json={"note": "scope rule approved"}).status_code == 200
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
                                               "input": {"text": "channel", "target_lang": "ko"}}).json()
        assert web["status"] == "succeeded"
        # a token holder is the "api" channel and cannot pretend to be the web UI
        api = t.post("/api/v1/me/calls", json={"agent_id": "translator-lite", "wait": True, "client": "web",
                                               "input": {"text": "channel", "target_lang": "ko"}}).json()
        assert api["status"] == "blocked" and "CHANNEL_RULE" in _codes(api)

        async def mcp():  # MCP delegated payment → "mcp" channel
            http = httpx2.AsyncClient(headers={"Authorization": f"Bearer {tok}"}, timeout=120)
            async with Client(streamable_http_client(f"{base}/mcp", http_client=http)) as m:
                return await m.call_tool("skill_translator_lite", {"text": "MCP channel", "target_lang": "ko"})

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
        r = _call(c, "translator-lite", {"text": "time window", "target_lang": "ko"})
        assert r["status"] == "blocked" and "TIME_WINDOW" in _codes(r)
        assert c.put("/api/v1/me/policy", json={"time_window": None}).json()["policy"]["time_window"] is None
        assert _call(c, "translator-lite", {"text": "time window off", "target_lang": "ko"})["status"] == "succeeded"
    finally:
        _reset(c)


def test_seller_rules_are_drafted_described_and_previewed(stack):
    c = login(stack["market"].url)
    _reset(c)
    d = c.post("/api/v1/me/policy/draft", json={"text": (
        "Only buy from BRONZE sellers or better, skip sellers rated below 3.5 after 5 reviews, new sellers at most "
        "$0.05 and require 2 on-chain reviews")}).json()
    p = d["policy"]
    assert d["source"] == "rules", d["notes"]
    assert p["min_seller_tier"] == "BRONZE" and float(p["min_seller_score"]) == 3.5 and p["min_seller_reviews"] == 5
    assert float(p["new_seller_max_usd"]) == 0.05 and p["min_onchain_reviews"] == 2
    assert {"Minimum seller tier", "Minimum seller rating", "New-seller limit", "On-chain reviews needed"} <= {
        x["label"] for x in d["changes"]}
    line = next(x for x in d["describe"] if x.startswith("Seller rules: "))
    assert "BRONZE or higher" in line and "3.5" in line and "$0.05" in line and "on-chain" in line
    assert any(x.startswith("Payment networks: ") for x in d["describe"])
    off = c.post("/api/v1/me/policy/draft", json={"text": "Remove the seller rules", "base": p}).json()["policy"]
    assert off["min_seller_tier"] is None and off["min_seller_score"] is None and off["min_onchain_reviews"] == 0

    sim = c.post("/api/v1/me/policy/simulate", json={"policy": p}).json()
    assert sim["context"]["network"] == "sepolia"
    rows = {r["agent_id"]: r for r in sim["rows"]}
    # three representative sellers show what each rule does
    assert rows["example:market-run"]["cells"]["chat"]["result"] == "allow"
    new = rows["example:new"]["cells"]["chat"]
    assert new["result"] == "deny" and "SELLER_TIER" in new["codes"]
    silver = rows["example:silver"]["cells"]["chat"]
    assert not any(code.startswith("SELLER_") for code in silver["codes"]) and silver["result"] == "approval_required"
    assert rows["example:silver"]["category"] == "Seller rules (examples)"
    # catalogue agents are judged with their own seller's credit: market-run ones pass, a NEW uploaded one does not
    assert rows["web-search"]["cells"]["chat"]["result"] == "allow"
    assert "SELLER_TIER" in rows["word-stats"]["cells"]["chat"]["codes"]
    # an agent scope that blocks by default does not hide what the seller rules do in the example rows
    scoped = c.post("/api/v1/me/policy/simulate", json={"policy": {**p, "default_skill_action": "block", "skill_rules": [
        {"match": "category", "value": "Translation", "action": "allow"}]}}).json()
    ex = {r["agent_id"]: r for r in scoped["rows"] if r["agent_id"].startswith("example:")}
    assert ex["example:market-run"]["cells"]["chat"]["result"] == "allow" and ex["example:new"]["skill_action"] == "allow"
    assert ex["example:new"]["cells"]["chat"]["codes"] == new["codes"]
    assert ex["example:silver"]["cells"]["chat"]["result"] == "approval_required"
    assert next(r for r in scoped["rows"] if r["agent_id"] == "web-search")["cells"]["chat"]["result"] == "deny"
    plain = c.post("/api/v1/me/policy/simulate", json={"policy": {}}).json()
    assert not any(r["agent_id"].startswith("example:") for r in plain["rows"])  # no seller rule, no examples
    assert "SELLER_TIER" not in plain["rows"][0]["cells"]["chat"]["codes"]


def test_allowed_recipients_are_validated_and_keep_the_market_reachable(stack):
    c = login(stack["market"].url)
    _reset(c)
    pay_to, other = stack["rail"].pay_to, "0x" + "AB" * 20
    try:
        bad = c.put("/api/v1/me/policy", json={"allowed_recipients": ["0x12"]})
        assert bad.status_code == 400 and "not an address" in bad.json()["detail"]
        ok = c.put("/api/v1/me/policy", json={"allowed_recipients": [other, other.lower()]})
        assert ok.status_code == 200 and ok.json()["policy"]["allowed_recipients"] == [other.lower()]
        # without the market's merchant, a list without its receiving address would refuse every paid call
        shut = c.put("/api/v1/me/policy", json={"allowed_recipients": [other], "allowed_merchants": []})
        assert shut.status_code == 400 and "receiving address" in shut.json()["detail"]
        upper = "0x" + pay_to[2:].upper()
        kept = c.put("/api/v1/me/policy", json={"allowed_recipients": [upper], "allowed_merchants": []})
        assert kept.status_code == 200 and kept.json()["policy"]["allowed_recipients"] == [pay_to.lower()]
        assert _call(c, "translator-lite", {"text": "recipients", "target_lang": "ko"})["status"] == "succeeded"
        studio = c.get("/api/v1/me/policy/studio").json()
        assert any(pay_to.lower() in x for x in studio["describe"] if x.startswith("Allowed recipient addresses"))
    finally:
        _reset(c)
