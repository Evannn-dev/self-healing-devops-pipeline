"""Self-healing demo service.

A small FastAPI application used to demonstrate a complete CI/CD pipeline with
health-gated deployments, runtime auto-healing and auto-rollback.

Endpoints
---------
GET  /healthz          liveness probe (process is up)
GET  /readyz           readiness probe (fails while chaos mode is "unready")
GET  /metrics          Prometheus metrics
GET  /api/version      build metadata
GET  /api/items        list items
POST /api/items        create an item
POST /api/chaos        fault injection for self-healing demos
"""

from __future__ import annotations

import os
import time
import uuid
from datetime import datetime, timezone
from threading import Lock
from typing import Literal

from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.responses import JSONResponse
from prometheus_client import (
    CONTENT_TYPE_LATEST,
    Counter,
    Gauge,
    Histogram,
    generate_latest,
)
from pydantic import BaseModel, Field
from starlette.background import BackgroundTask

STARTED_AT = time.time()
SERVICE_NAME = os.getenv("SERVICE_NAME", "selfheal-demo")
VERSION = os.getenv("APP_VERSION", "dev")
CHAOS_TOKEN = os.getenv("CHAOS_TOKEN", "let-me-heal")

REQUEST_COUNT = Counter(
    "http_requests_total",
    "Total HTTP requests processed.",
    ["method", "path", "status"],
)
REQUEST_LATENCY = Histogram(
    "http_request_duration_seconds",
    "HTTP request latency in seconds.",
    ["method", "path"],
)
READY = Gauge("app_ready", "1 when the service reports ready, 0 otherwise.")
UPTIME = Gauge("app_uptime_seconds", "Seconds since the process started.")
BUILD_INFO = Gauge(
    "app_build_info",
    "Build metadata (always 1).",
    ["version", "service"],
)

BUILD_INFO.labels(VERSION, SERVICE_NAME).set(1)
READY.set(1)

app = FastAPI(title=SERVICE_NAME, version=VERSION)


# ---------------------------------------------------------------------------
# State
# ---------------------------------------------------------------------------
class Item(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    description: str = Field(default="", max_length=500)


class ItemOut(Item):
    id: str
    created_at: str


class ChaosRequest(BaseModel):
    mode: Literal["healthy", "unready", "crash"]


_LOCK = Lock()
CHIEF = {"mode": "healthy"}
_ITEMS: dict[str, ItemOut] = {}


def _seed() -> None:
    item = ItemOut(
        id=str(uuid.uuid4()),
        name="welcome",
        description="Created at startup so the demo has data on first boot.",
        created_at=datetime.now(timezone.utc).isoformat(),
    )
    _ITEMS[item.id] = item


_seed()


# ---------------------------------------------------------------------------
# Middleware
# ---------------------------------------------------------------------------
@app.middleware("http")
async def metrics_middleware(request: Request, call_next):
    started = time.perf_counter()
    try:
        response = await call_next(request)
    except Exception:
        REQUEST_COUNT.labels(request.method, request.url.path, "500").inc()
        raise

    route = request.scope.get("route")
    path = getattr(route, "path", request.url.path)
    REQUEST_COUNT.labels(request.method, path, str(response.status_code)).inc()
    REQUEST_LATENCY.labels(request.method, path).observe(time.perf_counter() - started)
    return response


# ---------------------------------------------------------------------------
# Probes and metrics
# ---------------------------------------------------------------------------
@app.get("/healthz", tags=["ops"])
def healthz() -> dict:
    """Liveness: the process is running and serving requests."""
    return {
        "status": "ok",
        "service": SERVICE_NAME,
        "version": VERSION,
        "uptime_seconds": round(time.time() - STARTED_AT, 1),
    }


@app.get("/readyz", tags=["ops"])
def readyz() -> JSONResponse:
    """Readiness: fails while chaos mode is set to ``unready``."""
    UPTIME.set(time.time() - STARTED_AT)
    if CHIEF["mode"] == "unready":
        READY.set(0)
        return JSONResponse(
            status_code=503,
            content={"status": "unready", "chaos": CHIEF["mode"]},
        )
    READY.set(1)
    return JSONResponse(
        status_code=200,
        content={
            "status": "ready",
            "service": SERVICE_NAME,
            "version": VERSION,
            "uptime_seconds": round(time.time() - STARTED_AT, 1),
        },
    )


@app.get("/metrics", tags=["ops"], include_in_schema=False)
def metrics() -> Response:
    UPTIME.set(time.time() - STARTED_AT)
    return Response(content=generate_latest(), media_type=CONTENT_TYPE_LATEST)


@app.get("/api/version", tags=["app"])
def version() -> dict:
    return {
        "service": SERVICE_NAME,
        "version": VERSION,
        "started_at": datetime.fromtimestamp(STARTED_AT, timezone.utc).isoformat(),
    }


# ---------------------------------------------------------------------------
# Items API
# ---------------------------------------------------------------------------
@app.get("/api/items", response_model=list[ItemOut], tags=["app"])
def list_items() -> list[ItemOut]:
    with _LOCK:
        return list(_ITEMS.values())


@app.post("/api/items", response_model=ItemOut, status_code=201, tags=["app"])
def create_item(item: Item) -> ItemOut:
    record = ItemOut(
        id=str(uuid.uuid4()),
        name=item.name,
        description=item.description,
        created_at=datetime.now(timezone.utc).isoformat(),
    )
    with _LOCK:
        _ITEMS[record.id] = record
    return record


@app.get("/api/items/{item_id}", response_model=ItemOut, tags=["app"])
def get_item(item_id: str) -> ItemOut:
    with _LOCK:
        record = _ITEMS.get(item_id)
    if record is None:
        raise HTTPException(status_code=404, detail="item not found")
    return record


@app.get("/", tags=["app"])
def root() -> dict:
    return {
        "service": SERVICE_NAME,
        "version": VERSION,
        "docs": "/docs",
        "health": "/healthz",
        "metrics": "/metrics",
    }


# ---------------------------------------------------------------------------
# Chaos / fault injection
# ---------------------------------------------------------------------------
def _hard_exit() -> None:
    # Give uvicorn a moment to flush the response before dying.
    time.sleep(0.5)
    os._exit(1)


@app.post("/api/chaos", tags=["chaos"])
def chaos(payload: ChaosRequest, request: Request) -> JSONResponse:
    """Inject a fault to demonstrate self-healing.

    Requires the ``X-Chaos-Token`` header to match ``CHAOS_TOKEN``.
    Modes:
      * healthy - recover immediately
      * unready - readiness (and therefore the container healthcheck) fails
      * crash   - the process exits and the container restarts
    """
    if request.headers.get("x-chaos-token") != CHAOS_TOKEN:
        raise HTTPException(status_code=401, detail="invalid chaos token")

    CHIEF["mode"] = payload.mode
    READY.set(0 if payload.mode != "healthy" else 1)

    if payload.mode == "crash":
        return JSONResponse(
            status_code=202,
            content={"mode": "crash", "detail": "process will exit shortly"},
            background=BackgroundTask(_hard_exit),
        )

    return JSONResponse(
        status_code=200,
        content={"mode": payload.mode, "ready": payload.mode == "healthy"},
    )
