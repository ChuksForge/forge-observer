"""
tests/api/test_ingest.py

Tests for the ingest endpoint.
Patches QueueProducer at class level so no real Redis connection is attempted.
No running services required.

Run: pytest tests/api/test_ingest.py -v
"""

from __future__ import annotations

import uuid
from datetime import datetime, timezone
from unittest.mock import AsyncMock, MagicMock, patch, PropertyMock

import pytest
from fastapi.testclient import TestClient


def make_valid_span(**overrides):
    base = {
        "span_id":      str(uuid.uuid4()),
        "trace_id":     str(uuid.uuid4()),
        "project_id":   "test-project",
        "name":         "test_call",
        "kind":         "llm",
        "status":       "ok",
        "model":        "claude-haiku-4-5",
        "provider":     "anthropic",
        "prompt":       '[{"role": "user", "content": "hello"}]',
        "response":     "Hi there!",
        "latency_ms":   420,
        "token_counts": {"input_tokens": 10, "output_tokens": 5, "total_tokens": 15},
        "cost_usd":     0.0000126,
        "started_at":   datetime.now(timezone.utc).isoformat(),
    }
    base.update(overrides)
    return base


def _make_mock_producer():
    """Return a fully mocked QueueProducer instance."""
    mock = MagicMock()
    mock.connect      = AsyncMock()
    mock.disconnect   = AsyncMock()
    async def _push_batch(spans, **kwargs):
        return (len(spans), 0)
    mock.push_batch = _push_batch
    mock.health_check = AsyncMock(return_value={
        "status":           "ok",
        "queue_depth":      0,
        "dead_letter_depth": 0,
        "queue_key":        "forge:ingest:spans",
    })
    return mock


@pytest.fixture
def client():
    """
    FastAPI TestClient with QueueProducer fully mocked.
    Patches at class level so the lifespan factory creates a mock, not a
    real producer that tries to connect to Redis.
    """
    mock_producer = _make_mock_producer()

    # Patch QueueProducer class so QueueProducer(...) returns our mock
    with patch(
        "apps.ingest.main.QueueProducer",
        return_value=mock_producer,
    ):
        # Also patch the module-level producer global directly
        with patch("apps.ingest.main.producer", mock_producer):
            from apps.ingest.main import app
            with TestClient(app, raise_server_exceptions=True) as c:
                # Ensure route handlers see the mock (lifespan may have reset it)
                import apps.ingest.main as ingest_mod
                ingest_mod.producer = mock_producer
                yield c


# ── Tests ──────────────────────────────────────────────────────────────────────

class TestIngestEndpoint:

    def test_valid_single_span_accepted(self, client):
        resp = client.post(
            "/ingest/spans",
            json={"spans": [make_valid_span()]},
            headers={"Authorization": "Bearer fobs_test"},
        )
        assert resp.status_code == 200
        data = resp.json()
        assert data["accepted"] == 1
        assert data["rejected"] == 0

    def test_valid_batch_accepted(self, client):
        spans = [make_valid_span(span_id=str(uuid.uuid4())) for _ in range(5)]
        resp = client.post(
            "/ingest/spans",
            json={"spans": spans},
            headers={"Authorization": "Bearer fobs_test"},
        )
        assert resp.status_code == 200
        assert resp.json()["accepted"] == 5

    def test_missing_auth_header_returns_401(self, client):
        resp = client.post("/ingest/spans", json={"spans": [make_valid_span()]})
        assert resp.status_code == 401

    def test_empty_bearer_returns_401(self, client):
        resp = client.post(
            "/ingest/spans",
            json={"spans": [make_valid_span()]},
            headers={"Authorization": "Bearer "},
        )
        assert resp.status_code == 401

    def test_invalid_span_status_returns_422(self, client):
        resp = client.post(
            "/ingest/spans",
            json={"spans": [make_valid_span(status="invalid_status")]},
            headers={"Authorization": "Bearer fobs_test"},
        )
        assert resp.status_code == 422

    def test_invalid_span_kind_returns_422(self, client):
        resp = client.post(
            "/ingest/spans",
            json={"spans": [make_valid_span(kind="bad_kind")]},
            headers={"Authorization": "Bearer fobs_test"},
        )
        assert resp.status_code == 422

    def test_missing_project_id_returns_422(self, client):
        span = make_valid_span()
        del span["project_id"]
        resp = client.post(
            "/ingest/spans",
            json={"spans": [span]},
            headers={"Authorization": "Bearer fobs_test"},
        )
        assert resp.status_code == 422

    def test_invalid_uuid_returns_422(self, client):
        resp = client.post(
            "/ingest/spans",
            json={"spans": [make_valid_span(span_id="not-a-uuid")]},
            headers={"Authorization": "Bearer fobs_test"},
        )
        assert resp.status_code == 422

    def test_empty_spans_array_returns_422(self, client):
        resp = client.post(
            "/ingest/spans",
            json={"spans": []},
            headers={"Authorization": "Bearer fobs_test"},
        )
        assert resp.status_code == 422

    def test_health_endpoint_ok(self, client):
        resp = client.get("/health")
        assert resp.status_code == 200
        assert resp.json()["status"] == "ok"
