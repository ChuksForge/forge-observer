"""tests/ops/test_replay_dead_letter.py: replaying dead-lettered spans without losing any."""

from __future__ import annotations

import asyncio
import json
import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "../../scripts"))
import replay_dead_letter as rdl


class FakeRedis:
    def __init__(self, dead):
        self.lists = {rdl.DEAD_KEY: list(dead), rdl.QUEUE_KEY: []}
        self.fail_rpush_queue = False

    async def lrange(self, k, a, b): return self.lists[k][a:b + 1]
    async def llen(self, k): return len(self.lists[k])

    async def lpop(self, k, n):
        out, self.lists[k] = self.lists[k][:n], self.lists[k][n:]
        return out or None

    async def rpush(self, k, *v):
        if k == rdl.QUEUE_KEY and self.fail_rpush_queue:
            raise ConnectionError("redis down")
        self.lists[k].extend(v)

    async def lpush(self, k, *v):
        for x in v:
            self.lists[k].insert(0, x)


def dl(i, err="violates constraint"):
    return json.dumps({"span": {"span_id": f"s{i}", "prompt": "SECRET PROMPT"}, "error": err})


def go(r, **kw):
    kw.setdefault("limit", 1000); kw.setdefault("dry_run", False); kw.setdefault("drop_malformed", False)
    return asyncio.run(rdl.replay(r, **kw))


def test_spans_are_moved_back_to_the_queue_in_order_and_removed_from_the_dead_letter_list():
    r = FakeRedis([dl(1), dl(2), dl(3)])
    s = go(r)
    assert s["replayed"] == 3 and s["remaining"] == 0 and r.lists[rdl.DEAD_KEY] == []
    queued = [json.loads(x) for x in r.lists[rdl.QUEUE_KEY]]
    assert [q["span"]["span_id"] for q in queued] == ["s1", "s2", "s3"] and all(q["replayed"] for q in queued)


def test_replayed_envelopes_have_the_shape_the_consumer_reads():
    r = FakeRedis([dl(1)])
    go(r)
    assert json.loads(r.lists[rdl.QUEUE_KEY][0])["span"]["span_id"] == "s1"


def test_dry_run_changes_nothing():
    r = FakeRedis([dl(1), "garbage"])
    s = go(r, dry_run=True)
    assert s["replayed"] == 1 and s["malformed"] == 1 and len(r.lists[rdl.DEAD_KEY]) == 2 and r.lists[rdl.QUEUE_KEY] == []


def test_limit_is_respected_and_the_rest_stays():
    r = FakeRedis([dl(i) for i in range(10)])
    s = go(r, limit=4, batch=3)
    assert s["replayed"] == 4 and s["remaining"] == 6 and len(r.lists[rdl.QUEUE_KEY]) == 4


def test_malformed_items_are_kept_by_default_and_only_dropped_when_asked():
    r = FakeRedis(["not json", dl(1), json.dumps({"nospan": 1})])
    s = go(r)
    assert s["replayed"] == 1 and s["malformed"] == 2 and s["remaining"] == 2
    r2 = FakeRedis(["not json", dl(1)])
    s2 = go(r2, drop_malformed=True)
    assert s2["dropped"] == 1 and s2["remaining"] == 0


def test_a_redis_failure_puts_the_batch_back_instead_of_losing_it():
    items = [dl(1), dl(2), dl(3)]
    r = FakeRedis(items)
    r.fail_rpush_queue = True
    with pytest.raises(ConnectionError):
        go(r)
    assert r.lists[rdl.DEAD_KEY] == items and r.lists[rdl.QUEUE_KEY] == []


def test_error_summaries_are_reported_but_never_span_contents():
    r = FakeRedis([dl(1, "too long"), dl(2, "too long"), dl(3, "bad enum")])
    s = go(r)
    assert s["errors"]["too long"] == 2 and s["errors"]["bad enum"] == 1
    assert "SECRET PROMPT" not in repr(s)
