"""tests/ops/test_retention.py: retention must delete only what it should, in bounded batches."""

from __future__ import annotations

import asyncio
import os
import sys
from datetime import datetime, timedelta, timezone

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "../.."))

from packages.ops.retention import MIN_RETENTION_DAYS, group_projects, purge
from packages.tenancy import DEFAULT_PLANS, Plan, load_plans

NOW = datetime(2026, 11, 18, 12, 0, tzinfo=timezone.utc)
PLANS = dict(DEFAULT_PLANS)


class FakeConn:
    """Records deletes; `remaining[table]` rows are available to delete."""

    def __init__(self, projects, remaining=None, cache=0):
        self.projects, self.remaining, self.cache = projects, dict(remaining or {}), cache
        self.deletes, self.counts = [], []

    async def fetch(self, sql, *a):
        assert "FROM projects" in sql
        return [{"key": k, "plan": p} for k, p in self.projects]

    async def execute(self, sql, *args):
        if "llm_cache" in sql:
            n = min(self.cache, args[0])
            self.cache -= n
            return f"DELETE {n}"
        table = "spans" if "FROM spans" in sql else "traces"
        keys, cutoff, limit = args
        left = self.remaining.get((table, tuple(sorted(keys))), 0)
        n = min(left, limit)
        self.remaining[(table, tuple(sorted(keys)))] = left - n
        self.deletes.append((table, tuple(sorted(keys)), cutoff, limit))
        return f"DELETE {n}"

    async def fetchval(self, sql, *args):
        keys, cutoff = args
        table = "spans" if "FROM spans" in sql else "traces"
        self.counts.append((table, tuple(sorted(keys)), cutoff))
        return self.remaining.get((table, tuple(sorted(keys))), 0)


def run_(coro):
    return asyncio.run(coro)


def purge_(conn, **kw):
    kw.setdefault("pause_s", 0)
    kw.setdefault("now", NOW)
    return run_(purge(conn, PLANS, **kw))


def test_projects_are_grouped_by_their_plans_retention():
    groups, skipped = group_projects([("a", "free"), ("b", "free"), ("c", "pro"), ("d", "enterprise")], PLANS, None)
    assert groups == {14: ["a", "b"], 90: ["c"]} and skipped == 1


def test_default_days_cover_plans_without_their_own_retention():
    groups, skipped = group_projects([("d", "enterprise"), ("e", "enterprise")], PLANS, 365)
    assert groups == {365: ["d", "e"]} and skipped == 0


def test_unknown_plans_fall_back_to_the_free_plans_retention():
    assert group_projects([("x", "typo-plan")], PLANS, None)[0] == {14: ["x"]}


@pytest.mark.parametrize("days", [0, -5])
def test_retention_below_the_minimum_is_ignored_so_a_bad_value_cannot_wipe_data(days):
    plans = {**PLANS, "free": Plan("free", 1, 1, 1, 1, days)}
    groups, skipped = group_projects([("a", "free")], plans, None)
    assert groups == {} and skipped == 1 and MIN_RETENTION_DAYS >= 1


def test_nothing_is_deleted_when_no_retention_applies():
    conn = FakeConn([("d", "enterprise")])
    res = purge_(conn, default_days=None)
    assert conn.deletes == [] and res.skipped_projects == 1 and res.deleted.get("spans", 0) == 0


def test_cutoff_is_now_minus_the_retention_days_per_group():
    conn = FakeConn([("a", "free"), ("c", "pro")], {("spans", ("a",)): 3, ("spans", ("c",)): 2})
    purge_(conn)
    by = {(t, k): c for t, k, c, _ in conn.deletes}
    assert by[("spans", ("a",))] == NOW - timedelta(days=14) and by[("spans", ("c",))] == NOW - timedelta(days=90)


def test_deletes_run_in_batches_until_a_short_batch():
    conn = FakeConn([("a", "free")], {("spans", ("a",)): 12_000})
    res = purge_(conn, batch_size=5000)
    span_batches = [d for d in conn.deletes if d[0] == "spans"]
    assert len(span_batches) == 3 and res.deleted["spans"] == 12_000 and res.capped is False
    assert all(limit == 5000 for _, _, _, limit in span_batches)


def test_an_exact_multiple_costs_one_extra_empty_batch_and_stops():
    conn = FakeConn([("a", "free")], {("spans", ("a",)): 5000})
    res = purge_(conn, batch_size=5000)
    assert len([d for d in conn.deletes if d[0] == "spans"]) == 2 and res.deleted["spans"] == 5000


def test_the_run_is_capped_so_it_cannot_hog_the_database():
    conn = FakeConn([("a", "free")], {("spans", ("a",)): 10**9})
    res = purge_(conn, batch_size=100, max_batches=4)
    assert len(conn.deletes) <= 4 and res.capped is True and res.deleted["spans"] == 400


def test_spans_and_traces_are_both_purged_and_expired_cache_entries_too():
    conn = FakeConn([("a", "free")], {("spans", ("a",)): 10, ("traces", ("a",)): 4}, cache=7)
    res = purge_(conn)
    assert res.deleted == {"spans": 10, "traces": 4, "llm_cache": 7}


def test_dry_run_counts_but_never_deletes():
    conn = FakeConn([("a", "free")], {("spans", ("a",)): 123, ("traces", ("a",)): 45}, cache=9)
    res = purge_(conn, dry_run=True)
    assert conn.deletes == [] and res.deleted == {"spans": 123, "traces": 45} and res.dry_run
    assert conn.cache == 9


def test_deletes_only_touch_the_projects_in_their_group():
    conn = FakeConn([("a", "free"), ("c", "pro")], {("spans", ("a",)): 1, ("spans", ("c",)): 1})
    purge_(conn)
    assert {k for _, k, _, _ in conn.deletes} == {("a",), ("c",)}


def test_sql_is_parameterised_and_scoped_to_the_group():
    from packages.ops import retention
    sql = retention._DELETE_BATCH.format(table="spans")
    assert "project_id = ANY($1::text[])" in sql and "started_at < $2" in sql and "LIMIT $3" in sql
    assert "DELETE FROM spans" in sql and "WHERE" in sql


def test_default_plan_retention_values_and_plans_file_override():
    assert DEFAULT_PLANS["free"].retention_days == 14 and DEFAULT_PLANS["pro"].retention_days == 90
    assert DEFAULT_PLANS["enterprise"].retention_days is None
    import json, tempfile
    with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as fh:
        json.dump({"pro": {"retention_days": 30}}, fh)
    try:
        assert load_plans(fh.name)["pro"].retention_days == 30
    finally:
        os.unlink(fh.name)


@pytest.mark.skipif(not os.getenv("FORGE_TEST_DATABASE_URL"), reason="FORGE_TEST_DATABASE_URL not set")
def test_retention_against_real_postgres_deletes_only_old_rows_of_the_right_projects():
    import uuid
    import asyncpg

    async def go():
        conn = await asyncpg.connect(os.environ["FORGE_TEST_DATABASE_URL"])
        try:
            slug = f"r{uuid.uuid4().hex[:8]}"
            org = await conn.fetchval("INSERT INTO organizations (name, slug, plan) VALUES ($1,$1,'free') RETURNING id", slug)
            await conn.execute("INSERT INTO projects (org_id, name, slug, key) VALUES ($1,'m','m',$2)", org, f"{slug}_m")
            other = await conn.fetchval("INSERT INTO organizations (name, slug, plan) VALUES ($1,$1,'pro') RETURNING id", slug + "p")
            await conn.execute("INSERT INTO projects (org_id, name, slug, key) VALUES ($1,'m','m',$2)", other, f"{slug}p_m")
            now = datetime.now(timezone.utc)
            for key, age in ((f"{slug}_m", 30), (f"{slug}_m", 1), (f"{slug}p_m", 30)):
                sid = str(uuid.uuid4())
                await conn.execute("INSERT INTO spans (span_id, trace_id, project_id, name, kind, status, started_at) "
                                   "VALUES ($1,$2,$3,'n','llm','ok',$4)", sid, str(uuid.uuid4()), key, now - timedelta(days=age))
            await purge(conn, PLANS, default_days=None, pause_s=0)
            left = {(r["project_id"], round((now - r["started_at"]).days)) for r in await conn.fetch(
                "SELECT project_id, started_at FROM spans WHERE project_id LIKE $1", slug + "%")}
            return slug, left
        finally:
            await conn.close()

    slug, left = run_(go())
    assert left == {(f"{slug}_m", 1), (f"{slug}p_m", 30)}     # free 30d row gone; free 1d and pro 30d kept
