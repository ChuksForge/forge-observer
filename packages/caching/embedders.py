"""
packages/caching/embedders.py

Embedders for the semantic cache.

HashingEmbedder (default): deterministic, dependency-free. Word unigrams and bigrams are
hashed into a fixed number of buckets with a sign hash, sublinear term weighting, L2
normalised. It captures lexical overlap (rewordings that keep most words), NOT meaning:
"cheap flights" and "inexpensive airfare" will not match. That makes it conservative, which
suits a cache. Use SentenceTransformerEmbedder for true paraphrase matching.

The Postgres column is vector(256). Any embedder used with PgVectorBackend must produce 256
dimensions, or the column must be migrated to the new size.
"""

from __future__ import annotations

import hashlib
import math
import re
from typing import Protocol

_TOKEN = re.compile(r"[a-z0-9]+(?:'[a-z]+)?")
DEFAULT_DIM = 256


class Embedder(Protocol):
    dim: int

    def embed(self, text: str) -> list[float]: ...


class HashingEmbedder:
    def __init__(self, dim: int = DEFAULT_DIM):
        if dim < 16:
            raise ValueError("dim must be >= 16")
        self.dim = dim

    def _bucket(self, feature: str) -> tuple[int, float]:
        h = hashlib.blake2b(feature.encode("utf-8"), digest_size=8).digest()
        v = int.from_bytes(h, "big")
        return v % self.dim, 1.0 if (v >> 63) & 1 else -1.0

    def embed(self, text: str) -> list[float]:
        words = _TOKEN.findall(text.lower())
        counts: dict[str, int] = {}
        for w in words:
            counts[w] = counts.get(w, 0) + 1
        for a, b in zip(words, words[1:]):
            counts[a + " " + b] = counts.get(a + " " + b, 0) + 1
        vec = [0.0] * self.dim
        for feature, n in counts.items():
            idx, sign = self._bucket(feature)
            vec[idx] += sign * (1.0 + math.log(n))
        norm = math.sqrt(sum(x * x for x in vec))
        return [x / norm for x in vec] if norm else vec


class SentenceTransformerEmbedder:
    """Paraphrase-aware embeddings. Requires `sentence-transformers` (384 dims for MiniLM)."""

    def __init__(self, model: str = "all-MiniLM-L6-v2"):
        from sentence_transformers import SentenceTransformer     # lazy: heavy import
        self._model = SentenceTransformer(model)
        self.dim = int(self._model.get_sentence_embedding_dimension())

    def embed(self, text: str) -> list[float]:
        return self._model.encode(text, normalize_embeddings=True).tolist()


def cosine(u: list[float], v: list[float]) -> float:
    dot = sum(x * y for x, y in zip(u, v))
    nu, nv = math.sqrt(sum(x * x for x in u)), math.sqrt(sum(y * y for y in v))
    return dot / (nu * nv) if nu and nv else 0.0


def to_pgvector(vec: list[float]) -> str:
    """pgvector text literal, e.g. '[0.1,0.2]' (asyncpg has no vector codec by default)."""
    return "[" + ",".join(f"{x:.6g}" for x in vec) + "]"
