#!/usr/bin/env bash
# One-time setup: Python venv + editable packages, npm workspaces, frontend build, the folder for local key files.
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT"
PYBIN="${PYTHON:-python3}"
[ -d .venv ] || "$PYBIN" -m venv .venv
.venv/bin/pip install -q --upgrade pip
.venv/bin/pip install -q -e shared/hspkit -e agent-market/backend
.venv/bin/pip install -q pytest pytest-asyncio ruff openai websockets   # openai: SDK compatibility test; websockets: browser check
.venv/bin/pip uninstall -q -y hsp-gateway-sandbox 2>/dev/null || true    # the removed gateway sandbox, if an old install is left
npm install
npm run build --workspaces
mkdir -p .secrets && chmod 700 .secrets
echo "✔ setup complete."
echo "  1. open the HSP tunnel (docs/HSP-QA-fixed-ip.md), then check it:  .venv/bin/python scripts/hsp-check.py"
echo "  2. start:  bash scripts/dev-all.sh"
