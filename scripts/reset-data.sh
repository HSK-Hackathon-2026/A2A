#!/usr/bin/env bash
# Delete all local demo data (gateway chain, Agent Market DB incl. the embedded Spend Guard's wallets/decisions)
# for a fresh demo. Services must be stopped first (bash scripts/stop-all.sh). Asks for confirmation unless -y is given.
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
DIRS=("$ROOT/hsp-gateway-sandbox/data" "$ROOT/agent-market/data")
echo "다음 데모 데이터 폴더를 영구 삭제합니다 (되돌릴 수 없음):"; printf '  %s\n' "${DIRS[@]}"
if [ "${1:-}" != "-y" ]; then read -r -p "계속할까요? [y/N] " a; [ "$a" = "y" ] || { echo "취소"; exit 1; }; fi
for d in "${DIRS[@]}"; do rm -rf "$d"; done
echo "✔ 초기화 완료 — bash scripts/dev-all.sh 로 다시 시작하면 시드 데이터가 새로 생성됩니다."
echo "  (HSK Chain 온체인 모드의 relayer 키 hsp-gateway-sandbox/.secrets/ 는 테스트넷 자금 보호를 위해 지우지 않습니다)"
