"""packages/caching/types.py: shared dataclasses and the backend protocol."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Optional, Protocol


@dataclass
class CacheHit:
    response: str
    similarity: float            # 1.0 for an exact match
    exact: bool
    entry_id: str
    age_seconds: float
    input_tokens: int
    output_tokens: int
    saved_usd: float             # what the original call cost (estimated from the pricing table)


class CacheBackend(Protocol):
    """Synchronous backend used by the SDK (in-memory or over HTTP)."""

    def lookup(self, project_id: str, model: str, prompt: str, system_prompt: str = "",
               namespace: str = "", threshold: float = 0.92) -> Optional[CacheHit]: ...

    def store(self, project_id: str, model: str, prompt: str, response: str, system_prompt: str = "",
              namespace: str = "", input_tokens: int = 0, output_tokens: int = 0,
              ttl_seconds: int = 86400) -> None: ...
