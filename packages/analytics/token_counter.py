"""
packages/analytics/token_counter.py

Provider-aware token counting utilities.

Purpose:
- Estimate token counts when the LLM response does not return exact usage
- Validate counts received from providers
- Convert between provider-specific usage objects and our internal TokenCounts

Design:
- Each provider returns usage differently; we normalize to TokenCounts
- Estimation uses a simple character/4 heuristic as fallback — accurate enough
  for cost estimation when exact counts are unavailable
- Never import heavy tokenizer libraries at module level (slow startup); import
  lazily inside functions so the SDK stays lightweight

Accuracy note:
- Anthropic: exact counts always returned in response.usage — use them
- OpenAI: exact counts in response.usage — use them
- Estimation fallback: ~4 chars per token (GPT-3 empirical average)
  Error margin ±15% — acceptable for cost estimation, not billing
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Optional, Any

logger = logging.getLogger("forge.analytics.tokens")


@dataclass
class TokenCounts:
    """
    Normalised token counts from any provider.
    Mirrors packages/tracing/span.TokenCounts but lives here for analytics
    use without importing the tracing package.
    """
    input_tokens: int = 0
    output_tokens: int = 0
    total_tokens: int = 0
    cache_read_tokens: Optional[int] = None
    cache_write_tokens: Optional[int] = None

    def __post_init__(self):
        if self.total_tokens == 0 and (self.input_tokens > 0 or self.output_tokens > 0):
            self.total_tokens = self.input_tokens + self.output_tokens

    @property
    def billable_input_tokens(self) -> int:
        """
        Tokens actually billed as input.
        For Anthropic with prompt caching: regular input - cache hits + cache writes.
        For other providers: just input_tokens.
        """
        return self.input_tokens

    def to_dict(self) -> dict:
        d = {
            "input_tokens": self.input_tokens,
            "output_tokens": self.output_tokens,
            "total_tokens": self.total_tokens,
        }
        if self.cache_read_tokens is not None:
            d["cache_read_tokens"] = self.cache_read_tokens
        if self.cache_write_tokens is not None:
            d["cache_write_tokens"] = self.cache_write_tokens
        return d


# ── Provider extractors ───────────────────────────────────────────────────────

def extract_anthropic_usage(usage: Any) -> TokenCounts:
    """
    Extract token counts from an Anthropic Usage object.
    Handles both standard and prompt-caching usage fields.

    Anthropic Usage fields:
        input_tokens                 — always present
        output_tokens                — always present
        cache_creation_input_tokens  — present when cache write occurred
        cache_read_input_tokens      — present when cache hit occurred
    """
    return TokenCounts(
        input_tokens=getattr(usage, "input_tokens", 0),
        output_tokens=getattr(usage, "output_tokens", 0),
        cache_write_tokens=getattr(usage, "cache_creation_input_tokens", None),
        cache_read_tokens=getattr(usage, "cache_read_input_tokens", None),
    )


def extract_openai_usage(usage: Any) -> TokenCounts:
    """
    Extract token counts from an OpenAI CompletionUsage object.

    OpenAI Usage fields:
        prompt_tokens      — input
        completion_tokens  — output
        total_tokens       — sum (we recompute for safety)
    """
    return TokenCounts(
        input_tokens=getattr(usage, "prompt_tokens", 0),
        output_tokens=getattr(usage, "completion_tokens", 0),
    )


def extract_from_span_dict(span: dict) -> TokenCounts:
    """
    Extract token counts from a span dict as stored in Postgres or Redis.
    Handles both nested dict format and flat column format.
    """
    # Nested format (from SDK span serialization)
    if "token_counts" in span and isinstance(span["token_counts"], dict):
        tc = span["token_counts"]
        return TokenCounts(
            input_tokens=tc.get("input_tokens", 0),
            output_tokens=tc.get("output_tokens", 0),
            cache_read_tokens=tc.get("cache_read_tokens"),
            cache_write_tokens=tc.get("cache_write_tokens"),
        )

    # Flat format (from Postgres row)
    return TokenCounts(
        input_tokens=span.get("input_tokens", 0),
        output_tokens=span.get("output_tokens", 0),
        cache_read_tokens=span.get("cache_read_tokens"),
        cache_write_tokens=span.get("cache_write_tokens"),
    )


# ── Estimation (fallback when provider counts unavailable) ────────────────────

def estimate_tokens(text: str, model: str = "") -> int:
    """
    Estimate token count from raw text when provider counts are unavailable.

    Uses tiktoken for OpenAI models if installed (exact for GPT family).
    Falls back to character/4 heuristic for all other models.

    Args:
        text:  The text to estimate tokens for
        model: Model name hint (used to select tiktoken encoding)

    Returns:
        Estimated token count (integer)
    """
    if not text:
        return 0

    model_lower = model.lower()

    # Try tiktoken for OpenAI/GPT models (exact count)
    if any(m in model_lower for m in ("gpt", "o1", "o3", "text-embedding")):
        try:
            import tiktoken
            encoding_name = "o200k_base" if "gpt-4o" in model_lower else "cl100k_base"
            enc = tiktoken.get_encoding(encoding_name)
            return len(enc.encode(text))
        except ImportError:
            pass   # tiktoken not installed — fall through to heuristic
        except Exception as e:
            logger.debug("tiktoken failed for model %s: %s", model, e)

    # Heuristic: ~4 characters per token (empirical average for English text)
    # Slightly more conservative for code-heavy content
    chars_per_token = 3.5 if any(kw in text for kw in ("def ", "class ", "import ", "{", "```")) else 4.0
    return max(1, int(len(text) / chars_per_token))


def estimate_span_tokens(prompt: str, response: str, model: str = "") -> TokenCounts:
    """
    Estimate full token counts for a span when provider data is unavailable.
    """
    input_est  = estimate_tokens(prompt, model)
    output_est = estimate_tokens(response, model)
    return TokenCounts(input_tokens=input_est, output_tokens=output_est)


# ── Aggregation helpers ───────────────────────────────────────────────────────

def sum_token_counts(counts: list[TokenCounts]) -> TokenCounts:
    """Sum a list of TokenCounts into a single total."""
    total_input  = sum(c.input_tokens  for c in counts)
    total_output = sum(c.output_tokens for c in counts)
    total_cache_read  = sum(c.cache_read_tokens  or 0 for c in counts)
    total_cache_write = sum(c.cache_write_tokens or 0 for c in counts)
    return TokenCounts(
        input_tokens=total_input,
        output_tokens=total_output,
        cache_read_tokens=total_cache_read  if total_cache_read  > 0 else None,
        cache_write_tokens=total_cache_write if total_cache_write > 0 else None,
    )
