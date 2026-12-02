#!/usr/bin/env bash
# Static + dynamic checks for every component. Nothing here touches the network or needs funds: payments run
# against in-process test doubles of the HSP server and of a chain node.
#   SKIP_LLM=1      skip the tests that call the real local gemma4 model
#   SKIP_BROWSER=1  skip the headless-Chrome page check (it also skips itself when Chrome is not installed)
#   FORK=1          also run the contract tests against a local copy of HashKey testnet (needs the network)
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
run .venv/bin/ruff check shared agent-market scripts
run npm run typecheck --workspaces
run npm run build --workspaces
run .venv/bin/python -m pytest -q shared/hspkit/tests
run .venv/bin/python -m pytest -q ${MARK[@]+"${MARK[@]}"} agent-market/backend/tests
run sh -c ".venv/bin/python scripts/demo-attacks.py | tail -3"
if command -v forge >/dev/null 2>&1; then
  run sh -c 'cd contracts && forge test --no-match-contract Fork'
  [ "${FORK:-0}" = "1" ] && run sh -c 'cd contracts && forge test --match-contract Fork --fork-url https://testnet.hsk.xyz -j 1'
else
  echo; echo "── contracts: skipped (Foundry is not installed: brew install foundry)"
fi
echo; [ $fail = 0 ] && echo "✔ ALL CHECKS PASSED" || echo "✖ SOME CHECKS FAILED"
exit $fail
