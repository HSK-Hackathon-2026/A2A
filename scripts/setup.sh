#!/usr/bin/env bash
# One-time setup: Python venv + editable packages, npm workspaces, frontend builds.
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT"
PYBIN="${PYTHON:-python3}"
[ -d .venv ] || "$PYBIN" -m venv .venv
.venv/bin/pip install -q --upgrade pip
.venv/bin/pip install -q -e shared/hspkit -e hsp-gateway-sandbox/backend -e agent-market/backend
.venv/bin/pip install -q pytest pytest-asyncio ruff openai   # openai: OpenAI SDK compatibility test (MandatePay API binding)
npm install
npm run build --workspaces
echo "✔ setup complete. Start everything with: bash scripts/dev-all.sh"
