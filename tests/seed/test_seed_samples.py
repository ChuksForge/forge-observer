"""
Checks the seed scripts without a database:

  * every INSERT statement matches the real schema (columns exist, required columns are set)
  * seed_samples.py runs end to end against a fake connection, with correct parameter counts
  * the data it writes tells the intended story, verified with the repo's own comparison code

Run with `pytest tests/seed` or directly: `python tests/seed/test_seed_samples.py`.
"""

from __future__ import annotations

import asyncio
import importlib.util
import json
import math
import os
import re
import statistics
import sys
import types
from collections import Counter, defaultdict

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.abspath(os.path.join(HERE, "..", ".."))
sys.path.insert(0, ROOT)
sys.path.insert(0, HERE)

from schema_model import check_conflict_targets, check_inserts, load_schema, load_unique_keys  # noqa: E402


def _load_seed_module(name: str, fake_log: list):
    class FakeConn:
        async def execute(self, sql, *args):
            fake_log.append((sql, [args]))

        async def executemany(self, sql, rows):
            fake_log.append((sql, [tuple(r) for r in rows]))

        async def fetch(self, sql, *args):
            return []

    class _Acquire:
        async def __aenter__(self):
            return FakeConn()

        async def __aexit__(self, *exc):
            return False

    class FakePool:
        def acquire(self):
            return _Acquire()

        async def close(self):
            pass

    async def create_pool(*args, **kwargs):
        return FakePool()

    fake = types.ModuleType("asyncpg")
    fake.create_pool = create_pool
    sys.modules["asyncpg"] = fake
    spec = importlib.util.spec_from_file_location(name, os.path.join(ROOT, "scripts", f"{name}.py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


# ── schema ────────────────────────────────────────────────────────────────────

def test_inserts_match_the_schema():
    schema = load_schema()
    for script in ("seed_db.py", "seed_samples.py"):
        source = open(os.path.join(ROOT, "scripts", script), encoding="utf-8").read()
        assert check_inserts(source, schema) == [], f"{script}: {check_inserts(source, schema)}"


def test_conflict_targets_match_real_unique_keys():
    keys = load_unique_keys()
    for script in ("seed_db.py", "seed_samples.py"):
        source = open(os.path.join(ROOT, "scripts", script), encoding="utf-8").read()
        assert check_conflict_targets(source, keys) == [], f"{script}: {check_conflict_targets(source, keys)}"
    bad = check_conflict_targets("INSERT INTO eval_cases (run_id) VALUES ($1) ON CONFLICT (nope) DO NOTHING", keys)
    assert bad, "a conflict target with no matching unique key must be flagged"


def test_checker_flags_a_missing_required_column():
    # The bug that broke `make seed` once: projects.key is NOT NULL (migration 008) and the INSERT did not set it.
    problems = check_inserts("INSERT INTO projects (id, org_id, name, slug) VALUES ($1, $2, $3, $4)", load_schema())
    assert any("projects.key" in p for p in problems), problems
    problems = check_inserts("INSERT INTO spans (span_id, nope) VALUES ($1, $2)", load_schema())
    assert any("spans.nope" in p for p in problems), problems


# ── fake-database run ─────────────────────────────────────────────────────────

def _run():
    log: list = []
    module = _load_seed_module("seed_samples", log)
    asyncio.run(module.seed())
    return module, log


def _rows(log, needle):
    return [row for sql, rows in log if needle in sql for row in rows]


def test_every_statement_has_the_right_number_of_parameters():
    _, log = _run()
    for sql, rows in log:
        expected = max([int(n) for n in re.findall(r"\$(\d+)", sql)] or [0])
        for row in rows:
            assert len(row) == expected, f"{sql.strip()[:60]}: {len(row)} values for ${expected}"


def test_prompt_versions_form_a_chain_and_spans_point_at_them():
    _, log = _run()
    versions = _rows(log, "INSERT INTO prompt_versions")
    assert len(versions) == 9
    by_id = {v[0]: v for v in versions}
    for v in versions:
        parent = v[7]
        assert (parent is None) == (v[4] == 1), "only version 1 has no parent"
        assert parent is None or by_id[parent][2] == v[2], "parent belongs to the same prompt"
    spans = _rows(log, "INSERT INTO spans")
    tagged = {s[17] for s in spans if s[17] is not None}
    assert tagged == set(by_id), "every version has spans, and no span points at an unknown version"
    assert len({s[0] for s in spans}) == len(spans), "span ids are unique"
    assert all(re.fullmatch(r"[0-9a-f-]{36}", s[17]) for s in spans if s[17]), "spans store the version id, not a label"


def test_the_prompt_story_holds_under_the_repos_own_comparison():
    from packages.versioning.compare import compare_versions

    _, log = _run()
    versions = {v[0]: v for v in _rows(log, "INSERT INTO prompt_versions") if v[2] == "support-bot"}
    by_seq = {v[4]: vid for vid, v in versions.items()}
    spans = [s for s in _rows(log, "INSERT INTO spans") if s[17] in versions]
    groups = defaultdict(list)
    for s in spans:
        groups[s[17]].append(s)

    def stats(rows):  # same definitions as prompt_service.version_stats
        lat = [r[11] for r in rows]
        cost = [float(r[16]) for r in rows]
        scored = [r for r in rows if r[20] is not None]
        ordered = sorted(lat)
        pct = lambda p: ordered[min(len(ordered) - 1, int(p * (len(ordered) - 1)))]  # noqa: E731
        return dict(n=len(rows), errors=sum(1 for r in rows if r[5] != "ok"), scored=len(scored),
                    hallucinated=sum(1 for r in scored if r[20] >= 0.5), avg_latency_ms=statistics.mean(lat),
                    sd_latency_ms=statistics.stdev(lat), p50_latency_ms=pct(0.5), p95_latency_ms=pct(0.95),
                    avg_cost_usd=statistics.mean(cost), sd_cost_usd=statistics.stdev(cost), avg_tokens=statistics.mean(r[14] for r in rows))

    s = {seq: stats(groups[vid]) for seq, vid in by_seq.items()}
    assert all(v["n"] >= 200 for v in s.values()), {k: v["n"] for k, v in s.items()}
    verdicts = {}
    for a, b in ((1, 2), (2, 3), (3, 4)):
        verdicts[(a, b)] = compare_versions(s[a], s[b], f"v{a}", f"v{b}")["overall"]
    assert verdicts == {(1, 2): "improved", (2, 3): "regressed", (3, 4): "mixed"}, verdicts


def test_eval_runs_show_a_regression_and_the_latest_run_is_healthy():
    _, log = _run()
    runs = _rows(log, "INSERT INTO eval_runs")
    assert len(runs) == 8
    critical = [r for r in runs if any(x["severity"] == "critical" for x in json.loads(r[8]))]
    assert critical, "at least one run is flagged with a critical regression"
    latest = max(runs, key=lambda r: r[10])           # completed_at
    assert json.loads(latest[7])["pass_rate"] >= 0.7, "the newest run must not trip the eval pass-rate alert"
    cases = _rows(log, "INSERT INTO eval_cases")
    assert len(cases) == 80 and Counter(c[0] for c in cases).most_common(1)[0][1] == 10
    assert any(c[9] for c in cases), "one run includes an errored case"


def test_alert_rules_use_values_the_api_accepts():
    from packages.alerts.metrics import METRICS

    _, log = _run()
    rules = _rows(log, "INSERT INTO alert_rules")
    assert len(rules) == 5 and sum(1 for r in rules if not r[9]) == 1, "five rules, one paused"
    for r in rules:
        assert r[3] in METRICS, f"unknown metric {r[3]}"
        assert r[4] in {"gt", "gte", "lt", "lte", "eq"} and r[10] in {"absolute", "relative_change"}
        assert r[11] in {"info", "warning", "critical"} and r[7] in {"slack", "email", "webhook"}
        assert 60 <= r[6] <= 86400
        assert (r[10] != "relative_change") or METRICS[r[3]].supports_relative
    rule_ids = {r[0] for r in rules}
    incidents = _rows(log, "INSERT INTO alert_incidents")
    assert incidents and all(i[1] in rule_ids and i[6] is not None for i in incidents), "incidents belong to rules and are resolved"


def test_guardrail_and_cache_metadata_match_what_the_api_reads():
    _, log = _run()
    spans = _rows(log, "INSERT INTO spans")
    metas = [json.loads(s[19]) for s in spans]
    guard = [m["guardrails"] for m in metas if "guardrails" in m]
    kinds = {v["kind"] for g in guard for v in g["violations"]}
    assert {"pii:email", "pii:phone", "prompt_injection", "content_policy"} <= kinds, kinds
    assert all(set(v) == {"kind", "stage", "action", "detail"} for g in guard for v in g["violations"])
    blocked = [s for s, m in zip(spans, metas) if m.get("guardrails", {}).get("blocked")]
    assert blocked and all(s[5] == "error" and s[12] == 0 for s in blocked), "blocked requests never reached the model"
    cache = [m["cache"] for m in metas if "cache" in m]
    assert len(cache) > 300 and sum(1 for c in cache if c["hit"]) > 50
    assert all(c["hit"] or c["saved_usd"] == 0 for c in cache)
    entries = _rows(log, "INSERT INTO llm_cache")
    assert len(entries) > 20 and all(e[6].startswith("[") and e[6].count(",") == 255 for e in entries), "256-dimension vectors"


def test_ids_are_stable_so_a_second_run_adds_nothing():
    module, _ = _run()
    from datetime import datetime, timezone

    now = datetime(2026, 11, 22, 12, 0, tzinfo=timezone.utc)
    ids = {(v["name"], v["seq"]): v["id"] for v in module.prompt_version_rows(now)}
    first = [s[0] for s in module.build_spans(now, ids)]
    second = [s[0] for s in module.build_spans(now, ids)]
    assert first == second and len(set(first)) == len(first)


if __name__ == "__main__":
    failed = 0
    for name, fn in sorted((n, f) for n, f in globals().items() if n.startswith("test_") and callable(f)):
        try:
            fn()
            print(f"ok    {name}")
        except Exception as exc:  # noqa: BLE001
            failed += 1
            print(f"FAIL  {name}: {type(exc).__name__}: {exc}")
    sys.exit(1 if failed else 0)
