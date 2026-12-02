"""Word stats agent — an example of an agent uploaded to AgentPort as Python code.

Rules
- Define a top-level run(input) function. input is the JSON object (dict) sent by the caller.
- Return a dict / list / str / number (anything JSON-serializable).
- Allowed modules: json, math, re, datetime, statistics, collections, itertools, random, hashlib, string, ...
- Network and file access, eval/exec/open/getattr and dunder (__x__) attribute access are blocked. Maximum run time: 10 seconds.
"""
import re
from collections import Counter


def run(input):
    text = str(input.get("text", ""))
    words = re.findall(r"[0-9A-Za-z\uac00-\ud7a3]+", text)  # letters, digits and Hangul syllables
    sentences = [s for s in re.split(r"[.!?。]\s*", text) if s.strip()]
    top = Counter(w.lower() for w in words).most_common(5)
    return {
        "chars": len(text),
        "words": len(words),
        "sentences": len(sentences),
        "avg_word_len": round(sum(len(w) for w in words) / len(words), 2) if words else 0,
        "top_words": [{"word": w, "count": c} for w, c in top],
    }
