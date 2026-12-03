#!/usr/bin/env bash
# Inject a fault to watch the pipeline heal itself.
#
# Usage: ./scripts/chaos.sh [healthy|unready|crash]
set -euo pipefail

MODE="${1:-unready}"
BASE_URL="${BASE_URL:-http://127.0.0.1:8000}"
TOKEN="${CHAOS_TOKEN:-let-me-heal}"

case "$MODE" in
  healthy | unready | crash) ;;
  *)
    echo "unknown mode: ${MODE} (use: healthy, unready, crash)" >&2
    exit 1
    ;;
esac

echo "==> injecting chaos: ${MODE}"
curl -fsS -X POST "${BASE_URL}/api/chaos" \
  -H 'Content-Type: application/json' \
  -H "X-Chaos-Token: ${TOKEN}" \
  -d "{\"mode\":\"${MODE}\"}"
echo
