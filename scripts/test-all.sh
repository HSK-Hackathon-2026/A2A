#!/usr/bin/env bash
# Static + dynamic checks for every component. Set SKIP_LLM=1 to skip real-gemma4 tests and SKIP_BROWSER=1 to skip
# the headless-Chrome page check (it also skips itself when Chrome is not installed).
set -uo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT"
export DYLD_FALLBACK_LIBRARY_PATH="${DYLD_FALLBACK_LIBRARY_PATH:-/opt/homebrew/lib}"
SEL=""
[ "${SKIP_LLM:-0}" = "1" ] && SEL="not llm"
[ "${SKIP_BROWSER:-0}" = "1" ] && SEL="${SEL:+$SEL and }not browser"
MARK=()
[ -n "$SEL" ] && MARK=(-m "$SEL")
fail=0
run() { echo; echo "── $*"; "$@" || fail=1; }
run .venv/bin/ruff check shared hsp-gateway-sandbox agent-market
run npm run typecheck --workspaces
run npm run build --workspaces
run .venv/bin/python -m pytest -q shared/hspkit/tests
run .venv/bin/python -m pytest -q hsp-gateway-sandbox/backend/tests
run .venv/bin/python -m pytest -q ${MARK[@]+"${MARK[@]}"} agent-market/backend/tests
echo; [ $fail = 0 ] && echo "✔ ALL CHECKS PASSED" || echo "✖ SOME CHECKS FAILED"
exit $fail
