#!/usr/bin/env bash
# Roll the application back to the image recorded as "previous".
set -euo pipefail

cd "$(dirname "$0")/.."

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
path.write_text(
    json.dumps(
        {
            "current": current,
            "previous": previous,
            "updated_at": datetime.now(timezone.utc).isoformat(),
            "source": source,
        },
        indent=2,
    )
    + "\n"
)
PY
}

CURRENT="$(read_state current)"
PREVIOUS="$(read_state previous)"

if [[ -z "$PREVIOUS" ]]; then
  echo "rollback failed: no previous image recorded in deploy/state/deploy.json" >&2
  echo "deploy at least two images before attempting a rollback." >&2
  exit 1
fi

if [[ "$PREVIOUS" == "$CURRENT" ]]; then
  echo "rollback failed: previous and current images are identical (${CURRENT})" >&2
  exit 1
fi

echo "==> rolling back ${CURRENT:-unknown} -> ${PREVIOUS}"
APP_IMAGE="$PREVIOUS" docker compose -p selfheal-demo up -d --no-deps --pull missing --force-recreate app

# The image we abandoned failed its health gate, so it must not become the
# target of a future rollback.
write_state "$PREVIOUS" "" "rollback.sh"

echo "==> running post-rollback health gate"
if ! ./scripts/smoke-test.sh; then
  echo "!! rollback health gate failed; manual intervention required" >&2
  exit 1
fi

echo "==> rollback to ${PREVIOUS} succeeded"
