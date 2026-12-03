"""
apps/api/routes/projects.py

Projects within the caller's organization.

A project's `key` is the identifier stored on every span, prompt, cache entry and so on. It is
derived from the organization and slug and is globally unique. SDKs set `project=<key>`; the
API key itself is bound to one project, so the server never trusts a client-supplied project.
"""

from __future__ import annotations

from datetime import datetime
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field

from apps.api.dependencies.auth import AdminDep
from apps.api.dependencies.tenancy import Principal, principal_of, scoped_db
from apps.api.services import org_service as svc
from packages.tenancy import get_plan

router = APIRouter()


class ProjectCreate(BaseModel):
    name: str = Field(..., min_length=1, max_length=128)
    slug: str = Field(..., min_length=1, max_length=64, pattern=r"^[a-z0-9\-]+$")
    description: Optional[str] = Field(None, max_length=2000)


class ProjectResponse(BaseModel):
    id: str
    name: str
    slug: str
    key: str
    description: Optional[str]
    created_at: datetime


@router.get("/projects", response_model=list[ProjectResponse])
async def list_projects(request: Request):
    return await svc.list_projects(scoped_db(request), principal_of(request).org_id)


@router.post("/projects", response_model=ProjectResponse, status_code=201)
async def create_project(payload: ProjectCreate, request: Request, principal: Principal = AdminDep):
    db = scoped_db(request)
    org = await svc.get_org(db, principal.org_id)
    if org is None:
        raise HTTPException(status_code=404, detail="organization not found")
    plan = get_plan(org["plan"], request.app.state.plans)
    try:
        return await svc.create_project(db, principal.org_id, org["slug"], plan, payload.name,
                                        payload.slug, payload.description)
    except svc.LimitExceeded as exc:
        raise HTTPException(status_code=402, detail=exc.detail)
    except svc.Conflict as exc:
        raise HTTPException(status_code=409, detail=str(exc))


@router.get("/projects/{slug}", response_model=ProjectResponse)
async def get_project(slug: str, request: Request):
    rows = [p for p in await svc.list_projects(scoped_db(request), principal_of(request).org_id)
            if p["slug"] == slug]
    if not rows:
        raise HTTPException(status_code=404, detail=f"Project '{slug}' not found")
    return rows[0]
