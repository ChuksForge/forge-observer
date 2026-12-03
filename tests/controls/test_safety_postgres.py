"""
tests/controls/test_safety_postgres.py: guardrail and cache aggregations over spans.metadata.
Skipped unless FORGE_TEST_DATABASE_URL is set (needs migrations 001 to 008).
"""

from __future__ import annotations

import json
import os
import sys
import uuid
from datetime import datetime, timedelta, timezone

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "../.."))

DSN = os.getenv("FORGE_TEST_DATABASE_URL")
pytestmark = pytest.mark.skipif(not DSN, reason="FORGE_TEST_DATABASE_URL not set")


@pytest.fixture
async def pool():
    import asyncpg
    p = await asyncpg.create_pool(DSN, min_size=1, max_size=4)
    yield p
    await p.close()


@pytest.fixture
def project():
    return f"it-{uuid.uuid4().hex[:8]}"


async def add_span(pool, project, metadata, hours_ago=1.0):
    async with pool.acquire() as c:
        await c.execute(
            "INSERT INTO spans (span_id, trace_id, project_id, name, kind, status, model, provider, "
            "metadata, started_at) VALUES ($1,$2,$3,'llm_call','llm','ok','m','x',$4::jsonb,$5)",
            str(uuid.uuid4()), str(uuid.uuid4()), project, json.dumps(metadata),
            datetime.now(timezone.utc) - timedelta(hours=hours_ago))


def v(kind, action, stage="input"):
    return {"kind": kind, "action": action, "stage": stage, "detail": ""}


SINCE = lambda: datetime.now(timezone.utc) - timedelta(days=7)   # noqa: E731


@pytest.mark.asyncio
async def test_guardrail_summary_counts_by_kind_and_action(pool, project):
    from apps.api.services import safety_service as svc
    await add_span(pool, project, {"guardrails": {"blocked": True, "violations": [v("prompt_injection", "block")]}})
    await add_span(pool, project, {"guardrails": {"blocked": False, "violations": [v("pii:email", "redact"), v("pii:phone", "redact")]}})
    await add_span(pool, project, {"guardrails": {"blocked": False, "violations": [v("pii:email", "redact")]}})
    await add_span(pool, project, {})                                        # no guardrail activity
    s = await svc.guardrail_summary(pool, project, SINCE())
    assert (s["total_spans"], s["spans_with_activity"], s["blocked_spans"]) == (4, 3, 1)
    by = {(r["kind"], r["action"]): r["count"] for r in s["by_kind"]}
    assert by == {("pii:email", "redact"): 2, ("pii:phone", "redact"): 1, ("prompt_injection", "block"): 1}
    assert s["daily"][0]["blocked"] == 1 and s["daily"][0]["redacted"] == 3


@pytest.mark.asyncio
async def test_malformed_guardrail_metadata_does_not_break_the_summary(pool, project):
    from apps.api.services import safety_service as svc
    await add_span(pool, project, {"guardrails": {"violations": "not-an-array"}})
    await add_span(pool, project, {"guardrails": "scalar"})
    await add_span(pool, project, {"guardrails": {"blocked": True, "violations": [v("schema", "block", "output")]}})
    s = await svc.guardrail_summary(pool, project, SINCE())
    assert s["by_kind"] == [{"kind": "schema", "stage": "output", "action": "block", "count": 1}]


@pytest.mark.asyncio
async def test_window_excludes_old_spans(pool, project):
    from apps.api.services import safety_service as svc
    await add_span(pool, project, {"guardrails": {"blocked": True, "violations": [v("x", "block")]}}, hours_ago=24 * 10)
    assert (await svc.guardrail_summary(pool, project, SINCE()))["spans_with_activity"] == 0


@pytest.mark.asyncio
async def test_violations_list_filters(pool, project):
    from apps.api.services import safety_service as svc
    await add_span(pool, project, {"guardrails": {"blocked": True, "violations": [v("prompt_injection", "block")]}})
    await add_span(pool, project, {"guardrails": {"blocked": False, "violations": [v("pii:email", "redact")]}})
    everything = await svc.guardrail_violations(pool, project, SINCE())
    assert len(everything) == 2
    blocked = await svc.guardrail_violations(pool, project, SINCE(), only_blocked=True)
    assert len(blocked) == 1 and blocked[0]["blocked"] is True
    by_kind = await svc.guardrail_violations(pool, project, SINCE(), kind="pii:email")
    assert len(by_kind) == 1 and by_kind[0]["violations"][0]["kind"] == "pii:email"


@pytest.mark.asyncio
async def test_cache_overview(pool, project):
    from apps.api.services import safety_service as svc
    await add_span(pool, project, {"cache": {"hit": True, "exact": True, "saved_usd": 0.01}})
    await add_span(pool, project, {"cache": {"hit": True, "exact": False, "saved_usd": 0.02}})
    await add_span(pool, project, {"cache": {"hit": False}})
    await add_span(pool, project, {})
    o = await svc.cache_overview(pool, project, SINCE())
    assert (o["hits"], o["misses"], o["exact_hits"], o["lookups"]) == (2, 1, 1, 3)
    assert abs(o["hit_rate"] - 2 / 3) < 1e-9 and abs(o["saved_usd"] - 0.03) < 1e-9
    assert o["daily"][0]["hits"] == 2


@pytest.mark.asyncio
async def test_cache_overview_empty_has_null_hit_rate(pool, project):
    from apps.api.services import safety_service as svc
    o = await svc.cache_overview(pool, project, SINCE())
    assert o["hit_rate"] is None and o["lookups"] == 0 and o["daily"] == []
