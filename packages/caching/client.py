"""
packages/caching/client.py

HttpCacheBackend: SDK backend that uses the server-side pgvector cache.

A lookup sits on the LLM call's critical path, so it has a short timeout (default 1.5 s) and
fails open: any error is a miss, never an exception, and `cooldown_seconds` of consecutive
failures pauses lookups so a down cache does not add a timeout to every request.
"""

from __future__ import annotations

import logging
import threading
import time
from typing import Optional

from .types import CacheHit

logger = logging.getLogger("forge.cache.http")


class HttpCacheBackend:
    def __init__(self, api_url: str, api_key: str, timeout: float = 1.5, cooldown_seconds: float = 30.0,
                 client=None):
        import httpx
        self.base = api_url.rstrip("/") + "/api/v1/cache"
        self.cooldown = cooldown_seconds
        self._down_until = 0.0
        self._lock = threading.Lock()
        self._client = client or httpx.Client(
            timeout=timeout, headers={"Authorization": f"Bearer {api_key}", "User-Agent": "forge-sdk/0.1.0"})

    def _post(self, path: str, body: dict) -> Optional[dict]:
        if time.monotonic() < self._down_until:
            return None
        try:
            r = self._client.post(self.base + path, json=body)
            if r.status_code >= 500:
                raise RuntimeError(f"HTTP {r.status_code}")
            if r.status_code >= 400:
                logger.warning("cache request rejected (HTTP %d): %s", r.status_code, r.text[:200])
                return None
            return r.json()
        except Exception as exc:
            with self._lock:
                self._down_until = time.monotonic() + self.cooldown
            logger.warning("cache unavailable, pausing lookups for %.0fs: %s", self.cooldown, exc)
            return None

    def lookup(self, project_id, model, prompt, system_prompt="", namespace="", threshold=0.92) -> Optional[CacheHit]:
        data = self._post("/lookup", {"project_id": project_id, "model": model, "prompt": prompt,
                                      "system_prompt": system_prompt, "namespace": namespace,
                                      "threshold": threshold})
        if not data or not data.get("hit"):
            return None
        return CacheHit(data["response"], data["similarity"], data["exact"], data["entry_id"],
                        data.get("age_seconds", 0.0), data.get("input_tokens", 0),
                        data.get("output_tokens", 0), data.get("saved_usd", 0.0))

    def store(self, project_id, model, prompt, response, system_prompt="", namespace="",
              input_tokens=0, output_tokens=0, ttl_seconds=86400) -> None:
        self._post("/store", {"project_id": project_id, "model": model, "prompt": prompt,
                              "response": response, "system_prompt": system_prompt, "namespace": namespace,
                              "input_tokens": input_tokens, "output_tokens": output_tokens,
                              "ttl_seconds": ttl_seconds})
