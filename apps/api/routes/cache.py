"""
apps/api/routes/cache.py

Server-side semantic cache (pgvector). The SDK's HttpCacheBackend calls lookup and store;
the dashboard reads stats.

  POST   /cache/lookup   find a cached response for a prompt
  POST   /cache/store    cache a response
  GET    /cache/stats    entries, hits and estimated savings (the cache store itself)
  GET    /cache/overview hit rate and savings seen on trace spans (what the app experienced)
  DELETE /cache          purge a project's entries (optionally one model)

Cached prompts and responses are stored as plain text. Redact PII with the guardrails
package before caching, and do not cache user-specific or time-sensitive answers.
Note: per-project authorisation is provided by the tenancy layer (see docs/runbooks/tenancy.md).
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Optional

from fastapi import APIRouter, Depends, Query, Request
from apps.api.dependencies.tenancy import ensure_project, principal_of, scoped_db
from fastapi.encoders import jsonable_encoder
from pydantic import BaseModel, ConfigDict, Field

from apps.api.dependencies.auth import require_auth
from apps.api.services import safety_service
from packages.caching.embedders import HashingEmbedder
from packages.caching.pg import PgVectorBackend

router = APIRouter(dependencies=[Depends(require_auth)])

_EMBEDDER = HashingEmbedder()
MAX_TEXT = 100_000


class _Base(BaseModel):
    model_config = ConfigDict(extra="forbid")
    project_id: str = Field(..., min_length=1, max_length=128)
    model: str = Field(..., min_length=1, max_length=256)
    prompt: str = Field(..., min_length=1, max_length=MAX_TEXT)
    system_prompt: str = Field("", max_length=MAX_TEXT)
    namespace: str = Field("", max_length=128)


class LookupRequest(_Base):
    threshold: float = Field(0.92, gt=0.0, le=1.0)


class StoreRequest(_Base):
    response: str = Field(..., min_length=1, max_length=MAX_TEXT)
    input_tokens: int = Field(0, ge=0, le=10_000_000)
    output_tokens: int = Field(0, ge=0, le=10_000_000)
    ttl_seconds: int = Field(86_400, ge=60, le=30 * 86_400)


def _backend(request: Request) -> PgVectorBackend:
    return PgVectorBackend(scoped_db(request), _EMBEDDER)


@router.post("/cache/lookup", summary="Look up a cached response")
async def lookup(body: LookupRequest, request: Request):
    await ensure_project(request, body.project_id)
    hit = await _backend(request).lookup(body.project_id, body.model, body.prompt, body.system_prompt,
                                         body.namespace, body.threshold)
    if hit is None:
        return {"hit": False}
    return {"hit": True, "response": hit.response, "similarity": hit.similarity, "exact": hit.exact,
            "entry_id": hit.entry_id, "age_seconds": hit.age_seconds, "input_tokens": hit.input_tokens,
            "output_tokens": hit.output_tokens, "saved_usd": hit.saved_usd}


@router.post("/cache/store", summary="Cache a response")
async def store(body: StoreRequest, request: Request):
    await ensure_project(request, body.project_id)
    await _backend(request).store(body.project_id, body.model, body.prompt, body.response,
                                  body.system_prompt, body.namespace, body.input_tokens,
                                  body.output_tokens, body.ttl_seconds)
    return {"stored": True}


@router.get("/cache/stats", summary="Cache entries, hits and estimated savings")
async def stats(request: Request, project_id: str = Query(..., min_length=1), model: Optional[str] = None):
    s = await _backend(request).stats(project_id, model)
    return {"project_id": project_id, "model": model, **s,
            "note": "saved_usd is estimated from the pricing table for each hit's original call"}


@router.get("/cache/overview", summary="Hit rate and savings from annotated trace spans")
async def overview(request: Request, project_id: str = Query(..., min_length=1),
                   hours: int = Query(24 * 7, ge=1, le=24 * 90)):
    since = datetime.now(timezone.utc) - timedelta(hours=hours)
    data = await safety_service.cache_overview(scoped_db(request), project_id, since)
    return jsonable_encoder({"project_id": project_id, "hours": hours, **data})


@router.delete("/cache", summary="Purge cached entries")
async def purge(request: Request, project_id: str = Query(..., min_length=1), model: Optional[str] = None):
    return {"deleted": await _backend(request).purge(project_id, model)}
