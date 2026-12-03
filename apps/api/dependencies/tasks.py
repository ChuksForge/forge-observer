"""
apps/api/dependencies/tasks.py

Queue background tasks by NAME, without importing worker code.

The API image does not contain apps/worker, so routes cannot import Celery task objects.
A minimal Celery client publishes to the same broker; the worker process consumes by name.
Dispatch fails fast (no connection retries) so a request never hangs on a dead broker.
"""

from __future__ import annotations

import os
from functools import lru_cache


class TaskDispatchError(RuntimeError):
    """The task could not be queued (broker unreachable or misconfigured)."""


@lru_cache(maxsize=1)
def _client():
    from celery import Celery
    app = Celery("forge_api_client", broker=os.getenv("REDIS_URL", "redis://localhost:6379/0"))
    app.conf.update(task_serializer="json", accept_content=["json"],
                    broker_connection_timeout=3, broker_connection_retry_on_startup=False)
    return app


def dispatch(task_name: str, kwargs: dict | None = None) -> str:
    """Queue `task_name` with kwargs and return the task id."""
    try:
        return _client().send_task(task_name, kwargs=kwargs or {}, retry=False).id
    except Exception as exc:
        raise TaskDispatchError(f"could not queue {task_name}: {type(exc).__name__}") from exc
