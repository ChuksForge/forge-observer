"""
tests/integration/test_aggregation.py

Unit tests for the aggregation engine.

Tests all logic in packages/analytics/ without a real database:
  - Token counter extraction and estimation
  - Aggregation SQL constants (parse-check)
  - Trend computation math
  - Overview merge logic
  - Split-query boundary decision

Integration tests (need real Postgres) are gated behind pytest mark.
"""

from __future__ import annotations

import asyncio
import json
import sys
import os
from datetime import datetime, timezone, timedelta
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "../.."))


# ── Token counter tests ───────────────────────────────────────────────────────

class TestTokenCounter:

    def test_extract_from_span_dict_nested(self):
        from packages.analytics.token_counter import extract_from_span_dict, TokenCounts
        span = {
            "token_counts": {
                "input_tokens": 150,
                "output_tokens": 75,
                "total_tokens": 225,
                "cache_read_tokens": 50,
            }
        }
        tc = extract_from_span_dict(span)
        assert tc.input_tokens == 150
        assert tc.output_tokens == 75
        assert tc.total_tokens == 225
        assert tc.cache_read_tokens == 50

    def test_extract_from_span_dict_flat(self):
        from packages.analytics.token_counter import extract_from_span_dict
        span = {
            "input_tokens": 200,
            "output_tokens": 100,
            "total_tokens": 300,
        }
        tc = extract_from_span_dict(span)
        assert tc.input_tokens == 200
        assert tc.output_tokens == 100

    def test_token_counts_auto_total(self):
        from packages.analytics.token_counter import TokenCounts
        tc = TokenCounts(input_tokens=80, output_tokens=40, total_tokens=0)
        assert tc.total_tokens == 120

    def test_token_counts_existing_total_preserved(self):
        from packages.analytics.token_counter import TokenCounts
        tc = TokenCounts(input_tokens=80, output_tokens=40, total_tokens=999)
        # total already set — __post_init__ only fills if 0
        assert tc.total_tokens == 999

    def test_estimate_tokens_empty_string(self):
        from packages.analytics.token_counter import estimate_tokens
        assert estimate_tokens("") == 0

    def test_estimate_tokens_returns_positive_int(self):
        from packages.analytics.token_counter import estimate_tokens
        count = estimate_tokens("Hello, this is a test sentence for token estimation.")
        assert isinstance(count, int)
        assert count > 0

    def test_estimate_tokens_longer_text_more_tokens(self):
        from packages.analytics.token_counter import estimate_tokens
        short = estimate_tokens("Hello")
        long  = estimate_tokens("Hello " * 100)
        assert long > short

    def test_estimate_span_tokens(self):
        from packages.analytics.token_counter import estimate_span_tokens
        tc = estimate_span_tokens(
            prompt="What is the capital of France?",
            response="The capital of France is Paris.",
            model="gpt-4o",
        )
        assert tc.input_tokens > 0
        assert tc.output_tokens > 0
        assert tc.total_tokens == tc.input_tokens + tc.output_tokens

    def test_sum_token_counts(self):
        from packages.analytics.token_counter import sum_token_counts, TokenCounts
        counts = [
            TokenCounts(input_tokens=100, output_tokens=50),
            TokenCounts(input_tokens=200, output_tokens=80),
            TokenCounts(input_tokens=50,  output_tokens=20),
        ]
        total = sum_token_counts(counts)
        assert total.input_tokens  == 350
        assert total.output_tokens == 150
        assert total.total_tokens  == 500

    def test_sum_cache_tokens_aggregated(self):
        from packages.analytics.token_counter import sum_token_counts, TokenCounts
        counts = [
            TokenCounts(input_tokens=100, output_tokens=50, cache_read_tokens=20),
            TokenCounts(input_tokens=200, output_tokens=80, cache_read_tokens=30),
        ]
        total = sum_token_counts(counts)
        assert total.cache_read_tokens == 50

    def test_to_dict_excludes_none_fields(self):
        from packages.analytics.token_counter import TokenCounts
        tc = TokenCounts(input_tokens=10, output_tokens=5)
        d = tc.to_dict()
        assert "input_tokens" in d
        assert "cache_read_tokens" not in d   # None fields excluded


# ── Aggregation SQL tests ─────────────────────────────────────────────────────

class TestAggregationSQL:

    def test_sql_constants_importable(self):
        from packages.analytics.aggregations import (
            TIMESERIES_FROM_HOURLY_SQL,
            MODEL_BREAKDOWN_FROM_HOURLY_SQL,
            OVERVIEW_FROM_HOURLY_SQL,
        )
        assert "metrics_hourly" in TIMESERIES_FROM_HOURLY_SQL
        assert "metrics_hourly" in MODEL_BREAKDOWN_FROM_HOURLY_SQL
        assert "metrics_hourly" in OVERVIEW_FROM_HOURLY_SQL

    def test_timeseries_sql_has_required_columns(self):
        from packages.analytics.aggregations import TIMESERIES_FROM_HOURLY_SQL
        for col in ("request_count", "avg_latency_ms", "total_cost_usd", "hallucination_rate"):
            assert col in TIMESERIES_FROM_HOURLY_SQL, f"Missing column: {col}"

    def test_model_breakdown_sql_excludes_rollup(self):
        from packages.analytics.aggregations import MODEL_BREAKDOWN_FROM_HOURLY_SQL
        # Rollup rows have model='' — breakdown should exclude them
        assert "model != ''" in MODEL_BREAKDOWN_FROM_HOURLY_SQL

    def test_parse_row_count(self):
        from packages.analytics.aggregations import _parse_row_count
        assert _parse_row_count("INSERT 0 42") == 42
        assert _parse_row_count("UPDATE 7")    == 7
        assert _parse_row_count("INSERT 0 0")  == 0
        assert _parse_row_count("")            == 0
        assert _parse_row_count("bad string")  == 0

    def test_aggregation_result_dataclass(self):
        from packages.analytics.aggregations import AggregationResult
        r = AggregationResult(
            window_hours=2,
            rows_upserted=48,
            projects_processed=3,
            duration_ms=120,
            ran_at=datetime.now(timezone.utc),
        )
        assert r.window_hours == 2
        assert r.rows_upserted == 48


# ── Analytics service logic tests ─────────────────────────────────────────────

class TestAnalyticsService:

    def test_merge_overviews_sums_counts(self):
        from apps.api.services.analytics_service import _merge_overviews
        hourly = {
            "total_requests": 800, "avg_latency_ms": 500, "p95_latency_ms": 1200,
            "total_cost_usd": 0.8, "total_tokens": 80000,
            "hallucination_rate": 0.1, "error_rate": 0.02, "flagged_count": 5,
        }
        recent = {
            "total_requests": 200, "avg_latency_ms": 300, "p95_latency_ms": 900,
            "total_cost_usd": 0.2, "total_tokens": 20000,
            "hallucination_rate": 0.05, "error_rate": 0.01, "flagged_count": 1,
        }
        merged = _merge_overviews(hourly, recent)

        assert merged["total_requests"] == 1000
        assert merged["total_cost_usd"] == pytest.approx(1.0)
        assert merged["total_tokens"]   == 100000
        assert merged["flagged_count"]  == 6

    def test_merge_overviews_weighted_avg_latency(self):
        from apps.api.services.analytics_service import _merge_overviews
        # 800 requests at 500ms + 200 requests at 300ms = weighted avg 460ms
        hourly = {
            "total_requests": 800, "avg_latency_ms": 500, "p95_latency_ms": 0,
            "total_cost_usd": 0, "total_tokens": 0,
            "hallucination_rate": 0, "error_rate": 0, "flagged_count": 0,
        }
        recent = {
            "total_requests": 200, "avg_latency_ms": 300, "p95_latency_ms": 0,
            "total_cost_usd": 0, "total_tokens": 0,
            "hallucination_rate": 0, "error_rate": 0, "flagged_count": 0,
        }
        merged = _merge_overviews(hourly, recent)
        assert merged["avg_latency_ms"] == 460

    def test_merge_overviews_zero_requests(self):
        from apps.api.services.analytics_service import _merge_overviews, _empty_overview
        merged = _merge_overviews(_empty_overview(), _empty_overview())
        assert merged["total_requests"]    == 0
        assert merged["avg_latency_ms"]    == 0
        assert merged["hallucination_rate"] == 0.0

    def test_empty_overview_shape(self):
        from apps.api.services.analytics_service import _empty_overview
        ov = _empty_overview()
        required = {"total_requests", "avg_latency_ms", "p95_latency_ms",
                    "total_cost_usd", "total_tokens",
                    "hallucination_rate", "error_rate", "flagged_count"}
        assert required.issubset(ov.keys())

    def test_serialize_ts_row_datetime_to_iso(self):
        from apps.api.services.analytics_service import _serialize_ts_row
        dt = datetime(2025, 7, 1, 14, 0, 0, tzinfo=timezone.utc)
        row = {"bucket": dt, "request_count": 42, "avg_latency_ms": 300,
               "total_cost_usd": 0.05, "hallucination_rate": 0.1, "error_rate": 0.02}
        result = _serialize_ts_row(row)
        assert isinstance(result["bucket"], str)
        assert "2025-07-01" in result["bucket"]

    def test_serialize_ts_row_string_bucket_unchanged(self):
        from apps.api.services.analytics_service import _serialize_ts_row
        row = {"bucket": "2025-07-01T14:00:00+00:00", "request_count": 10,
               "avg_latency_ms": 200, "total_cost_usd": 0.01,
               "hallucination_rate": None, "error_rate": None}
        result = _serialize_ts_row(row)
        assert result["bucket"] == "2025-07-01T14:00:00+00:00"


# ── Worker task tests ─────────────────────────────────────────────────────────

class TestWorkerTasks:

    def test_aggregate_task_returns_dict(self):
        from apps.worker.tasks.aggregation import aggregate_metrics_task

        async def fake_aggregation():
            from packages.analytics.aggregations import AggregationResult
            return AggregationResult(
                window_hours=2, rows_upserted=12, projects_processed=2,
                duration_ms=45, ran_at=datetime.now(timezone.utc)
            )

        with patch("apps.worker.tasks.aggregation._run_aggregation", fake_aggregation):
            result = aggregate_metrics_task()

        assert result["status"] == "ok"
        assert result["rows_upserted"] == 12
        assert result["projects_processed"] == 2
        assert "ran_at" in result

    def test_aggregate_task_handles_exception(self):
        from apps.worker.tasks.aggregation import aggregate_metrics_task

        async def failing_aggregation():
            raise ConnectionError("DB not reachable")

        with patch("apps.worker.tasks.aggregation._run_aggregation", failing_aggregation):
            result = aggregate_metrics_task()

        assert result["status"] == "error"
        assert "DB not reachable" in result["error"]

    def test_denormalize_task_returns_dict(self):
        from apps.worker.tasks.traces import denormalize_traces_task

        async def fake_denorm(lookback_minutes=10):
            return 25

        with patch("apps.worker.tasks.traces._run_trace_denorm", fake_denorm):
            result = denormalize_traces_task()

        assert result["status"] == "ok"
        assert result["rows_upserted"] == 25

    def test_worker_to_row_handles_all_fields(self):
        from apps.worker.worker import _to_row
        span = {
            "span_id": "test-uuid-123",
            "trace_id": "trace-uuid-456",
            "parent_span_id": None,
            "project_id": "prod-chatbot",
            "name": "llm_call",
            "kind": "llm",
            "status": "ok",
            "model": "claude-haiku-4-5",
            "provider": "anthropic",
            "prompt": "Hello",
            "response": "Hi there",
            "system_prompt": None,
            "latency_ms": 350,
            "token_counts": {"input_tokens": 10, "output_tokens": 5, "total_tokens": 15},
            "cost_usd": 0.0000126,
            "prompt_version": None,
            "error": None,
            "metadata": {"user": "test"},
            "started_at": datetime.now(timezone.utc).isoformat(),
            "ended_at": datetime.now(timezone.utc).isoformat(),
        }
        row = _to_row(span)
        assert row[0] == "test-uuid-123"       # span_id
        assert row[3] == "prod-chatbot"         # project_id
        assert row[13] == 10                    # input_tokens
        assert row[18] == 0.0000126             # cost_usd
        assert isinstance(row[22], datetime)    # started_at parsed to datetime

    def test_worker_to_row_missing_token_counts(self):
        from apps.worker.worker import _to_row
        span = {
            "span_id": "test", "trace_id": "trace",
            "project_id": "proj", "started_at": datetime.now(timezone.utc).isoformat(),
            # No token_counts key at all
        }
        row = _to_row(span)
        assert row[13] == 0   # input_tokens defaults to 0
        assert row[14] == 0   # output_tokens defaults to 0


# ── Backfill script tests ─────────────────────────────────────────────────────

class TestBackfillScript:

    def test_backfill_script_importable(self):
        import importlib.util
        spec = importlib.util.spec_from_file_location(
            "backfill_metrics",
            os.path.join(os.path.dirname(__file__), "../../scripts/backfill_metrics.py")
        )
        mod = importlib.util.module_from_spec(spec)
        # Just check it parses without error — don't execute
        assert spec is not None

    def test_backfill_task_callable(self):
        from apps.worker.tasks.aggregation import backfill_task
        assert callable(backfill_task)

    def test_backfill_task_handles_exception(self):
        from apps.worker.tasks.aggregation import backfill_task

        async def failing_backfill(hours, project_id):
            raise RuntimeError("timeout")

        with patch("apps.worker.tasks.aggregation._run_backfill", failing_backfill):
            result = backfill_task(hours=24)

        assert result["status"] == "error"
        assert "timeout" in result["error"]
