"""
packages/sdk/python/forge_sdk/forge_sdk.py

The main ForgeSDK class. This is what users interact with directly.

    import forge_sdk as forge
    forge.init(api_key="fobs_...", project="prod-chatbot")

After init(), all LLM calls via anthropic/openai clients are automatically traced.
Users can also use the @forge.trace decorator for custom spans.
"""

from __future__ import annotations

import functools
import json
import logging
import os
from typing import Any, Callable, Optional, TypeVar, Union

from packages.tracing.tracer import Tracer
from packages.tracing.span import SpanKind, Span, TokenCounts
from packages.tracing.exporters.http_exporter import HttpExporter
from packages.tracing.exporters.stdout_exporter import StdoutExporter
from packages.caching import HttpCacheBackend, SemanticCache
from .prompts import PromptRegistrar, PromptVersion, content_hash, version_id

logger = logging.getLogger("forge.sdk")

F = TypeVar("F", bound=Callable[..., Any])

# Module-level singleton — forge.init() sets this
_instance: Optional["ForgeSdk"] = None


class ForgeSdk:
    """
    The ForgeObserver SDK.

    Manages:
    - SDK initialization and configuration
    - Tracer instance (singleton per SDK init)
    - Auto-patching of LLM provider clients
    - @trace decorator for manual instrumentation

    Args:
        api_key:      ForgeObserver API key
        project:      Project/application name (written to every span)
        ingest_url:   Override ingest endpoint (default: https://api.forgeobserver.io)
        api_url:      Main API base URL, used to register prompt versions (default: http://localhost:8000)
        debug:        Print spans to stderr during development
        auto_patch:   Automatically instrument anthropic/openai clients (default: True)
        enabled:      Master kill switch — set False to disable all tracing (default: True)
    """

    def __init__(
        self,
        api_key: str,
        project: str,
        ingest_url: str = "http://localhost:8001",
        debug: bool = False,
        auto_patch: bool = True,
        enabled: bool = True,
        api_url: str = "http://localhost:8000",
    ):
        self.api_key = api_key
        self.api_url = api_url
        self.project = project
        self.ingest_url = ingest_url
        self.debug = debug
        self.auto_patch = auto_patch
        self.enabled = enabled

        # Build exporter chain
        exporters = []

        if enabled:
            exporters.append(
                HttpExporter(
                    ingest_url=ingest_url,
                    api_key=api_key,
                    batch_size=10,
                    flush_interval_secs=5.0,
                )
            )

        if debug:
            exporters.append(StdoutExporter(pretty=True, include_prompt=False))

        self.tracer = Tracer(
            project_id=project,
            exporters=exporters,
            enabled=enabled,
            debug=debug,
        )

        self.registrar = PromptRegistrar(api_url=api_url, api_key=api_key, enabled=enabled)

        # Auto-instrument provider clients
        if auto_patch and enabled:
            self._apply_patches()

        logger.info(
            "ForgeObserver SDK initialized | project=%s | ingest=%s | debug=%s",
            project,
            ingest_url,
            debug,
        )

    def _apply_patches(self) -> None:
        """Auto-instrument all available LLM provider SDKs."""
        from .patchers.anthropic_patcher import patch_anthropic
        from .patchers.openai_patcher import patch_openai

        patch_anthropic(self)
        patch_openai(self)

    # ── @forge.trace decorator ────────────────────────────────────────────────

    def trace(
        self,
        name: Optional[str] = None,
        kind: SpanKind = SpanKind.LLM,
        model: str = "",
        provider: str = "",
        metadata: Optional[dict] = None,
        prompt_version: Optional[Union[str, PromptVersion]] = None,
        capture_input: bool = True,
        capture_output: bool = True,
    ) -> Callable[[F], F]:
        """
        Decorator for manual span instrumentation.

        Sync example:
            @forge.trace(name="summarize_document", model="claude-sonnet-4")
            def summarize(text: str) -> str:
                return client.messages.create(...).content[0].text

        Async example:
            @forge.trace(name="async_summarize")
            async def async_summarize(text: str) -> str:
                response = await async_client.messages.create(...)
                return response.content[0].text

        The decorator:
        - Creates a span wrapping the function execution
        - Uses function name as span name if not provided
        - Captures exceptions and marks span as ERROR
        - Works with both sync and async functions
        """

        tag = None if prompt_version is None else str(prompt_version)

        def decorator(func: F) -> F:
            span_name = name or func.__name__

            if _is_async(func):
                @functools.wraps(func)
                async def async_wrapper(*args, **kwargs):
                    async with self.tracer.start_span_async(
                        name=span_name,
                        kind=kind,
                        model=model,
                        provider=provider,
                        metadata=metadata or {},
                        prompt_version=tag,
                    ) as span:
                        # Capture first string arg as prompt hint
                        if capture_input and args:
                            first_arg = args[0] if args else None
                            if isinstance(first_arg, str):
                                span.prompt = first_arg[:4000]  # cap at 4k chars

                        result = await func(*args, **kwargs)

                        if capture_output and isinstance(result, str):
                            span.response = result[:4000]

                        return result

                return async_wrapper  # type: ignore
            else:
                @functools.wraps(func)
                def sync_wrapper(*args, **kwargs):
                    with self.tracer.start_span(
                        name=span_name,
                        kind=kind,
                        model=model,
                        provider=provider,
                        metadata=metadata or {},
                        prompt_version=tag,
                    ) as span:
                        if capture_input and args:
                            first_arg = args[0] if args else None
                            if isinstance(first_arg, str):
                                span.prompt = first_arg[:4000]

                        result = func(*args, **kwargs)

                        if capture_output and isinstance(result, str):
                            span.response = result[:4000]

                        return result

                return sync_wrapper  # type: ignore

        return decorator

    # ── Prompt versioning ─────────────────────────────────────────────────────

    def prompt(
        self,
        name: str,
        content: str,
        version: Optional[str] = None,
        parent_version: Optional[str] = None,
        description: Optional[str] = None,
        metadata: Optional[dict] = None,
    ) -> PromptVersion:
        """
        Declare the prompt text in use and get a handle for tagging traces.

        Never blocks and never raises. The id is computed locally; registration with the
        server happens in the background, once per process per distinct content.
        `version` is an optional label (e.g. "2.3"); otherwise the server numbers versions
        v1, v2, ... in registration order. Re-registering known content is a no-op.
        """
        pv = PromptVersion(
            id=version_id(self.project, name, content_hash(content)),
            project=self.project,
            name=name,
            content=content,
            content_hash=content_hash(content),
            version=version,
            meta=metadata or {},
        )
        try:
            self.registrar.register(pv, parent_version=parent_version, description=description)
        except Exception as exc:     # registration is best-effort by contract
            logger.warning("forge.prompt registration skipped: %s", exc)
        return pv

    def semantic_cache(self, threshold: float = 0.92, ttl_seconds: int = 86400, backend=None) -> SemanticCache:
        """
        Semantic cache for this project. By default it uses the server-side pgvector cache
        (needs migration 007 and `api_url`); pass `backend=InMemoryBackend()` for a local one.
        Lookups fail open: if the cache is unreachable the LLM is simply called.
        """
        return SemanticCache(backend or HttpCacheBackend(self.api_url, self.api_key), project=self.project,
                             threshold=threshold, ttl_seconds=ttl_seconds, enabled=self.enabled)

    def use_prompt(self, prompt_version):
        """Context manager: tag every span started inside the block with this prompt version."""
        return self.tracer.use_prompt_version(prompt_version)

    # ── Manual span API ───────────────────────────────────────────────────────

    def start_span(self, name: str, **kwargs):
        """Sync context manager. See Tracer.start_span()."""
        return self.tracer.start_span(name, **kwargs)

    def start_span_async(self, name: str, **kwargs):
        """Async context manager. See Tracer.start_span_async()."""
        return self.tracer.start_span_async(name, **kwargs)

    @property
    def trace_id(self) -> Optional[str]:
        """Current active trace_id — useful for log correlation."""
        return Tracer.current_trace_id()

    async def flush(self) -> None:
        """Flush all pending spans immediately. Call before process exit in scripts."""
        for exporter in self.tracer.exporters:
            if hasattr(exporter, "flush"):
                await exporter.flush()
        import asyncio
        await asyncio.get_running_loop().run_in_executor(None, self.registrar.flush, 5.0)

    def __repr__(self) -> str:
        return f"ForgeSdk(project={self.project!r}, ingest={self.ingest_url!r})"


def _is_async(func: Callable) -> bool:
    import asyncio
    return asyncio.iscoroutinefunction(func)


# ── Module-level convenience API ──────────────────────────────────────────────

def init(
    api_key: Optional[str] = None,
    project: Optional[str] = None,
    ingest_url: Optional[str] = None,
    debug: bool = False,
    auto_patch: bool = True,
    enabled: bool = True,
    api_url: Optional[str] = None,
) -> ForgeSdk:
    """
    Initialize the ForgeObserver SDK. Call once at application startup.

        import forge_sdk as forge

        forge.init(
            api_key="fobs_your_key_here",
            project="prod-chatbot",
        )

    Environment variable fallbacks:
        FORGE_API_KEY     → api_key
        FORGE_PROJECT     → project
        FORGE_INGEST_URL  → ingest_url
        FORGE_API_URL     → api_url (prompt registration)
        FORGE_DEBUG       → debug (set to "true")
        FORGE_ENABLED     → enabled (set to "false" to disable)
    """
    global _instance

    resolved_key = api_key or os.getenv("FORGE_API_KEY", "")
    resolved_project = project or os.getenv("FORGE_PROJECT", "default")
    resolved_url = ingest_url or os.getenv("FORGE_INGEST_URL", "http://localhost:8001")
    resolved_api_url = api_url or os.getenv("FORGE_API_URL", "http://localhost:8000")
    resolved_debug = debug or os.getenv("FORGE_DEBUG", "").lower() == "true"
    resolved_enabled = enabled and os.getenv("FORGE_ENABLED", "true").lower() != "false"

    if not resolved_key:
        logger.warning(
            "ForgeObserver: No API key provided. Set FORGE_API_KEY or pass api_key=. "
            "Tracing is disabled."
        )
        resolved_enabled = False

    _instance = ForgeSdk(
        api_key=resolved_key,
        project=resolved_project,
        ingest_url=resolved_url,
        api_url=resolved_api_url,
        debug=resolved_debug,
        auto_patch=auto_patch,
        enabled=resolved_enabled,
    )

    return _instance


def get_instance() -> Optional[ForgeSdk]:
    """Get the initialized SDK instance."""
    return _instance


def trace(*args, **kwargs):
    """Module-level @forge.trace decorator — delegates to active instance."""
    if _instance is None:
        raise RuntimeError(
            "forge_sdk not initialized. Call forge.init() before using @forge.trace"
        )
    return _instance.trace(*args, **kwargs)


def prompt(name: str, content: str, **kwargs) -> PromptVersion:
    """Module-level forge.prompt(): register a prompt version and get a tagging handle."""
    if _instance is None:
        raise RuntimeError("forge_sdk not initialized. Call forge.init() first.")
    return _instance.prompt(name, content, **kwargs)


def use_prompt(prompt_version):
    """Module-level context manager tagging spans inside the block with a prompt version."""
    if _instance is None:
        raise RuntimeError("forge_sdk not initialized. Call forge.init() first.")
    return _instance.use_prompt(prompt_version)


def start_span(name: str, **kwargs):
    """Module-level context manager — delegates to active instance."""
    if _instance is None:
        raise RuntimeError("forge_sdk not initialized. Call forge.init() first.")
    return _instance.start_span(name, **kwargs)


def current_trace_id() -> Optional[str]:
    """Get active trace_id for log correlation."""
    return Tracer.current_trace_id()


async def flush() -> None:
    """Flush all pending spans. Call before process exit in scripts."""
    if _instance:
        await _instance.flush()
