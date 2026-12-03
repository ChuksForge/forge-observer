"""
packages/ops/prodcheck.py

Refuse to start a production service with insecure or incomplete configuration.

When FORGE_ENV is "production" or "staging", `check_config()` returns findings and `enforce()` raises
ConfigError if any is an error. In development nothing is checked. Findings never contain secret
values (database passwords are not echoed).

The checks encode lessons from earlier phases: the API must connect as the restricted role (row-level
security), authentication must be enforced, defaults like forge:forge must not survive, and a Stripe
key without a webhook secret would silently never upgrade anyone.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Mapping, Optional
from urllib.parse import parse_qs, urlsplit

logger = logging.getLogger("forge.config")

PROD_ENVS = {"production", "staging"}
DEFAULT_PASSWORDS = {"forge", "forge_app", "password", "postgres", "changeme", ""}


class ConfigError(RuntimeError):
    """Startup refused: configuration is unsafe for this environment."""


@dataclass(frozen=True)
class Finding:
    severity: str            # "error" | "warning"
    code: str
    message: str

    def __str__(self) -> str:
        return f"[{self.severity}] {self.code}: {self.message}"


def _truthy(v: Optional[str]) -> bool:
    return (v or "").strip().lower() in ("1", "true", "yes", "on")


def _is_internal(host: str) -> bool:
    """Private-network hosts where TLS is not expected (Railway internal, localhost, compose names)."""
    return (host.endswith(".railway.internal") or host in ("localhost", "127.0.0.1", "::1")
            or "." not in host)


def _db(url: str):
    u = urlsplit(url)
    return u.username or "", u.password or "", u.hostname or "", parse_qs(u.query)


def check_config(env: Mapping[str, str], service: str) -> list[Finding]:
    """`service` is one of: api, ingest, worker, beat."""
    if env.get("FORGE_ENV", "development").lower() not in PROD_ENVS:
        return []
    out: list[Finding] = []
    err = lambda code, msg: out.append(Finding("error", code, msg))       # noqa: E731
    warn = lambda code, msg: out.append(Finding("warning", code, msg))    # noqa: E731

    if service in ("api", "ingest") and env.get("FORGE_AUTH_MODE", "").lower() != "enforced":
        err("auth-not-enforced", "FORGE_AUTH_MODE must be 'enforced' in production (it defaults to open dev mode)")
    if _truthy(env.get("FORGE_ALLOW_PRIVILEGED_DB")):
        err("rls-override", "FORGE_ALLOW_PRIVILEGED_DB=true disables the row-level-security startup guard")
    if _truthy(env.get("FORGE_DEBUG")) or _truthy(env.get("DEBUG")):
        err("debug-on", "debug mode must be off in production")
    if _truthy(env.get("FORGE_SKIP_CONFIG_CHECK")):
        warn("check-skipped", "FORGE_SKIP_CONFIG_CHECK is set; startup checks are bypassed")

    # ── database ──
    url = env.get("DATABASE_URL", "")
    if not url:
        err("db-missing", "DATABASE_URL is not set (the code would fall back to localhost)")
    else:
        user, password, host, query = _db(url)
        if password.lower() in DEFAULT_PASSWORDS or password.lower() == user.lower():
            err("db-default-password", "DATABASE_URL uses a default or guessable password")
        if service == "api" and user not in ("forge_app",) and not user.startswith("forge_app."):
            err("api-privileged-role", f"the API must connect as the restricted forge_app role, not {user!r} "
                                       "(row-level security does not apply to owners or superusers)")
        if service == "ingest" and user.startswith("forge_app"):
            warn("ingest-restricted-role", "ingest should connect as the table owner; with forge_app, usage "
                                           "seeding cannot read usage_monthly and limits may be lenient after a Redis loss")
        if not _is_internal(host) and (query.get("sslmode", [""])[0] not in ("require", "verify-ca", "verify-full")):
            warn("db-no-tls", f"database host {host!r} is not on a private network but the URL has no sslmode=require")

    if service in ("api", "ingest") and env.get("DATABASE_ADMIN_URL"):
        warn("admin-url-in-runtime", "DATABASE_ADMIN_URL (owner credentials) is present on this service; keep it "
                                     "only where migrations run")

    # ── redis ──
    redis = env.get("REDIS_URL", "")
    if not redis:
        err("redis-missing", "REDIS_URL is not set")
    else:
        rh = urlsplit(redis)
        if rh.hostname in ("localhost", "127.0.0.1"):
            err("redis-localhost", "REDIS_URL points at localhost")
        elif not _is_internal(rh.hostname or "") and rh.scheme != "rediss":
            warn("redis-no-tls", "REDIS_URL crosses a public network without TLS (use rediss://)")

    # ── per service ──
    if service == "api":
        origins = env.get("ALLOWED_ORIGINS", "")
        if not origins or any("localhost" in o or o.strip() == "*" for o in origins.split(",")):
            err("cors-dev-origins", "ALLOWED_ORIGINS must list your real dashboard origin(s), not localhost or *")
        if not (env.get("CLERK_ISSUER") and env.get("CLERK_JWKS_URL")):
            warn("clerk-missing", "Clerk is not configured: dashboard sign-in will not work (API keys still do)")
        if not env.get("FORGE_APP_URL") or "localhost" in env.get("FORGE_APP_URL", ""):
            warn("app-url", "FORGE_APP_URL is unset or localhost: Stripe return URLs will be wrong")
    if service == "ingest" and env.get("INGEST_ALLOWED_ORIGINS", "*").strip() == "*":
        warn("ingest-cors", "INGEST_ALLOWED_ORIGINS is '*'; fine for server SDKs, tighten if a browser SDK is used")

    if env.get("STRIPE_SECRET_KEY"):
        if not env.get("STRIPE_WEBHOOK_SECRET"):
            err("stripe-no-webhook-secret", "STRIPE_SECRET_KEY is set without STRIPE_WEBHOOK_SECRET: "
                                            "upgrades would never be applied")
        if not env.get("STRIPE_PRICE_PRO"):
            warn("stripe-no-price", "STRIPE_PRICE_PRO is not set: checkout will refuse to start")
        if env["STRIPE_SECRET_KEY"].startswith("sk_test_") and env.get("FORGE_ENV", "").lower() == "production":
            warn("stripe-test-key", "a Stripe TEST key is configured in production")

    if not env.get("SENTRY_DSN"):
        warn("no-error-tracking", "SENTRY_DSN is not set: unhandled errors will only appear in logs")
    if env.get("FORGE_LOG_FORMAT", "json").lower() != "json":
        warn("log-format", "FORGE_LOG_FORMAT is not 'json': logs will not be machine-parseable")
    return out


def enforce(env: Mapping[str, str], service: str, log=logger) -> list[Finding]:
    """Log findings and raise ConfigError on errors. Returns the findings (warnings included)."""
    findings = check_config(env, service)
    for f in findings:
        (log.error if f.severity == "error" else log.warning)("config: %s", f)
    errors = [f for f in findings if f.severity == "error"]
    if errors and not _truthy(env.get("FORGE_SKIP_CONFIG_CHECK")):
        raise ConfigError(f"{service}: refusing to start in {env.get('FORGE_ENV')} with unsafe configuration:\n  "
                          + "\n  ".join(str(f) for f in errors))
    return findings
