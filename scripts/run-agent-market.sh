#!/usr/bin/env bash
. "$(dirname "$0")/_env.sh"
export PORT="${PORT:-4100}" DATA_DIR="${DATA_DIR:-$ROOT/agent-market/data}"
exec "$PY" -m agent_market
