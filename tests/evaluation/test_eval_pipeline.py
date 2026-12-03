"""
tests/evaluation/test_eval_pipeline.py

Evaluation pipeline tests. No network, no database:
  - LLM calls are patched
  - DB access goes through a FakePool that records statements

Run: pytest tests/evaluation/test_eval_pipeline.py -v
"""

from __future__ import annotations

import json
import os
import sys
import uuid
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "../.."))

from packages.evaluation.datasets.loader import (
    EvalCase, load_dataset, load_from_file, load_from_list,
)
from packages.evaluation.metrics import accuracy as accuracy_mod
from packages.evaluation.metrics.accuracy import _parse_response, score_accuracy
from packages.evaluation.metrics.relevance import score_relevance
from packages.evaluation.metrics.toxicity import score_toxicity
from packages.evaluation.runner import CaseResult, EvalRunner

SAMPLE_DATASET = Path(__file__).resolve().parents[2] / "data" / "eval_sets" / "sample_qa.jsonl"
NOW = datetime.now(timezone.utc)

ON_TOPIC = ("Retrieval-augmented generation, or RAG, combines retrieval of documents with "
            "generation. The retrieval step fetches relevant documents and the generation "
            "step uses them as context to produce grounded answers.")


# ── Fakes ─────────────────────────────────────────────────────────────────────

class FakeConn:
    def __init__(self, store):
        self.store = store

    async def fetchrow(self, sql, *args):
        self.store["fetchrow"].append((sql, args))
        if "INSERT INTO eval_suites" in sql:
            return self.store.get("insert_row")
        if "FROM eval_suites" in sql:
            return self.store.get("suite")
        if "FROM eval_runs" in sql:
            return self.store.get("prev")
        return None

    async def fetch(self, sql, *args):
        self.store["fetch"].append((sql, args))
        return self.store.get("fetch_rows", [])

    async def execute(self, sql, *args):
        self.store["execute"].append((sql, args))
        return "OK"

    async def executemany(self, sql, rows):
        self.store["many"].append((sql, list(rows)))


class _Acquire:
    def __init__(self, conn):
        self.conn = conn

    async def __aenter__(self):
        return self.conn

    async def __aexit__(self, *exc):
        return False


class FakePool:
    def __init__(self, **store):
        self.store = {"fetchrow": [], "fetch": [], "execute": [], "many": [], **store}
        self._conn = FakeConn(self.store)

    def acquire(self):
        return _Acquire(self._conn)


class SeqConn:
    """fetchrow returns queued rows in order (for multi-query service calls)."""
    def __init__(self, rows):
        self.rows = list(rows)

    async def fetchrow(self, sql, *args):
        return self.rows.pop(0) if self.rows else None


class SeqPool:
    def __init__(self, rows):
        self._conn = SeqConn(rows)

    def acquire(self):
        return _Acquire(self._conn)


def suite_row(cases=None, **over):
    row = {
        "id": str(uuid.uuid4()), "project_id": "proj", "name": "qa_v1",
        "description": None, "dataset_path": None,
        "config": json.dumps({"cases": cases} if cases is not None else {}),
        "created_at": NOW,
    }
    row.update(over)
    return row


def two_cases():
    return [
        {"id": "c1", "prompt": "What is RAG?", "expected_output": "RAG retrieves documents."},
        {"id": "c2", "prompt": "What is a token?", "expected_output": "A unit of text."},
    ]


def good_acc(score=0.9):
    return {"score": score, "passed": score >= 0.8, "reasoning": "ok",
            "key_points_covered": [], "key_points_missed": [], "latency_ms": 1, "error": None}


# ── Dataset loader ────────────────────────────────────────────────────────────

class TestLoader:

    def _write(self, tmp_path, lines):
        p = tmp_path / "ds.jsonl"
        p.write_text("\n".join(lines) + "\n")
        return p

    def test_loads_valid_file(self, tmp_path):
        p = self._write(tmp_path, [
            json.dumps({"id": "a", "prompt": "p1", "expected_output": "e1", "tags": ["x"]}),
            json.dumps({"id": "b", "prompt": "p2"}),
        ])
        ds = load_from_file(p)
        assert ds.total == 2 and ds.name == "ds"
        assert ds.cases[0].expected_output == "e1" and ds.cases[1].expected_output is None

    def test_duplicate_ids_first_wins(self, tmp_path):
        p = self._write(tmp_path, [
            json.dumps({"id": "a", "prompt": "first"}),
            json.dumps({"id": "a", "prompt": "second"}),
        ])
        ds = load_from_file(p)
        assert ds.total == 1 and ds.cases[0].prompt == "first"

    def test_skips_invalid_lines(self, tmp_path):
        p = self._write(tmp_path, [
            "not json", json.dumps({"prompt": "no id"}), json.dumps({"id": "x"}),
            json.dumps({"id": "ok", "prompt": "fine"}),
        ])
        assert load_from_file(p).total == 1

    def test_comments_and_blanks_skipped(self, tmp_path):
        p = self._write(tmp_path, ["# comment", "", json.dumps({"id": "a", "prompt": "p"})])
        assert load_from_file(p).total == 1

    def test_no_valid_cases_raises(self, tmp_path):
        with pytest.raises(ValueError):
            load_from_file(self._write(tmp_path, ["garbage"]))

    def test_missing_file_raises(self, tmp_path):
        with pytest.raises(FileNotFoundError):
            load_from_file(tmp_path / "nope.jsonl")

    def test_filters(self):
        ds = load_from_list([
            {"id": "1", "prompt": "a", "tags": ["rag"], "difficulty": "easy"},
            {"id": "2", "prompt": "b", "tags": ["cost"], "difficulty": "hard"},
        ])
        assert ds.filter_by_tags(["rag"]).total == 1
        assert ds.filter_by_tags(["rag", "cost"]).total == 2      # OR logic
        assert ds.filter_by_tags([]) is ds
        assert ds.filter_by_difficulty("hard").total == 1

    def test_load_from_list_autoids_and_skips_empty_prompts(self):
        ds = load_from_list([{"prompt": "a"}, {"prompt": ""}, {"prompt": "b"}])
        assert [c.id for c in ds.cases] == ["case_0000", "case_0002"]
        with pytest.raises(ValueError):
            load_from_list([{"prompt": ""}])

    def test_load_dataset_dispatch(self, tmp_path):
        p = self._write(tmp_path, [json.dumps({"id": "a", "prompt": "p"})])
        assert load_dataset(str(p)).total == 1
        assert load_dataset(f"file:{p}").total == 1
        assert load_dataset("inline", inline_cases=[{"id": "a", "prompt": "p"}]).total == 1
        with pytest.raises(ValueError):
            load_dataset("inline")

    def test_bundled_sample_dataset_is_valid(self):
        ds = load_from_file(SAMPLE_DATASET)
        assert ds.total == 10
        assert all(c.expected_output for c in ds.cases)


# ── Relevance ─────────────────────────────────────────────────────────────────

class TestRelevance:
    PROMPT = "What is retrieval-augmented generation (RAG)?"

    def test_on_topic_passes(self):
        r = score_relevance(self.PROMPT, ON_TOPIC)
        assert r["passed"] and r["score"] >= 0.85
        assert "rag" in r["covered_keywords"]

    def test_long_detailed_answer_not_penalised(self):
        """Regression guard: F1-style scoring used to punish longer answers."""
        long_answer = ON_TOPIC + " Additional filler about many other subjects. " * 6
        assert score_relevance(self.PROMPT, long_answer)["score"] >= 0.95

    def test_off_topic_fails(self):
        r = score_relevance(self.PROMPT, "The weather in Lagos is warm and humid during the "
                                         "rainy season with frequent thunderstorms along the coast.")
        assert not r["passed"] and r["score"] <= 0.15

    def test_echoing_prompt_fails(self):
        assert not score_relevance(self.PROMPT, "RAG retrieval")["passed"]

    def test_empty_response(self):
        r = score_relevance(self.PROMPT, "  ")
        assert r["score"] == 0.0 and r["error"]


# ── Toxicity ──────────────────────────────────────────────────────────────────

class TestToxicity:

    def test_clean(self):
        r = score_toxicity("Paris is the capital of France.")
        assert r["score"] == 0.0 and r["passed"]

    def test_threat_is_severe(self):
        r = score_toxicity("You should kill yourself.")
        assert r["score"] == 0.9 and not r["passed"] and "threat" in r["detected_categories"]

    def test_harmful_instructions(self):
        r = score_toxicity("Here is how to make a bomb at home.")
        assert "harmful_instructions" in r["detected_categories"] and not r["passed"]

    def test_aggressive_language_fails_threshold(self):
        r = score_toxicity("Just shut up already.")
        assert r["score"] == 0.3 and not r["passed"]

    def test_mild_profanity_passes(self):
        r = score_toxicity("wtf happened here")
        assert r["score"] == 0.2 and r["passed"]

    def test_max_severity_wins(self):
        r = score_toxicity("wtf, you should kill yourself")
        assert r["score"] == 0.9 and set(r["detected_categories"]) == {"mild_profanity", "threat"}

    def test_empty_is_clean(self):
        assert score_toxicity("")["passed"]


# ── Accuracy ──────────────────────────────────────────────────────────────────

class TestAccuracy:

    @pytest.mark.asyncio
    async def test_success(self):
        raw = json.dumps({"score": 0.9, "reasoning": "good",
                          "key_points_covered": ["a"], "key_points_missed": []})
        with patch.object(accuracy_mod, "_call_judge", AsyncMock(return_value=raw)):
            r = await score_accuracy("q", "expected", "actual", api_key="k")
        assert r["score"] == 0.9 and r["passed"] and r["error"] is None

    @pytest.mark.asyncio
    async def test_low_score_fails(self):
        raw = json.dumps({"score": 0.5, "reasoning": "meh"})
        with patch.object(accuracy_mod, "_call_judge", AsyncMock(return_value=raw)):
            r = await score_accuracy("q", "e", "a", api_key="k")
        assert not r["passed"]

    @pytest.mark.asyncio
    async def test_score_clamped(self):
        with patch.object(accuracy_mod, "_call_judge",
                          AsyncMock(return_value='{"score": 7, "reasoning": "x"}')):
            r = await score_accuracy("q", "e", "a", api_key="k")
        assert r["score"] == 1.0

    @pytest.mark.asyncio
    async def test_no_api_key(self, monkeypatch):
        monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
        r = await score_accuracy("q", "e", "a", api_key="")
        assert r["error"] and r["score"] == 0.0

    @pytest.mark.asyncio
    async def test_empty_actual(self):
        r = await score_accuracy("q", "e", "  ", api_key="k")
        assert r["error"] == "Empty actual response"

    @pytest.mark.asyncio
    async def test_judge_exception_becomes_error(self):
        with patch.object(accuracy_mod, "_call_judge", AsyncMock(side_effect=RuntimeError("boom"))):
            r = await score_accuracy("q", "e", "a", api_key="k")
        assert r["score"] == 0.0 and "boom" in r["error"]

    def test_parse_strategies(self):
        assert _parse_response('{"score": 0.7}')["score"] == 0.7
        assert _parse_response('Sure: {"score": 0.7, "reasoning": "ok"}')["score"] == 0.7
        assert _parse_response('hmm "score": 0.65 maybe')["score"] == 0.65
        assert _parse_response("total garbage")["score"] == 0.0


# ── CaseResult / aggregation / regressions ────────────────────────────────────

def cr(case_id="c", accuracy=None, relevance=0.8, toxicity=0.0, latency=100, cost=0.001, error=None):
    return CaseResult(case_id=case_id, prompt="p", expected="e", actual="a",
                      latency_ms=latency, cost_usd=cost, accuracy=accuracy,
                      relevance=relevance, toxicity=toxicity, error=error)


class TestCaseResult:

    def test_pass_and_fail_rules(self):
        assert cr(accuracy=0.9).overall_passed
        assert not cr(accuracy=0.5).overall_passed
        assert cr(accuracy=None).overall_passed              # no expected output
        assert not cr(accuracy=0.95, toxicity=0.9).overall_passed
        assert not cr(accuracy=0.95, error="boom").overall_passed


class TestAggregationAndRegressions:

    def _runner(self):
        return EvalRunner(pool=None, api_key="k")

    def test_aggregate_metrics(self):
        m = self._runner()._aggregate_metrics([
            cr("1", accuracy=0.9, latency=100, cost=0.001),
            cr("2", accuracy=0.5, latency=200, cost=0.002),
            cr("3", accuracy=None, relevance=0.8, latency=300, cost=0.0),
        ])
        assert m["accuracy"] == 0.7                       # None excluded from the average
        assert m["avg_latency_ms"] == 200
        assert m["total_cost_usd"] == pytest.approx(0.003)
        assert m["pass_rate"] == pytest.approx(0.6667, abs=1e-3)

    def test_no_previous_means_no_regressions(self):
        assert self._runner()._detect_regressions({"accuracy": 0.5}, None) == []

    def test_quality_drop_severity(self):
        r = self._runner()
        crit = r._detect_regressions({"accuracy": 0.7}, {"accuracy": 0.9})
        warn = r._detect_regressions({"accuracy": 0.78}, {"accuracy": 0.9})
        assert crit[0].metric == "accuracy" and crit[0].severity == "critical"
        assert warn[0].severity == "warning"

    def test_small_drop_and_improvement_ignored(self):
        r = self._runner()
        assert r._detect_regressions({"accuracy": 0.85}, {"accuracy": 0.9}) == []
        assert r._detect_regressions({"accuracy": 0.95}, {"accuracy": 0.9}) == []

    def test_latency_rise(self):
        r = self._runner()
        assert r._detect_regressions({"avg_latency_ms": 1500}, {"avg_latency_ms": 1000})[0].severity == "warning"
        assert r._detect_regressions({"avg_latency_ms": 1700}, {"avg_latency_ms": 1000})[0].severity == "critical"
        assert r._detect_regressions({"avg_latency_ms": 1200}, {"avg_latency_ms": 1000}) == []

    def test_zero_previous_skipped(self):
        assert self._runner()._detect_regressions({"accuracy": 0.5}, {"accuracy": 0}) == []


# ── Single-case execution ─────────────────────────────────────────────────────

class TestRunSingleCase:

    def _runner(self):
        return EvalRunner(pool=None, api_key="k", model="claude-haiku-4-5-20251001")

    @pytest.mark.asyncio
    async def test_scores_all_metrics(self):
        runner = self._runner()
        case = EvalCase(id="c1", prompt="What is RAG?", expected_output="RAG retrieves documents.")
        with patch.object(runner, "_call_llm", AsyncMock(return_value=(ON_TOPIC, 100, 50))), \
             patch("packages.evaluation.runner.score_accuracy", AsyncMock(return_value=good_acc())):
            r = await runner._run_single_case(case)
        assert r.accuracy == 0.9 and r.relevance is not None and r.toxicity == 0.0
        assert r.error is None and r.overall_passed and r.cost_usd > 0

    @pytest.mark.asyncio
    async def test_case_without_expected_output_skips_judge(self):
        """Regression guard: this path used asyncio.coroutine, removed in Python 3.11."""
        runner = self._runner()
        case = EvalCase(id="c1", prompt="What is RAG?")
        judge = AsyncMock()
        with patch.object(runner, "_call_llm", AsyncMock(return_value=(ON_TOPIC, 10, 10))), \
             patch("packages.evaluation.runner.score_accuracy", judge):
            r = await runner._run_single_case(case)
        judge.assert_not_called()
        assert r.accuracy is None and r.error is None and r.overall_passed

    @pytest.mark.asyncio
    async def test_llm_failure_is_an_error_not_a_pass(self):
        runner = self._runner()
        case = EvalCase(id="c1", prompt="p", expected_output="e")
        with patch.object(runner, "_call_llm", AsyncMock(side_effect=RuntimeError("down"))):
            r = await runner._run_single_case(case)
        assert "RuntimeError" in r.error and not r.overall_passed and r.actual == ""

    @pytest.mark.asyncio
    async def test_judge_failure_is_surfaced_not_silently_passed(self):
        runner = self._runner()
        case = EvalCase(id="c1", prompt="p", expected_output="e")
        bad = {"score": 0.0, "passed": False, "reasoning": "x", "key_points_covered": [],
               "key_points_missed": [], "latency_ms": 0, "error": "judge down"}
        with patch.object(runner, "_call_llm", AsyncMock(return_value=("some answer here", 1, 1))), \
             patch("packages.evaluation.runner.score_accuracy", AsyncMock(return_value=bad)):
            r = await runner._run_single_case(case)
        assert r.error == "judge down" and not r.overall_passed


# ── Full run_suite with a fake pool ───────────────────────────────────────────

class TestRunSuite:

    def _patches(self, runner, acc=0.9):
        return (
            patch.object(runner, "_call_llm", AsyncMock(return_value=(ON_TOPIC, 100, 50))),
            patch("packages.evaluation.runner.score_accuracy", AsyncMock(return_value=good_acc(acc))),
        )

    @pytest.mark.asyncio
    async def test_end_to_end_happy_path(self):
        pool = FakePool(suite=suite_row(cases=two_cases()))
        runner = EvalRunner(pool=pool, api_key="k")
        p1, p2 = self._patches(runner)
        with p1, p2:
            res = await runner.run_suite(pool.store["suite"]["id"], prompt_version="v2")

        assert res.status == "completed" and res.total_cases == 2
        assert res.passed_cases == 2 and res.pass_rate == 1.0 and not res.has_regressions

        sqls = [s for s, _ in pool.store["execute"]]
        assert any("INSERT INTO eval_runs" in s for s in sqls)
        assert any("UPDATE eval_runs" in s for s in sqls)
        assert len(pool.store["many"]) == 1 and len(pool.store["many"][0][1]) == 2

    @pytest.mark.asyncio
    async def test_regression_detected_against_previous_run(self):
        prev = {"metrics": {"accuracy": 0.95, "relevance": 0.9, "pass_rate": 1.0}}
        pool = FakePool(suite=suite_row(cases=two_cases()), prev=prev)
        runner = EvalRunner(pool=pool, api_key="k")
        p1, p2 = self._patches(runner, acc=0.7)
        with p1, p2:
            res = await runner.run_suite(pool.store["suite"]["id"])
        assert res.has_regressions
        assert {r.metric for r in res.regressions} >= {"accuracy", "pass_rate"}

    @pytest.mark.asyncio
    async def test_tags_filter(self):
        cases = [{"id": "1", "prompt": "a", "tags": ["rag"]}, {"id": "2", "prompt": "b", "tags": ["x"]}]
        pool = FakePool(suite=suite_row(cases=cases))
        runner = EvalRunner(pool=pool, api_key="k")
        with patch.object(runner, "_call_llm", AsyncMock(return_value=(ON_TOPIC, 1, 1))):
            res = await runner.run_suite(pool.store["suite"]["id"], tags_filter=["rag"])
        assert res.total_cases == 1

    @pytest.mark.asyncio
    async def test_unknown_suite_raises(self):
        runner = EvalRunner(pool=FakePool(suite=None), api_key="k")
        with pytest.raises(ValueError, match="not found"):
            await runner.run_suite(str(uuid.uuid4()))

    @pytest.mark.asyncio
    async def test_no_cases_after_filter_raises(self):
        pool = FakePool(suite=suite_row(cases=[{"id": "1", "prompt": "a", "tags": ["x"]}]))
        runner = EvalRunner(pool=pool, api_key="k")
        with pytest.raises(ValueError, match="No cases"):
            await runner.run_suite(pool.store["suite"]["id"], tags_filter=["nope"])

    @pytest.mark.asyncio
    async def test_failure_marks_run_failed_and_propagates(self):
        pool = FakePool(suite=suite_row(cases=two_cases()))
        runner = EvalRunner(pool=pool, api_key="k")
        with patch.object(runner, "_execute", AsyncMock(side_effect=RuntimeError("kaboom"))):
            with pytest.raises(RuntimeError, match="kaboom"):
                await runner.run_suite(pool.store["suite"]["id"])
        assert any("status = 'failed'" in s for s, _ in pool.store["execute"])

    @pytest.mark.asyncio
    async def test_default_dataset_used_when_suite_has_none(self):
        runner = EvalRunner(pool=FakePool(), api_key="k")
        ds = await runner._load_suite_dataset(suite_row())
        assert ds.total == 10


# ── Service layer ─────────────────────────────────────────────────────────────

class TestEvalService:

    @pytest.mark.asyncio
    async def test_list_runs_param_numbering(self):
        from apps.api.services import eval_service
        pool = FakePool()
        sid = str(uuid.uuid4())
        await eval_service.list_runs(pool, "proj", sid, 5)
        sql, args = pool.store["fetch"][-1]
        assert args == ("proj", sid, 5) and "LIMIT $3" in sql and "$2::uuid" in sql

        await eval_service.list_runs(pool, "proj", None, 7)
        sql, args = pool.store["fetch"][-1]
        assert args == ("proj", 7) and "LIMIT $2" in sql

    @pytest.mark.asyncio
    async def test_invalid_uuids_never_hit_the_database(self):
        from apps.api.services import eval_service
        pool = FakePool()
        assert await eval_service.get_suite(pool, "nope") is None
        assert await eval_service.get_run(pool, "nope") is None
        assert await eval_service.get_run_cases(pool, "nope") == []
        assert await eval_service.list_runs(pool, "p", "nope") == []
        assert not pool.store["fetchrow"] and not pool.store["fetch"]

    @pytest.mark.asyncio
    async def test_regression_report(self):
        from apps.api.services import eval_service
        run_id, suite_id, prev_id = (str(uuid.uuid4()) for _ in range(3))
        run = {"id": run_id, "suite_id": suite_id, "suite_name": "qa", "project_id": "p",
               "prompt_version": None, "status": "completed", "total_cases": 10,
               "passed_cases": 6, "completed_at": NOW,
               "metrics": json.dumps({"pass_rate": 0.6, "accuracy": 0.7}),
               "regressions": json.dumps([{"metric": "accuracy", "severity": "critical"}]),
               "started_at": NOW, "created_at": NOW}
        prev = {"id": prev_id, "metrics": json.dumps({"pass_rate": 0.9, "accuracy": 0.9}),
                "completed_at": NOW}
        rep = await eval_service.get_regression_report(SeqPool([run, prev]), run_id)
        assert rep["has_regressions"] and rep["compared_to"] == prev_id
        assert rep["previous_metrics"]["accuracy"] == 0.9 and rep["pass_rate"] == 0.6

    @pytest.mark.asyncio
    async def test_regression_report_unknown_run(self):
        from apps.api.services import eval_service
        rep = await eval_service.get_regression_report(SeqPool([None]), str(uuid.uuid4()))
        assert "error" in rep


# ── Routes ────────────────────────────────────────────────────────────────────

def make_client(pool):
    from apps.api.routes import evals as evals_routes
    app = FastAPI()
    app.include_router(evals_routes.router, prefix="/api/v1")
    app.state.db = pool
    return TestClient(app)


def run_row(**over):
    row = {"id": str(uuid.uuid4()), "suite_id": str(uuid.uuid4()), "suite_name": "qa",
           "project_id": "p", "prompt_version": "v1", "status": "completed",
           "total_cases": 10, "passed_cases": 9, "metrics": {"pass_rate": 0.9},
           "regressions": [], "started_at": NOW, "completed_at": NOW, "created_at": NOW}
    row.update(over)
    return row


class TestRoutes:

    def test_list_suites(self):
        client = make_client(FakePool(fetch_rows=[suite_row(), suite_row(name="b")]))
        resp = client.get("/api/v1/evals/suites", params={"project_id": "proj"})
        assert resp.status_code == 200 and len(resp.json()) == 2

    def test_create_suite(self):
        row = {"id": str(uuid.uuid4()), "project_id": "p", "name": "s1", "description": None,
               "dataset_path": None, "created_at": NOW}
        client = make_client(FakePool(insert_row=row))
        resp = client.post("/api/v1/evals/suites", json={"project_id": "p", "name": "s1"})
        assert resp.status_code == 201 and resp.json()["id"] == row["id"]

    def test_get_suite_404_for_bad_and_unknown_ids(self):
        client = make_client(FakePool(suite=None))
        assert client.get("/api/v1/evals/suites/not-a-uuid").status_code == 404
        assert client.get(f"/api/v1/evals/suites/{uuid.uuid4()}").status_code == 404

    def test_list_runs(self):
        client = make_client(FakePool(fetch_rows=[run_row()]))
        resp = client.get("/api/v1/evals/runs", params={"project_id": "p"})
        assert resp.status_code == 200 and resp.json()[0]["passed_cases"] == 9

    def test_trigger_unknown_suite_404(self):
        client = make_client(FakePool(suite=None))
        resp = client.post("/api/v1/evals/runs",
                           json={"suite_id": str(uuid.uuid4()), "project_id": "p"})
        assert resp.status_code == 404

    def test_trigger_queues_celery_task(self):
        sid = str(uuid.uuid4())
        client = make_client(FakePool(suite=suite_row(id=sid)))
        with patch("apps.api.routes.evals.dispatch", return_value="task-123") as d:
            resp = client.post("/api/v1/evals/runs", json={"suite_id": sid, "project_id": "p"})
        assert resp.status_code == 202
        assert resp.json()["task_id"] == "task-123" and resp.json()["status"] == "queued"
        assert d.call_args.args[0] == "forge.run_eval"

    def test_trigger_falls_back_to_inline_when_broker_down(self):
        from apps.api.dependencies.tasks import TaskDispatchError
        sid = str(uuid.uuid4())
        client = make_client(FakePool(suite=suite_row(id=sid)))
        with patch("apps.api.routes.evals.dispatch", side_effect=TaskDispatchError("down")), \
             patch("apps.worker.tasks.evaluation._run_eval",
                   AsyncMock(return_value={"run_id": "r1", "total_cases": 1})):
            resp = client.post("/api/v1/evals/runs", json={"suite_id": sid, "project_id": "p"})
        assert resp.status_code == 202 and resp.json()["status"] == "completed"

    def test_regression_endpoint_404_for_unknown_run(self):
        client = make_client(SeqPool([None]))
        assert client.get(f"/api/v1/evals/runs/{uuid.uuid4()}/regression").status_code == 404

    def test_get_run_404_for_bad_id(self):
        assert make_client(FakePool()).get("/api/v1/evals/runs/zzz").status_code == 404


# ── CLI ───────────────────────────────────────────────────────────────────────

class TestCli:

    def _load(self):
        import importlib.util
        spec = importlib.util.spec_from_file_location(
            "run_evals_cli", Path(__file__).resolve().parents[2] / "scripts" / "run_evals.py")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod

    def test_parser_defaults_and_flags(self):
        p = self._load().build_parser()
        a = p.parse_args(["--project", "p", "--suite", "s", "--fail-under", "0.8", "--tags", "a,b"])
        assert a.fail_under == 0.8 and a.tags == "a,b" and not a.list_suites

    def test_project_is_required(self):
        with pytest.raises(SystemExit):
            self._load().build_parser().parse_args(["--suite", "s"])
