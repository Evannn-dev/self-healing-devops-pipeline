#!/usr/bin/env python3
"""Self-healing watcher for the demo stack.

Every POLL_SECONDS it inspects the application container through the Docker
socket. When the container is failing its healthcheck (or has stopped) for
longer than UNHEALTHY_GRACE_SECONDS it restarts it. If the service keeps
failing after MAX_ACTIONS remediations inside WINDOW_SECONDS it escalates to an
automatic rollback using the previous image recorded by scripts/deploy.sh.

It also exposes an HTTP API consumed by Prometheus/Alertmanager:

  GET  /healthz   liveness of the healer itself
  GET  /status    JSON snapshot of the observed container and recent actions
  GET  /metrics   Prometheus metrics
  POST /alerts    Alertmanager webhook receiver, triggers an immediate check

Only the Python standard library is required, which keeps the image tiny.
"""

from __future__ import annotations

import json
import os
import subprocess
import threading
import time
import urllib.request
from collections import deque
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

CONTAINER = os.getenv("APP_CONTAINER", "selfheal-demo-app-1")
COMPOSE_FILE = os.getenv("COMPOSE_FILE", "/project/docker-compose.yml")
PROJECT_DIR = os.getenv("PROJECT_DIR", "/project")
STATE_DIR = os.getenv("STATE_DIR", "/state")

POLL_SECONDS = int(os.getenv("POLL_SECONDS", "10"))
UNHEALTHY_GRACE_SECONDS = int(os.getenv("UNHEALTHY_GRACE_SECONDS", "30"))
COOLDOWN_SECONDS = int(os.getenv("COOLDOWN_SECONDS", "60"))
MAX_ACTIONS = int(os.getenv("MAX_ACTIONS", "3"))
WINDOW_SECONDS = int(os.getenv("WINDOW_SECONDS", "900"))
NOTIFY_WEBHOOK = os.getenv("NOTIFY_WEBHOOK", "").strip()
HTTP_PORT = int(os.getenv("HTTP_PORT", "9101"))

DEPLOY_STATE = os.path.join(STATE_DIR, "deploy.json")
HEAL_STATE = os.path.join(STATE_DIR, "heal.json")

_LOCK = threading.Lock()
_ACTIONS: dict[tuple[str, str], int] = {}
_ACTION_TIMES: deque[float] = deque()
_HISTORY: deque[dict] = deque(maxlen=100)
_SNAPSHOT: dict = {"healthy": None, "last_check": None, "detail": "starting"}
_LAST_ACTION_TS = 0.0
_NEXT_ALLOWED_TS = 0.0
_WAS_UNHEALTHY = False
_UNHEALTHY_SINCE: float | None = None


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
def log(message: str) -> None:
    stamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    print(f"{stamp} [healer] {message}", flush=True)


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def read_json(path: str, default: dict) -> dict:
    try:
        with open(path, encoding="utf-8") as handle:
            data = json.load(handle)
        return data if isinstance(data, dict) else default
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        return default


def write_json(path: str, payload: dict) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = f"{path}.tmp"
    with open(tmp, "w", encoding="utf-8") as handle:
        json.dump(payload, handle, indent=2)
        handle.write("\n")
    os.replace(tmp, path)


def prune_window(now: float) -> None:
    while _ACTION_TIMES and _ACTION_TIMES[0] < now - WINDOW_SECONDS:
        _ACTION_TIMES.popleft()


def record_action(action: str, result: str, message: str) -> None:
    entry = {
        "ts": time.time(),
        "at": now_iso(),
        "action": action,
        "result": result,
        "message": message,
    }
    with _LOCK:
        key = (action, result)
        _ACTIONS[key] = _ACTIONS.get(key, 0) + 1
        _HISTORY.appendleft(entry)
    log(f"{action}/{result}: {message}")


def persist_action_times() -> None:
    write_json(
        HEAL_STATE,
        {
            "action_times": list(_ACTION_TIMES),
            "history": list(_HISTORY)[:50],
            "actions": {
                f"{action}|{result}": count
                for (action, result), count in _ACTIONS.items()
            },
            "updated_at": now_iso(),
        },
    )


def notify(message: str) -> None:
    """Send a Slack-compatible webhook message when NOTIFY_WEBHOOK is set."""
    log(f"notify: {message}")
    if not NOTIFY_WEBHOOK:
        return
    body = json.dumps({"text": f":robot_face: self-heal: {message}"}).encode()
    request = urllib.request.Request(
        NOTIFY_WEBHOOK,
        data=body,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=10) as response:
            response.read()
    except Exception as exc:  # pragma: no cover - network failure is non fatal
        log(f"notify failed: {exc}")


def docker(*args: str, timeout: int = 60) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["docker", *args],
        capture_output=True,
        text=True,
        timeout=timeout,
    )


# ---------------------------------------------------------------------------
# Docker state
# ---------------------------------------------------------------------------
def inspect_container() -> dict | None:
    result = docker("inspect", CONTAINER, timeout=30)
    if result.returncode != 0:
        return None
    try:
        data = json.loads(result.stdout)[0]
    except (json.JSONDecodeError, IndexError):
        return None

    state = data.get("State") or {}
    health = (state.get("Health") or {}).get("Status")
    return {
        "running": bool(state.get("Running")),
        "status": state.get("Status"),
        "health": health,
        "restart_count": data.get("RestartCount", 0),
        "image": (data.get("Config") or {}).get("Image"),
        "started_at": state.get("StartedAt"),
    }


def container_is_healthy(info: dict | None) -> bool:
    if info is None:
        return False
    if not info["running"]:
        return False
    return info["health"] in (None, "healthy")


# ---------------------------------------------------------------------------
# Remediation
# ---------------------------------------------------------------------------
def restart_container(reason: str) -> None:
    global _LAST_ACTION_TS
    _LAST_ACTION_TS = time.time()

    result = docker("restart", "-t", "10", CONTAINER, timeout=90)
    if result.returncode == 0:
        record_action("restart", "success", f"restarted {CONTAINER} ({reason})")
    else:
        record_action(
            "restart",
            "failure",
            f"failed to restart {CONTAINER}: {result.stderr.strip()}",
        )
        return

    with _LOCK:
        _ACTION_TIMES.append(time.time())
    persist_action_times()
    notify(f"restarted `{CONTAINER}` because {reason}")


def rollback(reason: str) -> None:
    global _LAST_ACTION_TS, _NEXT_ALLOWED_TS
    _LAST_ACTION_TS = time.time()
    _NEXT_ALLOWED_TS = time.time() + max(COOLDOWN_SECONDS, 120)

    state = read_json(DEPLOY_STATE, {})
    current = state.get("current", "")
    previous = state.get("previous", "")

    if not previous or previous == current:
        record_action(
            "rollback",
            "skipped",
            f"no previous image recorded (current={current or 'unknown'})",
        )
        # Keep healing: reset the window so restarts resume after the cooldown
        # instead of retrying a rollback that can never succeed.
        with _LOCK:
            _ACTION_TIMES.clear()
        persist_action_times()
        _NEXT_ALLOWED_TS = time.time() + COOLDOWN_SECONDS
        notify(
            f"cannot roll back `{CONTAINER}`: no previous image; "
            "continuing restart-based remediation"
        )
        return

    log(f"rolling back {current} -> {previous}")
    env = os.environ.copy()
    env["APP_IMAGE"] = previous
    result = subprocess.run(
        [
            "docker",
            "compose",
            "-f",
            COMPOSE_FILE,
            "--project-directory",
            PROJECT_DIR,
            "up",
            "-d",
            "--no-deps",
            "--pull",
            "missing",
            "--force-recreate",
            "app",
        ],
        capture_output=True,
        text=True,
        timeout=300,
        env=env,
    )

    if result.returncode == 0:
        record_action("rollback", "success", f"rolled back to {previous} ({reason})")
        write_json(
            DEPLOY_STATE,
            {
                "current": previous,
                # The image we just abandoned failed; do not keep it as the
                # next rollback target.
                "previous": "",
                "updated_at": now_iso(),
                "source": "healer-rollback",
            },
        )
        notify(f"rolled back `{CONTAINER}` to `{previous}` because {reason}")
    else:
        record_action(
            "rollback",
            "failure",
            f"docker compose failed: {result.stderr.strip()[:500]}",
        )
        # Rollback failed but the service is still down; allow restarts again.
        with _LOCK:
            _ACTION_TIMES.clear()
        persist_action_times()
        notify(f"rollback of `{CONTAINER}` failed; manual intervention required")


# ---------------------------------------------------------------------------
# Control loop
# ---------------------------------------------------------------------------
def reconcile(reason: str = "poll") -> None:
    global _WAS_UNHEALTHY, _UNHEALTHY_SINCE

    now = time.time()
    info = inspect_container()

    if info is None:
        _SNAPSHOT.update(
            {
                "healthy": None,
                "last_check": now_iso(),
                "detail": "container not found (teardown or rename); skipping",
            }
        )
        return

    healthy = container_is_healthy(info)
    _SNAPSHOT.update(
        {
            "healthy": healthy,
            "last_check": now_iso(),
            "detail": reason,
            "container": info,
        }
    )

    if healthy:
        _UNHEALTHY_SINCE = None
        if _WAS_UNHEALTHY and now - _LAST_ACTION_TS > 15:
            _WAS_UNHEALTHY = False
            notify(f"`{CONTAINER}` recovered and is healthy again")
        return

    # A container that is still inside its healthcheck start period is not
    # failing yet. Pause the grace timer so slow boots are not killed.
    if info["running"] and info["health"] == "starting":
        _UNHEALTHY_SINCE = None
        _SNAPSHOT.update(
            {
                "healthy": False,
                "last_check": now_iso(),
                "detail": "container is starting (grace timer paused)",
                "container": info,
            }
        )
        return

    _WAS_UNHEALTHY = True
    if _UNHEALTHY_SINCE is None:
        _UNHEALTHY_SINCE = now
        log(
            f"{CONTAINER} unhealthy (running={info['running']}, "
            f"health={info['health']}); starting grace timer"
        )

    if now - _UNHEALTHY_SINCE < UNHEALTHY_GRACE_SECONDS:
        return
    if now < _NEXT_ALLOWED_TS or now - _LAST_ACTION_TS < COOLDOWN_SECONDS:
        return

    with _LOCK:
        prune_window(now)
        actions_in_window = len(_ACTION_TIMES)

    if actions_in_window >= MAX_ACTIONS:
        rollback(
            f"{actions_in_window} remediation attempts in {WINDOW_SECONDS}s "
            f"without recovery"
        )
        return

    restart_container(
        f"healthcheck failed for >{UNHEALTHY_GRACE_SECONDS}s "
        f"(status={info['status']}, health={info['health']})"
    )


def loop() -> None:
    log(
        f"watching {CONTAINER} every {POLL_SECONDS}s "
        f"(grace={UNHEALTHY_GRACE_SECONDS}s, cooldown={COOLDOWN_SECONDS}s, "
        f"max_actions={MAX_ACTIONS}/{WINDOW_SECONDS}s)"
    )
    while True:
        try:
            reconcile("poll")
        except Exception as exc:  # pragma: no cover - defensive
            log(f"reconcile failed: {exc}")
        time.sleep(POLL_SECONDS)


# ---------------------------------------------------------------------------
# Metrics / HTTP API
# ---------------------------------------------------------------------------
def metrics_text() -> str:
    with _LOCK:
        actions = dict(_ACTIONS)
        in_window = len(_ACTION_TIMES)

    lines = [
        "# HELP healer_app_healthy 1 when the watched container is healthy.",
        "# TYPE healer_app_healthy gauge",
        f"healer_app_healthy {1 if _SNAPSHOT.get('healthy') else 0}",
        "# HELP healer_last_action_timestamp_seconds Unix time of the last remediation.",
        "# TYPE healer_last_action_timestamp_seconds gauge",
        f"healer_last_action_timestamp_seconds {_LAST_ACTION_TS:.0f}",
        "# HELP healer_actions_in_window Remediations inside the rolling window.",
        "# TYPE healer_actions_in_window gauge",
        f"healer_actions_in_window {in_window}",
        "# HELP healer_actions_total Remediation actions by type and result.",
        "# TYPE healer_actions_total counter",
    ]
    for (action, result), count in sorted(actions.items()):
        lines.append(
            f'healer_actions_total{{action="{action}",result="{result}"}} {count}'
        )
    lines += [
        "# HELP healer_info Build information.",
        "# TYPE healer_info gauge",
        'healer_info{version="1.0.0"} 1',
    ]
    return "\n".join(lines) + "\n"


class Handler(BaseHTTPRequestHandler):
    server_version = "selfheal-healer/1.0"

    def _send(self, code: int, body: str, content_type: str) -> None:
        data = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        try:
            self.wfile.write(data)
        except BrokenPipeError:  # pragma: no cover
            pass

    def do_GET(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler API
        path = self.path.split("?", 1)[0]
        if path == "/healthz":
            self._send(200, json.dumps({"status": "ok"}), "application/json")
        elif path == "/metrics":
            self._send(200, metrics_text(), "text/plain; version=0.0.4; charset=utf-8")
        elif path == "/status":
            with _LOCK:
                payload = {
                    "container": CONTAINER,
                    "snapshot": _SNAPSHOT,
                    "last_action_ts": _LAST_ACTION_TS,
                    "actions": {
                        f"{action}/{result}": count
                        for (action, result), count in _ACTIONS.items()
                    },
                    "actions_in_window": len(_ACTION_TIMES),
                    "history": list(_HISTORY),
                    "deploy": read_json(DEPLOY_STATE, {}),
                    "config": {
                        "poll_seconds": POLL_SECONDS,
                        "grace_seconds": UNHEALTHY_GRACE_SECONDS,
                        "cooldown_seconds": COOLDOWN_SECONDS,
                        "max_actions": MAX_ACTIONS,
                        "window_seconds": WINDOW_SECONDS,
                    },
                }
            self._send(200, json.dumps(payload), "application/json")
        else:
            self._send(404, json.dumps({"error": "not found"}), "application/json")

    def do_POST(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler API
        path = self.path.split("?", 1)[0]
        if path != "/alerts":
            self._send(404, json.dumps({"error": "not found"}), "application/json")
            return

        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length else b"{}"
        try:
            payload = json.loads(raw)
        except json.JSONDecodeError:
            payload = {}

        alerts = [
            alert.get("labels", {}).get("alertname", "unknown")
            for alert in payload.get("alerts", [])
            if isinstance(alert, dict)
        ]
        log(f"alertmanager webhook received: {alerts or 'no alerts'}")
        threading.Thread(
            target=reconcile, kwargs={"reason": "webhook"}, daemon=True
        ).start()
        self._send(200, json.dumps({"status": "accepted"}), "application/json")

    def log_message(self, *args) -> None:  # silence default request logging
        return


def load_state() -> None:
    global _ACTION_TIMES
    state = read_json(HEAL_STATE, {})
    times = state.get("action_times", [])
    _ACTION_TIMES = deque(float(t) for t in times if isinstance(t, (int, float)))
    for entry in reversed(state.get("history", [])):
        if isinstance(entry, dict):
            _HISTORY.appendleft(entry)
    for key, count in state.get("actions", {}).items():
        if "|" in key and isinstance(count, (int, float)):
            action, result = key.split("|", 1)
            _ACTIONS[(action, result)] = int(count)
    log(
        f"loaded {len(_ACTION_TIMES)} previous remediation timestamps "
        f"and {len(_HISTORY)} history entries"
    )


def main() -> None:
    os.makedirs(STATE_DIR, exist_ok=True)
    load_state()

    server = ThreadingHTTPServer(("0.0.0.0", HTTP_PORT), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    log(f"http api listening on :{HTTP_PORT}")
    loop()


if __name__ == "__main__":
    main()
