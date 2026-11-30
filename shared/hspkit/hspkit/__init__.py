"""hspkit — shared building blocks for HSP (HashKey Settlement Platform) agent payments.

Modules
-------
canonical      Canonical JSON (RFC 8785 subset), SHA-256, decimal/unit helpers
networks       Supported networks / tokens (HSP v2.3.0 table) and EIP-712 domains
es256k         ES256K JWT (merchant_authorization) sign / verify
hmac_auth      HMAC-SHA256 request signing and webhook signatures
merchant       HspMerchantClient — Cart Mandate builder, orders, payment queries, webhooks
mandate        AP2 Payment Mandate + EIP-3009 / Permit2 typed data, wallet signing & recovery
policy         Spend policy model and the pure evaluation engine (guard rules)
guard_client   HTTP client for the Spend Policy Guard Agent service
x402           Paywall (provider side, HTTP 402) and PayingClient (consumer side)
llm            Ollama / OpenAI-compatible chat client with tool calling
db             Small SQLite helper
util           ids, time helpers
"""

__version__ = "1.0.0"
