"""
apps/api/middleware/errors.py

Global error handler — catches unhandled exceptions and returns consistent
JSON error responses instead of 500 HTML pages.

All errors include a request_id so users can find them in logs.
"""

from __future__ import annotations

import logging
import traceback

from fastapi import Request
from fastapi.responses import JSONResponse
from starlette.middleware.base import BaseHTTPMiddleware

logger = logging.getLogger("forge.api.errors")


class ErrorHandlingMiddleware(BaseHTTPMiddleware):
    """
    Catches any unhandled exception from a route handler and returns a
    structured JSON 500 response.

    FastAPI's own exception handlers deal with HTTPException and
    RequestValidationError — this catches everything else.
    """

    async def dispatch(self, request: Request, call_next):
        try:
            return await call_next(request)
        except Exception as exc:
            request_id = getattr(request.state, "request_id", "unknown")
            logger.error(
                "Unhandled exception [request_id=%s] %s: %s\n%s",
                request_id,
                type(exc).__name__,
                str(exc),
                traceback.format_exc(),
            )
            return JSONResponse(
                status_code=500,
                content={
                    "error": "internal_server_error",
                    "message": "An unexpected error occurred.",
                    "request_id": request_id,
                },
            )
