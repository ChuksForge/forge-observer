"""tests/controls/test_cache_api.py: cache routes (backend mocked)."""

from __future__ import annotations

import os
import sys
from unittest.mock import AsyncMock, patch

import pytest

pytest.importorskip("fastapi")
from fastapi import FastAPI                      # noqa: E402
from fastapi.testclient import TestClient         # noqa: E402

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "../.."))

from apps.api.routes import cache as routes       # noqa: E402
from packages.caching.types import CacheHit        # noqa: E402

BODY = {"project_id": "p", "model": "gpt-4o", "prompt": "hello world"}
STORE = {**BODY, "response": "hi"}


@pytest.fixture
def client():
    app = FastAPI()
    app.include_router(routes.router, prefix="/api/v1")
    app.state.db = object()
    return TestClient(app)


def test_lookup_miss(client):
    with patch.object(routes.PgVectorBackend, "lookup", AsyncMock(return_value=None)):
        assert client.post("/api/v1/cache/lookup", json=BODY).json() == {"hit": False}


def test_lookup_hit_returns_response_and_savings(client):
    hit = CacheHit("hi", 0.97, False, "e1", 12.0, 10, 5, 0.001)
    with patch.object(routes.PgVectorBackend, "lookup", AsyncMock(return_value=hit)) as m:
        r = client.post("/api/v1/cache/lookup", json={**BODY, "threshold": 0.9, "namespace": "n"}).json()
    assert r["hit"] and r["response"] == "hi" and r["similarity"] == 0.97 and r["saved_usd"] == 0.001
    assert m.await_args.args[-1] == 0.9 and m.await_args.args[-2] == "n"


def test_store_passes_fields_and_ttl(client):
    with patch.object(routes.PgVectorBackend, "store", AsyncMock()) as m:
        r = client.post("/api/v1/cache/store", json={**STORE, "ttl_seconds": 3600, "input_tokens": 7})
    assert r.json() == {"stored": True} and 3600 in m.await_args.args and 7 in m.await_args.args


@pytest.mark.parametrize("path,body", [
    ("lookup", {**BODY, "threshold": 0}), ("lookup", {**BODY, "threshold": 1.5}),
    ("lookup", {**BODY, "prompt": ""}), ("lookup", {**BODY, "extra": 1}),
    ("store", {**STORE, "ttl_seconds": 5}), ("store", {**STORE, "response": ""}),
    ("store", {**STORE, "input_tokens": -1}), ("lookup", {"project_id": "p"}),
])
def test_validation(client, path, body):
    assert client.post(f"/api/v1/cache/{path}", json=body).status_code == 422


def test_stats_and_purge(client):
    with patch.object(routes.PgVectorBackend, "stats", AsyncMock(return_value={"entries": 3, "hits": 9,
                      "saved_usd": 0.5, "entries_with_hits": 2})):
        s = client.get("/api/v1/cache/stats", params={"project_id": "p"}).json()
    assert s["hits"] == 9 and s["saved_usd"] == 0.5 and s["project_id"] == "p"
    with patch.object(routes.PgVectorBackend, "purge", AsyncMock(return_value=3)):
        assert client.delete("/api/v1/cache", params={"project_id": "p"}).json() == {"deleted": 3}
