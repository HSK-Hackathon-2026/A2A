#!/usr/bin/env bash
# Start the HSP gateway sandbox and AgentPort · Delego (Spend Guard built in) in the background (logs in ./logs).
# Stop with scripts/stop-all.sh
set -uo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
mkdir -p "$ROOT/logs"
start() {
  local name="$1" port="$2" script="$3"
  if lsof -iTCP:"$port" -sTCP:LISTEN >/dev/null 2>&1; then echo "• $name already on :$port"; return; fi
  nohup bash "$ROOT/scripts/$script" >"$ROOT/logs/$name.log" 2>&1 &
  echo $! >"$ROOT/logs/$name.pid"
  for _ in $(seq 1 60); do curl -sf "http://localhost:$port/healthz" >/dev/null 2>&1 && break; sleep 0.5; done
  echo "✔ $name → http://localhost:$port"
}
start hsp-gateway 4000 run-gateway.sh
start agent-market 4100 run-agent-market.sh
echo "HSP Gateway chain: $(curl -sf localhost:4000/healthz | grep -o '"chain":"[^"]*"' | cut -d'"' -f4 || echo unknown) (CHAIN_MODE=hashkey-testnet → real transactions on HashKey Chain testnet)"
echo "Ollama gemma4: $(curl -sf localhost:11434/api/tags | grep -o 'gemma4:26b-a4b-it-q4_K_M' | head -1 || echo 'not found (rule-based fallback)')"
