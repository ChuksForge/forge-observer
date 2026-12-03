"""
forge_sdk — ForgeObserver Python SDK

Quickstart:
    import forge_sdk as forge

    forge.init(
        api_key="fobs_your_key_here",
        project="prod-chatbot",
    )

    # Track prompt changes: pv = forge.prompt("support-bot", PROMPT_TEXT)
    # then tag with @forge.trace(prompt_version=pv) or `with forge.use_prompt(pv):`.

    # All anthropic/openai calls now automatically traced.
    # Use @forge.trace for custom spans:

    @forge.trace(name="my_chain")
    def my_llm_function(prompt: str) -> str:
        ...
"""

from .forge_sdk import (
    init,
    trace,
    start_span,
    flush,
    get_instance,
    current_trace_id,
    prompt,
    use_prompt,
    ForgeSdk,
)
from .prompts import PromptVersion
from packages.guardrails import ContentPolicy, Guard, GuardrailConfig, GuardrailViolation
from packages.routing import Router
from packages.caching import HttpCacheBackend, InMemoryBackend, SemanticCache

__all__ = [
    "init",
    "trace",
    "start_span",
    "flush",
    "get_instance",
    "current_trace_id",
    "prompt",
    "use_prompt",
    "PromptVersion",
    "ContentPolicy", "Guard", "GuardrailConfig", "GuardrailViolation",
    "Router",
    "HttpCacheBackend", "InMemoryBackend", "SemanticCache",
    "ForgeSdk",
]

__version__ = "0.1.0"
