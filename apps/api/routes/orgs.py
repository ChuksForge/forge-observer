"""
apps/api/routes/orgs.py

Organization, API key, usage and billing endpoints.

  GET    /org                       current organization, plan, caller's role
  GET    /org/usage                 traces, eval runs and projects against the plan
  GET    /org/api-keys              list keys (never the secret)
  POST   /org/api-keys              create a key (admin). The secret is returned once.
  DELETE /org/api-keys/{id}         revoke a key (admin). Takes effect immediately.
  POST   /billing/checkout          start a Stripe Checkout for a plan (admin)
  POST   /billing/portal            open the Stripe billing portal (admin)
  POST   /billing/webhook           Stripe webhook (signature verified; no auth header)
"""

from __future__ import annotations

import asyncio
import logging
import os
from typing import Literal, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.encoders import jsonable_encoder
from pydantic import BaseModel, ConfigDict, Field

from apps.api.dependencies.auth import AdminDep, require_auth
from apps.api.dependencies.tenancy import Principal, scoped_db
from apps.api.services import org_service as svc
from packages.tenancy import (
    SignatureError, StripeClient, get_plan, plan_from_event, verify_signature)
from packages.tenancy.billing import parse_event

logger = logging.getLogger("forge.api.orgs")

router = APIRouter(dependencies=[Depends(require_auth)])
webhook_router = APIRouter()           # mounted WITHOUT the auth dependency


def _plans(request: Request):
    return request.app.state.plans


class ApiKeyCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    project: str = Field(..., min_length=1, max_length=128, description="project key")
    name: str = Field(..., min_length=1, max_length=128)
    scopes: list[Literal["ingest", "api"]] = Field(default_factory=lambda: ["ingest", "api"], min_length=1)
    expires_in_days: Optional[int] = Field(None, ge=1, le=3650)


@router.get("/org", summary="Current organization")
async def get_org(request: Request, principal: Principal = Depends(require_auth)):
    org = await svc.get_org(scoped_db(request), principal.org_id)
    if org is None:
        raise HTTPException(404, "organization not found")
    plan = get_plan(org["plan"], _plans(request))
    return jsonable_encoder({**org, "role": principal.role, "kind": principal.kind,
                             "limits": {"traces_per_month": plan.traces_per_month,
                                        "eval_runs_per_month": plan.eval_runs_per_month,
                                        "max_projects": plan.max_projects}})


@router.get("/org/usage", summary="Usage against plan limits")
async def usage(request: Request, principal: Principal = Depends(require_auth)):
    db = scoped_db(request)
    org = await svc.get_org(db, principal.org_id)
    plan = get_plan(org["plan"] if org else principal.plan, _plans(request))
    return jsonable_encoder(await svc.usage_snapshot(db, principal.org_id, plan,
                                                     getattr(request.app.state, "usage_meter", None)))


@router.get("/org/api-keys", summary="List API keys")
async def list_keys(request: Request, project: Optional[str] = Query(None, max_length=128),
                    principal: Principal = Depends(require_auth)):
    if principal.kind == "api_key":
        raise HTTPException(403, "API keys cannot list API keys")
    return jsonable_encoder({"keys": await svc.list_api_keys(scoped_db(request), principal.org_id, project)})


@router.post("/org/api-keys", status_code=201, summary="Create an API key")
async def create_key(body: ApiKeyCreate, request: Request, principal: Principal = AdminDep):
    try:
        row, raw = await svc.create_api_key(scoped_db(request), principal.org_id, body.project, body.name,
                                            list(dict.fromkeys(body.scopes)), body.expires_in_days,
                                            principal.user_id)
    except svc.NotFound as exc:
        raise HTTPException(404, str(exc))
    except svc.LimitExceeded as exc:
        raise HTTPException(409, exc.detail)
    return jsonable_encoder({**row, "key": raw,
                             "notice": "Copy this key now. It is stored only as a hash and cannot be shown again."})


@router.delete("/org/api-keys/{key_id}", summary="Revoke an API key")
async def revoke_key(key_id: str, request: Request, principal: Principal = AdminDep):
    try:
        digest = await svc.revoke_api_key(scoped_db(request), principal.org_id, key_id)
    except svc.NotFound as exc:
        raise HTTPException(404, str(exc))
    resolver = getattr(request.app.state, "key_resolver", None)
    if resolver is not None:
        await resolver.invalidate(digest)
    return {"revoked": True}


# ── Billing ───────────────────────────────────────────────────────────────────

def _price_ids() -> dict[str, str]:
    """plan name -> Stripe price id, from configuration."""
    return {p: v for p, v in (("pro", os.getenv("STRIPE_PRICE_PRO")),) if v}


def _stripe() -> StripeClient:
    try:
        return StripeClient(os.getenv("STRIPE_SECRET_KEY", ""))
    except ValueError:
        raise HTTPException(503, "Billing is not configured on this server")


def _app_url() -> str:
    return os.getenv("FORGE_APP_URL", "http://localhost:3000").rstrip("/")


class CheckoutRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    plan: Literal["pro"]


@router.post("/billing/checkout", summary="Start a Stripe Checkout session")
async def checkout(body: CheckoutRequest, request: Request, principal: Principal = AdminDep):
    price = _price_ids().get(body.plan)
    if not price:
        raise HTTPException(400, f"The {body.plan!r} plan is not available for purchase")
    client = _stripe()
    customer = await svc.get_stripe_customer(scoped_db(request), principal.org_id)
    try:
        session = await asyncio.to_thread(
            client.create_checkout_session, principal.org_id, body.plan, price,
            f"{_app_url()}/settings?checkout=success", f"{_app_url()}/settings?checkout=cancelled", customer)
    except RuntimeError as exc:
        logger.error("Stripe checkout failed: %s", exc)
        raise HTTPException(502, "Could not start checkout. Try again shortly.")
    return {"url": session["url"]}


@router.post("/billing/portal", summary="Open the Stripe billing portal")
async def portal(request: Request, principal: Principal = AdminDep):
    customer = await svc.get_stripe_customer(scoped_db(request), principal.org_id)
    if not customer:
        raise HTTPException(400, "This organization has no billing account yet")
    client = _stripe()
    try:
        session = await asyncio.to_thread(client.create_portal_session, customer, f"{_app_url()}/settings")
    except RuntimeError as exc:
        logger.error("Stripe portal failed: %s", exc)
        raise HTTPException(502, "Could not open the billing portal. Try again shortly.")
    return {"url": session["url"]}


@webhook_router.post("/billing/webhook", include_in_schema=False)
async def stripe_webhook(request: Request):
    payload = await request.body()            # raw bytes: the signature covers them exactly
    try:
        verify_signature(payload, request.headers.get("Stripe-Signature", ""),
                         os.getenv("STRIPE_WEBHOOK_SECRET", ""))
        event = parse_event(payload)
    except (SignatureError, ValueError) as exc:
        logger.warning("Rejected Stripe webhook: %s", exc)
        raise HTTPException(400, "invalid webhook")

    change = plan_from_event(event, {v: k for k, v in _price_ids().items()})
    if change is None:
        return {"received": True, "ignored": True}

    outcome, org_id, hashes = await svc.apply_stripe_event_safe(request.app.state.db, event, change)
    if outcome == "unknown_org":
        logger.warning("Stripe event %s matched no organization", event["id"])
        return {"received": True, "ignored": "unknown organization"}
    if hashes and getattr(request.app.state, "key_resolver", None) is not None:
        await request.app.state.key_resolver.invalidate(*hashes)     # plan change applies at once
    return {"received": True, "outcome": outcome}
