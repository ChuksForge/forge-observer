"""tests/controls/test_caching.py: matching rules, embedder, in-memory backend, SemanticCache, HTTP client."""

from __future__ import annotations

import asyncio
import os
import sys
import types

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "../.."))

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import _httpx_stub  # noqa: E402
_httpx_stub.install()

from packages.analytics.pricing_models import compute_cost
from packages.caching import HashingEmbedder, HttpCacheBackend, InMemoryBackend, SemanticCache, compatible
from packages.caching.embedders import cosine, to_pgvector
from packages.caching.matching import numbers, prompt_hash, scope_hash
from packages.tracing.tracer import Tracer

Q = "How do I reset my password for the dashboard?"


class Clock:
    def __init__(self): self.t = 1000.0
    def __call__(self): return self.t


# ── matching ──────────────────────────────────────────────────────────────────

def test_compatible_requires_same_numbers_and_negations():
    assert compatible("refund 500 naira", "refund 500 naira please")
    assert not compatible("refund 500 naira", "refund 5000 naira")
    assert not compatible("reset my password", "do not reset my password")
    assert compatible("pay 1,000", "pay 1000")


def test_numbers_extraction():
    assert numbers("v2 costs 1,200.50 and 3") == ["1200.50", "2", "3"]


def test_hashes_ignore_whitespace_and_scope_by_system_prompt():
    assert prompt_hash("a  b\n c") == prompt_hash("a b c")
    assert scope_hash("sys", "") != scope_hash("other", "")
    assert scope_hash("sys", "a") != scope_hash("sys", "b")


# ── embedder ──────────────────────────────────────────────────────────────────

def test_embedder_is_deterministic_normalised_and_fixed_size():
    e = HashingEmbedder()
    v1, v2 = e.embed(Q), e.embed(Q)
    assert v1 == v2 and len(v1) == 256 and abs(sum(x * x for x in v1) - 1) < 1e-9


def test_embedder_similarity_orders_sensibly_and_empty_text_is_safe():
    e = HashingEmbedder()
    near = cosine(e.embed(Q), e.embed(Q + " Thanks!"))
    far = cosine(e.embed(Q), e.embed("What is the capital of France?"))
    assert near > 0.9 > 0.3 > far
    assert all(x == 0 for x in e.embed(""))


def test_pgvector_literal():
    assert to_pgvector([0.5, -1.0]) == "[0.5,-1]"


# ── in-memory backend ─────────────────────────────────────────────────────────

def backend(**kw):
    return InMemoryBackend(clock=kw.pop("clock", Clock()), **kw)


def test_exact_hit_then_scope_isolation():
    b = backend()
    b.store("p", "gpt-4o", Q, "Click Forgot password.", input_tokens=20, output_tokens=10)
    hit = b.lookup("p", "gpt-4o", Q)
    assert hit.response == "Click Forgot password." and hit.exact and hit.similarity == 1.0
    assert b.lookup("p", "gpt-4o", Q.replace("  ", " ")) is not None
    assert b.lookup("other-project", "gpt-4o", Q) is None
    assert b.lookup("p", "gpt-4o-mini", Q) is None
    assert b.lookup("p", "gpt-4o", Q, system_prompt="different system") is None
    assert b.lookup("p", "gpt-4o", Q, namespace="v2") is None


def test_fuzzy_hit_above_threshold_and_miss_below():
    b = backend()
    b.store("p", "gpt-4o", Q, "A")
    fuzzy = b.lookup("p", "gpt-4o", Q + " Thanks!")
    assert fuzzy is not None and not fuzzy.exact and 0.92 <= fuzzy.similarity < 1.0
    assert b.lookup("p", "gpt-4o", "How do I change my billing address on the dashboard?") is None
    assert b.lookup("p", "gpt-4o", Q + " Thanks!", threshold=0.99) is None


def test_numbers_and_negation_guard_blocks_near_duplicate_wrong_answers():
    b = backend()
    b.store("p", "gpt-4o", "Please refund 500 naira to my wallet today", "Refunded 500")
    assert b.lookup("p", "gpt-4o", "Please refund 5000 naira to my wallet today") is None
    b.store("p", "gpt-4o", "I want to reset my password for the dashboard now", "A")
    assert b.lookup("p", "gpt-4o", "I do not want to reset my password for the dashboard now") is None


def test_ttl_expiry():
    clock = Clock()
    b = backend(clock=clock)
    b.store("p", "gpt-4o", Q, "A", ttl_seconds=60)
    clock.t += 59
    assert b.lookup("p", "gpt-4o", Q) is not None
    clock.t += 2
    assert b.lookup("p", "gpt-4o", Q) is None


def test_savings_and_hit_counters():
    b = backend()
    b.store("p", "gpt-4o", Q, "A", input_tokens=1000, output_tokens=500)
    hit = b.lookup("p", "gpt-4o", Q)
    assert abs(hit.saved_usd - compute_cost("gpt-4o", "", 1000, 500)) < 1e-9 and hit.saved_usd > 0
    b.lookup("p", "gpt-4o", Q)
    s = b.stats()
    assert s["entries"] == 1 and s["hits"] == 2 and s["saved_usd"] > 0


def test_unknown_model_saves_zero_not_an_error():
    b = backend()
    b.store("p", "mystery-model", Q, "A", input_tokens=1000, output_tokens=500)
    assert b.lookup("p", "mystery-model", Q).saved_usd == 0


def test_empty_responses_are_not_stored():
    b = backend()
    b.store("p", "gpt-4o", Q, "")
    assert b.lookup("p", "gpt-4o", Q) is None


def test_eviction_keeps_the_newest_entries():
    clock = Clock()
    b = backend(clock=clock, max_entries=2)
    for i in range(3):
        clock.t += 1
        b.store("p", "m", f"distinct prompt number {i} about topic {i}", f"r{i}")
    assert b.stats()["entries"] == 2
    assert b.lookup("p", "m", "distinct prompt number 0 about topic 0") is None
    assert b.lookup("p", "m", "distinct prompt number 2 about topic 2") is not None


# ── SemanticCache ─────────────────────────────────────────────────────────────

def test_get_or_call_calls_once_then_serves_from_cache():
    cache = SemanticCache(backend(), project="p")
    calls = []

    def call():
        calls.append(1)
        return "answer"

    assert cache.get_or_call(call, prompt=Q, model="gpt-4o") == "answer"
    assert cache.get_or_call(call, prompt=Q, model="gpt-4o") == "answer"
    assert len(calls) == 1


def test_cacheable_predicate_and_non_string_results_are_not_cached():
    cache = SemanticCache(backend(), project="p")
    calls = []

    def call():
        calls.append(1)
        return "ERROR: rate limited"

    cache.get_or_call(call, prompt=Q, model="m", cacheable=lambda r: not r.startswith("ERROR"))
    cache.get_or_call(call, prompt=Q, model="m", cacheable=lambda r: not r.startswith("ERROR"))
    assert len(calls) == 2
    assert cache.get_or_call(lambda: {"obj": 1}, prompt="other prompt entirely", model="m") == {"obj": 1}


def test_disabled_cache_always_calls():
    cache = SemanticCache(backend(), project="p", enabled=False)
    calls = []
    for _ in range(2):
        cache.get_or_call(lambda: calls.append(1) or "x", prompt=Q, model="m")
    assert len(calls) == 2


def test_backend_failures_fail_open():
    class Broken:
        def lookup(self, *a, **k): raise RuntimeError("down")
        def store(self, *a, **k): raise RuntimeError("down")

    assert SemanticCache(Broken(), project="p").get_or_call(lambda: "live", prompt=Q, model="m") == "live"


def test_invalid_threshold_rejected():
    with pytest.raises(ValueError):
        SemanticCache(backend(), project="p", threshold=0)


def test_usage_callback_feeds_token_counts_for_savings():
    b = backend()
    cache = SemanticCache(b, project="p")
    cache.get_or_call(lambda: "A", prompt=Q, model="gpt-4o", usage=lambda: (1000, 500))
    assert abs(b.lookup("p", "gpt-4o", Q).saved_usd - compute_cost("gpt-4o", "", 1000, 500)) < 1e-9


def test_hit_and_miss_are_flagged_on_the_current_span():
    captured = []

    class Cap:
        async def export(self, span):
            captured.append(span)

    tracer = Tracer(project_id="p", exporters=[Cap()])
    cache = SemanticCache(backend(), project="p")
    with tracer.start_span("first"):
        cache.get_or_call(lambda: "A", prompt=Q, model="gpt-4o")
    with tracer.start_span("second"):
        cache.get_or_call(lambda: "A", prompt=Q, model="gpt-4o")
    assert captured[0].metadata["cache"] == {"hit": False}
    m = captured[1].metadata["cache"]
    assert m["hit"] is True and m["exact"] is True and "saved_usd" in m


def test_async_get_or_call():
    cache = SemanticCache(backend(), project="p")
    calls = []

    async def call():
        calls.append(1)
        return "A"

    async def main():
        a = await cache.aget_or_call(call, prompt=Q, model="m")
        b = await cache.aget_or_call(call, prompt=Q, model="m")
        return a, b

    assert asyncio.run(main()) == ("A", "A") and len(calls) == 1


# ── HttpCacheBackend ──────────────────────────────────────────────────────────

class Resp:
    def __init__(self, status, body=None, text=""):
        self.status_code, self._body, self.text = status, body, text
    def json(self): return self._body


class FakeClient:
    def __init__(self, *responses):
        self.responses, self.calls = list(responses), []
    def post(self, url, json=None):
        self.calls.append((url, json))
        r = self.responses.pop(0)
        if isinstance(r, Exception):
            raise r
        return r


HIT = {"hit": True, "response": "A", "similarity": 0.95, "exact": False, "entry_id": "e1",
       "age_seconds": 5.0, "input_tokens": 10, "output_tokens": 5, "saved_usd": 0.001}


def test_http_lookup_hit_and_miss_and_payload():
    c = FakeClient(Resp(200, HIT), Resp(200, {"hit": False}))
    b = HttpCacheBackend("http://api.test/", "k", client=c)
    hit = b.lookup("p", "m", Q, "sys", "ns", 0.9)
    assert hit.response == "A" and hit.similarity == 0.95 and hit.saved_usd == 0.001
    assert c.calls[0][0] == "http://api.test/api/v1/cache/lookup"
    assert c.calls[0][1] == {"project_id": "p", "model": "m", "prompt": Q, "system_prompt": "sys",
                             "namespace": "ns", "threshold": 0.9}
    assert b.lookup("p", "m", Q) is None


def test_http_failure_is_a_miss_and_pauses_lookups():
    c = FakeClient(RuntimeError("connection refused"), Resp(200, HIT))
    b = HttpCacheBackend("http://api.test", "k", client=c, cooldown_seconds=60)
    assert b.lookup("p", "m", Q) is None
    assert b.lookup("p", "m", Q) is None          # still cooling down: no second request
    assert len(c.calls) == 1


def test_http_server_error_triggers_cooldown_but_client_error_does_not():
    c = FakeClient(Resp(422, text="bad"), Resp(200, HIT))
    b = HttpCacheBackend("http://api.test", "k", client=c)
    assert b.lookup("p", "m", Q) is None
    assert b.lookup("p", "m", Q).response == "A"
    c2 = FakeClient(Resp(503))
    b2 = HttpCacheBackend("http://api.test", "k", client=c2)
    assert b2.lookup("p", "m", Q) is None and b2._down_until > 0


def test_http_store_payload():
    c = FakeClient(Resp(200, {"stored": True}))
    HttpCacheBackend("http://api.test", "k", client=c).store("p", "m", Q, "A", "sys", "", 10, 5, 3600)
    assert c.calls[0][0].endswith("/cache/store")
    assert c.calls[0][1]["ttl_seconds"] == 3600 and c.calls[0][1]["response"] == "A"
