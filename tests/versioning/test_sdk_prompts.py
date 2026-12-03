"""
tests/versioning/test_sdk_prompts.py: SDK prompt API (no network, no server).

Covers id parity with the server, the PromptVersion handle, background registration
(retry / dedupe / failure behaviour) and span tagging via forge.use_prompt / @forge.trace.
"""

from __future__ import annotations

import asyncio
import os
import sys
import types

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "../.."))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "../../packages/sdk/python"))

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import _httpx_stub  # noqa: E402
_httpx_stub.install()

from forge_sdk import prompts as sdk_prompts
from forge_sdk.forge_sdk import ForgeSdk
from packages.tracing.tracer import Tracer
from packages.versioning import registry as server


# ── parity with the server ────────────────────────────────────────────────────

def test_hash_and_id_match_server_implementation():
    for text in ["hello", "a\r\nb  \n", "  lead", "unicode: café ✓", "x" * 5000]:
        assert sdk_prompts.content_hash(text) == server.content_hash(text)
        h = server.content_hash(text)
        assert sdk_prompts.version_id("proj", "name", h) == server.version_id("proj", "name", h)


def test_namespace_is_pinned():
    assert str(sdk_prompts.PROMPT_NAMESPACE) == str(server.PROMPT_NAMESPACE)


# ── handle ────────────────────────────────────────────────────────────────────

def make_pv(content="Answer in {{language}} about ${topic} and {tone}.", **kw):
    h = sdk_prompts.content_hash(content)
    return sdk_prompts.PromptVersion(id=sdk_prompts.version_id("proj", "bot", h), project="proj",
                                     name="bot", content=content, content_hash=h, **kw)


def test_str_is_the_id_used_for_tagging():
    pv = make_pv()
    assert str(pv) == pv.id


def test_render_fills_all_placeholder_styles():
    assert make_pv().render(language="French", topic="tax", tone="formal") == \
        "Answer in French about tax and formal."


def test_render_missing_value_raises_keyerror():
    with pytest.raises(KeyError):
        make_pv().render(language="French")


def test_render_leaves_json_braces_alone():
    pv = make_pv('Return {"ok": true} for {name}')
    assert pv.render(name="x") == 'Return {"ok": true} for x'


# ── registrar ─────────────────────────────────────────────────────────────────

class FakeResponse:
    def __init__(self, status, text=""):
        self.status_code, self.text = status, text


class FakeClient:
    def __init__(self, statuses):
        self.statuses, self.calls = list(statuses), []

    def post(self, url, json=None):
        self.calls.append((url, json))
        return FakeResponse(self.statuses.pop(0))


def registrar(**kw):
    return sdk_prompts.PromptRegistrar("http://api.test/", "key", enabled=False, **kw)


def test_send_posts_to_register_endpoint(monkeypatch):
    monkeypatch.setattr(sdk_prompts.time, "sleep", lambda s: None)
    c = FakeClient([200])
    assert registrar()._send(c, {"name": "bot"}) is True
    assert c.calls == [("http://api.test/api/v1/prompts/register", {"name": "bot"})]


def test_send_does_not_retry_client_errors(monkeypatch):
    monkeypatch.setattr(sdk_prompts.time, "sleep", lambda s: None)
    c = FakeClient([422, 200])
    assert registrar()._send(c, {}) is False
    assert len(c.calls) == 1


def test_send_retries_server_errors_then_succeeds(monkeypatch):
    monkeypatch.setattr(sdk_prompts.time, "sleep", lambda s: None)
    c = FakeClient([503, 502, 200])
    assert registrar()._send(c, {}) is True
    assert len(c.calls) == 3


def test_send_gives_up_after_max_retries(monkeypatch):
    monkeypatch.setattr(sdk_prompts.time, "sleep", lambda s: None)
    c = FakeClient([500] * 5)
    assert registrar(max_retries=3)._send(c, {}) is False
    assert len(c.calls) == 3


class RecordingRegistrar(sdk_prompts.PromptRegistrar):
    """Replaces the HTTP call so the real queue and worker thread run."""

    def __init__(self, results):
        super().__init__("http://api.test", "k", enabled=True)
        self.results, self.sent = list(results), []

    def _send(self, client, payload):
        self.sent.append(payload)
        return self.results.pop(0) if self.results else True


def test_registration_is_sent_once_per_version_and_payload_is_complete():
    r = RecordingRegistrar([])
    pv = make_pv(version="2.3")
    for _ in range(5):                       # hot path: called on every request
        r.register(pv, parent_version="2.2", description="tighter tone")
    assert r.flush(3.0)
    assert len(r.sent) == 1
    assert r.sent[0] == {"project_id": "proj", "name": "bot", "content": pv.content,
                         "version": "2.3", "parent_version": "2.2",
                         "description": "tighter tone"}


def test_failed_registration_can_be_retried_by_a_later_call():
    r = RecordingRegistrar([False, True])
    pv = make_pv("another prompt")
    r.register(pv)
    assert r.flush(3.0)
    r.register(pv)                           # first attempt failed, so this queues again
    assert r.flush(3.0)
    assert len(r.sent) == 2


def test_disabled_registrar_queues_nothing():
    r = registrar()
    r.register(make_pv())
    assert r._q.empty()


def test_full_queue_drops_without_raising():
    r = RecordingRegistrar([])
    r._q.maxsize = 1
    r._q.put(("x", {}))                      # occupy the only slot; worker not started yet
    r._ensure_thread = lambda: None          # keep the worker from draining it
    r.register(make_pv("dropped"))           # must not raise
    assert make_pv("dropped").id not in r._seen


# ── tagging ───────────────────────────────────────────────────────────────────

def capture_tracer():
    captured = []

    class Capture:
        async def export(self, span):
            captured.append(span)

    return Tracer(project_id="proj", exporters=[Capture()]), captured


def test_use_prompt_version_tags_spans_and_resets():
    t, got = capture_tracer()
    pv = make_pv()
    with t.use_prompt_version(pv):
        with t.start_span("inside"):
            pass
    with t.start_span("outside"):
        pass
    assert [s.prompt_version for s in got] == [pv.id, None]


def test_explicit_tag_beats_context_and_nesting_restores_outer():
    t, got = capture_tracer()
    with t.use_prompt_version("outer"):
        with t.use_prompt_version("inner"):
            with t.start_span("a"):
                pass
        with t.start_span("b"):
            pass
        with t.start_span("c", prompt_version="explicit"):
            pass
    assert [s.prompt_version for s in got] == ["inner", "outer", "explicit"]


def test_async_spans_are_tagged_and_tasks_are_isolated():
    t, got = capture_tracer()

    async def work(tag):
        with t.use_prompt_version(tag):
            await asyncio.sleep(0)
            async with t.start_span_async(f"span-{tag}"):
                await asyncio.sleep(0)

    async def main():
        await asyncio.gather(work("A"), work("B"))

    asyncio.run(main())
    assert {s.name: s.prompt_version for s in got} == {"span-A": "A", "span-B": "B"}


def make_sdk():
    sdk = ForgeSdk(api_key="k", project="proj", auto_patch=False)
    sdk.registrar.enabled = False            # no background HTTP in unit tests
    t, got = capture_tracer()
    sdk.tracer = t
    return sdk, got


def test_trace_decorator_accepts_a_prompt_handle_or_a_string():
    sdk, got = make_sdk()
    pv = sdk.prompt("bot", "Be brief.")

    @sdk.trace(name="f", prompt_version=pv)
    def f(x):
        return x

    @sdk.trace(name="g", prompt_version="custom-tag")
    def g(x):
        return x

    f("q")
    g("q")
    assert [s.prompt_version for s in got] == [pv.id, "custom-tag"]


def test_sdk_prompt_returns_stable_local_id_even_when_registration_is_disabled():
    sdk, _ = make_sdk()
    a = sdk.prompt("bot", "Be brief.\r\n")
    b = sdk.prompt("bot", "Be brief.")
    c = sdk.prompt("bot", "Be very brief.")
    assert a.id == b.id != c.id
    assert a.project == "proj" and a.version is None


def test_use_prompt_on_sdk_tags_provider_style_spans():
    sdk, got = make_sdk()
    pv = sdk.prompt("bot", "Be brief.")
    with sdk.use_prompt(pv):
        with sdk.tracer.start_span("anthropic.messages.create"):   # what patchers do
            pass
    assert got[0].prompt_version == pv.id
