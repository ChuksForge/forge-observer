"""
packages/tenancy/resolver.py

Resolves a raw API key to the project and organization it belongs to, on the ingest hot path.

  raw key -> format check -> sha256 -> cache (Redis) -> Postgres (on miss) -> KeyRecord | None

* Valid keys are cached for `ttl` seconds, never beyond the key's own expiry.
* Unknown keys are cached for `negative_ttl` seconds so a flood of bad keys cannot hammer Postgres.
* Revocation: the API calls `invalidate()` / deletes the cache entry, so it takes effect at once;
  the TTL bounds the delay if that signal is lost.
* The cache and the database are injected, so this module has no I/O dependencies of its own.
"""

from __future__ import annotations

import json
import time
from dataclasses import asdict, dataclass
from typing import Awaitable, Callable, Optional, Protocol

from .keys import hash_key, looks_like_key

CACHE_PREFIX = "forge:apikey:"


@dataclass(frozen=True)
class KeyRecord:
    key_id: str
    org_id: str
    project_id: str          # projects.id (UUID)
    project_key: str         # projects.key: the identifier stored on spans and other data
    plan: str
    scopes: tuple[str, ...]
    expires_at: Optional[float] = None      # epoch seconds

    def to_json(self) -> str:
        d = asdict(self)
        d["scopes"] = list(self.scopes)
        return json.dumps(d)

    @classmethod
    def from_json(cls, raw: str) -> "KeyRecord":
        d = json.loads(raw)
        d["scopes"] = tuple(d.get("scopes", ()))
        return cls(**d)

    def allows(self, scope: str) -> bool:
        return scope in self.scopes


class AsyncCache(Protocol):
    async def get(self, key: str) -> Optional[str]: ...
    async def set(self, key: str, value: str, ex: int) -> None: ...
    async def delete(self, *keys: str) -> None: ...


class RedisCache:
    """AsyncCache over redis.asyncio (create the client with decode_responses=True)."""

    def __init__(self, client):
        self._r = client

    async def get(self, key):
        return await self._r.get(key)

    async def set(self, key, value, ex):
        await self._r.set(key, value, ex=ex)

    async def delete(self, *keys):
        if keys:
            await self._r.delete(*keys)


_INVALID = "invalid"


class KeyResolver:
    def __init__(self, cache: AsyncCache,
                 fetch: Callable[[str], Awaitable[Optional[KeyRecord]]],
                 ttl: int = 300, negative_ttl: int = 30, clock: Callable[[], float] = time.time):
        self._cache, self._fetch = cache, fetch
        self._ttl, self._neg_ttl, self._clock = ttl, negative_ttl, clock

    async def resolve(self, raw_key: str) -> Optional[KeyRecord]:
        if not looks_like_key(raw_key):
            return None
        digest = hash_key(raw_key)
        cache_key = CACHE_PREFIX + digest

        cached = None
        try:
            cached = await self._cache.get(cache_key)
        except Exception:
            cached = None                      # cache down: fall through to the database
        if cached == _INVALID:
            return None
        if cached:
            try:
                rec = KeyRecord.from_json(cached)
            except (ValueError, TypeError):
                rec = None
            if rec is not None:
                return self._live(rec)

        rec = await self._fetch(digest)        # may raise: caller decides (ingest returns 503)
        if rec is None or not self._live(rec):
            await self._safe_set(cache_key, _INVALID, self._neg_ttl)
            return None
        ttl = self._ttl
        if rec.expires_at is not None:
            ttl = max(1, min(ttl, int(rec.expires_at - self._clock())))
        await self._safe_set(cache_key, rec.to_json(), ttl)
        return rec

    def _live(self, rec: KeyRecord) -> Optional[KeyRecord]:
        if rec.expires_at is not None and self._clock() >= rec.expires_at:
            return None
        return rec

    async def invalidate(self, *digests: str) -> None:
        try:
            await self._cache.delete(*[CACHE_PREFIX + d for d in digests])
        except Exception:
            pass

    async def _safe_set(self, key: str, value: str, ex: int) -> None:
        try:
            await self._cache.set(key, value, ex)
        except Exception:
            pass                               # a cache write failure must not fail the request
