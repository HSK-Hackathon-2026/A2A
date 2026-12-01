#!/usr/bin/env bash
# Delete all local demo data (gateway chain, AgentPort · Delego DB incl. the embedded Spend Guard's wallets/decisions)
# for a fresh demo. Services must be stopped first (bash scripts/stop-all.sh). Asks for confirmation unless -y is given.
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
DIRS=("$ROOT/hsp-gateway-sandbox/data" "$ROOT/agent-market/data")
echo "This permanently deletes these demo data folders (cannot be undone):"; printf '  %s\n' "${DIRS[@]}"
if [ "${1:-}" != "-y" ]; then read -r -p "Continue? [y/N] " a; [ "$a" = "y" ] || { echo "Cancelled"; exit 1; }; fi
for d in "${DIRS[@]}"; do rm -rf "$d"; done
echo "✔ Reset done — start again with bash scripts/dev-all.sh and fresh seed data is created."
echo "  (The relayer key for HashKey Chain on-chain mode in hsp-gateway-sandbox/.secrets/ is kept, to protect the testnet funds)"
