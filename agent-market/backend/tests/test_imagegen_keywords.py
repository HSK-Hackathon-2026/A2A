"""Keyword fallback of the image agents (Sketch image always, Image generation without the LLM art director): English
keywords match whole words, Korean keywords match inside a word (particles attach to the noun)."""
from agent_market.agents.imagegen import fallback_spec


def spec(prompt: str) -> tuple[str, str, str]:
    s = fallback_spec(prompt)
    return s["scene"], s["time"], s["subject"]


def test_english_keywords_match_whole_words_only():
    assert spec("Mountains at dawn") == ("mountains", "dawn", "none")      # "ai" is not in "mountain"
    assert spec("a category indicator")[2] == "none"                        # "cat" is not in "category"
    assert spec("a red card")[2] == "none"                                  # "car" is not in "card"
    assert spec("start here")[2] == "none"                                  # "star" is not in "start"
    assert spec("a street at night")[:2] == ("city", "night")               # "tree" is not in "street"


def test_english_plurals_and_synonyms():
    assert spec("two cats on a beach at sunset") == ("sea", "sunset", "cat")
    assert spec("puppies in the snow")[0::2] == ("snow", "dog")
    assert spec("the moon")[1] == "night"
    assert spec("AI agents pay each other with stablecoins")[2] == "robot"
    assert spec("a space rocket")[0::2] == ("space", "rocket")


def test_korean_keywords_still_match_inside_words():
    assert spec("고양이를 그려줘")[2] == "cat"              # "draw a cat" (object particle)
    assert spec("밤하늘 도시")[:2] == ("city", "night")              # "city under the night sky"
