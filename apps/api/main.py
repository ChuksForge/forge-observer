"""
apps/api/main.py

Main ForgeObserver API — powers the dashboard frontend.

Handles reads: traces, analytics, evals, alerts, projects, prompt versions.
Writes only happen through the ingest service (spans) or direct user actions
(creating alert rules, uploading eval datasets).
"""

from __future__ import annotations

import logging
import logging.config
import os
from contextlib import asynccontextmanager

import asyncpg
from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from pathlib import Path
from typing import Optional

from packages.ops.logging_setup import configure_logging, init_sentry
from packages.ops.migrations import latest_version
from packages.ops.prodcheck import enforce
from packages.tenancy import ClerkVerifier, KeyResolver, RedisCache, UsageMeter, load_plans
from packages.tenancy.pg import MemoryCache, make_key_fetch, make_seed

from .routes import traces, analytics, projects, evals, alerts, prompts, cache, guardrails, orgs
from .dependencies.auth import AuthDep, auth_mode
from .dependencies.tenancy import rls_problems
from .middleware.logging import RequestLoggingMiddleware
from .middleware.errors import ErrorHandlingMiddleware

# ── Logging config ────────────────────────────────────────────
configure_logging("api")         # JSON + secret redaction in production, plain text in dev
init_sentry("api")               # no-op unless SENTRY_DSN is set
logger = logging.getLogger("forge.api")

# The newest migration this build expects. Readiness stays red until the database has it, so a new
# API version never takes traffic ahead of its schema (deploys across services run in parallel).
_SEED_DIR = Path(os.getenv("FORGE_MIGRATIONS_DIR", Path(__file__).resolve().parents[2] / "data" / "seed"))
try:
    EXPECTED_SCHEMA: Optional[str] = latest_version(_SEED_DIR)
except Exception:                # migrations not bundled in this image: skip the gate
    EXPECTED_SCHEMA = None

DATABASE_URL = os.getenv("DATABASE_URL", "postgresql://forge:forge@localhost:5432/forge_obs")

# ── DB pool singleton ─────────────────────────────────────────

@asynccontextmanager
async def lifespan(app: FastAPI):
    enforce(os.environ, "api")           # raises ConfigError (and the process exits) on unsafe production config
    db_pool = await asyncpg.create_pool(
        DATABASE_URL,
        min_size=2,
        max_size=20,
        command_timeout=30,
    )
    app.state.db = db_pool
    app.state.plans = load_plans()
    app.state.key_resolver = None
    app.state.usage_meter = None
    app.state.clerk = None
    redis_client = None

    if auth_mode() == "enforced":
        problems = await rls_problems(db_pool)
        if problems and os.getenv("FORGE_ALLOW_PRIVILEGED_DB", "false").lower() != "true":
            await db_pool.close()
            raise RuntimeError(
                "FORGE_AUTH_MODE=enforced but row-level security would not isolate tenants: "
                + "; ".join(problems) + ". Point DATABASE_URL at the forge_app role (make db-app-role). "
                "Set FORGE_ALLOW_PRIVILEGED_DB=true only if you accept cross-tenant risk.")
        if problems:
            logger.error("RLS is NOT protecting tenants (override active): %s", "; ".join(problems))

        redis_url = os.getenv("REDIS_URL")
        if redis_url:
            import redis.asyncio as aioredis
            redis_client = aioredis.from_url(redis_url, decode_responses=True)
            cache = RedisCache(redis_client)
            app.state.usage_meter = UsageMeter(redis_client, seed=make_seed(db_pool))
        else:
            logger.warning("REDIS_URL not set: API key cache is per-process, so a revoked key may stay "
                           "valid in other API processes for up to 5 minutes")
            cache = MemoryCache()
        app.state.key_resolver = KeyResolver(cache, make_key_fetch(db_pool))

        jwks, issuer = os.getenv("CLERK_JWKS_URL"), os.getenv("CLERK_ISSUER")
        if jwks and issuer:
            try:
                app.state.clerk = ClerkVerifier(
                    jwks, issuer, [p for p in os.getenv("CLERK_AUTHORIZED_PARTIES", "").split(",") if p])
            except ImportError:
                logger.error("CLERK_JWKS_URL is set but PyJWT is not installed (pip install 'PyJWT[crypto]')")
        else:
            logger.warning("CLERK_JWKS_URL / CLERK_ISSUER not set: only API keys can authenticate")

    logger.info("Main API started: DB pool ready (min=2 max=20), auth mode=%s", auth_mode())
    yield
    if redis_client is not None:
        await redis_client.aclose()
    await db_pool.close()
    logger.info("Main API stopped — DB pool closed")


app = FastAPI(
    title="ForgeObserver API",
    version="0.1.0",
    description="Dashboard API for the ForgeObserver LLM observability platform",
    lifespan=lifespan,
    docs_url="/docs",
    redoc_url="/redoc",
)

# ── Middleware (order matters — outermost first) ──────────────
# ErrorHandlingMiddleware must be outermost so it catches errors from all layers
app.add_middleware(ErrorHandlingMiddleware)
app.add_middleware(RequestLoggingMiddleware)
app.add_middleware(
    CORSMiddleware,
    allow_origins=os.getenv("ALLOWED_ORIGINS", "http://localhost:3000,http://localhost:5173").split(","),
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# ── Routers ───────────────────────────────────────────────────
app.include_router(traces.router,    prefix="/api/v1", tags=["Traces"], dependencies=[AuthDep])
app.include_router(analytics.router, prefix="/api/v1", tags=["Analytics"], dependencies=[AuthDep])
app.include_router(projects.router,  prefix="/api/v1", tags=["Projects"], dependencies=[AuthDep])
app.include_router(evals.router,     prefix="/api/v1", tags=["Evaluations"], dependencies=[AuthDep])
app.include_router(alerts.router,    prefix="/api/v1", tags=["Alerts"], dependencies=[AuthDep])
app.include_router(prompts.router,   prefix="/api/v1", tags=["Prompts"], dependencies=[AuthDep])
app.include_router(cache.router,     prefix="/api/v1", tags=["Cache"], dependencies=[AuthDep])
app.include_router(guardrails.router, prefix="/api/v1", tags=["Guardrails"], dependencies=[AuthDep])
app.include_router(orgs.router,       prefix="/api/v1", tags=["Organization"])        # authenticates itself
app.include_router(orgs.webhook_router, prefix="/api/v1", tags=["Billing"])           # Stripe signature, no bearer


@app.exception_handler(asyncpg.exceptions.InsufficientPrivilegeError)
async def rls_violation(request: Request, exc: Exception):
    """A write that row-level security refused (for example a project of another organization)."""
    logger.warning("RLS refused a statement: %s", exc)
    return JSONResponse(status_code=403, content={"detail": "forbidden"})


# ── Health endpoints ──────────────────────────────────────────

@app.get("/health", tags=["Health"], summary="Liveness probe")
async def health(request: Request):
    """Returns 200 if the API process is alive. Does not check dependencies."""
    return {"status": "ok", "service": "forge-api", "version": "0.1.0"}


@app.get("/health/ready", tags=["Health"], summary="Readiness probe")
async def readiness(request: Request):
    """Returns 200 only when Postgres is reachable. Used by load balancers."""
    schema = "skipped"
    try:
        async with request.app.state.db.acquire() as conn:
            await conn.fetchval("SELECT 1")
            if EXPECTED_SCHEMA and os.getenv("FORGE_ENV", "development").lower() in ("production", "staging"):
                try:
                    applied = await conn.fetchval("SELECT forge_schema_applied($1)", EXPECTED_SCHEMA)
                except Exception:            # function missing: migration 009 itself is still pending
                    applied = False
                schema = "ok" if applied else "pending_migrations"
        db_ok = True
    except Exception as exc:
        logger.warning("Readiness check failed: %s", exc)
        db_ok = False

    if not db_ok:
        return JSONResponse(status_code=503, content={"status": "not_ready", "db": "unreachable"})
    if schema == "pending_migrations":
        return JSONResponse(status_code=503, content={"status": "not_ready", "db": "ok", "schema": schema,
                                                       "expected": EXPECTED_SCHEMA})
    return {"status": "ready", "db": "ok", "schema": schema}


@app.get("/", include_in_schema=False)
async def root():
    return {"service": "ForgeObserver API", "docs": "/docs"}
