"""Built-in market agents: web search, translation, image generation, summarization.

Each agent publishes a price list. Handlers receive the frozen input and an
AgentContext (LLM client, media dir) and return a JSON-serialisable result.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
from collections import Counter
from dataclasses import dataclass
from html import unescape
from pathlib import Path
from typing import Any

import httpx
from hspkit.llm import LlmClient, LlmUnavailable, parse_json_loose
from hspkit.util import new_id

from .imagegen import fallback_spec, normalize_spec, render_svg, svg_to_png

log = logging.getLogger("agent_market.agents")


@dataclass
class AgentContext:
    llm: LlmClient
    media_dir: Path
    public_url: str
    invocation_id: str
    offline_search: bool = False


class AgentInputError(ValueError):
    pass


def _req(input_: dict[str, Any], key: str, max_len: int = 20000) -> str:
    v = input_.get(key)
    if not isinstance(v, str) or not v.strip():
        raise AgentInputError(f"input.{key} (string) is required")
    if len(v) > max_len:
        raise AgentInputError(f"input.{key} must be at most {max_len:,} characters")
    return v.strip()


# ------------------------------------------------------------------ search
# (title, text, search keywords). The keywords are only used for matching, never shown: besides English they keep the
# Korean search terms so that Korean queries (the agent also searches Korean Wikipedia) still find entries offline.
OFFLINE_CORPUS = [
    ("HSP (HashKey Settlement Platform)", "HashKey's payment and settlement platform. A merchant creates a Cart Mandate, the payer signs a Payment Mandate with their wallet, and the gateway verifies and executes the payment on chain. It provides HMAC authentication, ES256K merchant signatures and webhooks.", "hsp hashkey settlement payment 결제 정산"),
    ("x402 protocol", "An open payment protocol that uses the HTTP 402 Payment Required status code to request a stablecoin payment per API call. The client retries the request with a payment proof in a header.", "x402 http 402 payment api stablecoin 결제 스테이블코인"),
    ("AP2 (Agent Payments Protocol)", "A protocol for payments made by AI agents. It expresses the merchant's Cart Mandate and the user's Payment Mandate as verifiable digital credentials (VDCs), cryptographically binding the scope and authority of a transaction.", "ap2 agent payments mandate 에이전트 결제"),
    ("EIP-712", "The Ethereum standard for signing structured data. Wallets sign human-readable typed data, which reduces phishing risk; EIP-3009, Permit2 and others use it.", "eip712 signature typed data wallet 서명 지갑"),
    ("EIP-3009 transferWithAuthorization", "A standard in which a token holder approves a transfer with an off-chain signature and a third party pays the gas to execute it. USDC supports it, and a nonce prevents reuse.", "eip3009 usdc transfer signature gasless 이체 서명"),
    ("Stablecoins", "Crypto assets designed to track the value of a fiat currency. USDC and USDT are the best known; they are used for small and cross-border payments and for automatic payments between agents.", "stablecoin usdc usdt payment 스테이블코인 결제"),
    ("HashKey Chain", "An EVM-compatible layer-2 blockchain operated by HashKey. The testnet chain ID is 133 and the mainnet chain ID is 177.", "hashkey chain blockchain layer2 evm 블록체인 레이어2"),
    ("MCP (Model Context Protocol)", "An open protocol for connecting LLM applications to external tools and data. A server exposes tools, resources and prompts, and clients such as Claude call them.", "mcp model context protocol claude tools 도구"),
    ("Gemma", "A family of open-weight language models released by Google. Gemma 4 includes MoE variants and supports local inference and tool calling.", "gemma google llm moe local model 로컬 모델"),
    ("Mixture of Experts", "A neural network architecture that activates only some of its expert sub-networks to reduce compute. As in 26B-A4B, the active parameters are a small share of the total.", "moe mixture experts model 전문가 모델"),
    ("Saga pattern", "A design pattern that splits a distributed transaction into several local transactions and undoes them with compensating transactions on failure.", "saga compensation transaction rollback distributed 보상 트랜잭션 롤백 분산"),
    ("Seoul", "The capital and largest city of South Korea. It grew up along the Han River and is the country's political, economic and cultural center.", "seoul capital korea 서울 수도 한국"),
    ("Busan", "South Korea's second-largest city and its largest port, known for Haeundae and Gwangalli beaches.", "busan port beach korea 부산 항구 해변"),
    ("Jeju Island", "A volcanic island at the southern tip of South Korea, a tourist destination known for Hallasan and its coastal scenery.", "jeju island travel hallasan 제주 섬 관광 한라산"),
    ("Osaka", "The main city of Japan's Kansai region, known for its food and merchant culture.", "osaka japan travel 오사카 일본 여행"),
    ("AI agents", "AI systems that take a goal, plan on their own and call tools to get the work done. Delegating payment authority to them requires limits and policy controls.", "ai agent autonomous artificial intelligence 에이전트 자율 인공지능"),
    ("RAG (retrieval-augmented generation)", "A technique that retrieves external documents and adds them to the LLM prompt to make answers more accurate.", "rag retrieval augmented generation search 검색 증강 생성"),
    ("Block finality", "The property that a transaction included in a block can no longer be reversed. The more confirmation blocks, the lower the risk of a reorg.", "finality block reorg confirmation 확정 블록 컨펌"),
]


# \uac00-\ud7a3 in the regexes below = the Hangul syllable range (Korean text)
def _tokens(s: str) -> list[str]:
    return [t for t in re.split(r"[^0-9a-zA-Z\uac00-\ud7a3]+", s.lower()) if len(t) > 1]


def offline_search(q: str, n: int) -> list[dict[str, Any]]:
    qt = set(_tokens(q))
    scored = []
    for title, text, tags in OFFLINE_CORPUS:
        bag = set(_tokens(title + " " + tags + " " + text))
        score = len(qt & bag) + sum(1 for t in qt if any(t in b or b in t for b in bag)) * 0.3
        if score > 0:
            scored.append((score, title, text))
    scored.sort(key=lambda x: -x[0])
    return [{"title": t, "url": f"offline://kb/{t}", "snippet": x[:160], "extract": x} for _, t, x in scored[:n]]


async def web_search(input_: dict[str, Any], ctx: AgentContext) -> dict[str, Any]:
    q = _req(input_, "query", 300)
    depth = input_.get("depth") or "basic"
    n = 8 if depth == "deep" else 4
    lang = "ko" if re.search(r"[\uac00-\ud7a3]", q) else "en"
    if ctx.offline_search:
        return {"query": q, "source": "offline-kb", "results": offline_search(q, n)}
    try:
        async with httpx.AsyncClient(timeout=8, headers={"User-Agent": "HSP-Agent-Market-Demo/1.0 (search agent)"}) as c:
            r = await c.get(f"https://{lang}.wikipedia.org/w/api.php", params={
                "action": "query", "list": "search", "srsearch": q, "format": "json", "srlimit": n, "utf8": 1})
            hits = r.json().get("query", {}).get("search", [])
            titles = [h["title"] for h in hits]
            extracts: dict[str, str] = {}
            if titles and depth == "deep":
                r2 = await c.get(f"https://{lang}.wikipedia.org/w/api.php", params={
                    "action": "query", "prop": "extracts", "exintro": 1, "explaintext": 1, "exlimit": n,
                    "titles": "|".join(titles), "format": "json", "utf8": 1})
                for p in r2.json().get("query", {}).get("pages", {}).values():
                    extracts[p.get("title", "")] = (p.get("extract") or "")[:600]
        results = [{"title": h["title"], "url": f"https://{lang}.wikipedia.org/wiki/{h['title'].replace(' ', '_')}",
                    "snippet": unescape(re.sub(r"<[^>]+>", "", h.get("snippet", ""))),
                    "extract": extracts.get(h["title"], "")} for h in hits]
        if results:
            return {"query": q, "source": f"wikipedia-{lang}", "results": results}
    except (httpx.HTTPError, ValueError) as e:
        log.info("wikipedia unavailable, using offline KB: %s", e)
    return {"query": q, "source": "offline-kb", "results": offline_search(q, n)}


# ------------------------------------------------------------------ translation
LANGS = {"ko": "Korean", "en": "English", "ja": "Japanese", "zh": "Chinese (Simplified)", "es": "Spanish",
         "fr": "French", "de": "German", "vi": "Vietnamese"}
# offline fallback dictionary (language data: Korean <-> English phrases)
PHRASEBOOK = {
    ("ko", "en"): {"안녕하세요": "Hello", "감사합니다": "Thank you", "만나서 반갑습니다": "Nice to meet you",
                   "결제": "payment", "에이전트": "agent", "데이터": "data", "여행": "travel", "예산": "budget"},
    ("en", "ko"): {"hello": "안녕하세요", "thank you": "감사합니다", "nice to meet you": "만나서 반갑습니다",
                   "payment": "결제", "agent": "에이전트"},
}


async def translate(input_: dict[str, Any], ctx: AgentContext) -> dict[str, Any]:
    text = _req(input_, "text", 8000)
    target = (input_.get("target_lang") or "en").lower()
    if target not in LANGS:
        raise AgentInputError(f"target_lang must be one of {', '.join(LANGS)}")
    source = "ko" if re.search(r"[\uac00-\ud7a3]", text) else "ja" if re.search(r"[ぁ-んァ-ン]", text) else "en"
    if await ctx.llm.available():
        try:
            res = await ctx.llm.chat([
                {"role": "system", "content": f"You are a professional translator. Translate the user's text into "
                                              f"{LANGS[target]}. Preserve meaning, tone and formatting. Output ONLY the translation."},
                {"role": "user", "content": text}], temperature=0.1, max_tokens=2048)
            return {"translation": res.content.strip(), "source_lang": source, "target_lang": target,
                    "engine": ctx.llm.model, "chars": len(text)}
        except LlmUnavailable as e:
            log.info("translation LLM failed: %s", e)
    book = PHRASEBOOK.get((source, target), {})
    out = text
    for k, v in sorted(book.items(), key=lambda kv: -len(kv[0])):
        out = re.sub(re.escape(k), v, out, flags=re.I)
    return {"translation": out, "source_lang": source, "target_lang": target, "engine": "phrasebook-fallback",
            "chars": len(text), "note": "No LLM — approximate phrasebook translation"}


# ------------------------------------------------------------------ image generation
ART_DIRECTOR = (
    "You are an art director for a vector illustration renderer. Given the user's image request, reply with JSON only: "
    '{"title": short English title (<=20 chars), "subtitle": short caption (<=30 chars), '
    '"scene": one of ["mountains","city","sea","space","forest","desert","snow","abstract"], '
    '"time": one of ["day","sunset","night","dawn"], '
    '"subject": one of ["cat","dog","rocket","tree","house","car","robot","heart","star","coin","none"], '
    '"palette": [4 hex colors: sky top, sky bottom, ground light, ground dark], '
    '"elements": subset of ["sun","moon","clouds","stars","birds","aurora"]}'
)
SIZES = {"standard": 512, "hd": 1024, "ultra": 2048}


async def generate_image(input_: dict[str, Any], ctx: AgentContext) -> dict[str, Any]:
    prompt = _req(input_, "prompt", 500)
    quality = input_.get("quality") or "standard"
    if quality not in SIZES:
        raise AgentInputError("quality must be one of standard | hd | ultra")
    engine = "procedural-fallback"
    spec = fallback_spec(prompt)
    if await ctx.llm.available():
        try:
            raw = await ctx.llm.complete_json(ART_DIRECTOR, prompt)
            spec = normalize_spec(raw, prompt)
            engine = f"{ctx.llm.model} + svg-renderer"
        except (LlmUnavailable, ValueError, json.JSONDecodeError) as e:
            log.info("art director LLM failed: %s", e)
    size = SIZES[quality]
    svg = render_svg(spec, size, seed=prompt + ctx.invocation_id)
    ctx.media_dir.mkdir(parents=True, exist_ok=True)
    mid = new_id("img")
    (ctx.media_dir / f"{mid}.svg").write_text(svg, encoding="utf-8")
    has_png = await asyncio.to_thread(svg_to_png, svg, ctx.media_dir / f"{mid}.png")
    return {"image_url": f"{ctx.public_url}/media/{mid}.svg",
            "png_url": f"{ctx.public_url}/media/{mid}.png" if has_png else None,
            "width": size, "height": size, "quality": quality, "spec": spec, "engine": engine, "prompt": prompt}


async def translate_lite(input_: dict[str, Any], ctx: AgentContext) -> dict[str, Any]:
    """Cheaper short-text translator (max 1,000 chars, same engine, smaller output budget)."""
    text = _req(input_, "text", 1000)
    out = await translate({**input_, "text": text}, ctx)
    out["tier"] = "lite"
    return out


async def sketch_image(input_: dict[str, Any], ctx: AgentContext) -> dict[str, Any]:
    """Budget image agent: procedural sketch without the LLM art director (512px only)."""
    prompt = _req(input_, "prompt", 300)
    spec = fallback_spec(prompt)
    svg = render_svg(spec, 512, seed=prompt + ctx.invocation_id)
    ctx.media_dir.mkdir(parents=True, exist_ok=True)
    mid = new_id("img")
    (ctx.media_dir / f"{mid}.svg").write_text(svg, encoding="utf-8")
    has_png = await asyncio.to_thread(svg_to_png, svg, ctx.media_dir / f"{mid}.png")
    return {"image_url": f"{ctx.public_url}/media/{mid}.svg",
            "png_url": f"{ctx.public_url}/media/{mid}.png" if has_png else None,
            "width": 512, "height": 512, "quality": "sketch", "spec": spec, "engine": "procedural-sketch", "prompt": prompt}


# ------------------------------------------------------------------ summarization
def _sentences(text: str) -> list[str]:
    parts = re.split(r"(?<=[.!?。])\s+|(?<=\ub2e4\.)\s*|\n+", re.sub(r"[ \t]+", " ", text))  # \ub2e4\. = Korean "-da."
    return [p.strip() for p in parts if len(p.strip()) > 5]


def extractive_summary(text: str, n: int) -> str:
    sents = _sentences(text)
    freq = Counter(_tokens(text))
    scored = sorted(((sum(freq[t] for t in _tokens(s)) / max(4, len(_tokens(s))) + (0.5 if i == 0 else 0), i, s)
                     for i, s in enumerate(sents)), reverse=True)[:max(1, n)]
    return " ".join(s for _, _, s in sorted(scored, key=lambda x: x[1]))


async def summarize(input_: dict[str, Any], ctx: AgentContext) -> dict[str, Any]:
    text = _req(input_, "text", 30000)
    n = int(input_.get("sentences") or 3)
    if await ctx.llm.available() and len(text) > 200:
        try:
            res = await ctx.llm.chat([
                {"role": "system", "content": f"Summarize the user's text in English in at most {n} sentences. "
                                              "Then list up to 3 key points as '- ' bullets. Output plain text."},
                {"role": "user", "content": text}], temperature=0.2, max_tokens=600)
            return {"summary": res.content.strip(), "engine": ctx.llm.model, "chars": len(text)}
        except LlmUnavailable:
            pass
    return {"summary": extractive_summary(text, n), "engine": "extractive-fallback", "chars": len(text)}


# ------------------------------------------------------------------ catalogue
PROVIDERS = [
    {"id": "market-labs", "name": "Market Labs", "description": "Provider of general-purpose information agents such as search and summarization"},
    {"id": "linguabridge", "name": "LinguaBridge", "description": "Provider of multilingual translation agents"},
    {"id": "pixelforge", "name": "PixelForge", "description": "Provider of image generation agents"},
    {"id": "translite", "name": "TransLite", "description": "Low-cost translation provider for short texts"},
    {"id": "sketchbot", "name": "SketchBot", "description": "Low-cost sketch image provider"},
]

BUILTIN_AGENTS: list[dict[str, Any]] = [
    {
        "id": "web-search", "name": "Web search agent", "provider_id": "market-labs", "category": "Search", "icon": "🔎",
        "handler": web_search, "tags": ["search", "Wikipedia", "research"],
        "summary": "Finds web (Wikipedia) articles for a query and returns their titles, snippets and links.",
        "description": "Takes a query in English or Korean and finds the top articles with the Wikipedia search API. Deep mode also "
                       "includes article extracts. Without a network connection it falls back to a built-in knowledge base.",
        "pricing": {"model": "tiered", "field": "depth", "default": "basic",
                    "tiers": {"basic": {"price": "0.01", "label": "Basic search (4 results)"},
                              "deep": {"price": "0.03", "label": "Deep search (8 results + extracts)"}}},
        "input_schema": {"type": "object", "required": ["query"], "properties": {
            "query": {"type": "string", "description": "Search query"},
            "depth": {"type": "string", "enum": ["basic", "deep"], "description": "Search depth"}}},
        "sample_input": {"query": "stablecoin payments", "depth": "basic"}, "featured": 1,
    },
    {
        "id": "translator", "name": "Translation agent", "provider_id": "linguabridge", "category": "Language", "icon": "🌐",
        "handler": translate, "tags": ["translation", "multilingual", "gemma4"],
        "summary": "Multilingual translation powered by gemma4. Billed per 1,000 characters.",
        "description": "Translates between Korean, English, Japanese, Chinese, Spanish, French, German and Vietnamese. Runs the local "
                       "gemma4 26B-A4B MoE model and falls back to an approximate phrasebook translation when the model is unavailable.",
        "pricing": {"model": "per_unit", "field": "text", "unit_size": 1000, "unit_label": "1,000 chars",
                    "price_per_unit": "0.01", "min": "0.005", "max": "0.50"},
        "input_schema": {"type": "object", "required": ["text", "target_lang"], "properties": {
            "text": {"type": "string", "description": "Text to translate"},
            "target_lang": {"type": "string", "enum": list(LANGS), "description": "Target language code"}}},
        "sample_input": {"text": "Hello, nice to meet you. An agent handles today's payment.", "target_lang": "ko"},
        "featured": 1,
    },
    {
        "id": "image-gen", "name": "Image generation agent", "provider_id": "pixelforge", "category": "Image", "icon": "🎨",
        "handler": generate_image, "tags": ["image", "illustration", "generation"],
        "summary": "Generates an illustration from a prompt. Priced by quality (512px / 1024px / 2048px poster).",
        "description": "A gemma4 art director designs the scene (setting, time of day, subject, palette) and a vector renderer "
                       "produces the SVG/PNG image. The ultra (poster) tier costs $1.20, above the default spend policy "
                       "($1.00 per transaction), so it is used to demo a guard block.",
        "pricing": {"model": "tiered", "field": "quality", "default": "standard",
                    "tiers": {"standard": {"price": "0.04", "label": "Standard 512px"},
                              "hd": {"price": "0.08", "label": "HD 1024px"},
                              "ultra": {"price": "1.20", "label": "Poster 2048px"}}},
        "input_schema": {"type": "object", "required": ["prompt"], "properties": {
            "prompt": {"type": "string", "description": "Scene to draw"},
            "quality": {"type": "string", "enum": ["standard", "hd", "ultra"], "description": "Quality tier"}}},
        "sample_input": {"prompt": "A rocket flying over the sea at sunset", "quality": "standard"}, "featured": 1,
    },
    {
        "id": "summarizer", "name": "Document summarizer", "provider_id": "market-labs", "category": "Language", "icon": "📝",
        "handler": summarize, "tags": ["summary", "documents"],
        "summary": "Summarizes a long document into key sentences and points.",
        "description": "Writes a summary and key points with gemma4. Falls back to an extractive summary when the model is "
                       "unavailable.",
        "pricing": {"model": "per_unit", "field": "text", "unit_size": 2000, "unit_label": "2,000 chars",
                    "price_per_unit": "0.005", "min": "0.005", "max": "0.20"},
        "input_schema": {"type": "object", "required": ["text"], "properties": {
            "text": {"type": "string", "description": "Document to summarize"},
            "sentences": {"type": "integer", "description": "Number of summary sentences"}}},
        "sample_input": {"text": "This quarter the new service ran as a pilot with three customers. Company A finished the payment "
                                 "integration, while data migration at Company B is delayed. The delay is caused by missing metadata "
                                 "in legacy files. Company C is scheduled to start next month.", "sentences": 2},
    },
    {
        "id": "translator-lite", "name": "Translator Lite", "provider_id": "translite", "category": "Language", "icon": "💬",
        "handler": translate_lite, "tags": ["translation", "low-cost", "short text"],
        "summary": "Low-cost translation for short texts of up to 1,000 characters. Flat price per call.",
        "description": "A cheaper rival translation agent that handles only short texts (up to 1,000 characters). For long "
                       "documents, use the Translation agent (LinguaBridge).",
        "pricing": {"model": "per_call", "price": "0.004"},
        "input_schema": {"type": "object", "required": ["text", "target_lang"], "properties": {
            "text": {"type": "string", "description": "Text to translate (up to 1,000 characters)"},
            "target_lang": {"type": "string", "enum": list(LANGS), "description": "Target language code"}}},
        "sample_input": {"text": "Today's meeting starts at 3 p.m.", "target_lang": "ko"},
    },
    {
        "id": "sketch-image", "name": "Sketch image", "provider_id": "sketchbot", "category": "Image", "icon": "✏️",
        "handler": sketch_image, "tags": ["image", "low-cost", "sketch"],
        "summary": "Keyword-based procedural sketch (512px). Fast and cheap, with no art director.",
        "description": "A low-cost image agent that composes the scene from keywords, without the LLM art director. A good fit "
                       "when speed and cost matter more than quality.",
        "pricing": {"model": "per_call", "price": "0.015"},
        "input_schema": {"type": "object", "required": ["prompt"], "properties": {
            "prompt": {"type": "string", "description": "Scene to draw"}}},
        "sample_input": {"prompt": "A city under the night sky"},
    },
]


def offline_mode() -> bool:
    return os.environ.get("SEARCH_OFFLINE", "").lower() in {"1", "true", "yes"}


def parse_maybe_json(text: str) -> Any:
    try:
        return parse_json_loose(text)
    except (ValueError, json.JSONDecodeError):
        return None
