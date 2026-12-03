"""
apps/ingest/validation.py

Pydantic v2 schemas for validating incoming span payloads at the ingest boundary.

Design:
- Strict validation — reject malformed spans at the door, never store corrupt data
- All fields have sensible defaults so SDK can send partial spans without failing
- UUIDs validated as strings (not uuid.UUID) for JSON transport compatibility
- Timestamps must be ISO 8601 with timezone
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Optional
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
import uuid


class TokenCountsSchema(BaseModel):
    input_tokens: int = Field(default=0, ge=0)
    output_tokens: int = Field(default=0, ge=0)
    total_tokens: int = Field(default=0, ge=0)
    cache_read_tokens: Optional[int] = Field(default=None, ge=0)
    cache_write_tokens: Optional[int] = Field(default=None, ge=0)

    @model_validator(mode="after")
    def compute_total_if_missing(self) -> "TokenCountsSchema":
        if self.total_tokens == 0 and (self.input_tokens > 0 or self.output_tokens > 0):
            self.total_tokens = self.input_tokens + self.output_tokens
        return self


class SpanSchema(BaseModel):
    # Identity — UUIDs validated as strings
    span_id: str = Field(default_factory=lambda: str(uuid.uuid4()))
    trace_id: str = Field(default_factory=lambda: str(uuid.uuid4()))
    parent_span_id: Optional[str] = None

    # Scope
    project_id: str = Field(..., min_length=1, max_length=128)
    name: str = Field(default="llm_call", max_length=256)
    kind: str = Field(default="llm")
    status: str = Field(default="ok")

    # LLM specifics
    model: str = Field(default="", max_length=128)
    provider: str = Field(default="", max_length=64)
    prompt: str = Field(default="", max_length=100_000)   # 100k char cap
    response: str = Field(default="", max_length=100_000)
    system_prompt: Optional[str] = Field(default=None, max_length=50_000)

    # Metrics
    latency_ms: int = Field(default=0, ge=0, le=300_000)  # max 5 minutes
    token_counts: TokenCountsSchema = Field(default_factory=TokenCountsSchema)
    cost_usd: float = Field(default=0.0, ge=0.0)

    # Optional enrichment
    prompt_version: Optional[str] = Field(default=None, max_length=128)
    error: Optional[str] = Field(default=None, max_length=2000)
    metadata: dict[str, Any] = Field(default_factory=dict)

    # Timestamps
    started_at: datetime
    ended_at: Optional[datetime] = None

    @field_validator("kind")
    @classmethod
    def validate_kind(cls, v: str) -> str:
        valid = {"llm", "chain", "retrieval", "tool", "embedding"}
        if v not in valid:
            raise ValueError(f"kind must be one of {valid}, got {v!r}")
        return v

    @field_validator("status")
    @classmethod
    def validate_status(cls, v: str) -> str:
        valid = {"ok", "error", "timeout"}
        if v not in valid:
            raise ValueError(f"status must be one of {valid}, got {v!r}")
        return v

    @field_validator("span_id", "trace_id")
    @classmethod
    def validate_uuid_format(cls, v: str) -> str:
        try:
            uuid.UUID(v)
        except ValueError:
            raise ValueError(f"Must be a valid UUID, got {v!r}")
        return v

    @field_validator("metadata")
    @classmethod
    def cap_metadata_keys(cls, v: dict) -> dict:
        if len(v) > 50:
            raise ValueError("metadata cannot have more than 50 keys")
        return v

    model_config = ConfigDict(extra="ignore")


class SpanBatchSchema(BaseModel):
    """The top-level payload sent by the SDK."""
    spans: list[SpanSchema] = Field(..., min_length=1, max_length=500)

    @field_validator("spans")
    @classmethod
    def check_batch_size(cls, v: list) -> list:
        if len(v) > 500:
            raise ValueError("Batch cannot exceed 500 spans")
        return v


class IngestResponse(BaseModel):
    accepted: int
    rejected: int = 0
    errors: list[str] = Field(default_factory=list)
    queue_id: Optional[str] = None
