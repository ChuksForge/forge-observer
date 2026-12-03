"""
packages/alerts/metrics.py

The metrics an alert rule can watch, and how each is computed.

Span metrics are aggregated over a time window of the spans table. Every query is built
from the fixed expressions below; user input never reaches SQL text.

Each reading carries a sample count so the engine can refuse to judge a metric computed
from too little data (one failed request out of one is a 100% error rate, not an outage).
Hallucination metrics only count spans that have actually been scored.

Eval metrics read the most recent completed eval run in the project (across suites);
the rule's window is ignored. In relative mode they compare with the previous completed
run of the same suite.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import datetime
from typing import Optional

# Keep in sync with the analytics layer, which also counts score >= 0.5 as hallucinated.
HALLUCINATION_THRESHOLD = 0.5


@dataclass(frozen=True)
class MetricDef:
    name: str
    label: str
    description: str
    unit: str                 # ratio | ms | usd | count | score
    source: str               # spans | eval
    needs_samples: bool = True
    supports_relative: bool = True
    value_sql: str = ""
    samples_sql: str = ""
    eval_key: str = ""


@dataclass
class MetricReading:
    value: Optional[float]
    samples: int
    detail: dict = field(default_factory=dict)


def _span(name, label, description, unit, value_sql, samples_sql="COUNT(*)",
          needs_samples=True) -> MetricDef:
    return MetricDef(name=name, label=label, description=description, unit=unit,
                     source="spans", needs_samples=needs_samples,
                     value_sql=value_sql, samples_sql=samples_sql)


_HALLUCINATED = (f"AVG(CASE WHEN hallucination_score >= {HALLUCINATION_THRESHOLD} "
                 f"THEN 1.0 ELSE 0.0 END) FILTER (WHERE hallucination_score IS NOT NULL)")

_DEFS = [
    _span("request_count", "Request count", "Number of LLM calls in the window.",
          "count", "COUNT(*)::float", needs_samples=False),
    _span("error_rate", "Error rate", "Fraction of calls that ended in error.",
          "ratio", "AVG(CASE WHEN status = 'error' THEN 1.0 ELSE 0.0 END)"),
    _span("avg_latency_ms", "Average latency", "Mean call latency.",
          "ms", "AVG(latency_ms)"),
    _span("p95_latency_ms", "p95 latency", "95th percentile call latency.",
          "ms", "PERCENTILE_CONT(0.95) WITHIN GROUP (ORDER BY latency_ms)"),
    _span("p99_latency_ms", "p99 latency", "99th percentile call latency.",
          "ms", "PERCENTILE_CONT(0.99) WITHIN GROUP (ORDER BY latency_ms)"),
    _span("total_cost_usd", "Total cost", "Sum of call cost in the window.",
          "usd", "COALESCE(SUM(cost_usd), 0)"),
    _span("cost_per_request", "Cost per request", "Mean cost of a call.",
          "usd", "AVG(cost_usd)"),
    _span("hallucination_rate", "Hallucination rate",
          "Fraction of scored calls with hallucination score >= 0.5.",
          "ratio", _HALLUCINATED, samples_sql="COUNT(hallucination_score)"),
    _span("avg_hallucination_score", "Average hallucination score",
          "Mean hallucination score of scored calls.",
          "score", "AVG(hallucination_score)", samples_sql="COUNT(hallucination_score)"),
]

_EVAL = [
    MetricDef("eval_accuracy", "Eval accuracy", "Accuracy of the latest completed eval run.",
              "ratio", "eval", needs_samples=False, eval_key="accuracy"),
    MetricDef("eval_relevance", "Eval relevance", "Relevance of the latest completed eval run.",
              "ratio", "eval", needs_samples=False, eval_key="relevance"),
    MetricDef("eval_pass_rate", "Eval pass rate", "Pass rate of the latest completed eval run.",
              "ratio", "eval", needs_samples=False, eval_key="pass_rate"),
    MetricDef("eval_regression_count", "Eval regressions",
              "Number of regressions flagged on the latest completed eval run.",
              "count", "eval", needs_samples=False, supports_relative=False),
]

METRICS: dict[str, MetricDef] = {m.name: m for m in _DEFS + _EVAL}


async def fetch_span_metric(conn, project_id: str, metric: MetricDef,
                            start: datetime, end: datetime) -> MetricReading:
    """Aggregate a span metric over [start, end). The SQL comes only from the registry."""
    row = await conn.fetchrow(
        f"SELECT {metric.value_sql} AS value, {metric.samples_sql} AS samples "
        f"FROM spans WHERE project_id = $1 AND started_at >= $2 AND started_at < $3",
        project_id, start, end)
    value = float(row["value"]) if row["value"] is not None else None
    return MetricReading(value=value, samples=int(row["samples"] or 0))


def _decode(raw):
    if raw is None:
        return None
    return json.loads(raw) if isinstance(raw, str) else raw


def _eval_reading(row, metric: MetricDef) -> MetricReading:
    if metric.name == "eval_regression_count":
        regs = _decode(row["regressions"]) or []
        return MetricReading(float(len(regs)), int(row["total_cases"] or 0),
                             {"run_id": row["id"]})
    metrics = _decode(row["metrics"]) or {}
    raw = metrics.get(metric.eval_key)
    value = float(raw) if isinstance(raw, (int, float)) and not isinstance(raw, bool) else None
    return MetricReading(value, int(row["total_cases"] or 0), {"run_id": row["id"]})


_EVAL_COLS = "id::text, suite_id::text, metrics, regressions, total_cases, completed_at"


async def fetch_eval_readings(conn, project_id: str, metric: MetricDef
                              ) -> tuple[Optional[MetricReading], Optional[MetricReading]]:
    """(latest completed run, previous completed run of the same suite) for an eval metric."""
    latest = await conn.fetchrow(
        f"SELECT {_EVAL_COLS} FROM eval_runs WHERE project_id = $1 AND status = 'completed' "
        f"AND completed_at IS NOT NULL ORDER BY completed_at DESC LIMIT 1", project_id)
    if not latest:
        return None, None
    prev = await conn.fetchrow(
        f"SELECT {_EVAL_COLS} FROM eval_runs WHERE suite_id = $1::uuid AND status = 'completed' "
        f"AND id != $2::uuid AND completed_at IS NOT NULL AND completed_at < $3 "
        f"ORDER BY completed_at DESC LIMIT 1",
        latest["suite_id"], latest["id"], latest["completed_at"])
    return _eval_reading(latest, metric), (_eval_reading(prev, metric) if prev else None)
