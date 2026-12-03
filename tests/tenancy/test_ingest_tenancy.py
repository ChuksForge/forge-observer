"""
tests/tenancy/test_ingest_tenancy.py: ingest authentication, project binding and metering over HTTP.
Needs FastAPI (skipped where it is missing). Redis and Postgres are replaced with fakes.
"""

from __future__ import annotations

import os
import sys
from datetime import datetime, timezone

import pytest

pytest.importorskip("fastapi")
from fastapi.testclient import TestClient            # noqa: E402

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "../.."))

from apps.ingest import main as ingest                # noqa: E402
from packages.tenancy import DEFAULT_PLANS, KeyRecord, KeyResolver, UsageMeter, generate_api_key, hash_key  # noqa: E402

RAW, _, DIGEST = generate_api_key()
PROJECT = "acme_chat"


class FakeCache:
    def __init__(self): self.d = {}
    async def get(self, k): return self.d.get(k)
    async def set(self, k, v, ex): self.d[k] = v
    async def delete(self, *ks): [self.d.pop(k, None) for k in ks]


class FakeCounters:
    def __init__(self): self.v = {}
    async def incrby(self, k, n): self.v[k] = self.v.get(k, 0) + n; return self.v[k]
    async def get(self, k): return None if k not in self.v else str(self.v[k])
    async def expire(self, k, s): pass


class FakeProducer:
    def __init__(self): self.batches = []
    async def push_batch(self, spans): self.batches.append(spans); return len(spans), 0


class DB:
    def __init__(self, rec): self.rec, self.error = rec, None
    async def fetch(self, digest):
        if self.error: raise self.error
        return self.rec


def rec(**kw):
    base = dict(key_id="k1", org_id="org-1", project_id="pid", project_key=PROJECT, plan="free",
                scopes=("ingest", "api"))
    base.update(kw)
    return KeyRecord(**base)


def span(project=PROJECT, parent=None):
    return {"project_id": project, "parent_span_id": parent, "started_at": datetime.now(timezone.utc).isoformat()}


@pytest.fixture
def env(monkeypatch):
    monkeypatch.setenv("FORGE_AUTH_MODE", "enforced")
    db, counters, producer = DB(rec()), FakeCounters(), FakeProducer()
    ingest.app.state.resolver = KeyResolver(FakeCache(), db.fetch)
    ingest.app.state.meter = UsageMeter(counters)
    ingest.app.state.plans = DEFAULT_PLANS
    monkeypatch.setattr(ingest, "producer", producer)
    return type("Env", (), {"client": TestClient(ingest.app), "db": db, "counters": counters, "producer": producer})


def post(env, spans, key=RAW):
    headers = {"Authorization": f"Bearer {key}"} if key is not None else {}
    return env.client.post("/ingest/spans", json={"spans": spans}, headers=headers)


def test_valid_key_and_matching_project_is_accepted(env):
    r = post(env, [span(), span(parent="p1")])
    assert r.status_code == 200 and r.json()["accepted"] == 2 and len(env.producer.batches) == 1


def test_missing_header_malformed_unknown_and_revoked_keys_are_401(env):
    assert post(env, [span()], key=None).status_code == 401
    assert post(env, [span()], key="not-a-key").status_code == 401
    env.db.rec = None
    assert post(env, [span()]).status_code == 401
    assert env.producer.batches == []


def test_key_without_ingest_scope_is_403(env):
    env.db.rec = rec(scopes=("api",))
    assert post(env, [span()]).status_code == 403


def test_spans_for_another_project_are_refused_and_nothing_is_queued(env):
    r = post(env, [span(), span(project="someone_elses_project")])
    assert r.status_code == 403 and PROJECT in r.json()["detail"]
    assert env.producer.batches == [] and env.counters.v == {}


def test_only_root_spans_count_as_traces(env):
    post(env, [span(), span(parent="a"), span(parent="a"), span()])
    assert list(env.counters.v.values()) == [2]


def test_free_tier_cap_returns_429_with_retry_after_and_does_not_queue(env):
    from packages.tenancy import usage_key, period_key
    env.counters.v[usage_key("org-1", period_key())] = 10_000
    r = post(env, [span()])
    assert r.status_code == 429 and int(r.headers["Retry-After"]) > 0
    assert r.json()["detail"]["limit"] == 10_000 and env.producer.batches == []


def test_paid_plans_are_not_capped(env):
    from packages.tenancy import usage_key, period_key
    env.db.rec = rec(plan="enterprise")
    env.counters.v[usage_key("org-1", period_key())] = 50_000_000
    assert post(env, [span()]).status_code == 200


def test_auth_backend_outage_is_503_so_the_sdk_retries(env):
    env.db.error = ConnectionError("postgres down")
    assert post(env, [span()]).status_code == 503


def test_metering_outage_fails_open(env):
    async def boom(*a, **k): raise ConnectionError("redis down")
    env.counters.incrby = boom
    assert post(env, [span()]).status_code == 200 and len(env.producer.batches) == 1


def test_dev_mode_accepts_any_token_and_does_not_meter(env, monkeypatch):
    monkeypatch.setenv("FORGE_AUTH_MODE", "dev")
    assert post(env, [span(project="whatever")], key="anything").status_code == 200
    assert env.counters.v == {}
    assert post(env, [span()], key=None).status_code == 401           # a header is still required
