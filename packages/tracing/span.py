"""
packages/tracing/span.py

The Span is the atomic unit of tracing. Every LLM call produces one Span.
A Trace is a collection of Spans sharing the same trace_id (for chained calls).

Design decisions:
- Immutable after creation via __slots__ + frozen dataclass pattern
- All fields are serializable to JSON — no complex objects
- token_counts stored as dict to accommodate provider-specific fields
- metadata is a free-form dict for user-supplied context
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field, asdict
from datetime import datetime, timezone
from enum import Enum
from typing import Any, Optional


class SpanStatus(str, Enum):
    OK = "ok"
    ERROR = "error"
    TIMEOUT = "timeout"


class SpanKind(str, Enum):
    LLM = "llm"           # Direct LLM call
    CHAIN = "chain"        # Multi-step chain
    RETRIEVAL = "retrieval"  # Vector store / search
    TOOL = "tool"          # Tool/function call
    EMBEDDING = "embedding"  # Embedding generation


@dataclass
class TokenCounts:
    input_tokens: int = 0
    output_tokens: int = 0
    total_tokens: int = 0
    # Provider-specific (e.g. Anthropic cache read/write tokens)
    cache_read_tokens: Optional[int] = None
    cache_write_tokens: Optional[int] = None

    def to_dict(self) -> dict:
        return {k: v for k, v in asdict(self).items() if v is not None}


@dataclass
class Span:
    """
    A single unit of observable work — one LLM call, one retrieval, etc.

    Fields:
        span_id:        Unique ID for this span
        trace_id:       Groups related spans (e.g. a full RAG pipeline = 1 trace, N spans)
        parent_span_id: For nested spans (e.g. tool call inside a chain)
        project_id:     Which project/application this belongs to
        name:           Human-readable operation name (e.g. "generate_answer")
        kind:           SpanKind enum
        status:         SpanStatus enum
        model:          LLM model identifier (e.g. "claude-sonnet-4-20250514")
        provider:       LLM provider (e.g. "anthropic", "openai", "openrouter")
        prompt:         Raw input prompt / messages list as JSON string
        response:       Raw LLM response text
        latency_ms:     Wall-clock time of the LLM call in milliseconds
        token_counts:   Input/output/total tokens
        cost_usd:       Computed cost in USD (calculated by SDK, not trusted from provider)
        prompt_version: Optional prompt version tag from registry
        error:          Error message if status == ERROR
        metadata:       Free-form user-supplied key-value pairs
        started_at:     UTC timestamp when span started
        ended_at:       UTC timestamp when span ended
    """

    # Identity
    span_id: str = field(default_factory=lambda: str(uuid.uuid4()))
    trace_id: str = field(default_factory=lambda: str(uuid.uuid4()))
    parent_span_id: Optional[str] = None

    # Scope
    project_id: str = ""
    name: str = "llm_call"
    kind: SpanKind = SpanKind.LLM
    status: SpanStatus = SpanStatus.OK

    # LLM specifics
    model: str = ""
    provider: str = ""
    prompt: str = ""          # JSON-serialized messages array
    response: str = ""        # Raw response text
    system_prompt: Optional[str] = None

    # Metrics
    latency_ms: int = 0
    token_counts: TokenCounts = field(default_factory=TokenCounts)
    cost_usd: float = 0.0

    # Optional enrichment
    prompt_version: Optional[str] = None
    error: Optional[str] = None
    metadata: dict[str, Any] = field(default_factory=dict)

    # Timestamps — always UTC
    started_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
    ended_at: Optional[datetime] = None

    def to_dict(self) -> dict[str, Any]:
        """Serialize to a JSON-safe dict for transport and storage."""
        return {
            "span_id": self.span_id,
            "trace_id": self.trace_id,
            "parent_span_id": self.parent_span_id,
            "project_id": self.project_id,
            "name": self.name,
            "kind": self.kind.value,
            "status": self.status.value,
            "model": self.model,
            "provider": self.provider,
            "prompt": self.prompt,
            "response": self.response,
            "system_prompt": self.system_prompt,
            "latency_ms": self.latency_ms,
            "token_counts": self.token_counts.to_dict(),
            "cost_usd": self.cost_usd,
            "prompt_version": self.prompt_version,
            "error": self.error,
            "metadata": self.metadata,
            "started_at": self.started_at.isoformat(),
            "ended_at": self.ended_at.isoformat() if self.ended_at else None,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Span":
        """Deserialize from a dict (e.g. from Redis or HTTP payload)."""
        token_data = data.pop("token_counts", {})
        started_at = data.pop("started_at", None)
        ended_at = data.pop("ended_at", None)

        span = cls(**{k: v for k, v in data.items() if k in cls.__dataclass_fields__})
        span.token_counts = TokenCounts(**token_data)

        if started_at:
            span.started_at = datetime.fromisoformat(started_at)
        if ended_at:
            span.ended_at = datetime.fromisoformat(ended_at)

        return span
