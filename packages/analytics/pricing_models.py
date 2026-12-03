"""
packages/analytics/pricing_models.py

Pricing registry for all major LLM providers.
Prices are in USD per 1,000 tokens (input, output).

Design:
- Stored as config, not hardcoded in logic — update prices without touching tracer code
- lookup() returns (input_price_per_1k, output_price_per_1k)
- compute_cost() is the single source of truth for cost calculation
- Models are normalized to lowercase for lookup resilience

Last updated: 2025-04
Sources: Anthropic, OpenAI, Mistral, Google pricing pages
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Optional


@dataclass
class ModelPricing:
    provider: str
    model_id: str
    input_per_1k: float    # USD per 1,000 input tokens
    output_per_1k: float   # USD per 1,000 output tokens
    # Anthropic prompt caching fields (optional)
    cache_write_per_1k: Optional[float] = None
    cache_read_per_1k: Optional[float] = None


# ── Pricing table ─────────────────────────────────────────────────────────────
# Format: "provider/model-id" → ModelPricing
PRICING_TABLE: dict[str, ModelPricing] = {
    # ── Anthropic ──
    "anthropic/claude-opus-4-5": ModelPricing(
        provider="anthropic",
        model_id="claude-opus-4-5",
        input_per_1k=0.015,
        output_per_1k=0.075,
        cache_write_per_1k=0.01875,
        cache_read_per_1k=0.0015,
    ),
    "anthropic/claude-sonnet-4-20250514": ModelPricing(
        provider="anthropic",
        model_id="claude-sonnet-4-20250514",
        input_per_1k=0.003,
        output_per_1k=0.015,
        cache_write_per_1k=0.00375,
        cache_read_per_1k=0.0003,
    ),
    "anthropic/claude-haiku-4-5": ModelPricing(
        provider="anthropic",
        model_id="claude-haiku-4-5",
        input_per_1k=0.0008,
        output_per_1k=0.004,
        cache_write_per_1k=0.001,
        cache_read_per_1k=0.00008,
    ),
    # ── OpenAI ──
    "openai/gpt-4o": ModelPricing(
        provider="openai",
        model_id="gpt-4o",
        input_per_1k=0.005,
        output_per_1k=0.015,
    ),
    "openai/gpt-4o-mini": ModelPricing(
        provider="openai",
        model_id="gpt-4o-mini",
        input_per_1k=0.00015,
        output_per_1k=0.0006,
    ),
    "openai/gpt-4-turbo": ModelPricing(
        provider="openai",
        model_id="gpt-4-turbo",
        input_per_1k=0.01,
        output_per_1k=0.03,
    ),
    "openai/gpt-3.5-turbo": ModelPricing(
        provider="openai",
        model_id="gpt-3.5-turbo",
        input_per_1k=0.0005,
        output_per_1k=0.0015,
    ),
    "openai/o1": ModelPricing(
        provider="openai",
        model_id="o1",
        input_per_1k=0.015,
        output_per_1k=0.06,
    ),
    "openai/o3-mini": ModelPricing(
        provider="openai",
        model_id="o3-mini",
        input_per_1k=0.0011,
        output_per_1k=0.0044,
    ),
    # ── Mistral ──
    "mistral/mistral-large-latest": ModelPricing(
        provider="mistral",
        model_id="mistral-large-latest",
        input_per_1k=0.002,
        output_per_1k=0.006,
    ),
    "mistral/mistral-small-latest": ModelPricing(
        provider="mistral",
        model_id="mistral-small-latest",
        input_per_1k=0.0002,
        output_per_1k=0.0006,
    ),
    # ── Google ──
    "google/gemini-1.5-pro": ModelPricing(
        provider="google",
        model_id="gemini-1.5-pro",
        input_per_1k=0.00125,
        output_per_1k=0.005,
    ),
    "google/gemini-1.5-flash": ModelPricing(
        provider="google",
        model_id="gemini-1.5-flash",
        input_per_1k=0.000075,
        output_per_1k=0.0003,
    ),
}

# Alias map — normalize common shorthand model names
MODEL_ALIASES: dict[str, str] = {
    "claude-sonnet-4": "anthropic/claude-sonnet-4-20250514",
    "claude-opus-4": "anthropic/claude-opus-4-5",
    "claude-haiku-4": "anthropic/claude-haiku-4-5",
    "gpt-4o": "openai/gpt-4o",
    "gpt-4o-mini": "openai/gpt-4o-mini",
    "gpt-3.5-turbo": "openai/gpt-3.5-turbo",
    "o1": "openai/o1",
    "o3-mini": "openai/o3-mini",
    "mistral-large": "mistral/mistral-large-latest",
    "gemini-1.5-pro": "google/gemini-1.5-pro",
    "gemini-1.5-flash": "google/gemini-1.5-flash",
}


def lookup_pricing(model: str, provider: str = "") -> Optional[ModelPricing]:
    """
    Look up pricing for a model.

    Resolution order:
    1. "provider/model" exact key
    2. Alias map (shorthand names)
    3. Fuzzy prefix match (handles versioned model names like claude-sonnet-4-20250514)

    Returns None if no pricing found — caller decides whether to warn.
    """
    model_lower = model.lower()
    provider_lower = provider.lower()

    # 1. Exact match with provider prefix
    if provider_lower:
        key = f"{provider_lower}/{model_lower}"
        if key in PRICING_TABLE:
            return PRICING_TABLE[key]

    # 2. Direct key (model already includes provider prefix)
    if model_lower in PRICING_TABLE:
        return PRICING_TABLE[model_lower]

    # 3. Alias lookup
    alias_key = MODEL_ALIASES.get(model_lower)
    if alias_key:
        return PRICING_TABLE.get(alias_key)

    # 4. Fuzzy prefix match — handles "claude-sonnet-4-20250514" matching "claude-sonnet-4"
    for alias, full_key in MODEL_ALIASES.items():
        if model_lower.startswith(alias.lower()):
            return PRICING_TABLE.get(full_key)

    return None


def compute_cost(
    model: str,
    provider: str = "",
    input_tokens: int = 0,
    output_tokens: int = 0,
    cache_read_tokens: int = 0,
    cache_write_tokens: int = 0,
) -> float:
    """
    Compute the USD cost for an LLM call.

    Returns 0.0 if pricing data is unavailable (never raises).
    """
    pricing = lookup_pricing(model, provider)
    if not pricing:
        return 0.0

    cost = (
        (input_tokens / 1000) * pricing.input_per_1k
        + (output_tokens / 1000) * pricing.output_per_1k
    )

    # Anthropic prompt caching
    if cache_write_tokens and pricing.cache_write_per_1k:
        cost += (cache_write_tokens / 1000) * pricing.cache_write_per_1k
    if cache_read_tokens and pricing.cache_read_per_1k:
        cost += (cache_read_tokens / 1000) * pricing.cache_read_per_1k

    return round(cost, 8)
