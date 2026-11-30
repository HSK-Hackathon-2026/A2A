#!/usr/bin/env bash
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
for f in "$ROOT"/logs/*.pid; do
  [ -f "$f" ] || continue
  kill "$(cat "$f")" 2>/dev/null && echo "stopped $(basename "$f" .pid)"
  rm -f "$f"
done
