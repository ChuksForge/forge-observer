"""
packages/caching/cache.py

SemanticCache: the SDK-facing wrapper around a backend.

    cache = SemanticCache(InMemoryBackend(), project="prod-chatbot")

    def call_llm():
        return anthropic_client.messages.create(...).content[0].text

    text = cache.get_or_call(call_llm, prompt=prompt, model="claude-sonnet-4",
                             system_prompt=SYSTEM)

On a hit the LLM is not called and the current trace span (if any) gets
span.metadata["cache"] = {"hit": true, "similarity", "exact", "saved_usd", ...}. A miss records
{"hit": false}. Cache failures never break the call: any backend error is treated as a miss.

Do not cache calls whose answer depends on the user, the time, or tool results. The default
HashingEmbedder is lexical, so the default threshold (0.92) behaves like a fuzzy exact-match
cache; use SentenceTransformerEmbedder (and tune the threshold on your own traffic) for real
paraphrase matching.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Callable, Optional

from packages.analytics.token_counter import estimate_tokens

from .types import CacheBackend, CacheHit

logger = logging.getLogger("forge.cache")


class SemanticCache:
    def __init__(self, backend: CacheBackend, project: str, threshold: float = 0.92,
                 ttl_seconds: int = 86400, enabled: bool = True):
        if not 0.0 < threshold <= 1.0:
            raise ValueError("threshold must be in (0, 1]")
        self.backend, self.project = backend, project
        self.threshold, self.ttl_seconds, self.enabled = threshold, ttl_seconds, enabled

    def lookup(self, prompt: str, model: str, system_prompt: str = "", namespace: str = "") -> Optional[CacheHit]:
        if not self.enabled:
            return None
        try:
            hit = self.backend.lookup(self.project, model, prompt, system_prompt, namespace, self.threshold)
        except Exception as exc:
            logger.warning("cache lookup failed, treating as miss: %s", exc)
            hit = None
        _annotate(hit)
        return hit

    def store(self, prompt: str, response: str, model: str, system_prompt: str = "", namespace: str = "",
              input_tokens: Optional[int] = None, output_tokens: Optional[int] = None) -> None:
        if not self.enabled or not response or not response.strip():
            return
        try:
            self.backend.store(
                self.project, model, prompt, response, system_prompt, namespace,
                input_tokens if input_tokens is not None else estimate_tokens(f"{system_prompt}\n{prompt}", model),
                output_tokens if output_tokens is not None else estimate_tokens(response, model),
                self.ttl_seconds)
        except Exception as exc:
            logger.warning("cache store failed: %s", exc)

    def get_or_call(self, call: Callable[[], str], *, prompt: str, model: str, system_prompt: str = "",
                    namespace: str = "", cacheable: Callable[[str], bool] = lambda r: True,
                    usage: Optional[Callable[[], tuple[int, int]]] = None) -> str:
        """Return the cached response, or call `call()` and cache its string result."""
        hit = self.lookup(prompt, model, system_prompt, namespace)
        if hit is not None:
            return hit.response
        response = call()
        if isinstance(response, str) and cacheable(response):
            in_t, out_t = usage() if usage else (None, None)
            self.store(prompt, response, model, system_prompt, namespace, in_t, out_t)
        return response

    async def aget_or_call(self, call: Callable[[], "asyncio.Future[str]"], *, prompt: str, model: str,
                           system_prompt: str = "", namespace: str = "",
                           cacheable: Callable[[str], bool] = lambda r: True) -> str:
        """Async variant; backend I/O runs in a worker thread so the event loop is not blocked."""
        hit = await asyncio.to_thread(self.lookup, prompt, model, system_prompt, namespace)
        if hit is not None:
            return hit.response
        response = await call()
        if isinstance(response, str) and cacheable(response):
            await asyncio.to_thread(self.store, prompt, response, model, system_prompt, namespace)
        return response


def _annotate(hit: Optional[CacheHit]) -> None:
    try:
        from packages.tracing.tracer import current_span
    except Exception:
        return
    span = current_span()
    if span is None:
        return
    if hit is None:
        span.metadata["cache"] = {"hit": False}
    else:
        span.metadata["cache"] = {"hit": True, "similarity": hit.similarity, "exact": hit.exact,
                                  "saved_usd": hit.saved_usd, "entry_id": hit.entry_id}
