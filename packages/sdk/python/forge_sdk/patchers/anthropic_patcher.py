"""
packages/sdk/python/forge_sdk/patchers/anthropic_patcher.py

Auto-instrumentation for the Anthropic Python SDK.

Patches anthropic.Anthropic.messages.create and the async variant so that
every LLM call is automatically wrapped in a Forge span — zero user code changes.

Usage:
    import forge_sdk as forge
    forge.init(api_key="...", project="my-app")
    # All subsequent anthropic.messages.create() calls are now traced

Design notes:
- We wrap at the client instance level, not class level, to avoid cross-client contamination
- Original method is stored as _forge_original_* so it can be fully unwrapped
- Token counts are read from the response Usage object (Anthropic provides exact counts)
- System prompt extracted from messages array if present
"""

from __future__ import annotations

import json
import logging
from typing import TYPE_CHECKING, Any

from packages.tracing.span import SpanKind, TokenCounts
from packages.analytics.pricing_models import compute_cost

if TYPE_CHECKING:
    from ..forge_sdk import ForgeSdk

logger = logging.getLogger("forge.patcher.anthropic")


def patch_anthropic(sdk_instance: "ForgeSdk") -> None:
    """
    Patch the Anthropic client if it's installed.
    Safe to call even if anthropic is not installed.
    """
    try:
        import anthropic
    except ImportError:
        logger.debug("anthropic package not installed — skipping auto-instrumentation")
        return

    _patch_sync(sdk_instance, anthropic)
    _patch_async(sdk_instance, anthropic)
    logger.debug("Anthropic SDK patched for auto-instrumentation")


def _extract_prompt_text(messages: list[dict]) -> tuple[str, str | None]:
    """
    Extract prompt string and system prompt from Anthropic messages array.
    Returns (prompt_json, system_prompt_text | None)
    """
    system = None
    user_messages = []

    for msg in messages:
        if isinstance(msg, dict):
            role = msg.get("role", "")
            content = msg.get("content", "")
            if role == "system":
                system = content if isinstance(content, str) else json.dumps(content)
            else:
                user_messages.append(msg)

    return json.dumps(user_messages), system


def _extract_response_text(response: Any) -> str:
    """Extract text from an Anthropic Message response object."""
    try:
        parts = []
        for block in response.content:
            if hasattr(block, "text"):
                parts.append(block.text)
            elif hasattr(block, "type") and block.type == "text":
                parts.append(block.text)
        return "\n".join(parts)
    except Exception:
        return str(response)


def _patch_sync(sdk_instance: "ForgeSdk", anthropic_module: Any) -> None:
    """Patch Anthropic.messages.create (sync)."""
    original_create = anthropic_module.resources.messages.Messages.create

    if hasattr(original_create, "_forge_patched"):
        return  # Already patched

    def patched_create(self_messages, *args, **kwargs):
        model = kwargs.get("model", "unknown")
        messages = kwargs.get("messages", [])
        system_from_kwarg = kwargs.get("system")

        prompt_text, system_from_messages = _extract_prompt_text(messages)
        system_prompt = system_from_kwarg or system_from_messages

        tracer = sdk_instance.tracer

        with tracer.start_span(
            name="anthropic.messages.create",
            kind=SpanKind.LLM,
            model=model,
            provider="anthropic",
            metadata={"max_tokens": kwargs.get("max_tokens"), "temperature": kwargs.get("temperature")},
        ) as span:
            span.prompt = prompt_text
            span.system_prompt = system_prompt

            # Call original
            response = original_create(self_messages, *args, **kwargs)

            # Enrich span from response
            span.response = _extract_response_text(response)

            usage = response.usage
            tc = TokenCounts(
                input_tokens=usage.input_tokens,
                output_tokens=usage.output_tokens,
                total_tokens=usage.input_tokens + usage.output_tokens,
                cache_read_tokens=getattr(usage, "cache_read_input_tokens", None),
                cache_write_tokens=getattr(usage, "cache_creation_input_tokens", None),
            )
            span.token_counts = tc
            span.cost_usd = compute_cost(
                model=model,
                provider="anthropic",
                input_tokens=tc.input_tokens,
                output_tokens=tc.output_tokens,
                cache_read_tokens=tc.cache_read_tokens or 0,
                cache_write_tokens=tc.cache_write_tokens or 0,
            )

        return response

    patched_create._forge_patched = True
    patched_create._forge_original = original_create
    anthropic_module.resources.messages.Messages.create = patched_create


def _patch_async(sdk_instance: "ForgeSdk", anthropic_module: Any) -> None:
    """Patch AsyncAnthropic.messages.create (async)."""
    try:
        original_async_create = anthropic_module.resources.messages.AsyncMessages.create
    except AttributeError:
        return

    if hasattr(original_async_create, "_forge_patched"):
        return

    async def patched_async_create(self_messages, *args, **kwargs):
        model = kwargs.get("model", "unknown")
        messages = kwargs.get("messages", [])
        system_from_kwarg = kwargs.get("system")

        prompt_text, system_from_messages = _extract_prompt_text(messages)
        system_prompt = system_from_kwarg or system_from_messages

        tracer = sdk_instance.tracer

        async with tracer.start_span_async(
            name="anthropic.messages.create",
            kind=SpanKind.LLM,
            model=model,
            provider="anthropic",
            metadata={"max_tokens": kwargs.get("max_tokens"), "temperature": kwargs.get("temperature")},
        ) as span:
            span.prompt = prompt_text
            span.system_prompt = system_prompt

            response = await original_async_create(self_messages, *args, **kwargs)

            span.response = _extract_response_text(response)

            usage = response.usage
            tc = TokenCounts(
                input_tokens=usage.input_tokens,
                output_tokens=usage.output_tokens,
                total_tokens=usage.input_tokens + usage.output_tokens,
                cache_read_tokens=getattr(usage, "cache_read_input_tokens", None),
                cache_write_tokens=getattr(usage, "cache_creation_input_tokens", None),
            )
            span.token_counts = tc
            span.cost_usd = compute_cost(
                model=model,
                provider="anthropic",
                input_tokens=tc.input_tokens,
                output_tokens=tc.output_tokens,
                cache_read_tokens=tc.cache_read_tokens or 0,
                cache_write_tokens=tc.cache_write_tokens or 0,
            )

        return response

    patched_async_create._forge_patched = True
    patched_async_create._forge_original = original_async_create
    anthropic_module.resources.messages.AsyncMessages.create = patched_async_create


def unpatch_anthropic() -> None:
    """Restore original Anthropic methods — useful in tests."""
    try:
        import anthropic

        for cls_name, attr in [
            ("Messages", anthropic.resources.messages.Messages),
            ("AsyncMessages", anthropic.resources.messages.AsyncMessages),
        ]:
            if hasattr(attr, "create") and hasattr(attr.create, "_forge_original"):
                attr.create = attr.create._forge_original
                logger.debug("Unpatched %s.create", cls_name)
    except ImportError:
        pass
