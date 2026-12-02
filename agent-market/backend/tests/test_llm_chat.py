"""Real gemma4 user agent (OpenAI-compatible API): decides which skill to buy over MCP + MandatePay, pays, answers."""
import time

import httpx
import pytest
from conftest import login

USE_LLM = True


def _ollama_ready() -> bool:
    try:
        tags = httpx.get("http://localhost:11434/api/tags", timeout=3).json()
        return any(m["name"] == "gemma4:26b-a4b-it-q4_K_M" for m in tags.get("models", []))
    except Exception:  # noqa: BLE001
        return False


@pytest.mark.llm
@pytest.mark.skipif(not _ollama_ready(), reason="Ollama gemma4 not available")
def test_gemma4_agent_buys_skills(stack):
    c = login(stack["market"].url)
    sys_info = c.get("/api/v1/system").json()
    assert sys_info["llm"]["model"].startswith("gemma4")
    s = c.post("/api/v1/chat/sessions", json={"budget_usd": "0.50"}).json()
    run = c.post(f"/api/v1/chat/sessions/{s['id']}/messages",
                 json={"text": "Translate 'Agents handle today's payments' into Japanese"}).json()
    end = time.time() + 300
    r = {}
    while time.time() < end:
        r = c.get(f"/api/v1/chat/runs/{run['run_id']}").json()
        if r["status"] == "done":
            break
        time.sleep(1)
    events = r["events"]
    assert r["mode"].startswith("gemma4"), r.get("mode")
    results = [e for e in events if e["type"] == "tool_result"]
    calls = [e for e in results if not e.get("free")]  # the purchases (seller_info looks and reviews are free)
    assert calls and calls[0]["agent_id"] in ("translator", "translator-lite") and calls[0]["status"] == "succeeded", calls
    # the agent it bought was looked at first (seller_info), although AgentPort runs it itself
    looks = [e for e in results if e["tool"] == "seller_info" and e["agent_id"] == calls[0]["agent_id"]]
    assert looks and results.index(looks[0]) < results.index(calls[0]) and looks[0]["record"]["seller"], results
    llm_steps = [e for e in events if e["type"] == "llm"]
    assert llm_steps and llm_steps[0]["api"] == "ollama-native"                  # Ollama native API, 16k context
    answer = next(e for e in events if e["type"] == "assistant")["content"]
    assert answer and any("぀" <= ch <= "ヿ" or "一" <= ch <= "鿿" for ch in answer), answer
    spend = next(e for e in events if e["type"] == "spend")
    assert float(spend["total"]) > 0


@pytest.mark.llm
@pytest.mark.skipif(not _ollama_ready(), reason="Ollama gemma4 not available")
def test_gemma4_reads_the_built_in_guard_without_paying(stack):
    """The guard is built into the agent: gemma4 reads it with the free read-only tool and buys nothing."""
    c = login(stack["market"].url)
    s = c.post("/api/v1/chat/sessions", json={"budget_usd": "0.40"}).json()
    run = c.post(f"/api/v1/chat/sessions/{s['id']}/messages",
                 json={"text": "Check the Spend Guard and tell me my per-transaction limit and how much of this "
                               "conversation's budget is left"}).json()
    end, r = time.time() + 300, {}
    while time.time() < end:
        r = c.get(f"/api/v1/chat/runs/{run['run_id']}").json()
        if r["status"] == "done":
            break
        time.sleep(1)
    events = r["events"]
    used = [tc["name"] for e in events if e["type"] == "llm" for tc in e.get("tool_calls") or []]
    assert "spend_guard_status" in used, used
    assert not any(e["type"] == "tool_call" and e.get("paid") for e in events)      # no paid skill bought
    free = [e for e in events if e["type"] == "tool_call" and e["tool"] == "spend_guard_status"]
    assert free and free[0]["free"] is True and free[0]["paid"] is False             # shown as a free tool
    answer = next(e for e in events if e["type"] == "assistant")["content"]
    assert "1.00" in answer or "$1" in answer or "1 dollar" in answer.lower(), answer
    assert "0.40" in answer or "0.4" in answer, answer
