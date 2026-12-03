"""
packages/sdk/python/forge_sdk/patchers/openai_patcher.py

Auto-instrumentation for the OpenAI Python SDK.

Patches openai.chat.completions.create (sync + async) so all GPT calls
are automatically traced with full token counts and cost calculation.
"""

from __future__ import annotations

import json
import logging
from typing import TYPE_CHECKING, Any

from packages.tracing.span import SpanKind, TokenCounts
from packages.analytics.pricing_models import compute_cost

if TYPE_CHECKING:
    from ..forge_sdk import ForgeSdk

logger = logging.getLogger("forge.patcher.openai")


def patch_openai(sdk_instance: "ForgeSdk") -> None:
    """Patch the OpenAI client if installed."""
    try:
        import openai
    except ImportError:
        logger.debug("openai package not installed — skipping auto-instrumentation")
        return

    _patch_sync(sdk_instance, openai)
    _patch_async(sdk_instance, openai)
    logger.debug("OpenAI SDK patched for auto-instrumentation")


def _messages_to_prompt(messages: list[dict]) -> str:
    return json.dumps(messages)


def _extract_response_text(response: Any) -> str:
    try:
        return response.choices[0].message.content or ""
    except Exception:
        return str(response)


def _patch_sync(sdk_instance: "ForgeSdk", openai_module: Any) -> None:
    original = openai_module.resources.chat.completions.Completions.create

    if hasattr(original, "_forge_patched"):
        return

    def patched_create(self_completions, *args, **kwargs):
        model = kwargs.get("model", "unknown")
        messages = kwargs.get("messages", [])

        tracer = sdk_instance.tracer

        with tracer.start_span(
            name="openai.chat.completions.create",
            kind=SpanKind.LLM,
            model=model,
            provider="openai",
            metadata={
                "max_tokens": kwargs.get("max_tokens"),
                "temperature": kwargs.get("temperature"),
                "response_format": str(kwargs.get("response_format", "")),
            },
        ) as span:
            span.prompt = _messages_to_prompt(messages)

            response = original(self_completions, *args, **kwargs)

            span.response = _extract_response_text(response)

            if response.usage:
                tc = TokenCounts(
                    input_tokens=response.usage.prompt_tokens,
                    output_tokens=response.usage.completion_tokens,
                    total_tokens=response.usage.total_tokens,
                )
                span.token_counts = tc
                span.cost_usd = compute_cost(
                    model=model,
                    provider="openai",
                    input_tokens=tc.input_tokens,
                    output_tokens=tc.output_tokens,
                )

        return response

    patched_create._forge_patched = True
    patched_create._forge_original = original
    openai_module.resources.chat.completions.Completions.create = patched_create


def _patch_async(sdk_instance: "ForgeSdk", openai_module: Any) -> None:
    try:
        original = openai_module.resources.chat.completions.AsyncCompletions.create
    except AttributeError:
        return

    if hasattr(original, "_forge_patched"):
        return

    async def patched_async_create(self_completions, *args, **kwargs):
        model = kwargs.get("model", "unknown")
        messages = kwargs.get("messages", [])

        tracer = sdk_instance.tracer

        async with tracer.start_span_async(
            name="openai.chat.completions.create",
            kind=SpanKind.LLM,
            model=model,
            provider="openai",
            metadata={"max_tokens": kwargs.get("max_tokens"), "temperature": kwargs.get("temperature")},
        ) as span:
            span.prompt = _messages_to_prompt(messages)

            response = await original(self_completions, *args, **kwargs)

            span.response = _extract_response_text(response)

            if response.usage:
                tc = TokenCounts(
                    input_tokens=response.usage.prompt_tokens,
                    output_tokens=response.usage.completion_tokens,
                    total_tokens=response.usage.total_tokens,
                )
                span.token_counts = tc
                span.cost_usd = compute_cost(
                    model=model,
                    provider="openai",
                    input_tokens=tc.input_tokens,
                    output_tokens=tc.output_tokens,
                )

        return response

    patched_async_create._forge_patched = True
    patched_async_create._forge_original = original
    openai_module.resources.chat.completions.AsyncCompletions.create = patched_async_create


def unpatch_openai() -> None:
    """Restore original OpenAI methods."""
    try:
        import openai
        for cls_name, attr in [
            ("Completions", openai.resources.chat.completions.Completions),
            ("AsyncCompletions", openai.resources.chat.completions.AsyncCompletions),
        ]:
            if hasattr(attr, "create") and hasattr(attr.create, "_forge_original"):
                attr.create = attr.create._forge_original
    except ImportError:
        pass
