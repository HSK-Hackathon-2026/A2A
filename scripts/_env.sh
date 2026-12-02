#!/usr/bin/env bash
# Common environment for the service and the scripts (sourced by run-*.sh). Every value can be overridden from the
# shell or from .env (see .env.example). Nothing here is a secret: key files live in .secrets/ (git-ignored).
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
export PY="$ROOT/.venv/bin/python"
[ -f "$ROOT/.env" ] && set -a && . "$ROOT/.env" && set +a

# ── payment rail: HSP Agentic Payment MCP (QA) → Sepolia USDC ────────────────────────────────────────────────────
# HSP QA admits allow-listed IPs only: requests leave through the fixed-IP tunnel (docs/HSP-QA-fixed-ip.md).
export HSP_PROXY_URL="${HSP_PROXY_URL-socks5h://127.0.0.1:1080}"
export HSP_MCP_MERCHANT="${HSP_MCP_MERCHANT:-Call of Agents}"          # team name HSP attributes payments to
# Receiving address on the payment chain. Set it to an empty value to receive at the market's own custodial
# treasury wallet instead (then refunds and settlements can be sent automatically).
export HSP_MCP_PAY_TO="${HSP_MCP_PAY_TO-0xCDd6c69e04C8FE14877102A201037DCda3AAe092}"
export HSP_MCP_NETWORK="${HSP_MCP_NETWORK:-sepolia}" HSP_MCP_COIN="${HSP_MCP_COIN:-USDC}"
export PAYMENT_RPC_URL="${PAYMENT_RPC_URL:-https://ethereum-sepolia-rpc.publicnode.com}"
# optional: a key that pays gas for the treasury's refunds and settlements
[ -z "${CHAIN_GAS_KEY_FILE:-}" ] && [ -f "$ROOT/.secrets/gas-key.json" ] && export CHAIN_GAS_KEY_FILE="$ROOT/.secrets/gas-key.json"

# ── review records on HashKey Chain testnet (EAS + contracts/deployments/hashkey-testnet.json) ───────────────────
# On only when the vouching key is present: without it reviews stay in the market's own record.
[ -z "${REVIEW_ATTESTER_KEY_FILE:-}" ] && [ -f "$ROOT/.secrets/attester-key.json" ] && export REVIEW_ATTESTER_KEY_FILE="$ROOT/.secrets/attester-key.json"
if [ -n "${REVIEW_ATTESTER_KEY_FILE:-}" ]; then
  export REVIEW_ATTEST_NETWORK="${REVIEW_ATTEST_NETWORK:-hashkey-testnet}"
  export REVIEW_PAYMENT_RPCS="${REVIEW_PAYMENT_RPCS:-11155111=$PAYMENT_RPC_URL}"
fi

# ── self-custody buyer agent (scripts/a2a-agent.py, a2a-buy.py, demo-buy.sh) ─────────────────────────────────────
[ -z "${BUYER_KEY_FILE:-}" ] && [ -f "$ROOT/.secrets/buyer-key.json" ] && export BUYER_KEY_FILE="$ROOT/.secrets/buyer-key.json"

# ── demo line-up and the local model ─────────────────────────────────────────────────────────────────────────────
export DEMO_SELLERS="${DEMO_SELLERS:-1}"
export LLM_BASE_URL="${LLM_BASE_URL:-http://localhost:11434}"
export LLM_MODEL="${LLM_MODEL:-gemma4:26b-a4b-it-q4_K_M}"
# cairosvg (SVG→PNG for MCP image results) needs Homebrew's libcairo on macOS
export DYLD_FALLBACK_LIBRARY_PATH="${DYLD_FALLBACK_LIBRARY_PATH:-/opt/homebrew/lib}"
