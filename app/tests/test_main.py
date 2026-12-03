import pytest
from fastapi.testclient import TestClient

import main

client = TestClient(main.app)
CHAOS_HEADERS = {"X-Chaos-Token": main.CHAOS_TOKEN}


@pytest.fixture(autouse=True)
def reset_chaos():
    main.CHIEF["mode"] = "healthy"
    main.READY.set(1)
    yield
    main.CHIEF["mode"] = "healthy"
    main.READY.set(1)


def test_healthz():
    response = client.get("/healthz")
    assert response.status_code == 200
    assert response.json()["status"] == "ok"


def test_readyz_healthy():
    response = client.get("/readyz")
    assert response.status_code == 200
    assert response.json()["status"] == "ready"


def test_metrics_exposes_prometheus_data():
    response = client.get("/metrics")
    assert response.status_code == 200
    assert "http_requests_total" in response.text
    assert "app_ready" in response.text


def test_items_crud():
    created = client.post(
        "/api/items", json={"name": "pipeline", "description": "self-healing"}
    )
    assert created.status_code == 201
    item = created.json()
    assert item["name"] == "pipeline"

    listed = client.get("/api/items")
    assert listed.status_code == 200
    assert any(entry["id"] == item["id"] for entry in listed.json())

    fetched = client.get(f"/api/items/{item['id']}")
    assert fetched.status_code == 200
    assert fetched.json()["id"] == item["id"]


def test_get_missing_item_returns_404():
    assert client.get("/api/items/does-not-exist").status_code == 404


def test_create_item_validates_payload():
    assert client.post("/api/items", json={"name": ""}).status_code == 422


def test_chaos_requires_token():
    response = client.post("/api/chaos", json={"mode": "unready"})
    assert response.status_code == 401


def test_chaos_unready_fails_readiness_then_recovers():
    injected = client.post(
        "/api/chaos", json={"mode": "unready"}, headers=CHAOS_HEADERS
    )
    assert injected.status_code == 200
    assert client.get("/readyz").status_code == 503

    recovered = client.post(
        "/api/chaos", json={"mode": "healthy"}, headers=CHAOS_HEADERS
    )
    assert recovered.status_code == 200
    assert client.get("/readyz").status_code == 200


def test_chaos_rejects_unknown_mode():
    response = client.post(
        "/api/chaos", json={"mode": "nonsense"}, headers=CHAOS_HEADERS
    )
    assert response.status_code == 422
