"""packages/caching: semantic response cache (in-memory, HTTP client and pgvector backends)."""

from .cache import SemanticCache
from .client import HttpCacheBackend
from .embedders import HashingEmbedder
from .matching import compatible
from .memory import InMemoryBackend
from .types import CacheBackend, CacheHit

__all__ = ["CacheBackend", "CacheHit", "HashingEmbedder", "HttpCacheBackend", "InMemoryBackend",
           "SemanticCache", "compatible"]
