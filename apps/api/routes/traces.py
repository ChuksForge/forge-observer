"""
apps/api/routes/traces.py

Trace query routes — powers the Traces tab and trace detail panel.
"""

from __future__ import annotations

import json
from typing import Optional
from fastapi import APIRouter, Request, Query, HTTPException
from apps.api.dependencies.tenancy import ensure_project, principal_of, scoped_db
from pydantic import BaseModel
from datetime import datetime, timezone, timedelta

router = APIRouter()


# ── Response models ───────────────────────────────────────────

class SpanSummary(BaseModel):
    span_id: str
    trace_id: str
    project_id: str
    name: str
    kind: str
    status: str
    model: str
    provider: str
    latency_ms: int
    total_tokens: int
    cost_usd: float
    hallucination_score: Optional[float]
    prompt_version: Optional[str]
    started_at: datetime
    error: Optional[str]


class SpanDetail(SpanSummary):
    prompt: str
    response: str
    system_prompt: Optional[str]
    input_tokens: int
    output_tokens: int
    cache_read_tokens: Optional[int]
    cache_write_tokens: Optional[int]
    metadata: dict
    relevance_score: Optional[float]
    ended_at: Optional[datetime]


class TraceListResponse(BaseModel):
    spans: list[SpanSummary]
    total: int
    page: int
    page_size: int


# ── Routes ────────────────────────────────────────────────────

@router.get("/traces", response_model=TraceListResponse)
async def list_traces(
    request: Request,
    project_id: str = Query(..., description="Filter by project"),
    status: Optional[str] = Query(None, description="Filter by status: ok|error|flagged"),
    model: Optional[str] = Query(None),
    search: Optional[str] = Query(None, description="Text search in prompt"),
    hours: int = Query(24, ge=1, le=168, description="Lookback window in hours"),
    page: int = Query(1, ge=1),
    page_size: int = Query(50, ge=1, le=200),
):
    """
    List spans with filtering and pagination.
    Powers the main Traces tab in the dashboard.
    """
    db = scoped_db(request)

    since = datetime.now(timezone.utc) - timedelta(hours=hours)

    conditions = ["project_id = $1", "started_at >= $2"]
    params = [project_id, since]
    param_idx = 3

    if status == "flagged":
        conditions.append(f"hallucination_score >= 0.7")
    elif status in ("ok", "error", "timeout"):
        conditions.append(f"status = ${param_idx}")
        params.append(status)
        param_idx += 1

    if model:
        conditions.append(f"model = ${param_idx}")
        params.append(model)
        param_idx += 1

    if search:
        conditions.append(f"prompt ILIKE ${param_idx}")
        params.append(f"%{search}%")
        param_idx += 1

    where_clause = " AND ".join(conditions)
    offset = (page - 1) * page_size

    query = f"""
        SELECT
            span_id, trace_id, project_id, name, kind, status,
            model, provider, latency_ms, total_tokens, cost_usd,
            hallucination_score, prompt_version, started_at, error
        FROM spans
        WHERE {where_clause}
        ORDER BY started_at DESC
        LIMIT {page_size} OFFSET {offset}
    """

    count_query = f"SELECT COUNT(*) FROM spans WHERE {where_clause}"

    async with db.acquire() as conn:
        rows = await conn.fetch(query, *params)
        total = await conn.fetchval(count_query, *params)

    spans = [SpanSummary(**dict(row)) for row in rows]

    return TraceListResponse(
        spans=spans,
        total=total or 0,
        page=page,
        page_size=page_size,
    )


@router.get("/traces/{span_id}", response_model=SpanDetail)
async def get_trace(span_id: str, request: Request):
    """Get full detail for a single span — powers the slide-out trace panel."""
    db = scoped_db(request)

    query = """
        SELECT
            span_id, trace_id, project_id, name, kind, status,
            model, provider, prompt, response, system_prompt,
            latency_ms, input_tokens, output_tokens, total_tokens,
            cache_read_tokens, cache_write_tokens, cost_usd,
            hallucination_score, relevance_score, prompt_version,
            metadata, started_at, ended_at, error
        FROM spans
        WHERE span_id = $1
    """

    async with db.acquire() as conn:
        row = await conn.fetchrow(query, span_id)

    if not row:
        raise HTTPException(status_code=404, detail=f"Span {span_id} not found")

    data = dict(row)
    if isinstance(data.get("metadata"), str):
        data["metadata"] = json.loads(data["metadata"])

    return SpanDetail(**data)


@router.get("/traces/{trace_id}/spans")
async def get_trace_spans(trace_id: str, request: Request):
    """Get all spans in a trace (for the span timeline view)."""
    db = scoped_db(request)

    query = """
        SELECT
            span_id, parent_span_id, name, kind, status,
            latency_ms, started_at, ended_at, error
        FROM spans
        WHERE trace_id = $1
        ORDER BY started_at ASC
    """

    async with db.acquire() as conn:
        rows = await conn.fetch(query, trace_id)

    if not rows:
        raise HTTPException(status_code=404, detail=f"Trace {trace_id} not found")

    return {"trace_id": trace_id, "spans": [dict(row) for row in rows]}


@router.get("/traces/{span_id}/hallucination")
async def get_hallucination_detail(span_id: str, request: Request):
    """
    Full hallucination scoring detail for a span.
    Returns per-detector breakdown, flagged claims, and reasoning.
    Powers the hallucination detail panel in the trace drawer.
    """
    db = scoped_db(request)

    # Get score summary from spans table
    span_sql = """
        SELECT span_id, hallucination_score, relevance_score, scored_at
        FROM spans WHERE span_id = $1
    """
    # Get full detail from scoring_jobs if available
    job_sql = """
        SELECT span_id, score, severity, reasoning, flagged_claims,
               detector_scores, detectors_run, total_latency_ms, error, scored_at
        FROM scoring_jobs WHERE span_id = $1
    """

    async with db.acquire() as conn:
        span_row = await conn.fetchrow(span_sql, span_id)
        if not span_row:
            from fastapi import HTTPException
            raise HTTPException(status_code=404, detail=f"Span {span_id} not found")

        job_row = await conn.fetchrow(job_sql, span_id)

    if job_row:
        import json as _json
        return {
            "span_id":          span_id,
            "score":            float(job_row["score"]) if job_row["score"] is not None else None,
            "severity":         job_row["severity"],
            "reasoning":        job_row["reasoning"],
            "flagged_claims":   _json.loads(job_row["flagged_claims"]) if job_row["flagged_claims"] else [],
            "detector_scores":  _json.loads(job_row["detector_scores"]) if job_row["detector_scores"] else {},
            "detectors_run":    job_row["detectors_run"],
            "total_latency_ms": job_row["total_latency_ms"],
            "error":            job_row["error"],
            "scored_at":        job_row["scored_at"].isoformat() if job_row["scored_at"] else None,
        }

    # Fall back to spans table summary
    return {
        "span_id":         span_id,
        "score":           float(span_row["hallucination_score"]) if span_row["hallucination_score"] is not None else None,
        "severity":        None,
        "reasoning":       "Full detail not available — scoring_jobs table may not exist yet",
        "flagged_claims":  [],
        "detector_scores": {},
        "detectors_run":   0,
        "scored_at":       span_row["scored_at"].isoformat() if span_row["scored_at"] else None,
    }


@router.post("/traces/{span_id}/rescore", status_code=202)
async def rescore_span(span_id: str, request: Request):
    """
    Trigger on-demand re-scoring for a span.
    Dispatches to Celery score_span_now task.
    Returns 202 Accepted — poll /traces/{span_id}/hallucination for result.
    """
    from apps.api.dependencies.tasks import TaskDispatchError, dispatch
    try:
        task_id = dispatch("forge.score_span_now", {"span_id": span_id})
    except TaskDispatchError as e:
        raise HTTPException(status_code=503, detail=str(e))
    return {"status": "queued", "span_id": span_id, "task_id": task_id}
