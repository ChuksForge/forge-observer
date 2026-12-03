"""tests/ops/test_logging.py: secret redaction, JSON formatting, Sentry scrubbing."""

from __future__ import annotations

import io
import json
import logging
import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "../.."))

from packages.ops import logging_setup as ls
from packages.ops.logging_setup import JsonFormatter, configure_logging, init_sentry, redact, redact_obj

SECRETS = {
    "bearer": "Authorization: Bearer abcDEF123456789xyz",
    "forge key": "key=fobs_Ab3dEf6hIj9kLm2nOp5qRs8tUv1wXy4zA7bC0dEf",
    "anthropic": "using sk-ant-api03-AbCdEfGhIjKlMnOpQrStUv",
    "openai": "sk-proj-AbCdEfGhIjKlMnOpQrStUvWx",
    "stripe live": "sk_live_51AbCdEfGhIjKlMn",
    "stripe webhook": "whsec_AbCdEfGhIjKlMnOpQr",
    "github": "ghp_AbCdEfGhIjKlMnOpQrStUvWxYz012345",
    "jwt": "eyJhbGciOiJSUzI1NiJ9.eyJzdWIiOiJ1c2VyXzEifQ.AbCdEfGhIjKlMn",
    "db url": "postgresql://forge_app:Zk3pQ9vLm2XrT7wB@postgres.railway.internal:5432/forge_obs",
    "redis url": "redis://default:Xy9aRt3Lq@redis.railway.internal:6379",
    "stripe sig": "Stripe-Signature: t=1,v1=deadbeefdeadbeef",
}


@pytest.mark.parametrize("name", list(SECRETS))
def test_each_secret_type_is_redacted(name):
    text = SECRETS[name]
    out = redact(f"request failed: {text} (retrying)")
    secret_part = {"bearer": "abcDEF123456789xyz", "db url": "Zk3pQ9vLm2XrT7wB", "redis url": "Xy9aRt3Lq",
                   "stripe sig": "deadbeefdeadbeef"}.get(name, text.split()[-1].split("=")[-1])
    assert secret_part not in out and "REDACTED" in out and "request failed" in out and "(retrying)" in out


def test_connection_urls_keep_user_and_host_for_debugging():
    out = redact("connect to postgresql://forge_app:hunter2hunter2@db.internal:5432/x")
    assert "forge_app" in out and "db.internal" in out and "hunter2" not in out


def test_ordinary_text_is_untouched():
    for s in ["GET /api/v1/prompts 200 12ms", "span 3f9c trace a1b2 model claude-sonnet-4", "free plan limit 10000",
              "skipped sk-short", "project=acme_chat key prefix fobs_Ab3dEf6"]:
        assert redact(s) == s


def test_sensitive_field_names_are_redacted_whatever_their_value():
    out = redact_obj({"user": "u1", "password": "x", "api_key": "k", "Authorization": "Basic abc",
                      "nested": {"token": "t", "ok": 1}, "list": ["fine", "Bearer abcdefgh12345"]})
    assert out["user"] == "u1" and out["password"] == "[REDACTED]" and out["api_key"] == "[REDACTED]"
    assert out["Authorization"] == "[REDACTED]" and out["nested"] == {"token": "[REDACTED]", "ok": 1}
    assert "abcdefgh12345" not in json.dumps(out)


def make_record(msg, level=logging.INFO, exc=None, **extra):
    r = logging.LogRecord("forge.test", level, __file__, 1, msg, (), exc)
    for k, v in extra.items():
        setattr(r, k, v)
    return r


def fmt(record):
    return json.loads(JsonFormatter("api", "production").format(record))


def test_json_line_has_standard_fields():
    d = fmt(make_record("hello"))
    assert d["level"] == "info" and d["logger"] == "forge.test" and d["message"] == "hello"
    assert d["service"] == "api" and d["env"] == "production" and d["ts"].endswith("+00:00")


def test_a_message_that_is_already_json_is_merged_not_double_encoded():
    d = fmt(make_record(json.dumps({"method": "GET", "path": "/x", "status": 200, "duration_ms": 12})))
    assert d["method"] == "GET" and d["status"] == 200 and "message" not in d


def test_merged_json_cannot_overwrite_core_fields_and_is_redacted():
    d = fmt(make_record(json.dumps({"level": "debug", "service": "evil", "authorization": "Bearer abcdefgh12345"})))
    assert d["level"] == "info" and d["service"] == "api" and d["msg_level"] == "debug"
    assert d["authorization"] == "[REDACTED]"


def test_exception_text_and_extras_are_redacted():
    try:
        raise RuntimeError("could not connect to postgresql://forge:Sup3rS3cretPw@db:5432/x")
    except RuntimeError:
        d = fmt(make_record("failed", logging.ERROR, exc=sys.exc_info(), request_id="r1", api_key="fobs_Ab3dEf6hIj9kLm2nOp5qRs8t"))
    assert "Sup3rS3cretPw" not in json.dumps(d) and d["request_id"] == "r1" and d["api_key"] == "[REDACTED]"
    assert "RuntimeError" in d["exc"]


def test_non_json_serialisable_extras_do_not_break_logging():
    assert fmt(make_record("x", obj=object()))["message"] == "x"


def _configure(env):
    stream = io.StringIO()
    configure_logging("api", env)
    root = logging.getLogger()
    root.handlers[0].setStream(stream)
    return root, stream


def test_production_defaults_to_json_and_development_to_text():
    root, stream = _configure({"FORGE_ENV": "production"})
    logging.getLogger("forge.x").info("hi Bearer abcdefgh12345")
    line = stream.getvalue().strip()
    assert json.loads(line)["message"] == "hi Bearer [REDACTED]"
    root, stream = _configure({"FORGE_ENV": "development"})
    logging.getLogger("forge.x").info("plain")
    assert "plain" in stream.getvalue() and not stream.getvalue().strip().startswith("{")


def test_text_mode_also_redacts_and_log_level_is_honoured():
    root, stream = _configure({"FORGE_LOG_FORMAT": "text", "LOG_LEVEL": "warning"})
    logging.getLogger("forge.x").info("dropped")
    logging.getLogger("forge.x").warning("kept redis://:pw12345678@h:6379")
    out = stream.getvalue()
    assert "dropped" not in out and "kept" in out and "pw12345678" not in out


def test_uvicorn_loggers_are_routed_through_the_root_handler():
    _configure({"FORGE_ENV": "production"})
    for name in ("uvicorn", "uvicorn.access"):
        assert logging.getLogger(name).handlers == [] and logging.getLogger(name).propagate


def test_sentry_is_a_noop_without_dsn_and_never_raises_without_the_sdk():
    assert init_sentry("api", {}) is False
    assert init_sentry("api", {"SENTRY_DSN": "https://k@o.ingest.sentry.io/1"}) in (True, False)


def test_sentry_events_are_scrubbed_of_auth_headers_cookies_and_bodies():
    event = {"request": {"headers": {"Authorization": "Bearer abcdefgh12345", "Cookie": "s=1", "Accept": "json"},
                         "cookies": {"s": "1"}, "data": {"prompt": "my secret prompt"}},
             "message": "boom at postgresql://forge:Sup3rS3cretPw@db/x"}
    out = ls._scrub_event(event, None)
    assert out["request"]["headers"]["Authorization"] == "[REDACTED]" and out["request"]["headers"]["Accept"] == "json"
    assert "cookies" not in out["request"] and "data" not in out["request"]
    assert "Sup3rS3cretPw" not in json.dumps(out)
