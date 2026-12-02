"""scripts/demo-attacks.py: every scene of the attack demo ends the way the demo says it does."""
import asyncio
import importlib.util
from pathlib import Path


def test_every_attack_scene_is_answered_and_blocked_payments_are_never_signed():
    path = Path(__file__).resolve().parents[3] / "scripts" / "demo-attacks.py"
    spec = importlib.util.spec_from_file_location("demo_attacks", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    rows = asyncio.run(mod.run())
    assert rows[0]["scene"] == "Normal payment" and rows[0]["outcome"] == "settled"
    assert len(rows) == 19 and all(r["ok"] for r in rows), [r for r in rows if not r["ok"]]
    blocked = [r for r in rows if r["outcome"] == "blocked"]
    assert len(blocked) == len(mod.PAYMENT_ATTACKS) and all(r["signatures"] == 0 and r["submitted"] == 0 for r in blocked)
