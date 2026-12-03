#!/usr/bin/env bash
# End-to-end proof that the stack heals itself.
#
# Boots the full stack, breaks the app's readiness, waits for the healer to
# restart it, then crashes the process and verifies recovery again.
set -euo pipefail

cd "$(dirname "$0")/.."

BASE_URL="${BASE_URL:-http://127.0.0.1:8000}"
HEALER_URL="${HEALER_URL:-http://127.0.0.1:9101}"
TOKEN="${CHAOS_TOKEN:-let-me-heal}"
mkdir -p deploy/state

compose() { docker compose -p selfheal-demo "$@"; }

cleanup() {
  local status=$?
  compose logs --no-color --tail=300 >deploy/state/e2e-logs.txt 2>/dev/null || true
  if (( status != 0 )); then
    echo "!! e2e failed; logs written to deploy/state/e2e-logs.txt" >&2
    tail -80 deploy/state/e2e-logs.txt >&2 || true
  fi
  compose down -v --remove-orphans >/dev/null 2>&1 || true
  exit "$status"
}
trap cleanup EXIT

wait_ready() {
  local timeout="$1"
  local deadline=$(( $(date +%s) + timeout ))
  while :; do
    if curl -fsS --max-time 3 "${BASE_URL}/readyz" >/dev/null 2>&1; then
      return 0
    fi
    if (( $(date +%s) >= deadline )); then
      echo "!! service did not become ready within ${timeout}s" >&2
      return 1
    fi
    sleep 3
  done
}

chaos() {
  curl -fsS -X POST "${BASE_URL}/api/chaos" \
    -H 'Content-Type: application/json' \
    -H "X-Chaos-Token: ${TOKEN}" \
    -d "{\"mode\":\"$1\"}" >/dev/null
  echo "==> injected chaos: $1"
}

echo "==> building and starting the stack"
compose up -d --build

echo "==> waiting for initial health"
BASE_URL="$BASE_URL" TIMEOUT=180 ./scripts/smoke-test.sh

echo "==> healer status"
curl -fsS "${HEALER_URL}/status" || true
echo

echo "==> verifying dashboard and API proxies"
for _ in $(seq 1 30); do
  if curl -fsS --max-time 2 http://127.0.0.1:8080/healthz >/dev/null 2>&1; then
    break
  fi
  sleep 1
done
curl -fsS http://127.0.0.1:8080/ | grep -q "Self-Healing Control Room"
curl -fsS http://127.0.0.1:8080/api/healer/healthz | grep -q '"status": "ok"'
curl -fsS http://127.0.0.1:8080/api/prometheus/-/ready | grep -q "Prometheus"
curl -fsS -X POST http://127.0.0.1:8080/api/chaos \
  -H 'Content-Type: application/json' \
  -d '{"mode":"healthy"}' | grep -q '"mode":"healthy"'
echo "==> dashboard and proxies healthy"

echo "==> scenario 1: readiness failure -> healer restart"
chaos unready
wait_ready 240
echo "==> recovered from readiness failure"

echo "==> scenario 2: process crash -> restart policy + healer"
chaos crash
sleep 5
wait_ready 180
echo "==> recovered from crash"

echo "==> healer status after remediation"
curl -fsS "${HEALER_URL}/status"
echo

echo "==> self-healing e2e passed"
