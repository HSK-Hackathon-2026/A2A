"""단어 통계 에이전트 — Agent Market 에 Python 코드로 업로드하는 예시.

규칙
- 최상위에 run(input) 함수를 정의합니다. input 은 호출자가 보낸 JSON 객체(dict)입니다.
- 반환값은 dict / list / str / 숫자 (JSON 직렬화 가능) 이어야 합니다.
- 허용 모듈: json, math, re, datetime, statistics, collections, itertools, random, hashlib, string, ...
- 네트워크·파일 접근, eval/exec/open/getattr, 던더(__x__) 속성 접근은 차단됩니다. 실행 시간 최대 10초.
"""
import re
from collections import Counter


def run(input):
    text = str(input.get("text", ""))
    words = re.findall(r"[0-9A-Za-z가-힣]+", text)
    sentences = [s for s in re.split(r"[.!?。]\s*", text) if s.strip()]
    top = Counter(w.lower() for w in words).most_common(5)
    return {
        "chars": len(text),
        "words": len(words),
        "sentences": len(sentences),
        "avg_word_len": round(sum(len(w) for w in words) / len(words), 2) if words else 0,
        "top_words": [{"word": w, "count": c} for w, c in top],
    }
