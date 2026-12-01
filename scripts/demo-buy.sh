#!/usr/bin/env bash
# 구매 에이전트 한 번 실행: 사람 입력 없이 판매자 확인 → 주문 → 정책에 따른 결제 → 결과 받기.
#
#   PAYER=0x<결제 지갑> bash scripts/demo-buy.sh <agent-id> '<입력 JSON>'
#
# 바꿀 수 있는 값(환경변수): MARKET_URL, MARKET_USER, MARKET_PASSWORD, POLICY, KEY_FILE, HSP_PROXY_URL
# 정책 파일(POLICY)이 한도와 받는 주소를 정한다. 이 스크립트는 그 값을 바꾸지 못한다.
set -euo pipefail
cd "$(dirname "$0")/.."

export MARKET_PASSWORD="${MARKET_PASSWORD:-demo1234}"   # 로컬 시연 계정의 시드 비밀번호
proxy=()
if [ -n "${HSP_PROXY_URL:-}" ]; then proxy=(--proxy "$HSP_PROXY_URL"); fi

exec .venv/bin/python scripts/a2a-buy.py buy \
  --market "${MARKET_URL:-http://127.0.0.1:4100}" --user "${MARKET_USER:-demo}" \
  --agent "${1:?agent id 가 필요합니다}" --input "${2:-{\}}" \
  --payer "${PAYER:?PAYER=0x… (결제 지갑 주소)가 필요합니다}" \
  --policy "${POLICY:-agent-market/examples/buyer-policy.example.json}" \
  --key-file "${KEY_FILE:-hsp-gateway-sandbox/.secrets/hsk-relayer.json}" "${proxy[@]}"
