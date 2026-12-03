"""
apps/api/routes/analytics.py

Analytics API routes — powered by analytics_service.py.

All heavy SQL is in the service layer. Routes handle:
  - Request validation
  - Dependency injection (DB pool)
  - Response serialization

Behaviour:
  - /analytics/overview   now uses split-query strategy (hourly + recent)
  - /analytics/timeseries now uses split-query strategy
  - /analytics/models     now uses metrics_hourly fallback
  - /analytics/trends     NEW — period-over-period comparisons
  - /analytics/summary    NEW — single endpoint for dashboard init
"""

from __future__ import annotations

from datetime import datetime
from typing import Optional

from fastapi import APIRouter, Request, Query
from apps.api.dependencies.tenancy import ensure_project, principal_of, scoped_db
from pydantic import BaseModel

from apps.api.services import analytics_service

router = APIRouter()


# ── Response models ────────────────────────────────────────────────────────────

class StatCard(BaseModel):
    total_requests:    int
    avg_latency_ms:    int
    p95_latency_ms:    int
    total_cost_usd:    float
    total_tokens:      int
    hallucination_rate: float
    error_rate:        float
    flagged_count:     int


class TimeSeriesPoint(BaseModel):
    bucket:            str
    request_count:     int
    avg_latency_ms:    Optional[int]
    total_cost_usd:    float
    hallucination_rate: Optional[float]
    error_rate:        Optional[float]


class ModelBreakdown(BaseModel):
    model:             str
    request_count:     int
    total_cost_usd:    float
    avg_latency_ms:    int
    hallucination_rate: Optional[float]
    total_tokens:      int


class TrendMetric(BaseModel):
    metric:     str
    current:    float
    previous:   float
    delta:      float
    pct_change: float
    direction:  str   # "up" | "down" | "flat"


class DashboardSummary(BaseModel):
    """Single response for dashboard initial load — one round-trip."""
    overview:    StatCard
    trends:      dict[str, TrendMetric]
    timeseries:  list[TimeSeriesPoint]
    models:      list[ModelBreakdown]
    as_of:       str   # ISO timestamp


# ── Routes ─────────────────────────────────────────────────────────────────────

@router.get("/analytics/overview", response_model=StatCard)
async def get_overview(
    request: Request,
    project_id: str = Query(...),
    hours: int     = Query(24, ge=1, le=168),
):
    """
    Aggregated stats for dashboard stat cards.
    Uses split-query: metrics_hourly for bulk, raw spans for recent 2h.
    """
    db   = scoped_db(request)
    data = await analytics_service.get_overview(db, project_id, hours)
    return StatCard(**data)


@router.get("/analytics/timeseries", response_model=list[TimeSeriesPoint])
async def get_timeseries(
    request: Request,
    project_id:  str = Query(...),
    hours:       int = Query(24, ge=1, le=168),
    granularity: str = Query("hour", pattern="^(hour|day)$"),
):
    """
    Time-bucketed data for the request volume and latency charts.
    Uses metrics_hourly for older buckets, raw spans for recent 2h.
    """
    db   = scoped_db(request)
    rows = await analytics_service.get_timeseries(db, project_id, hours, granularity)

    result = []
    for r in rows:
        result.append(TimeSeriesPoint(
            bucket=r["bucket"] if isinstance(r["bucket"], str) else r["bucket"].isoformat(),
            request_count=r.get("request_count") or 0,
            avg_latency_ms=r.get("avg_latency_ms"),
            total_cost_usd=float(r.get("total_cost_usd") or 0),
            hallucination_rate=r.get("hallucination_rate"),
            error_rate=r.get("error_rate"),
        ))
    return result


@router.get("/analytics/models", response_model=list[ModelBreakdown])
async def get_model_breakdown(
    request: Request,
    project_id: str = Query(...),
    hours:      int = Query(24, ge=1, le=168),
):
    """
    Per-model aggregates for the Model Performance Comparison panel.
    Reads from metrics_hourly with raw-spans fallback.
    """
    db   = scoped_db(request)
    rows = await analytics_service.get_model_breakdown(db, project_id, hours)
    return [
        ModelBreakdown(
            model=r.get("model", ""),
            request_count=r.get("request_count") or 0,
            total_cost_usd=float(r.get("total_cost_usd") or 0),
            avg_latency_ms=r.get("avg_latency_ms") or 0,
            hallucination_rate=r.get("hallucination_rate"),
            total_tokens=r.get("total_tokens") or 0,
        )
        for r in rows
        if r.get("model")
    ]


@router.get("/analytics/trends", response_model=dict[str, TrendMetric])
async def get_trends(
    request: Request,
    project_id:    str = Query(...),
    current_hours: int = Query(24, ge=1, le=168),
    metrics:       str = Query(
        "request_count,total_cost_usd,avg_latency_ms,hallucination_rate",
        description="Comma-separated metric names",
    ),
):
    """
    Period-over-period trend comparison.
    Returns delta and pct_change vs the same-length previous period.
    Powers the trend arrows on stat cards.
    """
    db          = scoped_db(request)
    metric_list = [m.strip() for m in metrics.split(",") if m.strip()]
    data        = await analytics_service.get_trends(db, project_id, metric_list, current_hours)
    return {k: TrendMetric(**v) for k, v in data.items()}


@router.get("/analytics/summary", response_model=DashboardSummary)
async def get_dashboard_summary(
    request: Request,
    project_id: str = Query(...),
    hours:      int = Query(24, ge=1, le=168),
):
    """
    Single endpoint for dashboard initial load.
    Returns overview + trends + timeseries + model breakdown in one call.
    Reduces dashboard load from 4 serial round-trips to 1.
    """
    import asyncio as _asyncio

    db = scoped_db(request)

    overview_data, trends_data, ts_data, models_data = await _asyncio.gather(
        analytics_service.get_overview(db, project_id, hours),
        analytics_service.get_trends(db, project_id, current_hours=hours),
        analytics_service.get_timeseries(db, project_id, hours, "hour"),
        analytics_service.get_model_breakdown(db, project_id, hours),
    )

    ts_points = [
        TimeSeriesPoint(
            bucket=r["bucket"] if isinstance(r["bucket"], str) else r["bucket"].isoformat(),
            request_count=r.get("request_count") or 0,
            avg_latency_ms=r.get("avg_latency_ms"),
            total_cost_usd=float(r.get("total_cost_usd") or 0),
            hallucination_rate=r.get("hallucination_rate"),
            error_rate=r.get("error_rate"),
        )
        for r in ts_data
    ]

    model_rows = [
        ModelBreakdown(
            model=r.get("model", ""),
            request_count=r.get("request_count") or 0,
            total_cost_usd=float(r.get("total_cost_usd") or 0),
            avg_latency_ms=r.get("avg_latency_ms") or 0,
            hallucination_rate=r.get("hallucination_rate"),
            total_tokens=r.get("total_tokens") or 0,
        )
        for r in models_data
        if r.get("model")
    ]

    return DashboardSummary(
        overview=StatCard(**overview_data),
        trends={k: TrendMetric(**v) for k, v in trends_data.items()},
        timeseries=ts_points,
        models=model_rows,
        as_of=datetime.now().isoformat(),
    )


@router.get("/analytics/cost")
async def get_cost_breakdown(
    request: Request,
    project_id: str = Query(...),
    hours:      int = Query(24 * 30, ge=1),
    group_by:   str = Query("model", pattern="^(model|day)$"),
):
    """Cost breakdown by model or by day — powers the Cost Analytics tab."""
    db = scoped_db(request)
    return await analytics_service.get_cost_breakdown(db, project_id, hours, group_by)


@router.get("/analytics/latency/histogram")
async def get_latency_histogram(
    request: Request,
    project_id: str = Query(...),
    hours:      int = Query(24, ge=1, le=168),
):
    """Latency distribution in fixed buckets for the histogram chart."""
    db = scoped_db(request)
    return await analytics_service.get_latency_histogram(db, project_id, hours)
