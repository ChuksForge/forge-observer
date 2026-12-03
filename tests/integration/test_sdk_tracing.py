"""
tests/integration/test_sdk_tracing.py

Unit tests for the ForgeObserver SDK tracing pipeline.
No external services required — all exporters are mocked.

Run: pytest tests/integration/test_sdk_tracing.py -v
"""

from __future__ import annotations

import asyncio
import json
import sys
import os
from datetime import datetime, timezone
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "../.."))

from packages.tracing.span import Span, SpanKind, SpanStatus, TokenCounts
from packages.tracing.tracer import Tracer
from packages.tracing.exporters.stdout_exporter import StdoutExporter
from packages.analytics.pricing_models import compute_cost, lookup_pricing


# ── Helpers ───────────────────────────────────────────────────────────────────

def make_tracer():
    """Return a Tracer with a CaptureExporter for test assertions."""
    captured = []

    class CaptureExporter:
        async def export(self, span: Span):
            captured.append(span)

    tracer = Tracer(
        project_id="test",
        exporters=[CaptureExporter()],
        enabled=True,
    )
    return tracer, captured


# ── Span model ────────────────────────────────────────────────────────────────

class TestSpanModel:

    def test_default_ids_are_uuids(self):
        s = Span()
        assert len(s.span_id) == 36
        assert len(s.trace_id) == 36
        assert s.span_id != s.trace_id

    def test_round_trip_serialization(self):
        s = Span(
            project_id="proj",
            name="op",
            model="gpt-4o",
            token_counts=TokenCounts(input_tokens=10, output_tokens=20, total_tokens=30),
            cost_usd=0.000042,
            metadata={"k": "v"},
            started_at=datetime.now(timezone.utc),
            ended_at=datetime.now(timezone.utc),
        )
        raw = json.dumps(s.to_dict(), default=str)
        restored = Span.from_dict(json.loads(raw))
        assert restored.span_id == s.span_id
        assert restored.token_counts.total_tokens == 30
        assert restored.cost_usd == 0.000042
        assert restored.metadata == {"k": "v"}

    def test_to_dict_is_json_serializable(self):
        s = Span(project_id="t", started_at=datetime.now(timezone.utc))
        json.dumps(s.to_dict(), default=str)  # must not raise


# ── Tracer (sync) ─────────────────────────────────────────────────────────────

class TestTracerSync:

    def test_span_captures_latency_and_status(self):
        tracer, captured = make_tracer()
        import time

        with tracer.start_span("op", model="gpt-4o") as span:
            time.sleep(0.01)
            span.response = "done"

        # asyncio.run() in _export is synchronous in this context
        assert len(captured) == 1
        assert captured[0].latency_ms >= 5
        assert captured[0].status == SpanStatus.OK
        assert captured[0].model == "gpt-4o"

    def test_exception_sets_error_status(self):
        tracer, captured = make_tracer()

        with pytest.raises(ValueError):
            with tracer.start_span("op") as span:
                raise ValueError("test error")

        assert len(captured) == 1
        assert captured[0].status == SpanStatus.ERROR
        assert "ValueError" in captured[0].error
        assert "test error" in captured[0].error

    def test_nested_spans_share_trace_id(self):
        tracer, captured = make_tracer()

        with tracer.start_span("parent") as parent:
            ptrace = parent.trace_id
            pspan  = parent.span_id
            with tracer.start_span("child") as child:
                assert child.trace_id == ptrace
                assert child.parent_span_id == pspan
                with tracer.start_span("grandchild") as gc:
                    assert gc.trace_id == ptrace
                    assert gc.parent_span_id == child.span_id

        assert len(captured) == 3
        assert captured[0].name == "grandchild"
        assert captured[2].name == "parent"

    def test_context_resets_after_span(self):
        from packages.tracing.tracer import _current_trace_id, _current_span_id
        tracer, _ = make_tracer()
        with tracer.start_span("op"):
            pass
        assert _current_trace_id.get() is None
        assert _current_span_id.get() is None


# ── Tracer (async) ────────────────────────────────────────────────────────────

class TestTracerAsync:

    @pytest.mark.asyncio
    async def test_async_span_captures_latency(self):
        tracer, captured = make_tracer()

        async with tracer.start_span_async("async_op", model="claude-sonnet-4") as span:
            await asyncio.sleep(0.01)
            span.response = "async done"

        assert len(captured) == 1
        assert captured[0].latency_ms >= 5
        assert captured[0].model == "claude-sonnet-4"

    @pytest.mark.asyncio
    async def test_nested_async_trace_id_propagation(self):
        tracer, captured = make_tracer()

        async with tracer.start_span_async("outer") as outer:
            outer_trace = outer.trace_id
            async with tracer.start_span_async("inner") as inner:
                assert inner.trace_id == outer_trace
                assert inner.parent_span_id == outer.span_id

        assert len(captured) == 2

    @pytest.mark.asyncio
    async def test_concurrent_tasks_independent_trace_ids(self):
        tracer, _ = make_tracer()

        async def task_a():
            async with tracer.start_span_async("a") as s:
                await asyncio.sleep(0.02)
                return s.trace_id

        async def task_b():
            async with tracer.start_span_async("b") as s:
                await asyncio.sleep(0.02)
                return s.trace_id

        tid_a, tid_b = await asyncio.gather(task_a(), task_b())
        assert tid_a != tid_b

    @pytest.mark.asyncio
    async def test_context_resets_after_async_span(self):
        from packages.tracing.tracer import _current_trace_id, _current_span_id
        tracer, _ = make_tracer()
        async with tracer.start_span_async("op"):
            pass
        assert _current_trace_id.get() is None
        assert _current_span_id.get() is None


# ── @forge.trace decorator ────────────────────────────────────────────────────

class TestTraceDecorator:

    def _make_sdk(self, captured):
        from packages.sdk.python.forge_sdk.forge_sdk import ForgeSdk

        class Cap:
            async def export(self, span):
                captured.append(span)

        sdk = ForgeSdk.__new__(ForgeSdk)
        sdk.project = "test"
        sdk.tracer  = Tracer(project_id="test", exporters=[Cap()], enabled=True)
        return sdk

    def test_sync_function_wrapped(self):
        captured = []
        sdk = self._make_sdk(captured)

        @sdk.trace(name="my_op", model="gpt-4o")
        def fn(prompt: str) -> str:
            return "result"

        assert fn("test prompt") == "result"
        # _export uses asyncio.run() in sync context — blocks until done
        assert len(captured) == 1
        assert captured[0].name == "my_op"
        assert captured[0].prompt == "test prompt"
        assert captured[0].response == "result"
        assert captured[0].status == SpanStatus.OK

    def test_decorator_captures_exception(self):
        captured = []
        sdk = self._make_sdk(captured)

        @sdk.trace(name="err_op")
        def failing():
            raise RuntimeError("oops")

        with pytest.raises(RuntimeError):
            failing()

        assert len(captured) == 1
        assert captured[0].status == SpanStatus.ERROR
        assert "RuntimeError" in captured[0].error

    def test_default_name_from_function(self):
        captured = []
        sdk = self._make_sdk(captured)

        @sdk.trace()
        def my_function_name():
            return "x"

        my_function_name()
        assert captured[0].name == "my_function_name"

    @pytest.mark.asyncio
    async def test_async_function_wrapped(self):
        captured = []
        sdk = self._make_sdk(captured)

        @sdk.trace(name="async_op")
        async def async_fn(prompt: str) -> str:
            await asyncio.sleep(0.01)
            return "async result"

        result = await async_fn("async prompt")
        assert result == "async result"
        await asyncio.sleep(0.05)
        assert len(captured) == 1
        assert captured[0].name == "async_op"
        assert captured[0].prompt == "async prompt"
        assert captured[0].response == "async result"


# ── Pricing models ────────────────────────────────────────────────────────────

class TestPricingModels:

    def test_lookup_by_provider_and_model(self):
        p = lookup_pricing("claude-haiku-4-5", "anthropic")
        assert p is not None
        assert p.input_per_1k == 0.0008
        assert p.output_per_1k > p.input_per_1k

    def test_lookup_by_alias(self):
        p = lookup_pricing("gpt-4o")
        assert p is not None
        assert p.provider == "openai"

    def test_prefix_match_versioned_model(self):
        p = lookup_pricing("claude-sonnet-4-20250514")
        assert p is not None

    def test_unknown_model_returns_none(self):
        assert lookup_pricing("totally-fake-model-xyz") is None

    def test_cost_math_correct(self):
        cost = compute_cost("claude-haiku-4-5", "anthropic", 1000, 500)
        expected = (1000 / 1000) * 0.0008 + (500 / 1000) * 0.004
        assert abs(cost - expected) < 1e-9

    def test_unknown_model_zero_cost(self):
        assert compute_cost("unknown", "", 1000, 500) == 0.0

    def test_cache_write_increases_cost(self):
        base   = compute_cost("claude-sonnet-4-20250514", "anthropic", 1000, 200)
        cached = compute_cost("claude-sonnet-4-20250514", "anthropic", 1000, 200, cache_write_tokens=5000)
        assert cached > base


# ── StdoutExporter ────────────────────────────────────────────────────────────

class TestStdoutExporter:

    @pytest.mark.asyncio
    async def test_does_not_raise(self, capsys):
        exp  = StdoutExporter(pretty=True)
        span = Span(project_id="t", name="op", model="gpt-4o",
                    latency_ms=300, started_at=datetime.now(timezone.utc))
        await exp.export(span)
        err = capsys.readouterr().err
        assert "FORGE SPAN" in err
        assert "op" in err


# ── HttpExporter batching ─────────────────────────────────────────────────────

class TestHttpExporterBatching:

    @pytest.mark.asyncio
    async def test_batches_and_flushes_at_threshold(self):
        from packages.tracing.exporters.http_exporter import HttpExporter

        exporter = HttpExporter(
            ingest_url="http://localhost:8001",
            api_key="test",
            batch_size=3,
            flush_interval_secs=9999,
        )
        spans = [
            Span(project_id="t", name=f"op{i}", started_at=datetime.now(timezone.utc))
            for i in range(5)
        ]
        mock_resp = MagicMock()
        mock_resp.status_code = 200

        with patch.object(exporter, "_get_client") as mock_get:
            mock_client = AsyncMock()
            mock_client.post = AsyncMock(return_value=mock_resp)
            mock_get.return_value = mock_client

            await exporter.export(spans[0])
            await exporter.export(spans[1])
            assert len(exporter._buffer) == 2
            assert mock_client.post.call_count == 0

            await exporter.export(spans[2])   # triggers flush
            await asyncio.sleep(0.05)
            assert mock_client.post.call_count == 1

            await exporter.export(spans[3])
            await exporter.export(spans[4])
            await exporter.flush()
            await asyncio.sleep(0.05)
            assert mock_client.post.call_count == 2
