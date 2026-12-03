"""packages/caching/memory.py: in-process semantic cache backend (tests, single-process apps)."""

from __future__ import annotations

import threading
import time
import uuid
from dataclasses import dataclass, field
from typing import Callable, Optional

from packages.analytics.pricing_models import compute_cost

from .embedders import Embedder, HashingEmbedder, cosine
from .matching import compatible, prompt_hash, scope_hash
from .types import CacheHit


@dataclass
class _Entry:
    id: str
    model: str
    prompt: str
    response: str
    vec: list[float]
    input_tokens: int
    output_tokens: int
    created: float
    expires: float
    hits: int = 0
    saved_usd: float = 0.0


class InMemoryBackend:
    """Exact-hash lookup first, then best cosine match above the threshold that is compatible."""

    def __init__(self, embedder: Optional[Embedder] = None, max_entries: int = 10_000,
                 clock: Callable[[], float] = time.time):
        self.embedder = embedder or HashingEmbedder()
        self.max_entries, self._clock = max_entries, clock
        self._lock = threading.Lock()
        self._by_scope: dict[tuple, dict[str, _Entry]] = {}      # scope -> prompt_hash -> entry

    def _key(self, project_id: str, model: str, system_prompt: str, namespace: str) -> tuple:
        return (project_id, model, scope_hash(system_prompt, namespace))

    def lookup(self, project_id, model, prompt, system_prompt="", namespace="", threshold=0.92):
        now = self._clock()
        key = self._key(project_id, model, system_prompt, namespace)
        with self._lock:
            entries = self._by_scope.get(key)
            if not entries:
                return None
            for h in [h for h, e in entries.items() if e.expires <= now]:
                del entries[h]
            best, best_sim, exact = entries.get(prompt_hash(prompt)), 1.0, True
            if best is None:
                exact, best_sim, qv = False, -1.0, self.embedder.embed(prompt)
                for e in entries.values():
                    s = cosine(qv, e.vec)
                    if s >= threshold and s > best_sim and compatible(prompt, e.prompt):
                        best, best_sim = e, s
            if best is None:
                return None
            saved = compute_cost(best.model, "", best.input_tokens, best.output_tokens)
            best.hits += 1
            best.saved_usd += saved
            return CacheHit(best.response, 1.0 if exact else round(best_sim, 4), exact, best.id,
                            now - best.created, best.input_tokens, best.output_tokens, saved)

    def store(self, project_id, model, prompt, response, system_prompt="", namespace="",
              input_tokens=0, output_tokens=0, ttl_seconds=86400):
        if not response:
            return
        now = self._clock()
        key = self._key(project_id, model, system_prompt, namespace)
        vec = self.embedder.embed(prompt)
        with self._lock:
            self._by_scope.setdefault(key, {})[prompt_hash(prompt)] = _Entry(
                str(uuid.uuid4()), model, prompt, response, vec, input_tokens, output_tokens,
                now, now + ttl_seconds)
            self._evict()

    def _evict(self) -> None:
        total = sum(len(v) for v in self._by_scope.values())
        if total <= self.max_entries:
            return
        oldest = sorted(((e.created, k, h) for k, v in self._by_scope.items() for h, e in v.items()))
        for _, k, h in oldest[: total - self.max_entries]:
            del self._by_scope[k][h]

    def stats(self) -> dict:
        with self._lock:
            es = [e for v in self._by_scope.values() for e in v.values()]
        return {"entries": len(es), "hits": sum(e.hits for e in es),
                "saved_usd": round(sum(e.saved_usd for e in es), 8)}
