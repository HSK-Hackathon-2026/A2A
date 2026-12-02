#!/usr/bin/env bash
# Start AgentPort · Delego (Spend Guard built in) in the background (log in ./logs). Stop with scripts/stop-all.sh.
# Payments go to the real HSP QA server through the fixed-IP tunnel and settle on a public testnet.
set -uo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
. "$ROOT/scripts/_env.sh"
mkdir -p "$ROOT/logs"
PORT="${PORT:-4100}"
if lsof -iTCP:"$PORT" -sTCP:LISTEN >/dev/null 2>&1; then
  echo "• agent-market already on :$PORT"
else
  nohup bash "$ROOT/scripts/run-agent-market.sh" >"$ROOT/logs/agent-market.log" 2>&1 &
  echo $! >"$ROOT/logs/agent-market.pid"
  for _ in $(seq 1 60); do curl -sf "http://localhost:$PORT/healthz" >/dev/null 2>&1 && break; sleep 0.5; done
  echo "✔ agent-market → http://localhost:$PORT  (AgentPort /  ·  Delego /delego)"
fi
proxy="${HSP_PROXY_URL#*://}"
if [ -n "$proxy" ] && ! nc -z "${proxy%:*}" "${proxy##*:}" >/dev/null 2>&1; then
  echo "! the HSP tunnel ($HSP_PROXY_URL) is not up: paid calls will answer hsp_unreachable (docs/HSP-QA-fixed-ip.md)"
fi
sleep 2  # the first HSP probe runs right after start-up
echo "HSP: $("$PY" - "$PORT" <<'PY'
import json, sys, urllib.request
try:
    h = json.load(urllib.request.urlopen(f"http://localhost:{sys.argv[1]}/api/v1/system", timeout=5))["hsp"]
    state = {True: "reachable", False: "NOT reachable", None: "not asked yet"}[h.get("reachable")]
    print(f"{state} · {h.get('merchant')} → {h.get('pay_to')} · {h.get('coin')} on {h.get('network')}"
          f" · treasury {'custodial' if h.get('treasury_custodial') else 'external (operator settles by hand)'}")
except Exception as e:  # noqa: BLE001
    print(f"unknown ({e})")
PY
)"
echo "Ollama gemma4: $(curl -sf localhost:11434/api/tags | grep -o "$LLM_MODEL" | head -1 || echo 'not found (rule-based fallback)')"
echo "Live check: $PY scripts/hsp-check.py"
