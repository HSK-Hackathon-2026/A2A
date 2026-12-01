"""Image agent renderer: an LLM 'art director' picks a scene spec, this module renders it as SVG (and PNG)."""
from __future__ import annotations

import hashlib
import logging
import math
import random
import re
from html import escape
from pathlib import Path
from typing import Any

log = logging.getLogger("agent_market.image")

SCENES = ["mountains", "city", "sea", "space", "forest", "desert", "snow", "abstract"]
TIMES = ["day", "sunset", "night", "dawn"]
SUBJECTS = ["cat", "dog", "rocket", "tree", "house", "car", "robot", "heart", "star", "coin", "none"]

# Keyword tables for the fallback spec (language data): English and Korean words, so prompts in either language
# (e.g. a sentence Delego has just translated into Korean) still pick a matching subject, scene and time of day.
# English words match whole words (see _mentions); Korean words match inside a word, where particles attach.
KEYWORDS = {
    "cat": ["고양이", "cat", "kitten", "kitty", "냥"],
    "dog": ["강아지", "개", "dog", "puppy", "puppies"],
    "rocket": ["로켓", "rocket", "spaceship", "우주선"],
    "tree": ["나무", "tree", "숲"],
    "house": ["집", "house", "home", "cottage", "마을"],
    "car": ["자동차", "car", "차"],
    "robot": ["로봇", "robot", "에이전트", "agent", "ai"],
    "heart": ["사랑", "하트", "love", "heart"],
    "coin": ["코인", "결제", "coin", "money", "payment", "stablecoin", "돈", "스테이블", "usdc"],
    "star": ["별", "star"],
}
SCENE_KEYWORDS = {
    "mountains": ["산", "mountain", "hill", "alps", "등산", "알프스"],
    "city": ["도시", "city", "cities", "town", "street", "skyline", "building", "서울", "빌딩", "야경"],
    "sea": ["바다", "sea", "ocean", "beach", "wave", "해변", "제주", "파도"],
    "space": ["우주", "space", "galaxy", "galaxies", "planet", "은하", "행성"],
    "forest": ["숲", "forest", "jungle", "woods", "정글"],
    "desert": ["사막", "desert"],
    "snow": ["눈", "snow", "snowy", "winter", "겨울"],
}
TIME_KEYWORDS = {"night": ["밤", "night", "moon", "midnight", "야경", "달"],
                 "sunset": ["노을", "sunset", "evening", "dusk", "석양", "저녁"],
                 "dawn": ["새벽", "dawn", "sunrise", "morning", "아침"]}


def _mentions(text: str, word: str) -> bool:
    """English keywords match whole words, plural -s/-es included ("ai" is not in "mountain", "cat" not in
    "category", "car" not in "card"); Korean keywords match inside a word."""
    if word.isascii():
        return re.search(rf"\b{re.escape(word)}(?:s|es)?\b", text) is not None
    return word in text


PALETTES = {
    "day": ["#8EC5FF", "#E0F2FF", "#4C8C4A", "#2F5D3A"],
    "sunset": ["#FF7E5F", "#FEB47B", "#6A3093", "#2C2A4A"],
    "night": ["#0F2027", "#203A43", "#2C5364", "#0B132B"],
    "dawn": ["#FAD0C4", "#FFD1FF", "#7F7FD5", "#4B4E8C"],
}


def fallback_spec(prompt: str) -> dict[str, Any]:
    p = prompt.lower()

    def pick(table: dict[str, list[str]], default: str) -> str:
        for k, words in table.items():
            if any(_mentions(p, w) for w in words):
                return k
        return default

    h = int(hashlib.sha256(prompt.encode()).hexdigest(), 16)
    scene = pick(SCENE_KEYWORDS, SCENES[h % len(SCENES)])
    time = pick(TIME_KEYWORDS, TIMES[(h >> 8) % len(TIMES)])
    subject = pick(KEYWORDS, "none")
    title = re.sub(r"\s+", " ", prompt).strip()[:28]
    return {"title": title, "subtitle": "", "scene": scene, "time": time, "subject": subject,
            "palette": PALETTES[time], "elements": ["clouds"] if time == "day" else ["stars"] if time == "night" else []}


def normalize_spec(spec: dict[str, Any], prompt: str) -> dict[str, Any]:
    base = fallback_spec(prompt)
    out = dict(base)
    if isinstance(spec, dict):
        for k in ("title", "subtitle"):
            if isinstance(spec.get(k), str):
                out[k] = spec[k][:40]
        if spec.get("scene") in SCENES:
            out["scene"] = spec["scene"]
        if spec.get("time") in TIMES:
            out["time"] = spec["time"]
        if spec.get("subject") in SUBJECTS:
            out["subject"] = spec["subject"]
        pal = spec.get("palette")
        if isinstance(pal, list) and len(pal) >= 4 and all(isinstance(c, str) and re.fullmatch(r"#[0-9a-fA-F]{6}", c) for c in pal[:4]):
            out["palette"] = pal[:4]
        else:
            out["palette"] = PALETTES[out["time"]]
        els = spec.get("elements")
        if isinstance(els, list):
            out["elements"] = [e for e in els if e in ("sun", "moon", "clouds", "stars", "birds", "aurora")][:4]
    return out


def _subject_svg(subject: str, cx: float, cy: float, s: float, accent: str) -> str:
    """Simple vector icons so PNG output does not depend on emoji fonts."""
    if subject == "cat":
        return (f'<g transform="translate({cx},{cy}) scale({s})" fill="#2B2B2B">'
                '<ellipse cx="0" cy="30" rx="38" ry="30"/><circle cx="0" cy="-18" r="26"/>'
                '<polygon points="-24,-30 -18,-58 -4,-38"/><polygon points="24,-30 18,-58 4,-38"/>'
                '<path d="M30 45 Q70 40 60 5" stroke="#2B2B2B" stroke-width="8" fill="none" stroke-linecap="round"/>'
                '<circle cx="-9" cy="-20" r="4" fill="#FFD54F"/><circle cx="9" cy="-20" r="4" fill="#FFD54F"/></g>')
    if subject == "dog":
        return (f'<g transform="translate({cx},{cy}) scale({s})" fill="#8D6E63">'
                '<ellipse cx="0" cy="30" rx="40" ry="28"/><circle cx="0" cy="-16" r="26"/>'
                '<ellipse cx="-26" cy="-14" rx="9" ry="20" fill="#5D4037"/><ellipse cx="26" cy="-14" rx="9" ry="20" fill="#5D4037"/>'
                '<circle cx="-9" cy="-20" r="4" fill="#111"/><circle cx="9" cy="-20" r="4" fill="#111"/>'
                '<ellipse cx="0" cy="-6" rx="7" ry="5" fill="#111"/></g>')
    if subject == "rocket":
        return (f'<g transform="translate({cx},{cy}) rotate(-20) scale({s})">'
                '<path d="M0 -70 C25 -40 25 20 15 45 L-15 45 C-25 20 -25 -40 0 -70Z" fill="#ECEFF1"/>'
                f'<circle cx="0" cy="-15" r="11" fill="{accent}"/>'
                '<path d="M-15 25 L-35 55 L-12 45Z M15 25 L35 55 L12 45Z" fill="#E53935"/>'
                '<path d="M-10 45 Q0 85 10 45Z" fill="#FFB300"/></g>')
    if subject == "tree":
        return (f'<g transform="translate({cx},{cy}) scale({s})"><rect x="-8" y="10" width="16" height="50" fill="#6D4C41"/>'
                '<circle cx="0" cy="-10" r="38" fill="#43A047"/><circle cx="-24" cy="10" r="26" fill="#388E3C"/>'
                '<circle cx="24" cy="10" r="26" fill="#2E7D32"/></g>')
    if subject == "house":
        return (f'<g transform="translate({cx},{cy}) scale({s})"><rect x="-45" y="-10" width="90" height="70" fill="#FFF3E0"/>'
                '<polygon points="-55,-10 0,-60 55,-10" fill="#D84315"/><rect x="-12" y="25" width="24" height="35" fill="#6D4C41"/>'
                f'<rect x="-38" y="5" width="20" height="18" fill="{accent}"/><rect x="18" y="5" width="20" height="18" fill="{accent}"/></g>')
    if subject == "car":
        return (f'<g transform="translate({cx},{cy}) scale({s})"><path d="M-70 20 L-55 -10 L-25 -30 L30 -30 L55 -5 L75 5 L75 25 L-70 25Z" fill="#E53935"/>'
                f'<path d="M-20 -24 L25 -24 L42 -6 L-38 -6Z" fill="{accent}"/>'
                '<circle cx="-40" cy="28" r="14" fill="#212121"/><circle cx="45" cy="28" r="14" fill="#212121"/></g>')
    if subject == "robot":
        return (f'<g transform="translate({cx},{cy}) scale({s})"><rect x="-38" y="-50" width="76" height="60" rx="14" fill="#CFD8DC"/>'
                f'<circle cx="-15" cy="-22" r="9" fill="{accent}"/><circle cx="15" cy="-22" r="9" fill="{accent}"/>'
                '<rect x="-15" y="-4" width="30" height="5" rx="2" fill="#455A64"/><line x1="0" y1="-50" x2="0" y2="-68" stroke="#90A4AE" stroke-width="4"/>'
                '<circle cx="0" cy="-72" r="6" fill="#FF7043"/><rect x="-46" y="16" width="92" height="56" rx="12" fill="#B0BEC5"/></g>')
    if subject == "heart":
        return (f'<g transform="translate({cx},{cy}) scale({s})"><path d="M0 40 C-60 0 -45 -55 0 -25 C45 -55 60 0 0 40Z" fill="#E91E63"/></g>')
    if subject == "coin":
        return (f'<g transform="translate({cx},{cy}) scale({s})"><circle r="50" fill="#FFC107"/><circle r="40" fill="#FFB300"/>'
                '<text x="0" y="14" text-anchor="middle" font-size="42" font-weight="700" fill="#FFF8E1" font-family="Helvetica, Arial">$</text></g>')
    if subject == "star":
        pts = " ".join(f"{math.cos(math.radians(-90 + i * 36)) * (50 if i % 2 == 0 else 22):.1f},"
                       f"{math.sin(math.radians(-90 + i * 36)) * (50 if i % 2 == 0 else 22):.1f}" for i in range(10))
        return f'<g transform="translate({cx},{cy}) scale({s})"><polygon points="{pts}" fill="#FFEB3B"/></g>'
    return ""


def render_svg(spec: dict[str, Any], size: int, seed: str) -> str:
    rnd = random.Random(seed)
    w = h = size
    c1, c2, c3, c4 = spec["palette"][:4]
    k = size / 512
    parts = [f'<svg xmlns="http://www.w3.org/2000/svg" width="{w}" height="{h}" viewBox="0 0 512 512">',
             '<defs>'
             f'<linearGradient id="sky" x1="0" y1="0" x2="0" y2="1"><stop offset="0" stop-color="{c1}"/><stop offset="1" stop-color="{c2}"/></linearGradient>'
             f'<linearGradient id="ground" x1="0" y1="0" x2="0" y2="1"><stop offset="0" stop-color="{c3}"/><stop offset="1" stop-color="{c4}"/></linearGradient>'
             '<radialGradient id="glow"><stop offset="0" stop-color="#FFFFFF" stop-opacity=".9"/><stop offset="1" stop-color="#FFFFFF" stop-opacity="0"/></radialGradient>'
             '</defs>', '<rect width="512" height="512" fill="url(#sky)"/>']
    els = set(spec.get("elements") or [])
    t = spec["time"]
    if t == "night" or "stars" in els or spec["scene"] == "space":
        for _ in range(70):
            parts.append(f'<circle cx="{rnd.uniform(0, 512):.0f}" cy="{rnd.uniform(0, 330):.0f}" r="{rnd.uniform(.6, 2.2):.1f}" fill="#FFFFFF" opacity="{rnd.uniform(.4, 1):.2f}"/>')
    if "aurora" in els:
        parts.append('<path d="M0 120 Q128 60 256 130 T512 110 L512 170 Q384 140 256 190 T0 170Z" fill="#69F0AE" opacity=".25"/>')
    if t in ("night",) or "moon" in els:
        parts.append('<circle cx="400" cy="100" r="60" fill="url(#glow)"/><circle cx="400" cy="100" r="30" fill="#FFF9C4"/>')
    elif t in ("day", "sunset", "dawn") or "sun" in els:
        sy = 110 if t == "day" else 250
        parts.append(f'<circle cx="370" cy="{sy}" r="90" fill="url(#glow)"/><circle cx="370" cy="{sy}" r="42" fill="#FFF176"/>')
    if "clouds" in els or t == "day":
        for _ in range(3):
            x, y = rnd.uniform(40, 460), rnd.uniform(60, 180)
            parts.append(f'<g fill="#FFFFFF" opacity=".85"><ellipse cx="{x:.0f}" cy="{y:.0f}" rx="46" ry="18"/>'
                         f'<ellipse cx="{x - 26:.0f}" cy="{y + 6:.0f}" rx="28" ry="14"/><ellipse cx="{x + 28:.0f}" cy="{y + 5:.0f}" rx="30" ry="13"/></g>')
    if "birds" in els:
        for _ in range(4):
            x, y = rnd.uniform(60, 300), rnd.uniform(80, 200)
            parts.append(f'<path d="M{x:.0f} {y:.0f} q8 -8 16 0 q8 -8 16 0" stroke="#263238" stroke-width="2.5" fill="none"/>')
    sc = spec["scene"]
    if sc == "mountains" or sc == "snow":
        pts = [(0, 400)] + [(x, rnd.uniform(200, 330)) for x in range(0, 560, 70)] + [(512, 400)]
        parts.append('<polygon points="' + " ".join(f"{x:.0f},{y:.0f}" for x, y in pts) + f'" fill="{c3}" opacity=".75"/>')
        pts = [(0, 512)] + [(x, rnd.uniform(270, 380)) for x in range(-40, 600, 90)] + [(512, 512)]
        parts.append('<polygon points="' + " ".join(f"{x:.0f},{y:.0f}" for x, y in pts) + '" fill="url(#ground)"/>')
        if sc == "snow":
            parts.append('<rect y="420" width="512" height="92" fill="#F5F9FF"/>')
            for _ in range(80):
                parts.append(f'<circle cx="{rnd.uniform(0, 512):.0f}" cy="{rnd.uniform(0, 512):.0f}" r="{rnd.uniform(1, 3):.1f}" fill="#FFFFFF" opacity=".9"/>')
    elif sc == "city":
        x = 0.0
        while x < 512:
            bw, bh = rnd.uniform(30, 70), rnd.uniform(120, 300)
            parts.append(f'<rect x="{x:.0f}" y="{512 - bh:.0f}" width="{bw:.0f}" height="{bh:.0f}" fill="{c4}" opacity=".92"/>')
            for wy in range(int(512 - bh + 12), 500, 18):
                for wx in range(int(x + 6), int(x + bw - 8), 12):
                    if rnd.random() < (0.55 if t == "night" else 0.25):
                        parts.append(f'<rect x="{wx}" y="{wy}" width="6" height="8" fill="#FFE082" opacity=".9"/>')
            x += bw + rnd.uniform(2, 8)
    elif sc == "sea":
        parts.append(f'<rect y="330" width="512" height="182" fill="{c3}"/>')
        for i in range(6):
            y = 345 + i * 28
            parts.append(f'<path d="M0 {y} Q64 {y - 10} 128 {y} T256 {y} T384 {y} T512 {y}" stroke="#FFFFFF" stroke-width="2" fill="none" opacity=".35"/>')
    elif sc == "forest":
        for _ in range(16):
            x, y = rnd.uniform(-20, 530), rnd.uniform(330, 470)
            hh = rnd.uniform(70, 140)
            parts.append(f'<polygon points="{x:.0f},{y - hh:.0f} {x - 30:.0f},{y:.0f} {x + 30:.0f},{y:.0f}" fill="{c4}" opacity=".9"/>')
        parts.append(f'<rect y="440" width="512" height="72" fill="{c3}"/>')
    elif sc == "desert":
        parts.append(f'<path d="M0 380 Q130 330 260 380 T512 370 L512 512 L0 512Z" fill="{c3}"/>'
                     f'<path d="M0 430 Q160 390 300 440 T512 430 L512 512 L0 512Z" fill="{c4}"/>')
    elif sc == "space":
        parts.append(f'<circle cx="120" cy="380" r="150" fill="{c3}"/><ellipse cx="120" cy="380" rx="220" ry="40" fill="none" stroke="{c2}" stroke-width="6" opacity=".7"/>')
    else:
        for _ in range(9):
            parts.append(f'<circle cx="{rnd.uniform(0, 512):.0f}" cy="{rnd.uniform(0, 512):.0f}" r="{rnd.uniform(30, 140):.0f}" '
                         f'fill="{rnd.choice([c1, c2, c3, c4])}" opacity="{rnd.uniform(.25, .6):.2f}"/>')
    parts.append(_subject_svg(spec.get("subject", "none"), 256, 330, 1.25, c2))
    title = escape(spec.get("title") or "")
    sub = escape(spec.get("subtitle") or "")
    if title:
        parts.append('<rect x="0" y="0" width="512" height="64" fill="#000000" opacity=".25"/>'
                     f'<text x="256" y="42" text-anchor="middle" font-size="26" font-weight="700" fill="#FFFFFF" '
                     f'font-family="Apple SD Gothic Neo, Noto Sans KR, Helvetica, Arial, sans-serif">{title}</text>')
    if sub:
        parts.append(f'<text x="256" y="496" text-anchor="middle" font-size="16" fill="#FFFFFF" opacity=".9" '
                     f'font-family="Apple SD Gothic Neo, Noto Sans KR, Helvetica, Arial, sans-serif">{sub}</text>')
    parts.append("</svg>")
    _ = k
    return "".join(parts)


def svg_to_png(svg: str, path: Path) -> bool:
    try:
        import cairosvg  # type: ignore[import-untyped]

        cairosvg.svg2png(bytestring=svg.encode("utf-8"), write_to=str(path))
        return True
    except Exception as e:  # noqa: BLE001 - optional dependency / native lib
        log.info("PNG conversion unavailable: %s", e)
        return False
