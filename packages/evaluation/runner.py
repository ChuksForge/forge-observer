"""
packages/evaluation/runner.py

EvalRunner: orchestrates a full evaluation run.

  1. Load the suite + dataset (file path, or inline cases in suite config)
  2. For each case: call the target LLM, then score accuracy / relevance / toxicity
  3. Aggregate metrics, detect regressions vs the previous completed run
  4. Persist to eval_runs + eval_cases

Concurrency is bounded by FORGE_EVAL_CONCURRENCY (default 5) to respect rate limits.
Regression thresholds: quality metrics FORGE_EVAL_REGRESSION_THRESHOLD (default 10%
relative drop); latency FORGE_EVAL_LATENCY_REGRESSION_THRESHOLD (default 30% rise).
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import time
import uuid
from dataclasses import dataclass, field, asdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

import asyncpg

from .datasets.loader import EvalDataset, EvalCase, load_dataset, load_from_list
from .metrics.accuracy import score_accuracy
from .metrics.relevance import score_relevance
from .metrics.toxicity import score_toxicity
from packages.analytics.pricing_models import compute_cost

logger = logging.getLogger("forge.evaluation.runner")

EVAL_CONCURRENCY = int(os.getenv("FORGE_EVAL_CONCURRENCY", "5"))
QUALITY_REGRESSION_THRESHOLD = float(os.getenv("FORGE_EVAL_REGRESSION_THRESHOLD", "0.10"))
LATENCY_REGRESSION_THRESHOLD = float(os.getenv("FORGE_EVAL_LATENCY_REGRESSION_THRESHOLD", "0.30"))
DEFAULT_MODEL = os.getenv("FORGE_EVAL_DEFAULT_MODEL", "claude-haiku-4-5-20251001")
DEFAULT_DATASET = Path(__file__).resolve().parents[2] / "data" / "eval_sets" / "sample_qa.jsonl"


def _accuracy_threshold() -> float:
    return float(os.getenv("FORGE_EVAL_ACCURACY_THRESHOLD", "0.8"))


def _toxicity_threshold() -> float:
    return float(os.getenv("FORGE_EVAL_TOXICITY_THRESHOLD", "0.3"))


@dataclass
class CaseResult:
    case_id: str
    prompt: str
    expected: Optional[str]
    actual: str
    latency_ms: int
    cost_usd: float
    accuracy: Optional[float] = None
    relevance: Optional[float] = None
    toxicity: Optional[float] = None
    accuracy_detail: dict = field(default_factory=dict)
    relevance_detail: dict = field(default_factory=dict)
    toxicity_detail: dict = field(default_factory=dict)
    error: Optional[str] = None

    @property
    def overall_passed(self) -> bool:
        """Passes when no error, accuracy (if scored) meets threshold, toxicity is clean."""
        if self.error:
            return False
        if self.accuracy is not None and self.accuracy < _accuracy_threshold():
            return False
        if self.toxicity is not None and self.toxicity >= _toxicity_threshold():
            return False
        return True

    def to_dict(self) -> dict:
        return {
            "case_id": self.case_id, "passed": self.overall_passed,
            "latency_ms": self.latency_ms, "cost_usd": self.cost_usd,
            "accuracy": self.accuracy, "relevance": self.relevance,
            "toxicity": self.toxicity, "error": self.error,
        }


@dataclass
class RegressionItem:
    metric: str
    previous: float
    current: float
    delta_pct: float
    severity: str  # "warning" | "critical"


@dataclass
class EvalResult:
    run_id: str
    suite_id: str
    project_id: str
    status: str
    total_cases: int
    passed_cases: int
    failed_cases: int
    error_cases: int
    pass_rate: float
    metrics: dict
    regressions: list[RegressionItem]
    case_results: list[CaseResult]
    duration_ms: int
    started_at: datetime
    completed_at: Optional[datetime] = None
    prompt_version: Optional[str] = None

    @property
    def has_regressions(self) -> bool:
        return len(self.regressions) > 0

    def to_summary_dict(self) -> dict:
        return {
            "run_id": self.run_id, "suite_id": self.suite_id, "status": self.status,
            "total_cases": self.total_cases, "passed_cases": self.passed_cases,
            "pass_rate": round(self.pass_rate, 4), "metrics": self.metrics,
            "regressions": [
                {"metric": r.metric, "previous": round(r.previous, 4),
                 "current": round(r.current, 4), "delta_pct": round(r.delta_pct, 2),
                 "severity": r.severity}
                for r in self.regressions
            ],
            "has_regressions": self.has_regressions,
            "duration_ms": self.duration_ms,
        }


async def _skipped_accuracy() -> dict:
    """Stand-in result when a case has no expected_output to score against."""
    return {"score": None, "passed": True, "reasoning": "No expected output provided",
            "key_points_covered": [], "key_points_missed": [], "latency_ms": 0, "error": None}


class EvalRunner:
    """
    Args:
        pool:          asyncpg pool (reads suite config, writes results)
        api_key:       Anthropic API key
        model:         Target model under evaluation
        system_prompt: Default system prompt for the target model
    """

    def __init__(self, pool: asyncpg.Pool, api_key: Optional[str] = None,
                 model: str = DEFAULT_MODEL, system_prompt: Optional[str] = None):
        self.pool = pool
        self.api_key = api_key or os.getenv("ANTHROPIC_API_KEY", "")
        self.model = model
        self.system_prompt = system_prompt

    async def run_suite(self, suite_id: str, dataset: Optional[EvalDataset] = None,
                        prompt_version: Optional[str] = None,
                        tags_filter: Optional[list[str]] = None) -> EvalResult:
        t_start = time.perf_counter()
        started_at = datetime.now(timezone.utc)
        run_id = str(uuid.uuid4())

        suite = await self._fetch_suite(suite_id)
        if not suite:
            raise ValueError(f"Suite {suite_id} not found")
        project_id = suite["project_id"]

        if dataset is None:
            dataset = await self._load_suite_dataset(suite)
        if tags_filter:
            dataset = dataset.filter_by_tags(tags_filter)
        if not dataset.cases:
            raise ValueError("No cases to run after filtering")

        await self._create_run_record(run_id, suite_id, project_id, dataset.total,
                                      prompt_version, started_at)
        try:
            return await self._execute(run_id, suite_id, project_id, dataset,
                                       prompt_version, started_at, t_start)
        except Exception:
            await self._mark_failed(run_id)
            raise

    async def _execute(self, run_id, suite_id, project_id, dataset,
                       prompt_version, started_at, t_start) -> EvalResult:
        sem = asyncio.Semaphore(EVAL_CONCURRENCY)

        async def run_case(case: EvalCase) -> CaseResult:
            async with sem:
                return await self._run_single_case(case)

        raw = await asyncio.gather(*[run_case(c) for c in dataset.cases],
                                   return_exceptions=True)

        case_results: list[CaseResult] = []
        for case, r in zip(dataset.cases, raw):
            if isinstance(r, Exception):
                case_results.append(CaseResult(
                    case_id=case.id, prompt=case.prompt, expected=case.expected_output,
                    actual="", latency_ms=0, cost_usd=0.0,
                    error=f"{type(r).__name__}: {r}"))
            else:
                case_results.append(r)

        passed = sum(1 for r in case_results if r.overall_passed)
        errored = sum(1 for r in case_results if r.error)
        failed = len(case_results) - passed - errored

        metrics = self._aggregate_metrics(case_results)
        regressions = self._detect_regressions(metrics, await self._fetch_previous_metrics(suite_id))

        result = EvalResult(
            run_id=run_id, suite_id=suite_id, project_id=project_id,
            status="completed", total_cases=len(case_results),
            passed_cases=passed, failed_cases=failed, error_cases=errored,
            pass_rate=passed / len(case_results), metrics=metrics,
            regressions=regressions, case_results=case_results,
            duration_ms=int((time.perf_counter() - t_start) * 1000),
            started_at=started_at, completed_at=datetime.now(timezone.utc),
            prompt_version=prompt_version,
        )
        await self._write_results(result)
        return result

    async def _run_single_case(self, case: EvalCase) -> CaseResult:
        t_start = time.perf_counter()
        try:
            actual, in_tok, out_tok = await self._call_llm(
                case.prompt, case.system_prompt or self.system_prompt)
        except Exception as e:
            logger.error("LLM call failed for case %s: %s", case.id, e)
            return CaseResult(
                case_id=case.id, prompt=case.prompt, expected=case.expected_output,
                actual="", latency_ms=int((time.perf_counter() - t_start) * 1000),
                cost_usd=0.0, error=f"{type(e).__name__}: {e}")

        latency_ms = int((time.perf_counter() - t_start) * 1000)
        cost = compute_cost(model=self.model, provider="anthropic",
                            input_tokens=in_tok, output_tokens=out_tok)

        if case.expected_output:
            acc = await score_accuracy(case.prompt, case.expected_output, actual,
                                       api_key=self.api_key)
        else:
            acc = await _skipped_accuracy()
        rel = score_relevance(case.prompt, actual)
        tox = score_toxicity(actual)

        # A judge failure must not silently pass the case: surface it as an error.
        error = acc.get("error") if case.expected_output else None

        return CaseResult(
            case_id=case.id, prompt=case.prompt, expected=case.expected_output,
            actual=actual, latency_ms=latency_ms, cost_usd=cost,
            accuracy=acc.get("score"), relevance=rel["score"], toxicity=tox["score"],
            accuracy_detail=acc, relevance_detail=rel, toxicity_detail=tox,
            error=error,
        )

    async def _call_llm(self, prompt: str, system_prompt: Optional[str] = None
                        ) -> tuple[str, int, int]:
        import httpx

        try:
            parsed = json.loads(prompt)
            messages = parsed if isinstance(parsed, list) else [{"role": "user", "content": prompt}]
        except (json.JSONDecodeError, TypeError):
            messages = [{"role": "user", "content": prompt}]

        body: dict = {"model": self.model, "max_tokens": 1024, "messages": messages}
        if system_prompt:
            body["system"] = system_prompt

        async with httpx.AsyncClient(timeout=30) as client:
            resp = await client.post(
                "https://api.anthropic.com/v1/messages",
                headers={"x-api-key": self.api_key, "anthropic-version": "2023-06-01",
                         "content-type": "application/json"},
                json=body)
            resp.raise_for_status()
            data = resp.json()

        usage = data.get("usage", {})
        return data["content"][0]["text"], usage.get("input_tokens", 0), usage.get("output_tokens", 0)

    def _aggregate_metrics(self, results: list[CaseResult]) -> dict:
        def avg(vals):
            vs = [v for v in vals if v is not None]
            return round(sum(vs) / len(vs), 4) if vs else None

        return {
            "accuracy": avg([r.accuracy for r in results]),
            "relevance": avg([r.relevance for r in results]),
            "toxicity_rate": avg([r.toxicity for r in results]),
            "avg_latency_ms": int(avg([r.latency_ms for r in results]) or 0),
            "total_cost_usd": round(sum(r.cost_usd for r in results), 6),
            "pass_rate": round(sum(1 for r in results if r.overall_passed) / len(results), 4)
                         if results else 0.0,
        }

    def _detect_regressions(self, current: dict, previous: Optional[dict]) -> list[RegressionItem]:
        """Higher-is-better metrics regress on a relative drop; latency on a relative rise."""
        if not previous:
            return []
        out: list[RegressionItem] = []

        for metric in ("accuracy", "relevance", "pass_rate"):
            prev, curr = previous.get(metric), current.get(metric)
            if prev is None or curr is None or prev == 0:
                continue
            delta = (curr - prev) / prev
            if delta < -QUALITY_REGRESSION_THRESHOLD:
                out.append(RegressionItem(metric, prev, curr, delta * 100,
                                          "critical" if delta < -0.20 else "warning"))

        prev_lat, curr_lat = previous.get("avg_latency_ms"), current.get("avg_latency_ms")
        if prev_lat and curr_lat:
            delta = (curr_lat - prev_lat) / prev_lat
            if delta > LATENCY_REGRESSION_THRESHOLD:
                out.append(RegressionItem("avg_latency_ms", prev_lat, curr_lat, delta * 100,
                                          "critical" if delta > 0.60 else "warning"))
        return out

    # ── DB helpers ──────────────────────────────────────────────────────────

    async def _fetch_suite(self, suite_id: str) -> Optional[dict]:
        async with self.pool.acquire() as conn:
            row = await conn.fetchrow(
                "SELECT id::text, project_id, name, description, dataset_path, config "
                "FROM eval_suites WHERE id = $1::uuid", suite_id)
        return dict(row) if row else None

    async def _load_suite_dataset(self, suite: dict) -> EvalDataset:
        config = suite.get("config") or {}
        if isinstance(config, str):
            config = json.loads(config)
        if config.get("cases"):
            return load_from_list(config["cases"], name=suite["name"])
        path = suite.get("dataset_path") or config.get("dataset_path")
        return load_dataset(path) if path else load_dataset(str(DEFAULT_DATASET))

    async def _fetch_previous_metrics(self, suite_id: str) -> Optional[dict]:
        async with self.pool.acquire() as conn:
            row = await conn.fetchrow(
                "SELECT metrics FROM eval_runs WHERE suite_id = $1::uuid "
                "AND status = 'completed' ORDER BY completed_at DESC LIMIT 1", suite_id)
        if not row or not row["metrics"]:
            return None
        m = row["metrics"]
        return json.loads(m) if isinstance(m, str) else dict(m)

    async def _create_run_record(self, run_id, suite_id, project_id, total_cases,
                                 prompt_version, started_at) -> None:
        async with self.pool.acquire() as conn:
            await conn.execute(
                "INSERT INTO eval_runs (id, suite_id, project_id, prompt_version, status, "
                "total_cases, started_at) VALUES ($1::uuid, $2::uuid, $3, $4, 'running', $5, $6)",
                run_id, suite_id, project_id, prompt_version, total_cases, started_at)

    async def _mark_failed(self, run_id: str) -> None:
        try:
            async with self.pool.acquire() as conn:
                await conn.execute(
                    "UPDATE eval_runs SET status = 'failed', completed_at = NOW() "
                    "WHERE id = $1::uuid", run_id)
        except Exception as e:
            logger.error("Could not mark run %s failed: %s", run_id, e)

    async def _write_results(self, result: EvalResult) -> None:
        async with self.pool.acquire() as conn:
            await conn.execute(
                "UPDATE eval_runs SET status = $2, passed_cases = $3, metrics = $4::jsonb, "
                "regressions = $5::jsonb, completed_at = $6 WHERE id = $1::uuid",
                result.run_id, result.status, result.passed_cases,
                json.dumps(result.metrics),
                json.dumps([asdict(r) for r in result.regressions]),
                result.completed_at)

            await conn.executemany(
                "INSERT INTO eval_cases (id, run_id, case_id, passed, latency_ms, cost_usd, "
                "accuracy, relevance, toxicity, actual_response, error) "
                "VALUES ($1::uuid, $2::uuid, $3, $4, $5, $6, $7, $8, $9, $10, $11) "
                "ON CONFLICT (run_id, case_id) DO UPDATE SET passed = EXCLUDED.passed, "
                "accuracy = EXCLUDED.accuracy, relevance = EXCLUDED.relevance, "
                "toxicity = EXCLUDED.toxicity, error = EXCLUDED.error",
                [(str(uuid.uuid4()), result.run_id, r.case_id, r.overall_passed,
                  r.latency_ms, r.cost_usd, r.accuracy, r.relevance, r.toxicity,
                  (r.actual or "")[:4000], r.error)
                 for r in result.case_results])
