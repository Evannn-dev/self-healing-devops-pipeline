#!/usr/bin/env bash
# Wait for the service to report healthy, then verify core endpoints.
set -euo pipefail

BASE_URL="${BASE_URL:-http://127.0.0.1:8000}"
TIMEOUT="${TIMEOUT:-120}"
deadline=$(( $(date +%s) + TIMEOUT ))

echo "==> smoke testing ${BASE_URL} (timeout ${TIMEOUT}s)"

while :; do
  if curl -fsS --max-time 3 "${BASE_URL}/healthz" >/dev/null 2>&1 &&
    curl -fsS --max-time 3 "${BASE_URL}/readyz" >/dev/null 2>&1; then
    break
  fi

  if (( $(date +%s) >= deadline )); then
    echo "smoke test failed: service did not become healthy within ${TIMEOUT}s" >&2
    exit 1
  fi

  sleep 2
done

# The API must behave, not just answer health checks.
items="$(curl -fsS --max-time 5 "${BASE_URL}/api/items")"
grep -q '\[' <<<"$items" || {
  echo "smoke test failed: /api/items did not return a JSON list" >&2
  exit 1
}

created="$(curl -fsS --max-time 5 -X POST "${BASE_URL}/api/items" \
  -H 'Content-Type: application/json' \
  -d '{"name":"smoke-test","description":"created by the health gate"}')"
grep -q 'smoke-test' <<<"$created" || {
  echo "smoke test failed: could not create an item" >&2
  exit 1
}

curl -fsS --max-time 5 "${BASE_URL}/metrics" | grep -q 'http_requests_total' || {
  echo "smoke test failed: /metrics is missing http_requests_total" >&2
  exit 1
}

echo "smoke test passed"
