"""tests/ops/test_queue_consumer.py: the span consumer must not lose telemetry on outages or deploys."""

from __future__ import annotations

import asyncio
import json
import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "../.."))

from packages.ops.queue_consumer import HEARTBEAT_KEY, TransientError, process_batch, run_consumer

Q, DLQ = "q", "dlq"


class FakeRedis:
    def __init__(self, items=()):
        self.lists = {Q: list(items), DLQ: []}
        self.kv, self.set_calls, self.fail_lpop_times, self.fail_set, self.fail_lpush = {}, 0, 0, False, False

    async def lpop(self, key, count=1):
        if self.fail_lpop_times:
            self.fail_lpop_times -= 1
            raise ConnectionError("redis blip")
        lst = self.lists[key]
        if not lst:
            return None
        out, self.lists[key] = lst[:count], lst[count:]
        return out

    async def lpush(self, key, *vals):
        if self.fail_lpush:
            raise ConnectionError("redis down")
        for v in vals:
            self.lists[key].insert(0, v)

    async def rpush(self, key, *vals):
        self.lists[key].extend(vals)

    async def set(self, key, value, ex=None):
        self.set_calls += 1
        if self.fail_set:
            raise ConnectionError("no")
        self.kv[key] = value


def env(i, **extra):
    return json.dumps({"span": {"span_id": f"s{i}", **extra}})


class DBDown(Exception):
    pass


TRANSIENT = (DBDown,)


def run_(coro):
    return asyncio.run(coro)


def make_writer(written, fail_first=0, bad_ids=(), raises=None):
    state = {"calls": 0}

    async def write(spans):
        state["calls"] += 1
        if state["calls"] <= fail_first:
            raise DBDown("postgres restarting")
        if raises:
            raise raises
        failed = [(s, "violates constraint") for s in spans if s["span_id"] in bad_ids]
        written.extend(s["span_id"] for s in spans if s["span_id"] not in bad_ids)
        return failed
    return write


def kw(**extra):
    return dict(queue_key=Q, dead_key=DLQ, transient=TRANSIENT, **extra)


# ── process_batch ─────────────────────────────────────────────────────────────

def test_happy_path_writes_everything_and_dead_letters_nothing():
    r, written = FakeRedis(), []
    out = run_(process_batch(r, [env(1), env(2)], make_writer(written), **kw()))
    assert written == ["s1", "s2"] and out == {"written": 2, "dead": 0} and r.lists[DLQ] == []


def test_malformed_items_are_dead_lettered_with_an_error_and_do_not_block_valid_ones():
    r, written = FakeRedis(), []
    out = run_(process_batch(r, [env(1), "not json", json.dumps({"nospan": 1})], make_writer(written), **kw()))
    assert written == ["s1"] and out["dead"] == 2
    dead = [json.loads(x) for x in r.lists[DLQ]]
    assert all("malformed" in d["error"] for d in dead) and dead[0]["raw"] == "not json"


def test_a_database_outage_requeues_the_whole_batch_at_the_head_in_original_order():
    r = FakeRedis(items=[env(9)])                       # something already waiting behind the batch
    batch = [env(1), env(2), env(3)]
    with pytest.raises(TransientError):
        run_(process_batch(r, batch, make_writer([], fail_first=1), **kw()))
    assert r.lists[Q] == [env(1), env(2), env(3), env(9)] and r.lists[DLQ] == []


def test_rows_that_fail_for_data_reasons_are_dead_lettered_with_the_error_not_dropped():
    r, written = FakeRedis(), []
    out = run_(process_batch(r, [env(1), env(2), env(3)], make_writer(written, bad_ids={"s2"}), **kw()))
    assert written == ["s1", "s3"] and out == {"written": 2, "dead": 1}
    d = json.loads(r.lists[DLQ][0])
    assert d["span"]["span_id"] == "s2" and "constraint" in d["error"]


def test_an_unexpected_writer_bug_dead_letters_the_spans_instead_of_silently_losing_them():
    r = FakeRedis()
    run_(process_batch(r, [env(1), env(2)], make_writer([], raises=ValueError("boom")), **kw()))
    dead = [json.loads(x) for x in r.lists[DLQ]]
    assert [d["span"]["span_id"] for d in dead] == ["s1", "s2"] and "ValueError" in dead[0]["error"]


def test_a_failed_requeue_still_raises_transient_so_the_loop_backs_off():
    r = FakeRedis()
    r.fail_lpush = True
    with pytest.raises(TransientError):
        run_(process_batch(r, [env(1)], make_writer([], fail_first=1), **kw()))


# ── run_consumer ──────────────────────────────────────────────────────────────

async def drive(redis, write, until, **extra):
    """Run the consumer until `until()` is true (or 3s), then stop it like SIGTERM would."""
    stop = asyncio.Event()
    task = asyncio.create_task(run_consumer(
        redis, write, queue_key=Q, dead_key=DLQ, batch_size=2, poll_interval=0.01, stop=stop,
        transient=TRANSIENT, backoff_base=0.001, backoff_max=0.01, **extra))
    for _ in range(300):
        if until():
            break
        await asyncio.sleep(0.01)
    stop.set()
    await asyncio.wait_for(task, timeout=2)


def test_consumer_survives_a_database_outage_and_loses_nothing_in_order():
    r, written = FakeRedis(items=[env(i) for i in range(1, 7)]), []
    run_(drive(r, make_writer(written, fail_first=3), lambda: len(written) == 6))
    assert written == [f"s{i}" for i in range(1, 7)] and r.lists[DLQ] == [] and r.lists[Q] == []


def test_sigterm_finishes_the_batch_in_hand_and_exits():
    r, written = FakeRedis(items=[env(i) for i in range(1, 7)]), []
    stop = asyncio.Event()

    async def write(spans):
        stop.set()                                      # SIGTERM arrives mid-batch
        await asyncio.sleep(0.05)
        written.extend(s["span_id"] for s in spans)
        return []

    async def go():
        await asyncio.wait_for(run_consumer(r, write, queue_key=Q, dead_key=DLQ, batch_size=2, poll_interval=0.01,
                                            stop=stop, transient=TRANSIENT), timeout=2)
    run_(go())
    assert written == ["s1", "s2"]                      # batch finished, not abandoned
    assert r.lists[Q] == [env(3), env(4), env(5), env(6)]   # the rest stays queued for the next process


def test_idle_consumer_exits_promptly_on_stop():
    r = FakeRedis()
    run_(drive(r, make_writer([]), lambda: r.set_calls >= 1))


def test_heartbeat_is_published_and_throttled():
    r, written = FakeRedis(items=[env(i) for i in range(1, 9)]), []
    run_(drive(r, make_writer(written), lambda: len(written) == 8))
    assert HEARTBEAT_KEY in r.kv and r.kv[HEARTBEAT_KEY].isdigit()
    assert r.set_calls == 1                              # many loop iterations, one heartbeat within 5s


def test_a_failing_heartbeat_does_not_stop_processing():
    r, written = FakeRedis(items=[env(1), env(2)]), []
    r.fail_set = True
    run_(drive(r, make_writer(written), lambda: len(written) == 2))
    assert written == ["s1", "s2"]


def test_redis_connection_errors_are_retried_not_fatal():
    r, written = FakeRedis(items=[env(1), env(2)]), []
    r.fail_lpop_times = 3
    run_(drive(r, make_writer(written), lambda: len(written) == 2))
    assert written == ["s1", "s2"]


def test_unexpected_exceptions_in_the_loop_keep_it_alive():
    r, written = FakeRedis(items=[env(1), env(2)]), []
    calls = {"n": 0}

    async def write(spans):
        calls["n"] += 1
        if calls["n"] == 1:
            raise ValueError("bug")
        written.extend(s["span_id"] for s in spans)
        return []

    r.lists[Q] = [env(1), env(2), env(3), env(4)]
    run_(drive(r, write, lambda: len(written) == 2))
    assert written == ["s3", "s4"] and len(r.lists[DLQ]) == 2       # first batch kept in the dead letter
