"""English-only release: values that earlier releases stored in Korean are carried over once at startup, and only those.
Legacy values are spelled as unicode escapes so the codebase stays English-only."""
import hashlib
import json

from agent_market import migrate_en
from agent_market.guard.store import SCHEMA as GUARD_SCHEMA
from agent_market.migrate_en import LEGACY_SEED_NAMES, RUN_BY_SUFFIX_OLD, migrate_guard, migrate_market
from agent_market.store import SCHEMA
from hspkit.db import Database


def _u(s: str) -> str:
    return s.encode("ascii").decode("unicode_escape")


DATA_KO = _u("\\ub370\\uc774\\ud130")                    # "data"
IMAGE_KO = _u("\\uc774\\ubbf8\\uc9c0")                   # "image"
NEW_CONV_KO = _u("\\uc0c8 \\ub300\\ud654")               # "new conversation"
DEMO_USER_KO = _u("\\ub370\\ubaa8 \\uc0ac\\uc6a9\\uc790")  # "demo user"
PAYOUT_KO = _u(" \\uc815\\uc0b0 \\uc9c0\\uac11")          # " payout wallet"
AGENT_WALLET_KO = _u(" \\uc0ac\\uc6a9\\uc790 \\uc5d0\\uc774\\uc804\\ud2b8 \\uc9c0\\uac11")
CONV_KO = _u("\\ub300\\ud654 ")                          # "conversation "
OPENAI_KO = _u("OpenAI API \\uc694\\uccad \\uc608\\uc0b0")
PROVIDER_DESC_KO = _u("\\ubc88\\uc5ed \\uacf5\\uae09\\uc790")  # "translation provider"
USER_TEXT_KO = _u("\\ub0b4 \\uc5d0\\uc774\\uc804\\ud2b8")      # "my agent" — written by a person: stays


def test_market_values_move_to_english_once(tmp_path, monkeypatch):
    legacy_code = "def run(input):\n    return {}  # " + DATA_KO + "\n"
    monkeypatch.setitem(migrate_en.LEGACY_SEED_CODE_SHA256, "word-stats", hashlib.sha256(legacy_code.encode()).hexdigest())
    db = Database(tmp_path / "market.db", SCHEMA)
    db.insert("providers", {"id": "linguabridge", "name": "LinguaBridge", "payout_address": "0x1",
                            "description": PROVIDER_DESC_KO})
    db.insert("providers", {"id": "community", "name": "Community Dev", "payout_address": "0x2", "description": ""})
    db.insert("providers", {"id": "u-1", "name": "Dana", "payout_address": "0x3", "description": "dana" + RUN_BY_SUFFIX_OLD})
    db.insert("agents", {"id": "word-stats", "name": LEGACY_SEED_NAMES["word-stats"], "provider_id": "community",
                         "kind": "python", "pricing": "{}", "category": DATA_KO, "code": legacy_code,
                         "code_sha256": hashlib.sha256(legacy_code.encode()).hexdigest()})
    db.insert("agents", {"id": "edited", "name": "Edited", "provider_id": "community", "kind": "python", "pricing": "{}",
                         "code": legacy_code + "# edited\n", "code_sha256": "0" * 64})
    db.insert("agents", {"id": "unit-converter", "name": "My own converter", "provider_id": "community",   # renamed
                         "kind": "http", "pricing": "{}", "category": DATA_KO})
    db.insert("agents", {"id": "mine", "name": USER_TEXT_KO, "provider_id": "community", "kind": "http",
                         "pricing": "{}", "category": IMAGE_KO})
    db.insert("users", {"id": "u1", "username": "demo", "pw_hash": "x", "display_name": DEMO_USER_KO})
    db.insert("chat_sessions", {"id": "s1", "user_id": "u1", "title": NEW_CONV_KO})
    db.insert("chat_sessions", {"id": "s2", "user_id": "u1", "title": USER_TEXT_KO})
    seeds = {"word-stats": {"name": "Word stats (Python upload)", "category": "Data", "summary": "s", "description": "d",
                            "tags": ["python"], "sample_input": {"text": "t"}},
             "unit-converter": {"name": "Unit converter (API)", "category": "Utility"}}
    providers = [{"id": "linguabridge", "description": "Provider of multilingual translation agents"},
                 {"id": "community", "description": "Community provider"}]

    new_code = "def run(input):\n    return {}  # data\n"
    n = migrate_market(db, seeds=seeds, providers=providers, seed_code={"word-stats": new_code, "edited": new_code})
    assert n == {"categories": 3, "seed_agents": 1, "seed_code": 1, "providers": 2, "users": 1, "sessions": 1}
    ws_code = db.one("SELECT code, code_sha256 FROM agents WHERE id = 'word-stats'")
    assert ws_code == {"code": new_code, "code_sha256": hashlib.sha256(new_code.encode()).hexdigest()}
    assert db.one("SELECT code FROM agents WHERE id = 'edited'")["code"].endswith("# edited\n")   # someone's own code
    ws = db.one("SELECT * FROM agents WHERE id = 'word-stats'")
    assert ws["name"] == "Word stats (Python upload)" and ws["category"] == "Data" and json.loads(ws["tags"]) == ["python"]
    uc = db.one("SELECT name, category FROM agents WHERE id = 'unit-converter'")
    assert uc == {"name": "My own converter", "category": "Data"}       # the owner's name stays, the category moves
    assert db.one("SELECT name, category FROM agents WHERE id = 'mine'") == {"name": USER_TEXT_KO, "category": "Image"}
    assert db.one("SELECT description FROM providers WHERE id = 'linguabridge'")["description"].startswith("Provider of")
    assert db.one("SELECT description FROM providers WHERE id = 'community'")["description"] == ""   # not Korean: kept
    assert db.one("SELECT description FROM providers WHERE id = 'u-1'")["description"] == "Provider run by dana"
    assert db.one("SELECT display_name FROM users WHERE id = 'u1'")["display_name"] == "Demo user"
    titles = {r["id"]: r["title"] for r in db.query("SELECT id, title FROM chat_sessions")}
    assert titles == {"s1": "New conversation", "s2": USER_TEXT_KO}
    assert not any(migrate_market(db, seeds=seeds, providers=providers,
                                  seed_code={"word-stats": new_code}).values())              # idempotent


def test_guard_values_move_to_english_once(tmp_path):
    gdb = Database(tmp_path / "guard.db", GUARD_SCHEMA)
    policy = {"skill_rules": [{"match": "category", "value": IMAGE_KO, "action": "approval"},
                              {"match": "agent", "value": "translator", "action": "allow"}]}
    for wid, label, addr in (("w1", "demo" + AGENT_WALLET_KO, "0xa"), ("w2", "PixelForge" + PAYOUT_KO, "0xb"),
                             ("w3", "AgentPort treasury", "0xc")):
        gdb.insert("wallets", {"id": wid, "project": "agent-market", "label": label, "kind": "agent", "address": addr,
                               "enc_key": "k", "policy": json.dumps(policy if wid == "w1" else {})})
    gdb.insert("decisions", {"id": "d1", "project": "agent-market", "wallet_id": "w1", "wallet_label": "demo" + AGENT_WALLET_KO,
                             "kind": "payment", "result": "allow"})
    gdb.insert("budgets", {"scope_id": "b1", "wallet_id": "w1", "project": "agent-market", "label": CONV_KO + "Trip plan",
                           "limit_usd": "1"})
    gdb.insert("budgets", {"scope_id": "b2", "wallet_id": "w1", "project": "agent-market", "label": OPENAI_KO,
                           "limit_usd": "1"})

    assert migrate_guard(gdb) == {"policies": 1, "wallets": 2, "budgets": 2}
    labels = {r["id"]: r["label"] for r in gdb.query("SELECT id, label FROM wallets")}
    assert labels == {"w1": "demo agent wallet", "w2": "PixelForge payout wallet", "w3": "AgentPort treasury"}
    rules = json.loads(gdb.one("SELECT policy FROM wallets WHERE id = 'w1'")["policy"])["skill_rules"]
    assert [r["value"] for r in rules] == ["Image", "translator"]
    assert gdb.one("SELECT wallet_label FROM decisions WHERE id = 'd1'")["wallet_label"] == "demo agent wallet"
    budgets = {r["scope_id"]: r["label"] for r in gdb.query("SELECT scope_id, label FROM budgets")}
    assert budgets == {"b1": "Conversation Trip plan", "b2": "OpenAI API request budget"}
    assert not any(migrate_guard(gdb).values())                                       # idempotent
