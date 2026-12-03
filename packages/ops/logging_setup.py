"""
packages/ops/logging_setup.py

Structured, secret-safe logging and optional Sentry error tracking for every service.

* JSON lines in production (one object per line, ready for Railway's log search); plain text in dev.
* Secrets are redacted from messages, exception text and extra fields: Bearer tokens, API keys
  (fobs_...), Stripe/OpenAI/Anthropic-style keys, JWTs, and passwords inside connection URLs.
  Logging an auth header or a DATABASE_URL by mistake must not leak it.
* A message that is already a JSON object (the request-logging middleware emits those) is merged
  into the record instead of being double-encoded.
* Sentry is optional: set SENTRY_DSN and install sentry-sdk. PII is not sent; events are scrubbed.
"""

from __future__ import annotations

import json
import logging
import os
import re
import sys
from datetime import datetime, timezone
from typing import Any, Mapping, Optional

REDACTED = "[REDACTED]"
_PATTERNS: list[tuple[re.Pattern, str]] = [
    (re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/=\-]{8,}"), f"Bearer {REDACTED}"),
    (re.compile(r"\bfobs_[A-Za-z0-9_\-]{16,}"), f"fobs_{REDACTED}"),
    (re.compile(r"\bsk-(?:ant-|proj-)?[A-Za-z0-9_\-]{16,}"), f"sk-{REDACTED}"),
    (re.compile(r"\b(?:sk|rk|pk)_(?:live|test)_[A-Za-z0-9]{10,}"), REDACTED),
    (re.compile(r"\bwhsec_[A-Za-z0-9]{10,}"), REDACTED),
    (re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}"), REDACTED),
    (re.compile(r"\beyJ[A-Za-z0-9_\-]{8,}\.eyJ[A-Za-z0-9_\-]{8,}\.[A-Za-z0-9_\-]{8,}"), REDACTED),
    (re.compile(r"(?i)((?:postgres(?:ql)?|redis|rediss|amqp|mysql)://[^:/@\s]*:)[^@\s]+(@)"), rf"\1{REDACTED}\2"),
    # The header value is "t=...,v1=...": consume the commas too, and catch bare v1=/v0= signatures.
    (re.compile(r"(?i)(stripe-signature[\"']?\s*[:=]\s*[\"']?)[^\s\"']+"), rf"\1{REDACTED}"),
    (re.compile(r"\bv[01]=[0-9a-f]{16,}"), REDACTED),
]
_SENSITIVE_KEYS = re.compile(r"(?i)(password|passwd|secret|token|authorization|api[_-]?key|cookie|signature|dsn)")
_STD = set(vars(logging.LogRecord("", 0, "", 0, "", (), None)).keys()) | {"message", "asctime", "taskName"}


def redact(text: str) -> str:
    for pat, repl in _PATTERNS:
        text = pat.sub(repl, text)
    return text


def redact_obj(value: Any, key: str = "") -> Any:
    """Redact strings anywhere in a structure; values under sensitive-looking keys are replaced."""
    if key and _SENSITIVE_KEYS.search(key) and value not in (None, "", False):
        return REDACTED
    if isinstance(value, str):
        return redact(value)
    if isinstance(value, Mapping):
        return {str(k): redact_obj(v, str(k)) for k, v in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [redact_obj(v) for v in value]
    return value


class JsonFormatter(logging.Formatter):
    def __init__(self, service: str, environment: str):
        super().__init__()
        self.service, self.environment = service, environment

    def format(self, record: logging.LogRecord) -> str:
        msg = redact(record.getMessage())
        out: dict[str, Any] = {
            "ts": datetime.fromtimestamp(record.created, timezone.utc).isoformat(timespec="milliseconds"),
            "level": record.levelname.lower(), "logger": record.name,
            "service": self.service, "env": self.environment,
        }
        merged = False
        if msg.startswith("{") and msg.endswith("}"):
            try:
                inner = json.loads(msg)
                if isinstance(inner, dict):
                    for k, v in inner.items():
                        out.setdefault(k if k not in out else f"msg_{k}", redact_obj(v, k))
                    merged = True
            except ValueError:
                pass
        if not merged:
            out["message"] = msg
        for k, v in record.__dict__.items():
            if k not in _STD and not k.startswith("_"):
                out[k] = redact_obj(v, k)
        if record.exc_info:
            out["exc"] = redact(self.formatException(record.exc_info))
        return json.dumps(out, default=str, ensure_ascii=False)


def configure_logging(service: str, env: Optional[Mapping[str, str]] = None) -> None:
    """Install one root handler. JSON by default in production/staging, text in development."""
    env = os.environ if env is None else env
    environment = env.get("FORGE_ENV", "development").lower()
    fmt = env.get("FORGE_LOG_FORMAT") or ("json" if environment in ("production", "staging") else "text")
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(JsonFormatter(service, environment) if fmt == "json"
                         else _RedactingTextFormatter("%(asctime)s %(name)s %(levelname)s %(message)s"))
    root = logging.getLogger()
    root.handlers[:] = [handler]
    root.setLevel(env.get("LOG_LEVEL", "INFO").upper())
    for name in ("uvicorn", "uvicorn.error", "uvicorn.access", "celery"):
        lg = logging.getLogger(name)
        lg.handlers[:] = []
        lg.propagate = True


class _RedactingTextFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        return redact(super().format(record))


def _scrub_event(event: dict, hint: Any) -> dict:
    """Sentry before_send: drop auth headers and cookies, redact the rest."""
    req = event.get("request") or {}
    headers = req.get("headers")
    if isinstance(headers, dict):
        req["headers"] = {k: (REDACTED if _SENSITIVE_KEYS.search(k) else v) for k, v in headers.items()}
    req.pop("cookies", None)
    req.pop("data", None)                          # request bodies can hold prompts and PII
    return redact_obj(event)


def init_sentry(service: str, env: Optional[Mapping[str, str]] = None) -> bool:
    """Enable Sentry if SENTRY_DSN is set and sentry-sdk is installed. Never raises."""
    env = os.environ if env is None else env
    dsn = env.get("SENTRY_DSN")
    if not dsn:
        return False
    try:
        import sentry_sdk
    except ImportError:
        logging.getLogger("forge.sentry").warning("SENTRY_DSN is set but sentry-sdk is not installed")
        return False
    try:
        sentry_sdk.init(
            dsn=dsn, environment=env.get("FORGE_ENV", "development"),
            release=env.get("RAILWAY_GIT_COMMIT_SHA") or env.get("GIT_SHA"),
            send_default_pii=False, traces_sample_rate=float(env.get("SENTRY_TRACES_SAMPLE_RATE", "0")),
            before_send=_scrub_event, server_name=service)
        return True
    except Exception as exc:
        logging.getLogger("forge.sentry").warning("Sentry init failed: %s", exc)
        return False
