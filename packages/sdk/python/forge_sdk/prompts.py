"""
forge_sdk/prompts.py

Prompt versioning for the SDK.

    pv = forge.prompt("support-bot", "You are a support agent. Answer in {language}.")

    @forge.trace(prompt_version=pv)          # tag one function's spans
    def answer(question): ...

    with forge.use_prompt(pv):               # or tag everything inside the block,
        client.messages.create(...)          # including auto-instrumented provider calls

`forge.prompt()` never blocks and never raises:
  * the version id is computed locally (content-addressed UUIDv5), so spans can be tagged
    immediately;
  * registration is sent to the ForgeObserver API from a background thread, with retries,
    once per process per version.

Keep `content_hash` / `version_id` identical to packages/versioning/registry.py (the server
recomputes the id). tests/versioning/test_sdk_prompts.py asserts parity.
"""

from __future__ import annotations

import atexit
import hashlib
import logging
import queue
import re
import threading
import time
import uuid
from dataclasses import dataclass, field
from typing import Optional

logger = logging.getLogger("forge.prompts")

PROMPT_NAMESPACE = uuid.UUID("6f0e5c1a-3b7d-5e2a-9c41-0d6b8a7f2e10")   # never change
_VAR_RE = re.compile(r"\{\{\s*([A-Za-z_][A-Za-z0-9_.]*)\s*\}\}"
                     r"|\$\{\s*([A-Za-z_][A-Za-z0-9_.]*)\s*\}"
                     r"|(?<![{$])\{([A-Za-z_][A-Za-z0-9_]*)\}(?!\})")


def _normalize(content: str) -> str:
    return content.replace("\r\n", "\n").replace("\r", "\n").rstrip()


def content_hash(content: str) -> str:
    return hashlib.sha256(_normalize(content).encode("utf-8")).hexdigest()


def version_id(project_id: str, name: str, chash: str) -> str:
    return str(uuid.uuid5(PROMPT_NAMESPACE, f"{project_id}\x00{name}\x00{chash}"))


@dataclass(frozen=True)
class PromptVersion:
    """A registered (or registering) prompt version. `str(pv)` is the id used to tag spans."""

    id: str
    project: str
    name: str
    content: str
    content_hash: str
    version: Optional[str] = None            # requested label; the server assigns one if None
    meta: dict = field(default_factory=dict, compare=False, hash=False)

    def __str__(self) -> str:
        return self.id

    def render(self, **values) -> str:
        """Fill {{var}}, ${var} and {var} placeholders. Raises KeyError for a missing value."""
        def sub(m: re.Match) -> str:
            key = next(g for g in m.groups() if g)
            if key not in values:
                raise KeyError(f"missing value for prompt variable {key!r}")
            return str(values[key])
        return _VAR_RE.sub(sub, self.content)


class PromptRegistrar:
    """Background, best-effort registration. Safe to call from hot paths."""

    def __init__(self, api_url: str, api_key: str, enabled: bool = True,
                 max_retries: int = 5, timeout_secs: float = 5.0, queue_size: int = 1000):
        self.api_url = api_url.rstrip("/")
        self.api_key = api_key
        self.enabled = enabled
        self.max_retries = max_retries
        self.timeout_secs = timeout_secs
        self._q: queue.Queue = queue.Queue(maxsize=queue_size)
        self._seen: set[str] = set()
        self._lock = threading.Lock()
        self._thread: Optional[threading.Thread] = None
        if enabled:
            atexit.register(self.flush, 3.0)

    def register(self, pv: PromptVersion, parent_version: Optional[str] = None,
                 description: Optional[str] = None) -> None:
        if not self.enabled:
            return
        with self._lock:
            if pv.id in self._seen:
                return
            self._seen.add(pv.id)
            self._ensure_thread()
        job = {"project_id": pv.project, "name": pv.name, "content": pv.content,
               "version": pv.version, "parent_version": parent_version,
               "description": description, "metadata": pv.meta}
        try:
            self._q.put_nowait((pv.id, {k: v for k, v in job.items() if v not in (None, {})}))
        except queue.Full:
            logger.warning("prompt registration queue full; dropping %s", pv.name)
            with self._lock:
                self._seen.discard(pv.id)

    def flush(self, timeout: float = 5.0) -> bool:
        """Wait up to `timeout` seconds for queued registrations. True if all were sent."""
        deadline = time.monotonic() + timeout
        while self._q.unfinished_tasks and time.monotonic() < deadline:
            time.sleep(0.02)
        return self._q.unfinished_tasks == 0

    # ── internals ────────────────────────────────────────────────────────────

    def _ensure_thread(self) -> None:
        if self._thread is None or not self._thread.is_alive():
            self._thread = threading.Thread(target=self._run, name="forge-prompt-registrar",
                                            daemon=True)
            self._thread.start()

    def _run(self) -> None:
        import httpx
        with httpx.Client(timeout=self.timeout_secs, headers={
                "Authorization": f"Bearer {self.api_key}",
                "Content-Type": "application/json",
                "User-Agent": "forge-sdk/0.1.0"}) as client:
            while True:
                pid, payload = self._q.get()
                try:
                    ok = self._send(client, payload)
                except Exception as exc:               # never let the thread die
                    logger.warning("prompt registration error: %s", exc)
                    ok = False
                if not ok:
                    with self._lock:
                        self._seen.discard(pid)       # allow a later forge.prompt() to retry
                self._q.task_done()

    def _send(self, client, payload: dict) -> bool:
        import httpx
        url = f"{self.api_url}/api/v1/prompts/register"
        for attempt in range(self.max_retries):
            try:
                r = client.post(url, json=payload)
                if r.status_code < 300:
                    return True
                if r.status_code in (408, 429) or r.status_code >= 500:
                    logger.warning("prompt registration HTTP %d (attempt %d)", r.status_code, attempt + 1)
                else:
                    logger.error("prompt registration rejected (HTTP %d): %s",
                                 r.status_code, r.text[:200])
                    return False
            except (httpx.ConnectError, httpx.TimeoutException) as exc:
                logger.warning("prompt registration network error (attempt %d): %s", attempt + 1, exc)
            time.sleep(min(2 ** attempt, 16))
        return False
