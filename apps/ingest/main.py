"""
apps/ingest/main.py

The ingest service — a dedicated FastAPI app that receives spans from SDKs
and pushes them to the Redis queue.

Why a separate service from the main API?
- Ingest is on the hot path of every LLM call. It must be fast and never go down.
- Main API handles reads (dashboard queries) which have different scaling needs.
- You can scale ingest horizontally without touching the dashboard API.

Contract:
- POST /ingest/spans  → accepts a SpanBatchSchema, returns IngestResponse
- GET  /health        → returns queue health for load balancer checks

Authentication (FORGE_AUTH_MODE):
- dev (default): any non-empty Bearer token is accepted; nothing is metered.
- enforced: the key must be a valid, unexpired, unrevoked fobs_ API key with the "ingest" scope.
  The key decides the project and organization: spans naming a different project are refused
  (403), so a client cannot write into another tenant. Keys resolve through Redis, falling back
  to Postgres, and trace volume is metered against the organization's plan. A free-tier
  organization over its monthly cap gets 429; the SDK drops (does not retry) 4xx responses.
"""

from __future__ import annotations

import logging
import os
from typing import Optional
from contextlib import asynccontextmanager

from fastapi import FastAPI, HTTPException, Depends, Request, status
from fastapi.middleware.cors import CORSMiddleware
from pydantic import ValidationError

import asyncpg
import redis.asyncio as aioredis

from packages.ops.logging_setup import configure_logging, init_sentry
from packages.ops.prodcheck import enforce

from packages.tenancy import KeyRecord, KeyResolver, RedisCache, UsageMeter, count_traces, get_plan, load_plans
from packages.tenancy.mode import auth_mode
from packages.tenancy.pg import make_key_fetch, make_seed

from .validation import SpanBatchSchema, IngestResponse
from .queue_producer import QueueProducer

configure_logging("ingest")
init_sentry("ingest")
logger = logging.getLogger("forge.ingest")

# ── App state ─────────────────────────────────────────────────────────────────

producer: QueueProducer = None  # initialized on startup


@asynccontextmanager
async def lifespan(app: FastAPI):
    global producer
    redis_url = os.getenv("REDIS_URL", "redis://localhost:6379/0")
    enforce(os.environ, "ingest")        # raises ConfigError (and the process exits) on unsafe production config
    producer = QueueProducer(redis_url=redis_url)
    await producer.connect()

    app.state.resolver = app.state.meter = app.state.db = None
    app.state.plans = load_plans()
    redis_client = None
    if auth_mode() == "enforced":
        # Ingest connects as the table owner (trusted, cross-tenant by design); only the API uses
        # the restricted forge_app role.
        app.state.db = await asyncpg.create_pool(
            os.getenv("DATABASE_URL", "postgresql://forge:forge@localhost:5432/forge_obs"),
            min_size=1, max_size=int(os.getenv("INGEST_DB_POOL_MAX", "4")), command_timeout=5)
        redis_client = aioredis.from_url(redis_url, decode_responses=True)
        app.state.resolver = KeyResolver(RedisCache(redis_client), make_key_fetch(app.state.db))
        app.state.meter = UsageMeter(redis_client, seed=make_seed(app.state.db))
    logger.info("Ingest service started (auth mode: %s)", auth_mode())
    yield
    if app.state.db is not None:
        await app.state.db.close()
    if redis_client is not None:
        await redis_client.aclose()
    await producer.disconnect()
    logger.info("Ingest service stopped")


app = FastAPI(
    title="ForgeObserver Ingest API",
    version="0.1.0",
    description="Span ingestion endpoint for the ForgeObserver SDK",
    lifespan=lifespan,
    docs_url="/docs",
    redoc_url=None,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=os.getenv("INGEST_ALLOWED_ORIGINS", "*").split(","),
    allow_credentials=False,      # auth is a Bearer header, not cookies (and "*" forbids credentials)
    allow_methods=["POST", "GET"],
    allow_headers=["Authorization", "Content-Type"],
)


# ── Auth dependency ───────────────────────────────────────────────────────────

async def require_api_key(request: Request) -> Optional[KeyRecord]:
    """
    Validate Authorization: Bearer <key>. Returns the resolved KeyRecord in enforced mode, or
    None in dev mode (where any non-empty token is accepted).
    """
    auth_header = request.headers.get("Authorization", "")
    token = auth_header.removeprefix("Bearer ").strip() if auth_header.startswith("Bearer ") else ""
    if not token:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Missing or invalid Authorization header. Expected: Bearer <api_key>",
            headers={"WWW-Authenticate": "Bearer"},
        )
    if auth_mode() != "enforced":
        return None
    try:
        rec = await request.app.state.resolver.resolve(token)
    except Exception as exc:
        # Postgres unreachable: a 5xx tells the SDK to retry instead of dropping the batch.
        logger.error("API key lookup failed: %s", exc)
        raise HTTPException(status_code=503, detail="Authentication backend unavailable")
    if rec is None:
        raise HTTPException(status_code=401, detail="Invalid, expired or revoked API key",
                            headers={"WWW-Authenticate": "Bearer"})
    if not rec.allows("ingest"):
        raise HTTPException(status_code=403, detail="This API key does not have the 'ingest' scope")
    return rec


# ── Routes ────────────────────────────────────────────────────────────────────

@app.post(
    "/ingest/spans",
    response_model=IngestResponse,
    status_code=200,
    summary="Ingest a batch of spans from the SDK",
)
async def ingest_spans(
    request: Request,
    key: Optional[KeyRecord] = Depends(require_api_key),
) -> IngestResponse:
    """
    Receive a batch of spans from the ForgeObserver SDK.

    This endpoint is on the critical path of every LLM call — it MUST:
    - Return within ~10ms (no database writes here)
    - Never fail with 5xx under normal conditions
    - Validate the payload and push to Redis queue

    The actual database write happens in the Celery worker asynchronously.
    """
    # Parse body manually to give better error messages
    try:
        body = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid JSON body")

    try:
        batch = SpanBatchSchema.model_validate(body)
    except ValidationError as e:
        logger.warning("Span batch validation failed: %s", e.error_count())
        raise HTTPException(
            status_code=422,
            detail={
                "message": "Span validation failed",
                "errors": [
                    {k: str(v) if k == "ctx" else v for k, v in err.items()}
                    for err in e.errors(include_url=False)
                ],
            },
        )

    # Serialize validated spans to dicts for queue
    span_dicts = [span.model_dump(mode="json") for span in batch.spans]

    if key is not None:
        # The key decides the project. A span naming any other project is refused outright, which
        # also makes a misconfigured SDK `project=` setting visible immediately.
        wrong = {s["project_id"] for s in span_dicts if s["project_id"] != key.project_key}
        if wrong:
            raise HTTPException(status_code=403, detail=(
                f"This API key is for project {key.project_key!r}; the batch names "
                f"{sorted(wrong)[:3]}. Set project={key.project_key!r} in forge.init()."))
        n = count_traces(span_dicts)
        try:
            decision = await request.app.state.meter.check_and_incr(
                key.org_id, get_plan(key.plan, request.app.state.plans), n)
        except Exception as exc:
            decision = None               # metering must never cost telemetry: fail open
            logger.error("usage metering unavailable, accepting batch: %s", exc)
        if decision is not None and not decision.allowed:
            raise HTTPException(
                status_code=429,
                detail={"message": f"Monthly trace limit reached ({decision.limit:,} on the {key.plan} plan). "
                                   "Upgrade to keep recording traces.",
                        "limit": decision.limit, "resets_at": decision.resets_at.isoformat()},
                headers={"Retry-After": str(decision.retry_after_seconds)})

    # Push to Redis queue
    accepted, dropped = await producer.push_batch(span_dicts)

    if dropped > 0:
        logger.warning("Dropped %d spans due to queue backpressure", dropped)

    return IngestResponse(
        accepted=accepted,
        rejected=dropped,
        errors=["Queue backpressure — some spans dropped"] if dropped > 0 else [],
    )


@app.get("/health", summary="Health check for load balancers")
async def health_check() -> dict:
    queue_health = await producer.health_check()
    return {
        "status": "ok" if queue_health["status"] == "ok" else "degraded",
        "service": "forge-ingest",
        "version": "0.1.0",
        "queue": queue_health,
    }


@app.get("/health/pipeline", summary="End-to-end pipeline health (for uptime monitors)")
async def pipeline_health():
    """200 when spans are flowing (consumer alive, queue not backed up); 503 otherwise."""
    from fastapi.responses import JSONResponse
    try:
        status_ = await producer.pipeline_status(
            int(os.getenv("FORGE_HEARTBEAT_MAX_AGE_S", "60")), int(os.getenv("FORGE_QUEUE_ALERT_DEPTH", "10000")))
    except Exception as exc:
        return JSONResponse(status_code=503, content={"status": "error", "error": type(exc).__name__})
    return JSONResponse(status_code=200 if status_["status"] == "ok" else 503, content=status_)


@app.get("/health/ready", summary="Readiness probe")
async def readiness() -> dict:
    """Returns 200 only when Redis is reachable."""
    health = await producer.health_check()
    if health["status"] != "ok":
        raise HTTPException(status_code=503, detail="Redis not reachable")
    return {"ready": True}
