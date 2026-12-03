"""tests/versioning/test_prompt_api.py: prompt versioning routes (service layer mocked)."""

from __future__ import annotations

import os
import sys
import uuid
from datetime import datetime, timezone
from unittest.mock import AsyncMock, patch

import pytest

pytest.importorskip("fastapi")
from fastapi import FastAPI                      # noqa: E402
from fastapi.testclient import TestClient         # noqa: E402

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "../.."))

from apps.api.routes import prompts as routes     # noqa: E402

svc = routes.svc
NOW = datetime.now(timezone.utc)
V1, V2 = str(uuid.uuid4()), str(uuid.uuid4())


@pytest.fixture
def client():
    app = FastAPI()
    app.include_router(routes.router, prefix="/api/v1")
    app.state.db = object()
    return TestClient(app)


def row(vid=V1, version="v1", **over):
    r = {"id": vid, "project_id": "p", "name": "bot", "version": version, "version_seq": 1,
         "content_hash": "h", "parent_id": None, "description": None, "variables": [],
         "metadata": {}, "created_at": NOW}
    r.update(over)
    return r


BODY = {"project_id": "p", "name": "bot", "content": "Be brief."}


# ── register ──────────────────────────────────────────────────────────────────

def test_register_returns_created_row(client):
    with patch.object(svc, "register_version", AsyncMock(return_value=(row(), True))) as m:
        r = client.post("/api/v1/prompts/register", json=BODY)
    assert r.status_code == 200 and r.json()["created"] is True and r.json()["version"] == "v1"
    assert m.await_args.args[1:4] == ("p", "bot", "Be brief.")


def test_register_existing_content_reports_created_false(client):
    with patch.object(svc, "register_version", AsyncMock(return_value=(row(), False))):
        assert client.post("/api/v1/prompts/register", json=BODY).json()["created"] is False


def test_register_conflict_is_409(client):
    with patch.object(svc, "register_version", AsyncMock(side_effect=svc.PromptConflict("taken"))):
        r = client.post("/api/v1/prompts/register", json={**BODY, "version": "v1"})
    assert r.status_code == 409 and "taken" in r.json()["detail"]


def test_register_unknown_parent_is_422(client):
    with patch.object(svc, "register_version", AsyncMock(side_effect=svc.PromptRefError("no parent"))):
        assert client.post("/api/v1/prompts/register",
                           json={**BODY, "parent_version": "zzz"}).status_code == 422


def test_register_invalid_name_is_422(client):
    from packages.versioning.registry import PromptNameError
    with patch.object(svc, "register_version", AsyncMock(side_effect=PromptNameError("bad name"))):
        assert client.post("/api/v1/prompts/register", json=BODY).status_code == 422


def test_register_rejects_unknown_fields_and_missing_content(client):
    assert client.post("/api/v1/prompts/register", json={**BODY, "bogus": 1}).status_code == 422
    assert client.post("/api/v1/prompts/register",
                       json={"project_id": "p", "name": "bot"}).status_code == 422


# ── reads ─────────────────────────────────────────────────────────────────────

def test_list_prompts(client):
    with patch.object(svc, "list_prompts", AsyncMock(return_value=[{"name": "bot", "version_count": 2}])):
        r = client.get("/api/v1/prompts", params={"project_id": "p"})
    assert r.json() == {"prompts": [{"name": "bot", "version_count": 2}]}


def test_versions_404_when_prompt_unknown(client):
    with patch.object(svc, "list_versions", AsyncMock(return_value=[])):
        assert client.get("/api/v1/prompts/nope/versions", params={"project_id": "p"}).status_code == 404


def test_versions_lists_lineage(client):
    rows = [row(V2, "v2", parent_id=V1, parent_version="v1"), row(V1, "v1")]
    with patch.object(svc, "list_versions", AsyncMock(return_value=rows)):
        r = client.get("/api/v1/prompts/bot/versions", params={"project_id": "p"})
    assert [v["version"] for v in r.json()["versions"]] == ["v2", "v1"]
    assert r.json()["versions"][0]["parent_version"] == "v1"


def test_diff_resolves_refs_and_returns_semantic_diff(client):
    contents = {V1: "Always cite sources.", V2: "You may cite sources."}
    with patch.object(svc, "resolve_ref", AsyncMock(side_effect=lambda pool, p, n, ref: {"v1": V1, "v2": V2}[ref])), \
         patch.object(svc, "get_content", AsyncMock(side_effect=lambda pool, vid: contents[vid])):
        r = client.get("/api/v1/prompts/bot/diff", params={"project_id": "p", "from": "v1", "to": "v2"})
    body = r.json()
    assert r.status_code == 200 and body["from"] == V1 and body["to"] == V2
    assert any(s["kind"] == "instruction_softened" for s in body["signals"])


def test_diff_unknown_version_is_404(client):
    with patch.object(svc, "resolve_ref", AsyncMock(return_value=None)):
        r = client.get("/api/v1/prompts/bot/diff", params={"project_id": "p", "from": "x", "to": "y"})
    assert r.status_code == 404


def test_diff_requires_both_refs(client):
    assert client.get("/api/v1/prompts/bot/diff", params={"project_id": "p", "from": "v1"}).status_code == 422


STATS = dict(n=400, errors=8, scored=400, hallucinated=80, avg_latency_ms=900.0, sd_latency_ms=300.0,
             p50_latency_ms=850.0, p95_latency_ms=1500.0, avg_cost_usd=0.002, sd_cost_usd=0.001,
             avg_tokens=500.0)


def test_compare_returns_deltas_and_summary(client):
    stats = {V1: STATS, V2: {**STATS, "n": 380, "scored": 380, "hallucinated": 46}}
    meta = {V1: row(V1, "v2.2"), V2: row(V2, "v2.3")}
    with patch.object(svc, "resolve_ref", AsyncMock(side_effect=lambda pool, p, n, ref: {"a": V1, "b": V2}[ref])), \
         patch.object(svc, "version_stats", AsyncMock(return_value=stats)), \
         patch.object(svc, "get_version", AsyncMock(side_effect=lambda pool, vid, include_content=True: meta[vid])):
        r = client.get("/api/v1/prompts/bot/compare",
                       params={"project_id": "p", "base": "a", "candidate": "b", "window_hours": 24})
    body = r.json()
    assert r.status_code == 200 and body["overall"] == "improved" and body["window_hours"] == 24
    assert body["summary"][0].startswith("v2.3 has")


def test_compare_with_no_traces_reports_insufficient_data(client):
    meta = {V1: row(V1, "v1"), V2: row(V2, "v2")}
    with patch.object(svc, "resolve_ref", AsyncMock(side_effect=lambda pool, p, n, ref: {"a": V1, "b": V2}[ref])), \
         patch.object(svc, "version_stats", AsyncMock(return_value={})), \
         patch.object(svc, "get_version", AsyncMock(side_effect=lambda pool, vid, include_content=True: meta[vid])):
        r = client.get("/api/v1/prompts/bot/compare", params={"project_id": "p", "base": "a", "candidate": "b"})
    assert r.status_code == 200 and r.json()["overall"] == "insufficient_data"


def test_compare_unknown_candidate_is_404(client):
    with patch.object(svc, "resolve_ref", AsyncMock(side_effect=[V1, None])):
        r = client.get("/api/v1/prompts/bot/compare", params={"project_id": "p", "base": "a", "candidate": "b"})
    assert r.status_code == 404 and "candidate" in r.json()["detail"]


def test_compare_validates_parameters(client):
    assert client.get("/api/v1/prompts/bot/compare",
                      params={"project_id": "p", "base": "a", "candidate": "b", "min_samples": 1}).status_code == 422


def test_get_version_and_404(client):
    with patch.object(svc, "get_version", AsyncMock(return_value={**row(), "content": "Be brief."})):
        assert client.get(f"/api/v1/prompt-versions/{V1}").json()["content"] == "Be brief."
    with patch.object(svc, "get_version", AsyncMock(return_value=None)):
        assert client.get(f"/api/v1/prompt-versions/{V1}").status_code == 404


def test_version_traces(client):
    with patch.object(svc, "get_version", AsyncMock(return_value=row())), \
         patch.object(svc, "version_traces", AsyncMock(return_value=[{"span_id": "s1"}])) as m:
        r = client.get(f"/api/v1/prompt-versions/{V1}/traces", params={"limit": 10})
    assert r.json()["traces"] == [{"span_id": "s1"}] and m.await_args.args[-2:] == (10, 0)
