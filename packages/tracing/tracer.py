"""
packages/tracing/tracer.py

The Tracer is the central coordinator:
  - Manages trace context (trace_id propagation across nested calls)
  - Builds Span objects during LLM calls
  - Dispatches completed spans to configured exporters asynchronously

Thread-safety: uses contextvars for per-async-task / per-thread context isolation.
This means trace_id propagates correctly across async chains without manual passing.

Usage (internal — most users never touch this directly):
    tracer = Tracer(project_id="prod-chatbot", exporters=[HttpExporter(...)])
    with tracer.start_span("generate_answer", model="claude-sonnet-4") as span:
        # do LLM call
        span.response = result
        span.token_counts = TokenCounts(...)
    # span is automatically ended and exported on context exit
"""

from __future__ import annotations

import asyncio
import contextvars
import json
import logging
import time
from contextlib import contextmanager, asynccontextmanager
from datetime import datetime, timezone
from typing import Generator, AsyncGenerator, Optional

from .span import Span, SpanKind, SpanStatus, TokenCounts

logger = logging.getLogger("forge.tracer")

# Context variable -- propagates trace_id across async tasks automatically.
# ContextVar is safe across threads AND async tasks: each asyncio Task gets its
# own copy, so concurrent requests never bleed into each other.
_current_trace_id: contextvars.ContextVar[Optional[str]] = contextvars.ContextVar(
    "forge_trace_id", default=None
)
_current_prompt_version: contextvars.ContextVar[Optional[str]] = contextvars.ContextVar(
    "forge_current_prompt_version", default=None
)
_current_span: contextvars.ContextVar[Optional[Span]] = contextvars.ContextVar(
    "forge_current_span", default=None
)
_current_span_id: contextvars.ContextVar[Optional[str]] = contextvars.ContextVar(
    "forge_span_id", default=None
)


def current_span() -> Optional[Span]:
    """The span currently open in this context (sync or async), or None."""
    return _current_span.get()


def _resolve_prompt_version(explicit) -> Optional[str]:
    """Explicit tag wins; otherwise the version set by Tracer.use_prompt_version()."""
    if explicit is not None:
        return str(explicit)
    return _current_prompt_version.get()


class Tracer:
    """
    Central tracer. One instance per SDK init (stored as a singleton on ForgeSDK).

    Args:
        project_id:  Project identifier, written to every span
        exporters:   List of SpanExporter instances (HttpExporter, StdoutExporter, etc.)
        enabled:     Kill switch -- set False in tests to suppress all export
        debug:       Log every span to stderr for local development
    """

    def __init__(
        self,
        project_id: str,
        exporters: list,
        enabled: bool = True,
        debug: bool = False,
    ):
        self.project_id = project_id
        self.exporters = exporters
        self.enabled = enabled
        self.debug = debug

    @contextmanager
    def use_prompt_version(self, prompt_version) -> Generator[None, None, None]:
        """Tag every span started inside the block (sync or async) with this prompt version."""
        token = _current_prompt_version.set(None if prompt_version is None else str(prompt_version))
        try:
            yield
        finally:
            _current_prompt_version.reset(token)

    # -- Synchronous context manager -----------------------------------------

    @contextmanager
    def start_span(
        self,
        name: str,
        kind: SpanKind = SpanKind.LLM,
        model: str = "",
        provider: str = "",
        metadata: Optional[dict] = None,
        prompt_version: Optional[str] = None,
        trace_id: Optional[str] = None,
    ) -> Generator[Span, None, None]:
        """
        Sync context manager. Creates a span, yields it for mutation,
        then finalises and exports it on exit.

            with tracer.start_span("my_call", model="gpt-4o") as span:
                span.prompt = "..."
                span.response = result
        """
        active_trace_id = trace_id or _current_trace_id.get()
        parent_span_id = _current_span_id.get()

        span = Span(
            project_id=self.project_id,
            name=name,
            kind=kind,
            model=model,
            provider=provider,
            metadata=metadata or {},
            prompt_version=_resolve_prompt_version(prompt_version),
            started_at=datetime.now(timezone.utc),
        )

        # Inherit trace_id from parent context, or this span starts a new trace
        if active_trace_id:
            span.trace_id = active_trace_id
        if parent_span_id:
            span.parent_span_id = parent_span_id

        # Push this span as the current context so child spans can find it
        trace_token = _current_trace_id.set(span.trace_id)
        span_token = _current_span_id.set(span.span_id)
        obj_token = _current_span.set(span)

        t_start = time.perf_counter()
        try:
            yield span
            span.status = SpanStatus.OK
        except Exception as exc:
            span.status = SpanStatus.ERROR
            span.error = f"{type(exc).__name__}: {str(exc)}"
            raise
        finally:
            span.ended_at = datetime.now(timezone.utc)
            span.latency_ms = int((time.perf_counter() - t_start) * 1000)

            # Restore context to what it was before this span
            _current_trace_id.reset(trace_token)
            _current_span_id.reset(span_token)
            _current_span.reset(obj_token)

            self._export(span)

    # -- Async context manager ------------------------------------------------

    @asynccontextmanager
    async def start_span_async(
        self,
        name: str,
        kind: SpanKind = SpanKind.LLM,
        model: str = "",
        provider: str = "",
        metadata: Optional[dict] = None,
        prompt_version: Optional[str] = None,
        trace_id: Optional[str] = None,
    ) -> AsyncGenerator[Span, None]:
        """
        Async version. Use inside async functions and FastAPI endpoints.

            async with tracer.start_span_async("my_call") as span:
                span.prompt = "..."
                response = await async_llm_call()
                span.response = response
        """
        active_trace_id = trace_id or _current_trace_id.get()
        parent_span_id = _current_span_id.get()

        span = Span(
            project_id=self.project_id,
            name=name,
            kind=kind,
            model=model,
            provider=provider,
            metadata=metadata or {},
            prompt_version=_resolve_prompt_version(prompt_version),
            started_at=datetime.now(timezone.utc),
        )

        if active_trace_id:
            span.trace_id = active_trace_id
        if parent_span_id:
            span.parent_span_id = parent_span_id

        trace_token = _current_trace_id.set(span.trace_id)
        span_token = _current_span_id.set(span.span_id)
        obj_token = _current_span.set(span)

        t_start = time.perf_counter()
        try:
            yield span
            span.status = SpanStatus.OK
        except Exception as exc:
            span.status = SpanStatus.ERROR
            span.error = f"{type(exc).__name__}: {str(exc)}"
            raise
        finally:
            span.ended_at = datetime.now(timezone.utc)
            span.latency_ms = int((time.perf_counter() - t_start) * 1000)

            _current_trace_id.reset(trace_token)
            _current_span_id.reset(span_token)
            _current_span.reset(obj_token)

            # Already inside a running event loop -- await directly
            await self._export_async(span)

    # -- Export dispatch -------------------------------------------------------

    def _export(self, span: Span) -> None:
        """
        Called from synchronous start_span on context exit.

        Strategy (Python 3.10+ compatible):
          1. asyncio.get_running_loop() -- returns the running loop if we are
             inside an async context (e.g. a FastAPI route called a sync helper).
             If found, schedule the export as a fire-and-forget background task.
          2. RuntimeError from get_running_loop() means no loop is running --
             plain sync script or test. Use asyncio.run() to spin up a fresh
             loop just for this export call.
          3. If asyncio.run() itself fails, fall back to calling export_sync()
             on each exporter that supports it (HttpExporter does).

        This method NEVER raises -- a failed export must never crash the caller.
        """
        if not self.enabled:
            return

        if self.debug:
            logger.debug("SPAN: %s", json.dumps(span.to_dict(), indent=2, default=str))

        try:
            # Path 1: we are inside a running event loop
            loop = asyncio.get_running_loop()
            loop.create_task(self._export_async(span))
        except RuntimeError:
            # Path 2: no running loop -- sync context (scripts, tests, etc.)
            try:
                asyncio.run(self._export_async(span))
            except Exception as exc:
                # Path 3: asyncio.run() failed (nested loop, platform edge case)
                logger.warning("asyncio.run() export failed, using sync fallback: %s", exc)
                self._export_sync_fallback(span)

    def _export_sync_fallback(self, span: Span) -> None:
        """
        Last-resort sync export. Calls export_sync() on exporters that support it.
        HttpExporter implements this as a blocking httpx.Client request.
        """
        for exporter in self.exporters:
            if hasattr(exporter, "export_sync"):
                try:
                    exporter.export_sync(span)
                except Exception as exc:
                    logger.warning(
                        "Sync fallback exporter %s failed: %s",
                        exporter.__class__.__name__,
                        exc,
                    )

    async def _export_async(self, span: Span) -> None:
        """
        Dispatch span to all exporters concurrently via asyncio.gather.
        Exceptions from individual exporters are caught and logged so one
        bad exporter never blocks the others.
        """
        if not self.enabled:
            return

        tasks = [
            exporter.export(span)
            for exporter in self.exporters
            if hasattr(exporter, "export")
        ]

        if not tasks:
            return

        results = await asyncio.gather(*tasks, return_exceptions=True)
        for exporter, result in zip(self.exporters, results):
            if isinstance(result, Exception):
                logger.warning(
                    "Exporter %s failed silently: %s",
                    exporter.__class__.__name__,
                    result,
                )

    # -- Utility --------------------------------------------------------------

    @staticmethod
    def current_trace_id() -> Optional[str]:
        """Active trace_id from context -- useful for injecting into log records."""
        return _current_trace_id.get()

    @staticmethod
    def current_span_id() -> Optional[str]:
        """Active span_id from context."""
        return _current_span_id.get()
