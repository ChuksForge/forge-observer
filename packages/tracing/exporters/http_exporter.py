"""
packages/tracing/exporters/http_exporter.py

Ships spans to the ForgeObserver ingest API over HTTP.

Design:
- Batches spans in memory and flushes every N spans or every T seconds
- Exponential backoff retry on 5xx / network errors
- Never blocks the calling thread — all I/O is async
- On process exit, flushes the remaining buffer (atexit hook)
"""

from __future__ import annotations

import asyncio
import atexit
import json
import logging
import time
from collections import deque
from typing import Optional

import httpx

from ..span import Span

logger = logging.getLogger("forge.exporter.http")


class HttpExporter:
    """
    Async HTTP exporter with in-memory batching.

    Args:
        ingest_url:   Full URL of the ingest endpoint, e.g. http://localhost:8001/ingest/spans
        api_key:      ForgeObserver API key (sent as Authorization: Bearer <key>)
        batch_size:   Flush when buffer reaches this many spans (default: 10)
        flush_interval_secs: Flush every N seconds regardless of batch size (default: 5)
        max_retries:  Number of retry attempts on transient failure (default: 3)
        timeout_secs: HTTP request timeout (default: 10)
    """

    def __init__(
        self,
        ingest_url: str,
        api_key: str,
        batch_size: int = 10,
        flush_interval_secs: float = 5.0,
        max_retries: int = 3,
        timeout_secs: float = 10.0,
    ):
        self.ingest_url = ingest_url.rstrip("/")
        self.api_key = api_key
        self.batch_size = batch_size
        self.flush_interval_secs = flush_interval_secs
        self.max_retries = max_retries
        self.timeout_secs = timeout_secs

        self._buffer: deque[dict] = deque()
        self._last_flush: float = time.monotonic()
        self._lock = asyncio.Lock()
        self._client: Optional[httpx.AsyncClient] = None

        # Flush remaining spans on clean process exit
        atexit.register(self._sync_flush_on_exit)

    def _get_client(self) -> httpx.AsyncClient:
        if self._client is None or self._client.is_closed:
            self._client = httpx.AsyncClient(
                headers={
                    "Authorization": f"Bearer {self.api_key}",
                    "Content-Type": "application/json",
                    "User-Agent": "forge-sdk/0.1.0",
                },
                timeout=self.timeout_secs,
            )
        return self._client

    async def export(self, span: Span) -> None:
        """
        Called by Tracer after each span completes.
        Adds to buffer; flushes if batch_size or interval is exceeded.
        """
        async with self._lock:
            self._buffer.append(span.to_dict())

            should_flush = (
                len(self._buffer) >= self.batch_size
                or (time.monotonic() - self._last_flush) >= self.flush_interval_secs
            )

        if should_flush:
            await self.flush()

    async def flush(self) -> None:
        """Drain the buffer and POST all pending spans."""
        async with self._lock:
            if not self._buffer:
                return
            batch = list(self._buffer)
            self._buffer.clear()
            self._last_flush = time.monotonic()

        await self._send_with_retry(batch)

    async def _send_with_retry(self, spans: list[dict]) -> None:
        """POST a batch of spans with exponential backoff retry."""
        payload = json.dumps({"spans": spans})
        client = self._get_client()

        for attempt in range(self.max_retries + 1):
            try:
                response = await client.post(
                    f"{self.ingest_url}/ingest/spans",
                    content=payload,
                )

                if response.status_code == 200:
                    logger.debug("Exported %d spans successfully", len(spans))
                    return

                if response.status_code < 500:
                    # 4xx — don't retry, log and drop
                    logger.error(
                        "Ingest API rejected spans (HTTP %d): %s",
                        response.status_code,
                        response.text[:200],
                    )
                    return

                # 5xx — retryable
                logger.warning(
                    "Ingest API error (HTTP %d), attempt %d/%d",
                    response.status_code,
                    attempt + 1,
                    self.max_retries,
                )

            except (httpx.ConnectError, httpx.TimeoutException) as e:
                logger.warning(
                    "Network error exporting spans, attempt %d/%d: %s",
                    attempt + 1,
                    self.max_retries,
                    str(e),
                )

            if attempt < self.max_retries:
                await asyncio.sleep(2 ** attempt)  # 1s, 2s, 4s

        logger.error(
            "Failed to export %d spans after %d attempts — dropping",
            len(spans),
            self.max_retries,
        )

    def export_sync(self, span: Span) -> None:
        """
        Synchronous fallback used when no event loop is running.
        Fires a blocking HTTP request — only used as last resort.
        """
        try:
            with httpx.Client(
                headers={
                    "Authorization": f"Bearer {self.api_key}",
                    "Content-Type": "application/json",
                },
                timeout=self.timeout_secs,
            ) as client:
                client.post(
                    f"{self.ingest_url}/ingest/spans",
                    content=json.dumps({"spans": [span.to_dict()]}),
                )
        except Exception as e:
            logger.warning("Sync export failed: %s", e)

    def _sync_flush_on_exit(self) -> None:
        """atexit handler — best-effort flush of remaining buffer."""
        if not self._buffer:
            return
        batch = list(self._buffer)
        self._buffer.clear()
        try:
            with httpx.Client(
                headers={"Authorization": f"Bearer {self.api_key}", "Content-Type": "application/json"},
                timeout=5.0,
            ) as client:
                client.post(
                    f"{self.ingest_url}/ingest/spans",
                    content=json.dumps({"spans": batch}),
                )
            logger.debug("Flushed %d spans on exit", len(batch))
        except Exception as e:
            logger.warning("Exit flush failed: %s", e)

    async def close(self) -> None:
        await self.flush()
        if self._client and not self._client.is_closed:
            await self._client.aclose()
