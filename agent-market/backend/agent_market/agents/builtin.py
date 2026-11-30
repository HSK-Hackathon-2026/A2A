"""Built-in market agents: web search, translation, image generation, summarization.

Each agent publishes a price list (가격표). Handlers receive the frozen input and an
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
        raise AgentInputError(f"input.{key} (문자열) 이 필요합니다")
    if len(v) > max_len:
        raise AgentInputError(f"input.{key} 는 최대 {max_len:,}자입니다")
    return v.strip()


# ------------------------------------------------------------------ search
OFFLINE_CORPUS = [
    ("HSP (HashKey Settlement Platform)", "HashKey 의 결제·정산 플랫폼. 가맹점이 Cart Mandate 를 만들면 지불자가 Payment Mandate 에 지갑 서명하고 게이트웨이가 온체인 결제를 검증·실행한다. HMAC 인증, ES256K 가맹점 서명, 웹훅을 제공한다.", "hsp hashkey 결제 정산 settlement payment"),
    ("x402 프로토콜", "HTTP 402 Payment Required 상태코드를 이용해 API 호출 단위로 스테이블코인 결제를 요구하는 개방형 결제 프로토콜. 클라이언트는 결제 증명을 헤더에 실어 재요청한다.", "x402 http 402 결제 api 스테이블코인"),
    ("AP2 (Agent Payments Protocol)", "AI 에이전트 결제를 위한 프로토콜. 가맹점의 Cart Mandate 와 사용자의 Payment Mandate 를 검증 가능한 디지털 자격증명(VDC)으로 표현해 거래 범위와 권한을 암호학적으로 묶는다.", "ap2 agent payments mandate 에이전트 결제"),
    ("EIP-712", "이더리움 구조화 데이터 서명 표준. 지갑이 사람이 읽을 수 있는 타입 데이터에 서명하게 해 피싱 위험을 줄이며 EIP-3009, Permit2 등에 쓰인다.", "eip712 서명 signature typed data 지갑"),
    ("EIP-3009 transferWithAuthorization", "토큰 보유자가 오프체인 서명으로 이체를 승인하고 제3자가 가스를 내고 실행하는 표준. USDC 가 지원하며 nonce 로 재사용을 막는다.", "eip3009 usdc 이체 서명 gasless"),
    ("스테이블코인", "법정화폐 가치에 연동되도록 설계된 암호자산. USDC, USDT 가 대표적이며 소액·국경 간 결제와 에이전트 간 자동 결제에 활용된다.", "stablecoin usdc usdt 스테이블코인 결제"),
    ("HashKey Chain", "HashKey 가 운영하는 EVM 호환 레이어2 블록체인. 테스트넷 체인 ID 는 133, 메인넷은 177 이다.", "hashkey chain 블록체인 레이어2 evm"),
    ("MCP (Model Context Protocol)", "LLM 애플리케이션이 외부 도구·데이터에 연결하기 위한 개방형 프로토콜. 서버가 tools, resources, prompts 를 노출하고 Claude 같은 클라이언트가 이를 호출한다.", "mcp model context protocol claude 도구"),
    ("Gemma", "Google 이 공개한 오픈 가중치 언어모델 계열. Gemma 4 는 MoE 구조 변형을 포함해 로컬 추론과 도구 호출을 지원한다.", "gemma google llm moe 로컬 모델"),
    ("Mixture of Experts", "여러 전문가 하위 네트워크 중 일부만 활성화해 연산량을 줄이는 신경망 구조. 26B-A4B 처럼 전체 파라미터 대비 활성 파라미터가 작다.", "moe mixture experts 전문가 모델"),
    ("Saga 패턴", "분산 트랜잭션을 여러 로컬 트랜잭션으로 나누고 실패 시 보상 트랜잭션으로 되돌리는 설계 패턴.", "saga 보상 트랜잭션 롤백 분산"),
    ("서울", "대한민국의 수도이자 최대 도시. 한강을 중심으로 발달했으며 정치·경제·문화의 중심지다.", "서울 seoul 수도 한국"),
    ("부산", "대한민국 제2의 도시이자 최대 항구 도시. 해운대, 광안리 해변으로 유명하다.", "부산 busan 항구 해변"),
    ("제주도", "대한민국 최남단의 화산섬. 한라산과 해안 경관으로 유명한 관광지다.", "제주 jeju 섬 관광 한라산"),
    ("오사카", "일본 간사이 지방의 중심 도시. 먹거리와 상업 문화로 알려져 있다.", "오사카 osaka 일본 여행"),
    ("인공지능 에이전트", "목표를 받아 스스로 계획하고 도구를 호출해 작업을 수행하는 AI 시스템. 결제 권한을 위임할 때는 한도와 정책 통제가 필요하다.", "ai agent 에이전트 자율 인공지능"),
    ("RAG (검색 증강 생성)", "외부 문서를 검색해 LLM 프롬프트에 넣어 답변 정확도를 높이는 기법.", "rag retrieval 검색 증강 생성"),
    ("블록 확정성(Finality)", "블록에 포함된 트랜잭션이 되돌려질 수 없게 확정되는 성질. 확인 블록 수가 늘수록 재구성 위험이 줄어든다.", "finality 확정 블록 reorg 컨펌"),
]


def _tokens(s: str) -> list[str]:
    return [t for t in re.split(r"[^0-9a-zA-Z가-힣]+", s.lower()) if len(t) > 1]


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
    lang = "ko" if re.search(r"[가-힣]", q) else "en"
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
        raise AgentInputError(f"target_lang 은 {', '.join(LANGS)} 중 하나여야 합니다")
    source = "ko" if re.search(r"[가-힣]", text) else "ja" if re.search(r"[ぁ-んァ-ン]", text) else "en"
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
            "chars": len(text), "note": "LLM 미사용 — 사전 기반 근사 번역"}


# ------------------------------------------------------------------ image generation
ART_DIRECTOR = (
    "You are an art director for a vector illustration renderer. Given the user's image request, reply with JSON only: "
    '{"title": short Korean title (<=20 chars), "subtitle": short caption (<=30 chars), '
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
        raise AgentInputError("quality 는 standard | hd | ultra 중 하나입니다")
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
    parts = re.split(r"(?<=[.!?。])\s+|(?<=다\.)\s*|\n+", re.sub(r"[ \t]+", " ", text))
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
                {"role": "system", "content": f"Summarize the user's text in Korean in at most {n} sentences. "
                                              "Then list up to 3 key points as '- ' bullets. Output plain text."},
                {"role": "user", "content": text}], temperature=0.2, max_tokens=600)
            return {"summary": res.content.strip(), "engine": ctx.llm.model, "chars": len(text)}
        except LlmUnavailable:
            pass
    return {"summary": extractive_summary(text, n), "engine": "extractive-fallback", "chars": len(text)}


# ------------------------------------------------------------------ catalogue
PROVIDERS = [
    {"id": "market-labs", "name": "Market Labs", "description": "검색·요약 등 범용 정보 에이전트 공급자"},
    {"id": "linguabridge", "name": "LinguaBridge", "description": "다국어 번역 에이전트 공급자"},
    {"id": "pixelforge", "name": "PixelForge", "description": "이미지 생성 에이전트 공급자"},
    {"id": "translite", "name": "TransLite", "description": "짧은 문장 전용 저가 번역 공급자"},
    {"id": "sketchbot", "name": "SketchBot", "description": "저가 스케치 이미지 공급자"},
]

BUILTIN_AGENTS: list[dict[str, Any]] = [
    {
        "id": "web-search", "name": "웹 검색 에이전트", "provider_id": "market-labs", "category": "검색", "icon": "🔎",
        "handler": web_search, "tags": ["검색", "위키백과", "리서치"],
        "summary": "질의에 맞는 웹(위키백과) 문서를 찾아 제목·요약·링크를 돌려줍니다.",
        "description": "한국어/영어 질의를 받아 위키백과 검색 API로 상위 문서를 찾습니다. deep 모드는 본문 요약(extract)까지 포함합니다. "
                       "네트워크가 없으면 내장 지식베이스로 대체합니다.",
        "pricing": {"model": "tiered", "field": "depth", "default": "basic",
                    "tiers": {"basic": {"price": "0.01", "label": "기본 검색 (4건)"},
                              "deep": {"price": "0.03", "label": "심층 검색 (8건+본문)"}}},
        "input_schema": {"type": "object", "required": ["query"], "properties": {
            "query": {"type": "string", "description": "검색어"},
            "depth": {"type": "string", "enum": ["basic", "deep"], "description": "검색 깊이"}}},
        "sample_input": {"query": "스테이블코인 결제", "depth": "basic"}, "featured": 1,
    },
    {
        "id": "translator", "name": "번역 에이전트", "provider_id": "linguabridge", "category": "언어", "icon": "🌐",
        "handler": translate, "tags": ["번역", "다국어", "gemma4"],
        "summary": "gemma4 기반 다국어 번역. 1,000자 단위 과금.",
        "description": "한국어·영어·일본어·중국어·스페인어·프랑스어·독일어·베트남어 간 번역. 로컬 gemma4 26B-A4B MoE 모델을 사용하며, "
                       "모델이 없으면 사전 기반 근사 번역으로 대체합니다.",
        "pricing": {"model": "per_unit", "field": "text", "unit_size": 1000, "unit_label": "1,000자",
                    "price_per_unit": "0.01", "min": "0.005", "max": "0.50"},
        "input_schema": {"type": "object", "required": ["text", "target_lang"], "properties": {
            "text": {"type": "string", "description": "번역할 텍스트"},
            "target_lang": {"type": "string", "enum": list(LANGS), "description": "목표 언어 코드"}}},
        "sample_input": {"text": "안녕하세요, 만나서 반갑습니다. 오늘 결제는 에이전트가 처리합니다.", "target_lang": "en"},
        "featured": 1,
    },
    {
        "id": "image-gen", "name": "이미지 생성 에이전트", "provider_id": "pixelforge", "category": "이미지", "icon": "🎨",
        "handler": generate_image, "tags": ["이미지", "일러스트", "생성"],
        "summary": "프롬프트로 일러스트를 생성합니다. 품질별 가격표(512px / 1024px / 2048px 포스터).",
        "description": "gemma4 아트 디렉터가 장면(배경·시간대·피사체·팔레트)을 설계하고 벡터 렌더러가 SVG/PNG 이미지를 만듭니다. "
                       "ultra(포스터) 등급은 $1.20 로 기본 지출 정책(건당 $1.00)을 넘어 가드 차단 데모에 쓰입니다.",
        "pricing": {"model": "tiered", "field": "quality", "default": "standard",
                    "tiers": {"standard": {"price": "0.04", "label": "표준 512px"},
                              "hd": {"price": "0.08", "label": "HD 1024px"},
                              "ultra": {"price": "1.20", "label": "포스터 2048px"}}},
        "input_schema": {"type": "object", "required": ["prompt"], "properties": {
            "prompt": {"type": "string", "description": "그릴 장면 설명"},
            "quality": {"type": "string", "enum": ["standard", "hd", "ultra"], "description": "품질 등급"}}},
        "sample_input": {"prompt": "노을 지는 바다 위를 나는 로켓", "quality": "standard"}, "featured": 1,
    },
    {
        "id": "summarizer", "name": "문서 요약 에이전트", "provider_id": "market-labs", "category": "언어", "icon": "📝",
        "handler": summarize, "tags": ["요약", "문서"],
        "summary": "긴 문서를 핵심 문장과 요점으로 요약합니다.",
        "description": "gemma4 로 한국어 요약과 핵심 요점을 생성합니다. 모델이 없으면 추출 요약으로 대체합니다.",
        "pricing": {"model": "per_unit", "field": "text", "unit_size": 2000, "unit_label": "2,000자",
                    "price_per_unit": "0.005", "min": "0.005", "max": "0.20"},
        "input_schema": {"type": "object", "required": ["text"], "properties": {
            "text": {"type": "string", "description": "요약할 문서"},
            "sentences": {"type": "integer", "description": "요약 문장 수"}}},
        "sample_input": {"text": "이번 분기 신규 서비스는 3개 고객사를 대상으로 시범 운영되었다. A사는 결제 연동을 완료했고 B사는 데이터 이관이 지연되고 있다. "
                                 "지연 원인은 레거시 파일의 메타데이터 누락이다. C사는 다음 달 착수 예정이다.", "sentences": 2},
    },
    {
        "id": "translator-lite", "name": "라이트 번역", "provider_id": "translite", "category": "언어", "icon": "💬",
        "handler": translate_lite, "tags": ["번역", "저가", "짧은 문장"],
        "summary": "1,000자 이하 짧은 문장 전용 저가 번역. 호출당 정액.",
        "description": "짧은 문장(최대 1,000자)만 처리하는 대신 저렴한 경쟁 번역 에이전트입니다. 긴 문서는 번역 에이전트(LinguaBridge)를 쓰세요.",
        "pricing": {"model": "per_call", "price": "0.004"},
        "input_schema": {"type": "object", "required": ["text", "target_lang"], "properties": {
            "text": {"type": "string", "description": "번역할 텍스트 (최대 1,000자)"},
            "target_lang": {"type": "string", "enum": list(LANGS), "description": "목표 언어 코드"}}},
        "sample_input": {"text": "오늘 회의는 3시에 시작합니다.", "target_lang": "en"},
    },
    {
        "id": "sketch-image", "name": "스케치 이미지", "provider_id": "sketchbot", "category": "이미지", "icon": "✏️",
        "handler": sketch_image, "tags": ["이미지", "저가", "스케치"],
        "summary": "키워드 기반 절차적 스케치(512px). 아트 디렉터 없이 빠르고 저렴합니다.",
        "description": "LLM 아트 디렉터 없이 키워드로 장면을 구성하는 저가 이미지 에이전트입니다. 품질보다 속도·비용이 중요할 때 적합합니다.",
        "pricing": {"model": "per_call", "price": "0.015"},
        "input_schema": {"type": "object", "required": ["prompt"], "properties": {
            "prompt": {"type": "string", "description": "그릴 장면 설명"}}},
        "sample_input": {"prompt": "밤하늘 아래 도시"},
    },
]


def offline_mode() -> bool:
    return os.environ.get("SEARCH_OFFLINE", "").lower() in {"1", "true", "yes"}


def parse_maybe_json(text: str) -> Any:
    try:
        return parse_json_loose(text)
    except (ValueError, json.JSONDecodeError):
        return None
