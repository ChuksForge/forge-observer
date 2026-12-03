"""tests/ops/test_prodcheck.py: production configuration guard."""

from __future__ import annotations

import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "../.."))

from packages.ops.prodcheck import ConfigError, check_config, enforce

GOOD_API = {
    "FORGE_ENV": "production", "FORGE_AUTH_MODE": "enforced",
    "DATABASE_URL": "postgresql://forge_app:Zk3pQ9vLm2XrT7wB@postgres.railway.internal:5432/forge_obs",
    "REDIS_URL": "redis://default:Xy9aRt3Lq@redis.railway.internal:6379",
    "ALLOWED_ORIGINS": "https://app.forgeobserver.com", "CLERK_ISSUER": "https://clerk.example",
    "CLERK_JWKS_URL": "https://clerk.example/.well-known/jwks.json", "FORGE_APP_URL": "https://app.forgeobserver.com",
    "SENTRY_DSN": "https://k@o.ingest.sentry.io/1", "FORGE_LOG_FORMAT": "json",
}
GOOD_INGEST = {**GOOD_API, "INGEST_ALLOWED_ORIGINS": "https://app.forgeobserver.com", "DATABASE_URL": "postgresql://forge:Zk3pQ9vLm2XrT7wB@postgres.railway.internal:5432/forge_obs"}


def codes(findings, severity=None):
    return {f.code for f in findings if severity is None or f.severity == severity}


def mutate(base, **kw):
    out = dict(base)
    for k, v in kw.items():
        if v is None:
            out.pop(k, None)
        else:
            out[k] = v
    return out


def test_a_correct_production_api_config_has_no_findings():
    assert check_config(GOOD_API, "api") == []


def test_a_correct_production_ingest_config_has_no_findings():
    assert check_config(GOOD_INGEST, "ingest") == []


@pytest.mark.parametrize("env", ["development", "", "test"])
def test_nothing_is_checked_outside_production_and_staging(env):
    assert check_config({"FORGE_ENV": env, "FORGE_AUTH_MODE": "dev"}, "api") == []
    assert check_config({}, "api") == []


def test_staging_is_checked_like_production():
    assert "auth-not-enforced" in codes(check_config(mutate(GOOD_API, FORGE_ENV="staging", FORGE_AUTH_MODE="dev"), "api"))


@pytest.mark.parametrize("change,code", [
    ({"FORGE_AUTH_MODE": "dev"}, "auth-not-enforced"),
    ({"FORGE_AUTH_MODE": None}, "auth-not-enforced"),
    ({"DATABASE_URL": None}, "db-missing"),
    ({"DATABASE_URL": "postgresql://forge_app:forge_app@postgres.railway.internal/forge_obs"}, "db-default-password"),
    ({"DATABASE_URL": "postgresql://forge_app:forge_app@postgres.railway.internal/forge_obs"}, "db-default-password"),
    ({"DATABASE_URL": "postgresql://forge:Zk3pQ9vLm2XrT7wB@postgres.railway.internal/forge_obs"}, "api-privileged-role"),
    ({"DATABASE_URL": "postgresql://postgres:Zk3pQ9vLm2XrT7wB@postgres.railway.internal/forge_obs"}, "api-privileged-role"),
    ({"REDIS_URL": None}, "redis-missing"),
    ({"REDIS_URL": "redis://localhost:6379"}, "redis-localhost"),
    ({"ALLOWED_ORIGINS": None}, "cors-dev-origins"),
    ({"ALLOWED_ORIGINS": "http://localhost:3000"}, "cors-dev-origins"),
    ({"ALLOWED_ORIGINS": "https://app.example.com,*"}, "cors-dev-origins"),
    ({"FORGE_ALLOW_PRIVILEGED_DB": "true"}, "rls-override"),
    ({"FORGE_DEBUG": "1"}, "debug-on"),
    ({"STRIPE_SECRET_KEY": "sk_live_abcdefghijklmnop"}, "stripe-no-webhook-secret"),
])
def test_each_unsafe_api_setting_is_an_error(change, code):
    assert code in codes(check_config(mutate(GOOD_API, **change), "api"), "error")


@pytest.mark.parametrize("change,code", [
    ({"CLERK_ISSUER": None}, "clerk-missing"),
    ({"FORGE_APP_URL": "http://localhost:3000"}, "app-url"),
    ({"SENTRY_DSN": None}, "no-error-tracking"),
    ({"FORGE_LOG_FORMAT": "text"}, "log-format"),
    ({"DATABASE_URL": "postgresql://forge_app:Zk3pQ9vLm2XrT7wB@db.example.com:5432/forge_obs"}, "db-no-tls"),
    ({"REDIS_URL": "redis://default:Xy9aRt3Lq@redis.example.com:6379"}, "redis-no-tls"),
    ({"DATABASE_ADMIN_URL": "postgresql://forge:x@h/db"}, "admin-url-in-runtime"),
    ({"STRIPE_SECRET_KEY": "sk_test_abcdefghijkl", "STRIPE_WEBHOOK_SECRET": "whsec_x"}, "stripe-no-price"),
    ({"STRIPE_SECRET_KEY": "sk_test_abcdefghijkl", "STRIPE_WEBHOOK_SECRET": "whsec_x", "STRIPE_PRICE_PRO": "price_1"}, "stripe-test-key"),
])
def test_softer_problems_are_warnings_not_errors(change, code):
    findings = check_config(mutate(GOOD_API, **change), "api")
    assert code in codes(findings, "warning") and code not in codes(findings, "error")


def test_tls_is_not_demanded_on_the_private_network_but_is_for_public_hosts_with_sslmode():
    ok = mutate(GOOD_API, DATABASE_URL="postgresql://forge_app:Zk3pQ9vLm2XrT7wB@db.example.com:5432/x?sslmode=require")
    assert "db-no-tls" not in codes(check_config(ok, "api"))
    assert "db-no-tls" not in codes(check_config(GOOD_API, "api"))


def test_pooler_style_usernames_with_a_project_suffix_are_accepted_as_the_restricted_role():
    env = mutate(GOOD_API, DATABASE_URL="postgresql://forge_app.abcdefgh:Zk3pQ9vLm2XrT7wB@aws-0.pooler.supabase.com:5432/postgres?sslmode=require")
    assert "api-privileged-role" not in codes(check_config(env, "api"))


def test_ingest_may_use_the_owner_role_but_is_warned_if_it_uses_the_restricted_one():
    assert "api-privileged-role" not in codes(check_config(GOOD_INGEST, "ingest"))
    restricted = mutate(GOOD_INGEST, DATABASE_URL=GOOD_API["DATABASE_URL"])
    assert "ingest-restricted-role" in codes(check_config(restricted, "ingest"), "warning")


def test_worker_does_not_need_cors_clerk_or_auth_mode():
    env = {k: v for k, v in GOOD_INGEST.items() if k not in ("ALLOWED_ORIGINS", "CLERK_ISSUER", "CLERK_JWKS_URL", "FORGE_AUTH_MODE", "FORGE_APP_URL")}
    assert check_config(env, "worker") == []


def test_enforce_raises_listing_every_error_and_never_echoes_secrets():
    env = mutate(GOOD_API, FORGE_AUTH_MODE="dev", REDIS_URL=None)
    with pytest.raises(ConfigError) as exc:
        enforce(env, "api")
    msg = str(exc.value)
    assert "auth-not-enforced" in msg and "redis-missing" in msg
    assert "Zk3pQ9vLm2XrT7wB" not in msg


def test_enforce_passes_warnings_through_without_raising():
    findings = enforce(mutate(GOOD_API, SENTRY_DSN=None), "api")
    assert codes(findings) == {"no-error-tracking"}


def test_the_emergency_skip_flag_downgrades_errors_but_is_itself_reported():
    env = mutate(GOOD_API, FORGE_AUTH_MODE="dev", FORGE_SKIP_CONFIG_CHECK="true")
    findings = enforce(env, "api")
    assert "check-skipped" in codes(findings, "warning") and "auth-not-enforced" in codes(findings, "error")
