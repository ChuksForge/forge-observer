"""
apps/api/routes/prompts.py

Prompt versioning API.

  POST /prompts/register                          register a version (idempotent, content-addressed)
  GET  /prompts?project_id=                       prompts with latest version and usage
  GET  /prompts/{name}/versions?project_id=       version history with lineage and usage
  GET  /prompts/{name}/diff?project_id=&from=&to= semantic diff (labels, ids or "latest")
  GET  /prompts/{name}/compare?project_id=&base=&candidate=&window_hours=&min_samples=
                                                  metric deltas with significance
  GET  /prompt-versions/{id}                      one version, including content
  GET  /prompt-versions/{id}/traces               traces that used it

Note: per-project authorisation is provided by the tenancy layer (see docs/runbooks/tenancy.md).
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from apps.api.dependencies.tenancy import ensure_project, principal_of, scoped_db
from fastapi.encoders import jsonable_encoder
from pydantic import BaseModel, ConfigDict, Field

from apps.api.dependencies.auth import require_auth
from apps.api.services import prompt_service
from packages.versioning import compare_versions, diff_prompts
from packages.versioning.diff import load_default_embedder
from packages.versioning.registry import PromptNameError

router = APIRouter(dependencies=[Depends(require_auth)])

svc = prompt_service


class RegisterRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    project_id: str = Field(..., min_length=1, max_length=128)
    name: str
    content: str
    version: Optional[str] = None
    parent_version: Optional[str] = None
    description: Optional[str] = Field(default=None, max_length=2000)
    metadata: dict = Field(default_factory=dict)


def _pool(request: Request):
    return scoped_db(request)


async def _resolve_or_404(pool, project_id: str, name: str, ref: str, role: str) -> str:
    found = await svc.resolve_ref(pool, project_id, name, ref)
    if not found:
        raise HTTPException(404, f"{role} version {ref!r} of prompt {name!r} not found")
    return found


@router.post("/prompts/register", summary="Register a prompt version")
async def register_prompt(payload: RegisterRequest, request: Request):
    await ensure_project(request, payload.project_id)
    try:
        row, created = await svc.register_version(
            _pool(request), payload.project_id, payload.name, payload.content,
            version=payload.version, parent_version=payload.parent_version,
            description=payload.description, metadata=payload.metadata)
    except (PromptNameError, ValueError) as exc:
        raise HTTPException(422, str(exc))
    except svc.PromptConflict as exc:
        raise HTTPException(409, str(exc))
    except svc.PromptRefError as exc:
        raise HTTPException(422, str(exc))
    return jsonable_encoder({"created": created, **row})


@router.get("/prompts", summary="List prompts in a project")
async def list_prompts(request: Request, project_id: str = Query(..., min_length=1)):
    return jsonable_encoder({"prompts": await svc.list_prompts(_pool(request), project_id)})


@router.get("/prompts/{name}/versions", summary="Version history and lineage")
async def list_versions(name: str, request: Request, project_id: str = Query(..., min_length=1)):
    versions = await svc.list_versions(_pool(request), project_id, name)
    if not versions:
        raise HTTPException(404, f"prompt {name!r} not found")
    return jsonable_encoder({"name": name, "versions": versions})


@router.get("/prompts/{name}/diff", summary="Semantic diff between two versions")
async def diff_versions(
    name: str, request: Request,
    project_id: str = Query(..., min_length=1),
    from_: str = Query(..., alias="from", description="version label, id or 'latest'"),
    to: str = Query(..., description="version label, id or 'latest'"),
):
    pool = _pool(request)
    from_id = await _resolve_or_404(pool, project_id, name, from_, "from")
    to_id = await _resolve_or_404(pool, project_id, name, to, "to")
    old = await svc.get_content(pool, from_id)
    new = await svc.get_content(pool, to_id)
    result = diff_prompts(old, new, embed_fn=load_default_embedder())
    return jsonable_encoder({"name": name, "from": from_id, "to": to_id, **result})


@router.get("/prompts/{name}/compare", summary="Metric deltas between two versions")
async def compare(
    name: str, request: Request,
    project_id: str = Query(..., min_length=1),
    base: str = Query(..., description="baseline version label, id or 'latest'"),
    candidate: str = Query(..., description="candidate version label, id or 'latest'"),
    window_hours: Optional[int] = Query(None, ge=1, le=24 * 365,
                                        description="only count traces from the last N hours"),
    min_samples: int = Query(30, ge=2, le=100_000),
):
    pool = _pool(request)
    base_id = await _resolve_or_404(pool, project_id, name, base, "base")
    cand_id = await _resolve_or_404(pool, project_id, name, candidate, "candidate")
    since = (datetime.now(timezone.utc) - timedelta(hours=window_hours)) if window_hours else None

    stats = await svc.version_stats(pool, project_id, [base_id, cand_id], since)
    base_meta = await svc.get_version(pool, base_id, include_content=False)
    cand_meta = await svc.get_version(pool, cand_id, include_content=False)

    result = compare_versions(stats.get(base_id, {}), stats.get(cand_id, {}),
                              base_label=base_meta["version"], cand_label=cand_meta["version"],
                              min_samples=min_samples)
    return jsonable_encoder({"name": name, "base_id": base_id, "candidate_id": cand_id,
                             "window_hours": window_hours, **result})


@router.get("/prompt-versions/{version_id}", summary="One prompt version, with content")
async def get_version(version_id: str, request: Request):
    row = await svc.get_version(_pool(request), version_id)
    if not row:
        raise HTTPException(404, "prompt version not found")
    return jsonable_encoder(row)


@router.get("/prompt-versions/{version_id}/traces", summary="Traces that used this version")
async def version_traces(version_id: str, request: Request,
                         limit: int = Query(50, ge=1, le=200), offset: int = Query(0, ge=0)):
    pool = _pool(request)
    row = await svc.get_version(pool, version_id, include_content=False)
    if not row:
        raise HTTPException(404, "prompt version not found")
    traces = await svc.version_traces(pool, row["project_id"], row["id"], limit, offset)
    return jsonable_encoder({"version_id": row["id"], "name": row["name"],
                             "version": row["version"], "traces": traces,
                             "limit": limit, "offset": offset})
