#!/usr/bin/env bash
. "$(dirname "$0")/_env.sh"
export GATEWAY_PORT="${GATEWAY_PORT:-4000}" GATEWAY_DATA_DIR="$ROOT/hsp-gateway-sandbox/data"
exec "$PY" -m hsp_gateway
