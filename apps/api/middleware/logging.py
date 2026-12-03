"""
apps/api/middleware/logging.py

Structured request/response logging middleware for the main API.

Logs every request with:
- request_id (from X-Request-ID header or auto-generated UUID)
- method, path, status_code, duration_ms
- forge trace_id if present (for correlation with SDK spans)

Structured as JSON so it's parseable by log aggregators (Datadog, Loki, etc.).
"""

from __future__ import annotations

import json
import logging
import time
import uuid
from typing import Callable

from fastapi import Request, Response
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.types import ASGIApp

logger = logging.getLogger("forge.api.access")


class RequestLoggingMiddleware(BaseHTTPMiddleware):
    """
    Logs every HTTP request as a structured JSON line.

    Adds X-Request-ID to every response so clients can correlate logs.
    Skip logging for health check endpoints to avoid noise.
    """

    SKIP_PATHS = {"/health", "/health/ready", "/health/live"}

    def __init__(self, app: ASGIApp, skip_paths: set[str] | None = None):
        super().__init__(app)
        self.skip_paths = skip_paths or self.SKIP_PATHS

    async def dispatch(self, request: Request, call_next: Callable) -> Response:
        # Skip health checks
        if request.url.path in self.skip_paths:
            return await call_next(request)

        request_id = request.headers.get("X-Request-ID") or str(uuid.uuid4())
        # Store on request state so route handlers can access it
        request.state.request_id = request_id

        t_start = time.perf_counter()
        status_code = 500

        try:
            response = await call_next(request)
            status_code = response.status_code
            return response
        except Exception as exc:
            logger.error(
                json.dumps({
                    "event": "request_error",
                    "request_id": request_id,
                    "method": request.method,
                    "path": request.url.path,
                    "error": str(exc),
                })
            )
            raise
        finally:
            duration_ms = int((time.perf_counter() - t_start) * 1000)
            log_record = {
                "event": "http_request",
                "request_id": request_id,
                "method": request.method,
                "path": request.url.path,
                "query": str(request.url.query) or None,
                "status": status_code,
                "duration_ms": duration_ms,
                "ip": request.client.host if request.client else None,
            }
            # Include forge trace_id if the route handler set it
            forge_trace_id = getattr(request.state, "forge_trace_id", None)
            if forge_trace_id:
                log_record["forge_trace_id"] = forge_trace_id

            level = logging.WARNING if status_code >= 400 else logging.INFO
            logger.log(level, json.dumps(log_record))

            # Inject request_id into response headers for client correlation
            if hasattr(response, "headers"):
                response.headers["X-Request-ID"] = request_id
