"""Rule catalogue and channel labels for the Spend Guard built into Delego (custody of the account wallet).

The rules themselves are evaluated by ``hspkit.policy.evaluate`` (pure engine); this catalogue only describes them
for the UI and docs (what each check does and which ``SpendPolicy`` fields tune it).
"""
from __future__ import annotations

from typing import Any

# code, name, group, severity, applies_to, policy_fields, description
_RULES: list[tuple[str, str, str, str, tuple[str, ...], tuple[str, ...], str]] = [
    ("WALLET_FROZEN", "Freeze wallet", "Control", "block", ("payment", "transfer"), (),
     "Kill switch. While the wallet is frozen, every payment signature is refused."),
    ("POLICY_DISABLED", "Policy enabled", "Control", "block", ("payment", "transfer"), ("enabled",),
     "When the policy is turned off, no payment is allowed."),
    ("AMOUNT_INVALID", "Valid amount", "Integrity", "block", ("payment", "transfer"), (),
     "Never signs an amount of 0 or less."),
    ("TOTAL_MISMATCH", "Cart total consistency", "Integrity", "block", ("payment",), (),
     "The cart's display items must add up to the amount being signed."),
    ("MERCHANT_SIGNATURE", "Merchant signature (JWT)", "Integrity", "block", ("payment",), ("require_merchant_signature",),
     "Verifies the Cart Mandate's ES256K signature and cart_hash with the merchant's public key."),
    ("NETWORK_NOT_ALLOWED", "Allowed networks", "Assets", "block", ("payment", "transfer"), ("allowed_networks",),
     "Pays only on networks in the allow list."),
    ("TOKEN_NOT_ALLOWED", "Allowed tokens", "Assets", "block", ("payment", "transfer"), ("allowed_tokens",),
     "Pays only with tokens in the allow list."),
    ("RECIPIENT_BLOCKED", "Blocked recipients", "Recipients", "block", ("payment", "transfer"), ("blocked_recipients",),
     "Never sends to an address on the block list."),
    ("RECIPIENT_NOT_ALLOWED", "Allowed recipients", "Recipients", "block", ("payment", "transfer"),
     ("allowed_merchants", "allowed_recipients"),
     "Sends only to an allowed merchant's registered receiving address (pay_to) or to an allowed address."),
    ("CART_EXPIRED", "Expiry time", "Expiry", "block", ("payment",), (),
     "Never signs an expired Cart Mandate."),
    ("CART_EXPIRING", "Minimum time left", "Expiry", "block", ("payment",), ("min_remaining_sec",),
     "Refuses carts that are about to expire."),
    ("CART_TTL_TOO_LONG", "Maximum validity", "Expiry", "block", ("payment",), ("max_cart_ttl_sec",),
     "Refuses carts with an unusually long validity period."),
    ("PER_TX_LIMIT", "Per-transaction limit", "Limits", "block", ("payment", "transfer"), ("max_per_tx_usd",),
     "The most a single payment can be."),
    ("DAILY_LIMIT", "Daily limit", "Limits", "block", ("payment", "transfer"), ("daily_limit_usd",),
     "Total payment limit over the last 24 hours."),
    ("MONTHLY_LIMIT", "Monthly limit", "Limits", "block", ("payment", "transfer"), ("monthly_limit_usd",),
     "Total payment limit over the last 30 days (checked only when set)."),
    ("SCOPE_BUDGET", "Conversation budget", "Limits", "block", ("payment",), (),
     "Blocks payments that go over the budget scope created for each conversation."),
    ("SCOPE_EXPIRED", "Budget validity", "Limits", "block", ("payment",), (),
     "Never pays from an expired budget scope."),
    ("VELOCITY", "Payment frequency", "Behavior", "block", ("payment", "transfer"), ("velocity_max_tx", "velocity_window_sec"),
     "Blocks bursts of payments in a short time (a runaway agent loop)."),
    ("DUPLICATE_CART", "Duplicate payment", "Behavior", "block", ("payment",), ("block_duplicate_cart",),
     "Never signs the same Cart Mandate twice."),
    ("FLOW_CONSUMED", "Payment status", "Behavior", "block", ("payment",), (),
     "Never signs a cart that has already been paid."),
    ("PURPOSE_NOT_ALLOWED", "Allowed purposes", "Treasury", "block", ("transfer",), ("allowed_purposes",),
     "Treasury transfers are allowed only for refunds, settlements and payouts."),
    ("REFERENCE_CHECK", "Reference transaction check", "Treasury", "block", ("transfer",), (),
     "A refund must match the original transaction's payer, payee and amount."),
    ("SKILL_RULE", "Agent scope", "Scope", "block", ("payment",), ("skill_rules", "default_skill_action"),
     "Sets what can be bought. For each agent or category, choose Auto-pay, Pay after human approval or Block. "
     "Agent rules take precedence over category rules."),
    ("SKILL_LIMIT", "Per-agent transaction limit", "Scope", "block", ("payment",), ("skill_rules",),
     "Sets a lower per-transaction limit for specific agents or categories only."),
    ("CHANNEL_RULE", "Payment channel", "Method", "block", ("payment",), ("channel_rules",),
     "Sets which channels may pay (Delego chat, external agents calling Delego over A2A, external MCP agents, "
     "the OpenAI API, the AgentPort web console, the HTTP API). For each channel, choose Auto, Approval or Block."),
    ("TIME_WINDOW", "Allowed hours", "Method", "block", ("payment",), ("time_window",),
     "Pays only on set days and hours (KST by default). Payments outside the window are blocked or sent for "
     "human approval."),
    ("APPROVAL_THRESHOLD", "Approval threshold", "Approval", "approval", ("payment", "transfer"), ("require_approval_over_usd",),
     "Payments above the threshold are signed only after a human approves them."),
]

RULES: list[dict[str, Any]] = [
    {"code": c, "name": n, "group": g, "severity": s, "applies_to": list(a), "policy_fields": list(f), "description": d}
    for c, n, g, s, a, f, d in _RULES
]
RULE_NAMES: dict[str, str] = {r["code"]: r["name"] for r in RULES}

CHANNELS: dict[str, str] = {
    "chat": "Delego chat",
    "a2a": "A2A (external agent → Delego)",
    "mcp": "MCP (external agent)",
    "openai": "OpenAI-compatible API",
    "web": "Web",
    "api": "HTTP API",
    "system": "System",
}


def channel_of(agent: str | None) -> str:
    """Decision ``agent`` label (``chat:demo``, ``mcp:demo``…) → channel id."""
    if not agent:
        return "system"
    return agent.split(":", 1)[0] or "api"


def channel_label(channel: str) -> str:
    return CHANNELS.get(channel, channel)
