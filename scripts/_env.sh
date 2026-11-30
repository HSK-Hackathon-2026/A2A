#!/usr/bin/env bash
# Common environment for all services (sourced by run-*.sh)
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
export PY="$ROOT/.venv/bin/python"
export HSP_MODE="${HSP_MODE:-sandbox}"
export HSP_GATEWAY_URL="${HSP_GATEWAY_URL:-http://localhost:4000}"
# LLM: OpenAI-compatible Chat Completions ({LLM_BASE_URL}/v1/chat/completions). LLM_API=ollama → native /api/chat
export LLM_API="${LLM_API:-openai}"
export LLM_BASE_URL="${LLM_BASE_URL:-http://localhost:11434}"
export LLM_MODEL="${LLM_MODEL:-gemma4:26b-a4b-it-q4_K_M}"
[ -f "$ROOT/.env" ] && set -a && . "$ROOT/.env" && set +a
# cairosvg (SVG→PNG for MCP image results) needs Homebrew's libcairo on macOS
export DYLD_FALLBACK_LIBRARY_PATH="${DYLD_FALLBACK_LIBRARY_PATH:-/opt/homebrew/lib}"
