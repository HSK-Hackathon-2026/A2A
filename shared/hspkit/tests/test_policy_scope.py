"""Scope (skill, category) and method (payment channel, time window) rules of the pure policy engine."""
from datetime import UTC, datetime, timedelta

import pytest
from hspkit.policy import GuardContext, PaymentIntent, SpendPolicy, TimeWindow, evaluate, skill_action
from pydantic import ValidationError

PAY_TO = "0x" + "ab" * 20
NOW = datetime(2026, 11, 30, 3, 0, tzinfo=UTC)  # Monday 12:00 KST


def intent(amount: str = "0.05", agent: str = "image-gen", category: str = "Image", channel: str = "chat",
           kind: str = "payment", at: datetime = NOW) -> PaymentIntent:
    return PaymentIntent(kind=kind, payer="0x" + "11" * 20, merchant_name="AgentPort", pay_to=PAY_TO,
                         amount_usd=amount, token="USDC", network="hashkey-testnet", merchant_signature="valid",
                         cart_expiry=at + timedelta(minutes=30), authorized_at=at, agent_id=agent,
                         agent_name=agent, category=category, channel=channel)


def ctx(at: datetime = NOW) -> GuardContext:
    return GuardContext(now=at, default_network="hashkey-testnet", merchant_addresses={"AgentPort": [PAY_TO]})


def policy(**kw) -> SpendPolicy:
    return SpendPolicy(allowed_merchants=["AgentPort"], **kw)


def codes(d, severity: str | None = None) -> set[str]:
    return {v.code for v in d.violations if severity is None or v.severity == severity}


def test_default_policy_allows_and_records_scope_checks():
    d = evaluate(policy(), intent(), ctx())
    assert d.result == "allow"
    assert {c.code for c in d.checks} >= {"SKILL_RULE", "CHANNEL_RULE"}


def test_category_rule_and_agent_rule_precedence():
    p = policy(skill_rules=[{"match": "category", "value": "Image", "action": "approval"},
                            {"match": "agent", "value": "sketch-image", "action": "block"}])
    assert evaluate(p, intent(agent="image-gen"), ctx()).result == "approval_required"
    d = evaluate(p, intent(agent="sketch-image"), ctx())
    assert d.result == "deny" and codes(d, "block") == {"SKILL_RULE"}
    assert evaluate(p, intent(agent="web-search", category="Search"), ctx()).result == "allow"
    assert skill_action(p, "sketch-image", "Image")[0] == "block"


def test_default_block_with_allow_list_and_skill_cap():
    p = policy(default_skill_action="block",
               skill_rules=[{"match": "category", "value": "Language", "action": "allow", "max_per_tx_usd": "0.02"}])
    assert evaluate(p, intent(agent="translator", category="Language", amount="0.011"), ctx()).result == "allow"
    over = evaluate(p, intent(agent="translator", category="Language", amount="0.03"), ctx())
    assert over.result == "deny" and codes(over) == {"SKILL_LIMIT"}
    assert evaluate(p, intent(agent="web-search", category="Search"), ctx()).result == "deny"
    # a rule never blocks treasury transfers (refunds / settlements)
    t = evaluate(p, intent(kind="transfer", agent=None, category=None), ctx())
    assert "SKILL_RULE" not in {c.code for c in t.checks}


def test_channel_rules():
    p = policy(channel_rules={"mcp": "block", "openai": "approval", "chat": "allow"})
    assert p.channel_rules == {"mcp": "block", "openai": "approval"}  # "allow" is the default and is not stored
    assert evaluate(p, intent(channel="mcp"), ctx()).result == "deny"
    assert codes(evaluate(p, intent(channel="openai"), ctx()), "approval") == {"CHANNEL_RULE"}
    assert evaluate(p, intent(channel="chat"), ctx()).result == "allow"
    with pytest.raises(ValidationError):
        policy(channel_rules={"telegram": "block"})


def test_time_window_inside_outside_and_overnight():
    weekday = policy(time_window={"start_hour": 9, "end_hour": 18})  # Mon-Fri 09-18 KST
    assert evaluate(weekday, intent(), ctx()).result == "allow"
    night = NOW + timedelta(hours=10)  # Monday 22:00 KST
    d = evaluate(weekday, intent(at=night), ctx(night))
    assert d.result == "deny" and codes(d) == {"TIME_WINDOW"}
    soft = policy(time_window={"start_hour": 9, "end_hour": 18, "outside": "approval"})
    assert evaluate(soft, intent(at=night), ctx(night)).result == "approval_required"
    saturday = NOW + timedelta(days=5)
    assert codes(evaluate(weekday, intent(at=saturday), ctx(saturday))) == {"TIME_WINDOW"}
    overnight = TimeWindow(start_hour=22, end_hour=6, weekdays=[0])  # Monday night shift (local wall-clock times)
    assert overnight.contains(datetime(2026, 11, 30, 23, 0))      # Mon 23:00
    assert overnight.contains(datetime(2026, 12, 1, 2, 0))        # Tue 02:00 still belongs to Monday's shift
    assert not overnight.contains(datetime(2026, 12, 1, 23, 0))   # Tue 23:00
    assert not overnight.contains(datetime(2026, 11, 30, 12, 0))  # Mon noon
    with pytest.raises(ValidationError):
        TimeWindow(start_hour=9, end_hour=9)
    whole_weekdays = TimeWindow(start_hour=0, end_hour=24)  # "weekdays only" = all day Mon-Fri
    assert whole_weekdays.contains(datetime(2026, 11, 30, 0, 30)) and not whole_weekdays.contains(datetime(2026, 12, 5, 12))


def test_approval_rules_combine_with_amount_threshold():
    p = policy(require_approval_over_usd="0.08", skill_rules=[{"match": "category", "value": "Image", "action": "approval"}])
    d = evaluate(p, intent(amount="0.088"), ctx())
    assert d.result == "approval_required" and codes(d, "approval") == {"SKILL_RULE", "APPROVAL_THRESHOLD"}
    # block beats approval
    p2 = policy(channel_rules={"mcp": "block"}, skill_rules=[{"match": "category", "value": "Image", "action": "approval"}])
    assert evaluate(p2, intent(channel="mcp"), ctx()).result == "deny"


def test_duplicate_rules_collapse_to_the_last_one():
    p = policy(skill_rules=[{"match": "category", "value": "Image", "action": "approval"},
                            {"match": "category", "value": "Image", "action": "block"}])
    assert [r.action for r in p.skill_rules] == ["block"]
