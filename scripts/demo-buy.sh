#!/usr/bin/env bash
# One run of the buyer, nobody at the keyboard: seller check → order → payment under the policy → result.
#
#   PAYER=0x<paying wallet> KEY_FILE=<key file of that wallet> bash scripts/demo-buy.sh <agent-id> '<input JSON>'
#
# Required: PAYER, KEY_FILE. Optional: MARKET_URL, MARKET_USER, MARKET_PASSWORD, POLICY, HSP_PROXY_URL
# The policy file (POLICY) sets the limits and the recipient addresses. This script cannot change them.
set -euo pipefail
cd "$(dirname "$0")/.."

export MARKET_PASSWORD="${MARKET_PASSWORD:-buyer1234}"  # seed password of the local "buyer" account
proxy=()
if [ -n "${HSP_PROXY_URL:-}" ]; then proxy=(--proxy "$HSP_PROXY_URL"); fi
input="${2:-}"
if [ -z "$input" ]; then input='{}'; fi

# ${proxy[@]+…}: bash 3.2 (macOS) takes an empty array for an unset variable under `set -u`
exec .venv/bin/python scripts/a2a-buy.py buy \
  --market "${MARKET_URL:-http://127.0.0.1:4100}" --user "${MARKET_USER:-buyer}" \
  --agent "${1:?an agent id is needed}" --input "$input" \
  --payer "${PAYER:?PAYER=0x… (address of the paying wallet) is needed}" \
  --policy "${POLICY:-agent-market/examples/buyer-policy.example.json}" \
  --key-file "${KEY_FILE:?KEY_FILE=<path> (key file of the paying wallet) is needed}" ${proxy[@]+"${proxy[@]}"}
