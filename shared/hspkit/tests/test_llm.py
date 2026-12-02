"""hspkit.llm.LlmClient: Ollama's native API by default for an Ollama server (16k context, thinking off, keep-alive),
/v1 when asked for or for any other server, and the same results from both (tool calls, history, JSON mode,
truncation)."""
import asyncio
import json

import httpx
import pytest
from hspkit.llm import (
    LlmClient,
    LlmUnavailable,
    to_ollama_messages,
    to_openai_messages,
    tool_message,
    tool_spec,
)

ENV = ("LLM_API", "LLM_BASE_URL", "LLM_PROVIDER", "LLM_MODEL", "LLM_NUM_CTX", "LLM_TIMEOUT", "LLM_DISABLED", "LLM_API_KEY")
TOOLS = [tool_spec("add", "Add two numbers", {"a": {"type": "integer"}, "b": {"type": "integer"}}, ["a", "b"])]


@pytest.fixture(autouse=True)
def clean_env(monkeypatch):
    for name in ENV:
        monkeypatch.delenv(name, raising=False)


class Server:
    """Answers like Ollama (native and /v1) and keeps what it was sent."""

    def __init__(self, native=None, openai=None, status=200):
        self.seen: list[tuple[str, dict]] = []
        self.native, self.openai, self.status = native or [], openai or [], status

    def handle(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        body = json.loads(request.content or b"{}") if request.method == "POST" else {}
        self.seen.append((path, body))
        if self.status != 200:
            return httpx.Response(self.status, text="model failed to parse the tool call")
        if path == "/api/tags":
            return httpx.Response(200, json={"models": [{"name": "gemma4:26b-a4b-it-q4_K_M", "model": "gemma4:26b-a4b-it-q4_K_M"}]})
        if path == "/v1/models":
            return httpx.Response(200, json={"data": [{"id": "gemma4:26b-a4b-it-q4_K_M"}]})
        if path == "/api/chat":
            return httpx.Response(200, json=self.native.pop(0))
        if path == "/v1/chat/completions":
            return httpx.Response(200, json=self.openai.pop(0))
        return httpx.Response(200, json={})

    def client(self, **kw) -> LlmClient:
        return LlmClient(transport=httpx.MockTransport(self.handle), **kw)


def native(content="", calls=None, reason="stop", ids=True):
    msg = {"role": "assistant", "content": content}
    if calls:
        msg["tool_calls"] = [{**({"id": f"call_{i}"} if ids else {}), "function": {"index": i, "name": n, "arguments": a}}
                             for i, (n, a) in enumerate(calls)]
    return {"model": "gemma4", "message": msg, "done": True, "done_reason": reason, "eval_count": 7,
            "prompt_eval_count": 91}


def openai(content="", calls=None, reason="stop"):
    msg = {"role": "assistant", "content": content}
    if calls:
        msg["tool_calls"] = [{"id": f"call_{i}", "type": "function", "function": {"name": n, "arguments": json.dumps(a)}}
                             for i, (n, a) in enumerate(calls)]
    return {"choices": [{"message": msg, "finish_reason": reason}], "usage": {"prompt_tokens": 91, "completion_tokens": 7}}


def test_an_ollama_server_is_spoken_to_natively_with_a_16k_context_unless_told_otherwise(monkeypatch):
    assert LlmClient().api == "ollama" and LlmClient().info()["api"] == "ollama-native"
    assert LlmClient("http://localhost:11434/v1").api == "ollama"           # an OpenAI base of Ollama: still native
    assert LlmClient("https://api.example.com/v1").api == "openai"           # any other server: /v1
    monkeypatch.setenv("LLM_API", "openai")
    assert LlmClient().api == "openai" and LlmClient().info()["api"] == "openai-chat-completions"
    monkeypatch.setenv("LLM_API", "ollama")
    monkeypatch.setenv("LLM_NUM_CTX", "32768")
    assert LlmClient().num_ctx == 32768

    srv = Server(native=[native("hi")])
    res = asyncio.run(srv.client().chat([{"role": "user", "content": "x"}], tools=TOOLS, max_tokens=50))
    path, body = srv.seen[-1]
    assert path == "/api/chat" and body["think"] is False and body["keep_alive"] == "30m" and body["stream"] is False
    assert body["options"] == {"temperature": 0.2, "num_ctx": 32768, "num_predict": 50} and body["tools"] == TOOLS
    assert res.content == "hi" and not res.truncated and res.finish_reason == "stop" and res.prompt_tokens == 91


def test_native_tool_calls_and_tool_results_round_trip():
    srv = Server(native=[native(calls=[("add", {"a": 1, "b": 2})], ids=False), native("3")])
    llm = srv.client()
    msgs = [{"role": "system", "content": "s"}, {"role": "user", "content": "1+2"}]
    res = asyncio.run(llm.chat(msgs, tools=TOOLS))
    assert [(c.name, c.arguments) for c in res.tool_calls] == [("add", {"a": 1, "b": 2})]
    assert res.tool_calls[0].id.startswith("call_") and res.finish_reason == "tool_calls"   # an id is made up
    assert res.raw["message"]["tool_calls"][0]["function"]["arguments"] == {"a": 1, "b": 2}
    msgs += [res.raw["message"], tool_message("add", {"result": 3}, res.tool_calls[0].id)]
    asyncio.run(llm.chat(msgs, tools=TOOLS))
    sent = srv.seen[-1][1]["messages"]
    assert sent[-1] == {"role": "tool", "tool_name": "add", "content": '{"result": 3}'}
    assert sent[-2]["tool_calls"][0]["function"] == {"name": "add", "arguments": {"a": 1, "b": 2}}


def test_the_same_history_goes_to_either_transport():
    hist = [{"role": "user", "content": "q"},
            {"role": "assistant", "content": "", "tool_calls": [
                {"id": "c1", "type": "function", "function": {"name": "add", "arguments": '{"a": 1}'}},
                {"id": "c2", "type": "function", "function": {"name": "seller", "arguments": {"agent_id": "x"}}}]},
            {"role": "tool", "tool_call_id": "c1", "name": "add", "content": "1"},
            {"role": "tool", "tool_call_id": "c2", "content": {"ok": True}},
            {"role": "tool", "tool_call_id": "c9", "content": "orphan"},
            {"role": "user", "content": "go on"},
            {"role": "tool", "content": "orphan after a user turn"}]
    nat = to_ollama_messages(hist)
    assert nat[1]["tool_calls"][0]["function"]["arguments"] == {"a": 1}
    assert [(m["tool_name"], m["content"]) for m in nat if m["role"] == "tool"] == [("add", "1"), ("seller", '{"ok": true}')]
    assert nat[-1] == {"role": "user", "content": "go on"}
    oai = to_openai_messages(hist)
    assert [m["tool_call_id"] for m in oai if m["role"] == "tool"] == ["c1", "c2"]
    assert json.loads(oai[1]["tool_calls"][1]["function"]["arguments"]) == {"agent_id": "x"}


def test_a_cut_answer_is_marked_truncated_on_both_transports():
    srv = Server(native=[native("1 2 3", reason="length")], openai=[openai("1 2 3", reason="length")])
    assert asyncio.run(srv.client().chat([{"role": "user", "content": "x"}])).truncated
    res = asyncio.run(srv.client(api="openai").chat([{"role": "user", "content": "x"}]))
    assert res.truncated and res.finish_reason == "length"


def test_openai_path_is_unchanged_when_forced():
    srv = Server(openai=[openai(calls=[("add", {"a": 1, "b": 2})])])
    llm = srv.client(api="openai")
    res = asyncio.run(llm.chat([{"role": "user", "content": "x"}], tools=TOOLS))
    path, body = srv.seen[0]
    assert path == "/v1/chat/completions" and body["reasoning_effort"] == "none" and body["tool_choice"] == "auto"
    assert "options" not in body and res.tool_calls[0].arguments == {"a": 1, "b": 2}
    assert res.raw["message"]["tool_calls"][0]["function"]["arguments"] == '{"a": 1, "b": 2}'


def test_json_mode_and_availability_on_the_native_path():
    srv = Server(native=[native('```json\n{"patch": {"daily_limit_usd": "3.00"}}\n```')])
    llm = srv.client()
    assert asyncio.run(llm.available(refresh=True)) is True and srv.seen[-1][0] == "/api/tags"
    out = asyncio.run(llm.complete_json("sys", "user"))
    assert out == {"patch": {"daily_limit_usd": "3.00"}} and srv.seen[-1][1]["format"] == "json"
    assert asyncio.run(srv.client(model="other:1b").available(refresh=True)) is False


def test_a_server_error_is_llm_unavailable(monkeypatch):
    with pytest.raises(LlmUnavailable):
        asyncio.run(Server(status=500).client().chat([{"role": "user", "content": "x"}], tools=TOOLS))
    monkeypatch.setenv("LLM_DISABLED", "1")
    with pytest.raises(LlmUnavailable):
        asyncio.run(Server().client().chat([{"role": "user", "content": "x"}]))
