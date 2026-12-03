#!/usr/bin/env bash
# Health-gated deployment with automatic rollback.
#
# Usage:
#   ./scripts/deploy.sh --build                 # build locally and deploy
#   ./scripts/deploy.sh <image:tag>             # deploy a pushed image
#   APP_IMAGE=<image:tag> ./scripts/deploy.sh   # same, via environment
set -euo pipefail

cd "$(dirname "$0")/.."

BUILD=false
IMAGE="${APP_IMAGE:-}"
POSITIONAL=()

for arg in "$@"; do
  case "$arg" in
    --build) BUILD=true ;;
    -h | --help)
      sed -n '2,8p' "$0"
      exit 0
      ;;
    *) POSITIONAL+=("$arg") ;;
  esac
done

if [[ ${#POSITIONAL[@]} -gt 0 ]]; then
  IMAGE="${POSITIONAL[0]}"
fi

if [[ -z "$IMAGE" && -f .env ]]; then
  IMAGE="$(grep -E '^APP_IMAGE=' .env | head -1 | cut -d= -f2- || true)"
fi

IMAGE="${IMAGE:-ghcr.io/evannn-dev/self-healing-devops-pipeline:latest}"
mkdir -p deploy/state

read_state() {
  python3 - "$1" <<'PY'
import json
import pathlib
import sys

path = pathlib.Path("deploy/state/deploy.json")
key = sys.argv[1]
try:
    print(json.loads(path.read_text()).get(key, ""))
except (FileNotFoundError, json.JSONDecodeError):
    print("")
PY
}

write_state() {
  python3 - "$1" "$2" "$3" <<'PY'
import json
import pathlib
import sys
from datetime import datetime, timezone

current, previous, source = sys.argv[1:4]
path = pathlib.Path("deploy/state/deploy.json")
path.parent.mkdir(parents=True, exist_ok=True)
payload = {
    "current": current,
    "previous": previous,
    "updated_at": datetime.now(timezone.utc).isoformat(),
    "source": source,
}
path.write_text(json.dumps(payload, indent=2) + "\n")
print(f"state -> current={current} previous={previous or '(none)'}")
PY
}

PREVIOUS_CURRENT="$(read_state current)"
PREVIOUS_PREVIOUS="$(read_state previous)"

echo "==> deploying image: ${IMAGE}"

if $BUILD; then
  APP_IMAGE="$IMAGE" docker compose -p selfheal-demo up -d --build
else
  APP_IMAGE="$IMAGE" docker compose -p selfheal-demo up -d --no-deps --pull missing app
fi

if [[ -n "$PREVIOUS_CURRENT" && "$PREVIOUS_CURRENT" != "$IMAGE" ]]; then
  write_state "$IMAGE" "$PREVIOUS_CURRENT" "deploy.sh"
else
  write_state "$IMAGE" "$PREVIOUS_PREVIOUS" "deploy.sh"
fi

echo "==> running health gate"
if ! ./scripts/smoke-test.sh; then
  echo "!! health gate failed for ${IMAGE}"
  if [[ -n "$PREVIOUS_CURRENT" && "$PREVIOUS_CURRENT" != "$IMAGE" ]]; then
    echo "==> rolling back to ${PREVIOUS_CURRENT}"
    ./scripts/rollback.sh || true
  fi
  exit 1
fi

echo "==> deployment of ${IMAGE} succeeded"
