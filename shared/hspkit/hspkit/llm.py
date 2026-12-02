"""LLM client over Ollama's native chat API (default for an Ollama server) or the OpenAI-compatible Chat Completions API.

The default model is gemma4 26B-A4B MoE served by a local Ollama. Against Ollama the client talks to the native
``/api/chat`` endpoint, because only that one can set the context length: through Ollama's OpenAI-compatible ``/v1``
the model runs with the server's default context (4096 tokens), which cuts the last answer of a buyer run and makes
longer runs silently lose the start of the prompt. The native requests carry ``num_ctx`` (16384), thinking off and a
keep-alive. Any other server (OpenAI, vLLM, LM Studio, …) is spoken to over ``/v1/chat/completions``. Both
transports take and return the same thing: tool definitions in the OpenAI ``tools`` format, ``ToolCall`` objects,
``raw["message"]`` (the assistant message to append to the history) and ``truncated`` (the answer stopped at a
length limit, not because the model was done).

Environment
-----------
LLM_BASE_URL       default http://localhost:11434  server root, or an OpenAI base ending in /v1
LLM_MODEL          default gemma4:26b-a4b-it-q4_K_M
LLM_PROVIDER       ollama | openai               default: ollama when the base URL looks like Ollama (11434, "ollama")
LLM_API            ollama | openai               transport; default: ollama (native) for an Ollama server, else openai.
                                                 LLM_API=openai forces /v1 even against Ollama (then the server's
                                                 own context length applies: start it with OLLAMA_CONTEXT_LENGTH)
LLM_NUM_CTX        default 16384                 context length asked for on the native path
LLM_API_KEY        bearer key for OpenAI-compatible servers (optional for Ollama)
LLM_TIMEOUT        default 180 (seconds)         per request; the first request also loads the model (~18 GB)
LLM_DISABLED       set to 1 to force the deterministic fallback paths
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import time
import uuid
from dataclasses import dataclass, field
from typing import Any

import httpx

log = logging.getLogger("hspkit.llm")

DEFAULT_MODEL = "gemma4:26b-a4b-it-q4_K_M"
DEFAULT_NUM_CTX = 16384
KEEP_ALIVE = "30m"


class LlmUnavailable(RuntimeError):
    pass


@dataclass
class ToolCall:
    name: str
    arguments: dict[str, Any]
    id: str = ""


@dataclass
class ChatResult:
    content: str
    tool_calls: list[ToolCall] = field(default_factory=list)
    raw: dict[str, Any] = field(default_factory=dict)   # raw["message"]: assistant message to append to history
    elapsed: float = 0.0
    eval_tokens: int = 0
    prompt_tokens: int = 0
    finish_reason: str = ""  # "stop" | "tool_calls" | "length" | … as the server said it
    truncated: bool = False  # stopped at the context or output limit: the answer is cut, not finished


def tool_spec(name: str, description: str, properties: dict[str, Any], required: list[str] | None = None) -> dict:
    return {
        "type": "function",
        "function": {
            "name": name,
            "description": description,
            "parameters": {"type": "object", "properties": properties, "required": required or []},
        },
    }


class LlmClient:
    def __init__(self, base_url: str | None = None, model: str | None = None, timeout: float | None = None,
                 api: str | None = None, api_key: str | None = None, *, num_ctx: int | None = None,
                 transport: httpx.AsyncBaseTransport | None = None):
        base = (base_url or os.environ.get("LLM_BASE_URL") or "http://localhost:11434").rstrip("/")
        self.provider = (os.environ.get("LLM_PROVIDER")
                         or ("ollama" if ("11434" in base or "ollama" in base.lower()) else "openai")).lower()
        # an Ollama server is spoken to natively unless the caller insists on its OpenAI-compatible endpoint
        self.api = (api or os.environ.get("LLM_API") or ("ollama" if self.provider == "ollama" else "openai")).lower()
        if self.api not in ("ollama", "openai"):
            self.api = "openai"
        self.api_key = api_key if api_key is not None else os.environ.get("LLM_API_KEY", "")
        if base.endswith("/v1"):
            self.openai_base, self.root = base, base[:-3]
        else:
            self.openai_base, self.root = base + "/v1", base
        self.base_url = self.root
        self.model = model or os.environ.get("LLM_MODEL") or DEFAULT_MODEL
        self.timeout = timeout or float(os.environ.get("LLM_TIMEOUT", "180"))
        self.num_ctx = num_ctx or int(os.environ.get("LLM_NUM_CTX") or DEFAULT_NUM_CTX)
        self.disabled = os.environ.get("LLM_DISABLED", "").lower() in {"1", "true", "yes"}
        self._transport = transport  # tests only
        self._available: bool | None = None
        self._checked_at = 0.0
        self._keepalive_at = 0.0
        self.calls = 0

    # ------------------------------------------------------------------ discovery
    def _headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.api_key}"} if self.api_key else {}

    def _http(self, timeout: float) -> httpx.AsyncClient:
        return httpx.AsyncClient(timeout=timeout, transport=self._transport)

    async def available(self, refresh: bool = False) -> bool:
        if self.disabled:
            return False
        if not refresh and self._available is not None and time.time() - self._checked_at < 30:
            return self._available
        try:
            async with self._http(3) as c:
                if self.api == "openai":
                    r = await c.get(f"{self.openai_base}/models", headers=self._headers())
                    names = {m.get("id") for m in r.json().get("data", [])}
                else:
                    r = await c.get(f"{self.root}/api/tags")
                    names = {m.get("name") for m in r.json().get("models", [])}
                    names |= {m.get("model") for m in r.json().get("models", [])}
                self._available = self.model in names or f"{self.model}:latest" in names
        except Exception:  # noqa: BLE001
            self._available = False
        self._checked_at = time.time()
        return self._available

    def info(self) -> dict[str, Any]:
        return {"provider": self.provider, "api": "openai-chat-completions" if self.api == "openai" else "ollama-native",
                "base_url": self.openai_base if self.api == "openai" else self.root, "model": self.model,
                "num_ctx": self.num_ctx if self.api == "ollama" else None,
                "available": bool(self._available), "disabled": self.disabled, "calls": self.calls}

    # ------------------------------------------------------------------ chat
    async def chat(self, messages: list[dict[str, Any]], *, tools: list[dict] | None = None,
                   temperature: float = 0.2, json_mode: bool = False, think: bool = False,
                   num_ctx: int | None = None, max_tokens: int | None = None) -> ChatResult:
        if self.disabled:
            raise LlmUnavailable("LLM disabled")
        self.calls += 1
        if self.api == "openai":
            return await self._chat_openai(messages, tools=tools, temperature=temperature, json_mode=json_mode,
                                           think=think, max_tokens=max_tokens)
        return await self._chat_ollama(messages, tools=tools, temperature=temperature, json_mode=json_mode,
                                       think=think, num_ctx=num_ctx or self.num_ctx, max_tokens=max_tokens)

    async def _post(self, url: str, body: dict[str, Any], headers: dict[str, str] | None = None) -> dict[str, Any]:
        try:
            async with self._http(self.timeout) as c:
                r = await c.post(url, json=body, headers=headers or {})
        except httpx.HTTPError as e:
            self._available = False
            raise LlmUnavailable(f"LLM request failed: {type(e).__name__}: {e}") from e
        if r.status_code != 200:
            raise LlmUnavailable(f"LLM HTTP {r.status_code}: {r.text[:200]}")
        try:
            data = r.json()
        except ValueError as e:
            raise LlmUnavailable(f"LLM answer is not JSON: {r.text[:200]}") from e
        if not isinstance(data, dict):
            raise LlmUnavailable("LLM answer is not a JSON object")
        return data

    async def _chat_openai(self, messages: list[dict[str, Any]], *, tools: list[dict] | None, temperature: float,
                           json_mode: bool, think: bool, max_tokens: int | None) -> ChatResult:
        body: dict[str, Any] = {"model": self.model, "messages": to_openai_messages(messages), "temperature": temperature,
                                "stream": False}
        if max_tokens:
            body["max_tokens"] = max_tokens
        if tools:
            body["tools"] = tools
            body["tool_choice"] = "auto"
        if json_mode:
            body["response_format"] = {"type": "json_object"}
        if self.provider == "ollama" and not think:
            body["reasoning_effort"] = "none"      # gemma4 thinking off (Ollama OpenAI compatibility)
        t0 = time.time()
        data = await self._post(f"{self.openai_base}/chat/completions", body, self._headers())
        choice = (data.get("choices") or [{}])[0]
        msg = choice.get("message") or {}
        calls: list[ToolCall] = []
        out_calls: list[dict[str, Any]] = []
        for tc in msg.get("tool_calls") or []:
            fn = tc.get("function") or {}
            raw_args = fn.get("arguments") or "{}"
            args = _parse_args(raw_args)
            cid = tc.get("id") or ("call_" + uuid.uuid4().hex[:10])
            calls.append(ToolCall(name=fn.get("name", ""), arguments=args, id=cid))
            out_calls.append({"id": cid, "type": "function", "function": {
                "name": fn.get("name", ""), "arguments": raw_args if isinstance(raw_args, str) else json.dumps(raw_args)}})
        content = strip_thinking(msg.get("content") or "")
        assistant: dict[str, Any] = {"role": "assistant", "content": content}
        if out_calls:
            assistant["tool_calls"] = out_calls
        usage = data.get("usage") or {}
        reason = str(choice.get("finish_reason") or "")
        self._schedule_keepalive()
        return ChatResult(content=content, tool_calls=calls, raw={**data, "message": assistant}, elapsed=time.time() - t0,
                          eval_tokens=int(usage.get("completion_tokens") or 0),
                          prompt_tokens=int(usage.get("prompt_tokens") or 0),
                          finish_reason=reason, truncated=reason == "length")

    async def _chat_ollama(self, messages: list[dict[str, Any]], *, tools: list[dict] | None, temperature: float,
                           json_mode: bool, think: bool, num_ctx: int, max_tokens: int | None) -> ChatResult:
        body: dict[str, Any] = {"model": self.model, "messages": to_ollama_messages(messages), "stream": False,
                                "think": think, "options": {"temperature": temperature, "num_ctx": num_ctx},
                                "keep_alive": KEEP_ALIVE}
        if max_tokens:
            body["options"]["num_predict"] = max_tokens
        if tools:
            body["tools"] = tools
        if json_mode:
            body["format"] = "json"
        t0 = time.time()
        data = await self._post(f"{self.root}/api/chat", body)
        msg = data.get("message") or {}
        calls: list[ToolCall] = []
        out_calls: list[dict[str, Any]] = []
        for tc in msg.get("tool_calls") or []:
            fn = tc.get("function") or {}
            args = _parse_args(fn.get("arguments") or {})
            # Ollama gives no call ids on every version: one is made up so tool results can be paired with calls
            cid = tc.get("id") or ("call_" + uuid.uuid4().hex[:10])
            calls.append(ToolCall(name=fn.get("name", ""), arguments=args, id=cid))
            out_calls.append({"id": cid, "type": "function", "function": {"name": fn.get("name", ""), "arguments": args}})
        content = strip_thinking(msg.get("content") or "")
        assistant: dict[str, Any] = {"role": "assistant", "content": content}
        if out_calls:
            assistant["tool_calls"] = out_calls
        reason = str(data.get("done_reason") or "")
        return ChatResult(content=content, tool_calls=calls, raw={**data, "message": assistant}, elapsed=time.time() - t0,
                          eval_tokens=int(data.get("eval_count") or 0), prompt_tokens=int(data.get("prompt_eval_count") or 0),
                          finish_reason="tool_calls" if calls and reason == "stop" else reason,
                          truncated=reason == "length")

    def _schedule_keepalive(self) -> None:
        """OpenAI-compatible requests cannot carry Ollama's keep_alive; refresh it natively (≤ once a minute)."""
        if self.provider != "ollama" or time.time() - self._keepalive_at < 60:
            return
        self._keepalive_at = time.time()

        async def _ping() -> None:
            try:
                async with self._http(10) as c:
                    await c.post(f"{self.root}/api/generate", json={"model": self.model, "keep_alive": KEEP_ALIVE})
            except Exception:  # noqa: BLE001 - best effort
                pass

        try:
            asyncio.get_running_loop().create_task(_ping())
        except RuntimeError:
            pass

    async def complete_json(self, system: str, user: str, *, temperature: float = 0.1) -> Any:
        res = await self.chat([{"role": "system", "content": system}, {"role": "user", "content": user}],
                              temperature=temperature, json_mode=True)
        return parse_json_loose(res.content)

    async def warmup(self) -> bool:
        if not await self.available(refresh=True):
            return False
        try:
            await self.chat([{"role": "user", "content": "ping"}], max_tokens=1)
            return True
        except LlmUnavailable:
            return False


def _parse_args(args: Any) -> dict[str, Any]:
    if isinstance(args, dict):
        return args
    try:
        v = json.loads(args or "{}")
        return v if isinstance(v, dict) else {"_raw": v}
    except (json.JSONDecodeError, TypeError):
        return {"_raw": args}


def to_openai_messages(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Normalise history to the OpenAI wire format.

    * assistant ``tool_calls`` get ids and JSON-string arguments (native Ollama history uses dicts)
    * ``tool`` messages get the ``tool_call_id`` of the matching call (in order) and lose ``tool_name``
    * unanswered tool calls are trimmed so every ``tool_call_id`` has exactly one response
    """
    out: list[dict[str, Any]] = []
    i = 0
    while i < len(messages):
        m = dict(messages[i])
        if m.get("role") == "assistant" and m.get("tool_calls"):
            calls = []
            for tc in m["tool_calls"]:
                fn = dict(tc.get("function") or {})
                args = fn.get("arguments")
                calls.append({"id": tc.get("id") or ("call_" + uuid.uuid4().hex[:10]), "type": "function",
                              "function": {"name": fn.get("name", ""),
                                           "arguments": args if isinstance(args, str) else json.dumps(args or {}, ensure_ascii=False)}})
            j = i + 1
            responses = []
            while j < len(messages) and messages[j].get("role") == "tool":
                responses.append(dict(messages[j]))
                j += 1
            answered = calls[:len(responses)]
            m["tool_calls"] = answered
            if not answered:
                m.pop("tool_calls")
            m["content"] = m.get("content") or ""
            out.append(m)
            for k, resp in enumerate(responses[:len(answered)]):
                out.append({"role": "tool", "tool_call_id": resp.get("tool_call_id") or answered[k]["id"],
                            "content": resp.get("content") if isinstance(resp.get("content"), str)
                            else json.dumps(resp.get("content"), ensure_ascii=False)})
            i = j
            continue
        if m.get("role") == "tool":
            i += 1          # orphan tool message (no preceding call) — drop
            continue
        m.pop("tool_name", None)
        out.append(m)
        i += 1
    return out


def to_ollama_messages(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Normalise history to Ollama's native chat format.

    * assistant ``tool_calls`` carry their arguments as objects (OpenAI-format history has JSON strings)
    * a ``tool`` message names its tool in ``tool_name`` (taken from ``name`` or from the call it answers, in order)
      and carries text content
    * tool messages with no call before them are dropped, as on the OpenAI path
    """
    out: list[dict[str, Any]] = []
    pending: list[str] = []  # names of the calls of the last assistant message not answered yet, in order
    by_id: dict[str, str] = {}
    calling = False  # the last message other than a tool result was an assistant message with tool calls
    for src in messages:
        m = dict(src)
        role = m.get("role")
        if role == "assistant":
            calls = []
            pending = []
            calling = bool(m.get("tool_calls"))
            for tc in m.get("tool_calls") or []:
                fn = dict(tc.get("function") or {})
                name = str(fn.get("name") or "")
                calls.append({**({"id": tc["id"]} if tc.get("id") else {}),
                              "function": {"name": name, "arguments": _parse_args(fn.get("arguments") or {})}})
                pending.append(name)
                if tc.get("id"):
                    by_id[str(tc["id"])] = name
            m = {"role": "assistant", "content": m.get("content") or ""}
            if calls:
                m["tool_calls"] = calls
            out.append(m)
            continue
        if role == "tool":
            if not calling or not pending:  # no call before it, or every call is answered already
                continue
            name = m.get("tool_name") or m.get("name") or by_id.get(str(m.get("tool_call_id") or "")) \
                or (pending[0] if pending else "")
            if name in pending:
                pending.remove(name)
            else:
                pending.pop(0)
            content = m.get("content")
            out.append({"role": "tool", "tool_name": name,
                        "content": content if isinstance(content, str) else json.dumps(content, ensure_ascii=False)})
            continue
        m.pop("tool_name", None)
        m.pop("tool_call_id", None)
        calling = False
        out.append(m)
    return out


_THINK_RE = re.compile(r"<think>.*?</think>", re.S)


def strip_thinking(text: str) -> str:
    return _THINK_RE.sub("", text).strip()


def parse_json_loose(text: str) -> Any:
    text = text.strip()
    if text.startswith("```"):
        text = re.sub(r"^```[a-zA-Z]*\n?", "", text)
        text = re.sub(r"\n?```$", "", text)
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        m = re.search(r"(\{.*\}|\[.*\])", text, re.S)
        if m:
            return json.loads(m.group(1))
        raise


def tool_message(name: str, payload: Any, call_id: str | None = None) -> dict[str, Any]:
    content = payload if isinstance(payload, str) else json.dumps(payload, ensure_ascii=False, default=str)
    if len(content) > 12000:
        content = content[:12000] + "…(truncated)"
    msg: dict[str, Any] = {"role": "tool", "tool_name": name, "content": content}
    if call_id:
        msg["tool_call_id"] = call_id
    return msg
