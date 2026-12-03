"""
apps/api/routes/evals.py

Evaluation API.

  GET  /evals/suites                     list suites for a project
  POST /evals/suites                     create a suite
  GET  /evals/suites/{suite_id}          suite detail
  GET  /evals/runs                       list runs (optionally per suite)
  POST /evals/runs                       trigger a run (Celery, inline fallback)
  GET  /evals/runs/{run_id}              run detail + metrics
  GET  /evals/runs/{run_id}/cases        per-case results
  GET  /evals/runs/{run_id}/regression   regression report vs previous run
"""

from __future__ import annotations

import asyncio
from datetime import datetime
from typing import Optional

from fastapi import APIRouter, HTTPException, Query, Request
from apps.api.dependencies.auth import auth_mode
from apps.api.services import org_service
from packages.tenancy import get_plan
from apps.api.dependencies.tenancy import ensure_project, principal_of, scoped_db
from pydantic import BaseModel, Field

from apps.api.dependencies.tasks import TaskDispatchError, dispatch
from apps.api.services import eval_service

router = APIRouter()


class SuiteCreate(BaseModel):
    project_id: str
    name: str = Field(..., min_length=1, max_length=256)
    description: Optional[str] = None
    dataset_path: Optional[str] = None
    config: dict = Field(default_factory=dict)


class SuiteResponse(BaseModel):
    id: str
    project_id: str
    name: str
    description: Optional[str]
    dataset_path: Optional[str]
    created_at: datetime


class RunTrigger(BaseModel):
    suite_id: str
    project_id: str
    model: Optional[str] = None
    system_prompt: Optional[str] = None
    prompt_version: Optional[str] = None
    tags_filter: Optional[list[str]] = None
    dataset_path: Optional[str] = None


class RunSummary(BaseModel):
    id: str
    suite_id: str
    suite_name: Optional[str]
    project_id: str
    prompt_version: Optional[str]
    status: str
    total_cases: int
    passed_cases: Optional[int]
    metrics: Optional[dict]
    regressions: Optional[list]
    started_at: Optional[datetime]
    completed_at: Optional[datetime]
    created_at: datetime


@router.get("/evals/suites", response_model=list[SuiteResponse])
async def list_suites(request: Request, project_id: str = Query(...)):
    rows = await eval_service.list_suites(scoped_db(request), project_id)
    return [SuiteResponse(**r) for r in rows]


@router.post("/evals/suites", response_model=SuiteResponse, status_code=201)
async def create_suite(payload: SuiteCreate, request: Request):
    await ensure_project(request, payload.project_id)
    row = await eval_service.create_suite(
        scoped_db(request), project_id=payload.project_id, name=payload.name,
        description=payload.description, dataset_path=payload.dataset_path,
        config=payload.config)
    return SuiteResponse(**row)


@router.get("/evals/suites/{suite_id}", response_model=SuiteResponse)
async def get_suite(suite_id: str, request: Request):
    row = await eval_service.get_suite(scoped_db(request), suite_id)
    if not row:
        raise HTTPException(status_code=404, detail=f"Suite {suite_id} not found")
    return SuiteResponse(**row)


@router.get("/evals/runs", response_model=list[RunSummary])
async def list_runs(request: Request, project_id: str = Query(...),
                    suite_id: Optional[str] = Query(None),
                    limit: int = Query(20, ge=1, le=100)):
    rows = await eval_service.list_runs(scoped_db(request), project_id, suite_id, limit)
    return [RunSummary(**r) for r in rows]


@router.post("/evals/runs", status_code=202)
async def trigger_eval_run(payload: RunTrigger, request: Request):
    """Queue an eval run. Falls back to running inline when no Celery broker is reachable."""
    await ensure_project(request, payload.project_id)
    principal = principal_of(request)
    try:
        await org_service.check_eval_quota(scoped_db(request), principal.org_id,
                                           get_plan(principal.plan, request.app.state.plans))
    except org_service.LimitExceeded as exc:
        raise HTTPException(status_code=402, detail=exc.detail)
    suite = await eval_service.get_suite(scoped_db(request), payload.suite_id)
    if not suite:
        raise HTTPException(status_code=404, detail=f"Suite {payload.suite_id} not found")

    kwargs = dict(
        model=payload.model, system_prompt=payload.system_prompt,
        prompt_version=payload.prompt_version, tags_filter=payload.tags_filter,
        dataset_path=payload.dataset_path,
    )
    try:
        task_id = dispatch("forge.run_eval", {"suite_id": payload.suite_id,
                                              "project_id": payload.project_id, **kwargs})
        return {"status": "queued", "task_id": task_id, "suite_id": payload.suite_id,
                "message": "Eval run queued. Poll GET /evals/runs for results."}
    except TaskDispatchError:
        pass            # broker unreachable: run inline if this deployment has the worker code

    if auth_mode() == "enforced":
        # The inline path opens its own connection without an organization scope, which the
        # restricted API role (row-level security) correctly refuses. Use the task queue.
        raise HTTPException(status_code=503, detail="Task queue is unavailable")
    try:
        from apps.worker.tasks.evaluation import _run_eval
    except ImportError:
        raise HTTPException(status_code=503,
                            detail="Task queue is unavailable and inline execution is not "
                                   "supported in this deployment")
    try:
        result = await asyncio.wait_for(
            _run_eval(suite_id=payload.suite_id, project_id=payload.project_id, **kwargs),
            timeout=120)
        return {"status": "completed", **result}
    except Exception as inner:
        raise HTTPException(status_code=500, detail=f"Eval run failed: {inner}")


@router.get("/evals/runs/{run_id}", response_model=RunSummary)
async def get_run(run_id: str, request: Request):
    row = await eval_service.get_run(scoped_db(request), run_id)
    if not row:
        raise HTTPException(status_code=404, detail=f"Run {run_id} not found")
    return RunSummary(**row)


@router.get("/evals/runs/{run_id}/cases")
async def get_run_cases(run_id: str, request: Request, limit: int = Query(200, ge=1, le=1000)):
    rows = await eval_service.get_run_cases(scoped_db(request), run_id, limit)
    return {"run_id": run_id, "cases": rows, "total": len(rows)}


@router.get("/evals/runs/{run_id}/regression")
async def get_regression_report(run_id: str, request: Request):
    report = await eval_service.get_regression_report(scoped_db(request), run_id)
    if "error" in report:
        raise HTTPException(status_code=404, detail=report["error"])
    return report
