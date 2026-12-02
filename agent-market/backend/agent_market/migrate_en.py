"""Carry data written before the English-only release over to English.

The services used to store some system-generated values in Korean: agent categories, the seeded provider agents,
provider and wallet labels, budget labels and default conversation titles. They are rewritten once at startup
(idempotent). What people wrote themselves — conversation text, agents they registered, notes — and history such as
past guard decisions is left as it was. Legacy values are kept as unicode escapes so the codebase stays English-only.
"""
from __future__ import annotations

import hashlib
import json
import re
from typing import Any

from hspkit.db import Database, dumps, loads
from hspkit.util import iso_now


def _u(s: str) -> str:
    return s.encode("ascii").decode("unicode_escape")


CATEGORIES = {
    _u("\\uac80\\uc0c9"): "Search",                       # search
    _u("\\uc5b8\\uc5b4"): "Language",                     # language
    _u("\\uc774\\ubbf8\\uc9c0"): "Image",                  # image
    _u("\\ub370\\uc774\\ud130"): "Data",                   # data
    _u("\\uc720\\ud2f8\\ub9ac\\ud2f0"): "Utility",         # utility
    _u("\\uae30\\ud0c0"): "Other",                        # other
    _u("\\ud14c\\uc2a4\\ud2b8"): "Test",                   # test
}
DISPLAY_NAMES = {
    _u("\\ub370\\ubaa8 \\uc0ac\\uc6a9\\uc790"): "Demo user",   # demo user
    _u("\\uc6b4\\uc601\\uc790"): "Operator",                   # operator
}
NEW_CONVERSATION_OLD = _u("\\uc0c8 \\ub300\\ud654")             # "new conversation"
BUDGET_PREFIX_OLD = _u("\\ub300\\ud654 ")                       # "conversation "
OPENAI_BUDGET_OLD = _u("OpenAI API \\uc694\\uccad \\uc608\\uc0b0")  # "OpenAI API request budget"
PAYOUT_SUFFIX_OLD = _u(" \\uc815\\uc0b0 \\uc9c0\\uac11")          # " payout wallet"
AGENT_WALLET_SUFFIX_OLD = _u(" \\uc0ac\\uc6a9\\uc790 \\uc5d0\\uc774\\uc804\\ud2b8 \\uc9c0\\uac11")  # " user agent wallet"
RUN_BY_SUFFIX_OLD = _u(" \\uc774(\\uac00) \\uc6b4\\uc601\\ud558\\ub294 \\uacf5\\uae09\\uc790")  # "{user}: provider run by"
LEGACY_SEED_NAMES = {
    "word-stats": _u("\\ub2e8\\uc5b4 \\ud1b5\\uacc4 (Python \\uc5c5\\ub85c\\ub4dc)"),
    "unit-converter": _u("\\ub2e8\\uc704 \\ubcc0\\ud658 (API \\ub4f1\\ub85d)"),
}
# sha256 of the example code the earlier release uploaded for its seeded Python agent (Korean comments); replaced only
# when the stored code is exactly that file, so an agent whose code someone changed is left alone
LEGACY_SEED_CODE_SHA256 = {"word-stats": "e55455ffe8827047232cae2f9f4ff670dc7cf2f9784c4e649eb07ce52e132a63"}
_HANGUL = re.compile("[\\uac00-\\ud7a3]")


def migrate_market(db: Database, *, seeds: dict[str, dict[str, Any]], providers: list[dict[str, Any]],
                   seed_code: dict[str, str] | None = None, new_conversation: str = "New conversation") -> dict[str, int]:
    """Market database: categories, seeded agents (still under their seeded Korean name) and their example code,
    built-in providers' texts, demo users' display names, default conversation titles."""
    n = {"categories": 0, "seed_agents": 0, "seed_code": 0, "providers": 0, "users": 0, "sessions": 0}
    for old, new in CATEGORIES.items():
        n["categories"] += db.execute("UPDATE agents SET category = ? WHERE category = ?", (new, old))
    for aid, legacy in LEGACY_SEED_NAMES.items():
        seed = seeds.get(aid)
        row = db.one("SELECT name FROM agents WHERE id = ?", (aid,))
        if not seed or not row or row["name"] != legacy:
            continue
        db.update("agents", "id", aid, {"name": seed["name"], "summary": seed.get("summary"),
                                        "description": seed.get("description"), "category": seed.get("category"),
                                        "tags": dumps(seed.get("tags") or []),
                                        "sample_input": dumps(seed.get("sample_input") or {}), "updated_at": iso_now()})
        n["seed_agents"] += 1
    for aid, code in (seed_code or {}).items():
        row = db.one("SELECT code_sha256 FROM agents WHERE id = ?", (aid,))
        if row and row["code_sha256"] and row["code_sha256"] == LEGACY_SEED_CODE_SHA256.get(aid):
            db.update("agents", "id", aid, {"code": code, "code_sha256": hashlib.sha256(code.encode()).hexdigest(),
                                            "updated_at": iso_now()})
            n["seed_code"] += 1
    for p in providers:
        row = db.one("SELECT description FROM providers WHERE id = ?", (p["id"],))
        if row and row["description"] != p.get("description") and _HANGUL.search(row["description"] or ""):
            n["providers"] += db.execute("UPDATE providers SET description = ? WHERE id = ?", (p["description"], p["id"]))
    for r in db.query("SELECT id, description FROM providers"):
        d = r["description"] or ""
        if d.endswith(RUN_BY_SUFFIX_OLD):              # providers created when a user published an agent
            n["providers"] += db.execute("UPDATE providers SET description = ? WHERE id = ?",
                                         (f"Provider run by {d[: -len(RUN_BY_SUFFIX_OLD)]}", r["id"]))
    for old, new in DISPLAY_NAMES.items():
        n["users"] += db.execute("UPDATE users SET display_name = ? WHERE display_name = ?", (new, old))
    n["sessions"] += db.execute("UPDATE chat_sessions SET title = ? WHERE title = ?", (new_conversation, NEW_CONVERSATION_OLD))
    return n


def migrate_guard(gdb: Database, *, agent_wallet_label: str = "{owner} agent wallet",
                  payout_wallet_label: str = "{name} payout wallet",
                  openai_budget_label: str = "OpenAI API request budget") -> dict[str, int]:
    """Guard database: category values in skill rules, wallet labels (and the copy each decision keeps for display),
    budget labels."""
    n = {"policies": 0, "wallets": 0, "budgets": 0}
    for w in gdb.query("SELECT id, policy, label FROM wallets"):
        pol = loads(w["policy"]) or {}
        changed = False
        for r in pol.get("skill_rules") or []:
            if r.get("match") == "category" and r.get("value") in CATEGORIES:
                r["value"] = CATEGORIES[r["value"]]
                changed = True
        if changed:
            gdb.execute("UPDATE wallets SET policy = ?, updated_at = ? WHERE id = ?", (json.dumps(pol), iso_now(), w["id"]))
            n["policies"] += 1
        label = w["label"] or ""
        new = None
        if label.endswith(AGENT_WALLET_SUFFIX_OLD):
            new = agent_wallet_label.format(owner=label[: -len(AGENT_WALLET_SUFFIX_OLD)])
        elif label.endswith(PAYOUT_SUFFIX_OLD):
            new = payout_wallet_label.format(name=label[: -len(PAYOUT_SUFFIX_OLD)])
        if new:
            gdb.execute("UPDATE wallets SET label = ? WHERE id = ?", (new, w["id"]))
            gdb.execute("UPDATE decisions SET wallet_label = ? WHERE wallet_id = ? AND wallet_label = ?",
                        (new, w["id"], label))
            n["wallets"] += 1
    for b in gdb.query("SELECT scope_id, label FROM budgets"):
        label = b["label"] or ""
        new = None
        if label == OPENAI_BUDGET_OLD:
            new = openai_budget_label
        elif label.startswith(BUDGET_PREFIX_OLD):
            new = "Conversation " + label[len(BUDGET_PREFIX_OLD):]
        if new:
            gdb.execute("UPDATE budgets SET label = ? WHERE scope_id = ?", (new, b["scope_id"]))
            n["budgets"] += 1
    return n
