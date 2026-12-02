"""hspkit — shared building blocks for HSP (HashKey Settlement Platform) agent payments.

Modules
-------
canonical      Canonical JSON (RFC 8785 subset), SHA-256, decimal/unit helpers
networks       Supported networks / tokens (HSP v2.3.0 table) and EIP-712 domains
es256k         ES256K JWT (merchant_authorization) sign / verify
hmac_auth      HMAC-SHA256 helper (the market's signature on calls to provider endpoints)
hsp_mcp        HSP Agentic Payment MCP client (the payment rail); hsp_mcp_checks: pre-signature checks
hsp_mcp_pay    one payment: order → checks → sign → submit → confirm; auto_pay: unattended payer rules
hsp_status     HSP payment statuses and the USD money object
rail           RailConfig — the rail's one configuration (server, merchant, token, node, explorer)
chain          payment chain reads and the market's own EIP-3009 transfer sender (testnets only)
mandate        AP2 Payment Mandate + EIP-3009 / Permit2 typed data, wallet signing & recovery
policy         Spend policy model and the pure evaluation engine (guard rules)
guard_client   HTTP client for the Spend Guard (embedded in AgentPort · Delego)
bootstrap      custodied wallets kept under a stable key (``ensure_wallet``)
runtime        HspRuntime — a service's guard client, treasury wallet, rail config and refunds
x402           PayingClient: the HTTP reference payer (402 HSP order → Spend Guard → retry with the payment id)
llm            Ollama / OpenAI-compatible chat client with tool calling
db             Small SQLite helper
util           ids, time helpers
"""

__version__ = "1.0.0"
