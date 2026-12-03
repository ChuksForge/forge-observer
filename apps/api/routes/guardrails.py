"""
apps/api/routes/guardrails.py

Guardrail activity read from trace span metadata.

  GET /guardrails/summary?project_id=&hours=       totals, by violation kind, daily series
  GET /guardrails/violations?project_id=&hours=    recent spans with violations

Violations carry kinds, stages and actions only. The text that triggered them is never recorded.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Optional

from fastapi import APIRouter, Query, Request
from apps.api.dependencies.tenancy import ensure_project, principal_of, scoped_db
from fastapi.encoders import jsonable_encoder

from apps.api.services import safety_service as svc

router = APIRouter()


def _since(hours: int) -> datetime:
    return datetime.now(timezone.utc) - timedelta(hours=hours)


@router.get("/guardrails/summary", summary="Guardrail activity summary")
async def summary(request: Request, project_id: str = Query(..., min_length=1),
                  hours: int = Query(24 * 7, ge=1, le=24 * 90)):
    data = await svc.guardrail_summary(scoped_db(request), project_id, _since(hours))
    return jsonable_encoder({"project_id": project_id, "hours": hours, **data})


@router.get("/guardrails/violations", summary="Recent spans with guardrail violations")
async def violations(request: Request, project_id: str = Query(..., min_length=1),
                     hours: int = Query(24 * 7, ge=1, le=24 * 90),
                     only_blocked: bool = False, kind: Optional[str] = Query(None, max_length=128),
                     limit: int = Query(50, ge=1, le=200), offset: int = Query(0, ge=0)):
    rows = await svc.guardrail_violations(scoped_db(request), project_id, _since(hours),
                                          only_blocked, kind, limit, offset)
    return jsonable_encoder({"project_id": project_id, "hours": hours, "violations": rows,
                             "limit": limit, "offset": offset})
