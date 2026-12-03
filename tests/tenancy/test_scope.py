"""tests/tenancy/test_scope.py: ScopedPool never lets a tenant scope leak between requests."""

from __future__ import annotations

import asyncio
import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "../.."))

from packages.tenancy import ScopedPool

ORG_A = "11111111-1111-1111-1111-111111111111"
ORG_B = "22222222-2222-2222-2222-222222222222"


def run(coro):
    return asyncio.run(coro)


class FakeConn:
    def __init__(self, fail_on=None):
        self.log, self.terminated, self.fail_on = [], False, fail_on

    async def execute(self, sql, *args):
        self.log.append((sql, args))
        if self.fail_on and self.fail_on in sql and (self.fail_on != "''" or "''" in sql):
            raise RuntimeError("boom")

    async def fetch(self, sql, *args):
        self.log.append((sql, args))
        return [1, 2]

    async def fetchrow(self, sql, *args):
        self.log.append((sql, args))
        return {"a": 1}

    async def fetchval(self, sql, *args):
        self.log.append((sql, args))
        return 7

    def terminate(self):
        self.terminated = True


class FakePool:
    def __init__(self, conn):
        self.conn, self.released, self.acquired = conn, [], 0

    async def acquire(self):
        self.acquired += 1
        return self.conn

    async def release(self, conn):
        self.released.append(conn)


def test_scope_is_set_on_acquire_and_cleared_on_exit_in_order():
    conn = FakeConn()
    pool = FakePool(conn)

    async def go():
        async with ScopedPool(pool, ORG_A).acquire() as c:
            assert c is conn
            await c.fetch("SELECT 1")

    run(go())
    sqls = [s for s, _ in conn.log]
    assert sqls[0].startswith("SELECT set_config('app.org_id', $1, false)") and conn.log[0][1] == (ORG_A,)
    assert sqls[1] == "SELECT 1"
    assert "''" in sqls[2] and "set_config('app.org_id'" in sqls[2]          # cleared
    assert pool.released == [conn] and not conn.terminated


def test_org_id_is_a_bind_parameter_never_interpolated():
    conn = FakeConn()
    evil = "x'); DROP TABLE spans; --"

    async def go():
        async with ScopedPool(FakePool(conn), evil).acquire():
            pass

    run(go())
    assert all(evil not in sql for sql, _ in conn.log) and conn.log[0][1] == (evil,)


def test_scope_is_cleared_and_connection_released_when_the_body_raises():
    conn = FakeConn()
    pool = FakePool(conn)

    async def go():
        async with ScopedPool(pool, ORG_A).acquire():
            raise ValueError("handler failed")

    with pytest.raises(ValueError):
        run(go())
    assert "''" in conn.log[-1][0] and pool.released == [conn]


def test_a_connection_that_cannot_be_cleared_is_terminated_not_reused():
    conn = FakeConn(fail_on="''")
    pool = FakePool(conn)

    async def go():
        async with ScopedPool(pool, ORG_A).acquire():
            pass

    run(go())
    assert conn.terminated and pool.released == [conn]


def test_failure_to_set_the_scope_releases_the_connection_and_raises():
    conn = FakeConn(fail_on="$1")
    pool = FakePool(conn)

    async def go():
        async with ScopedPool(pool, ORG_A).acquire():
            raise AssertionError("body must not run")

    with pytest.raises(RuntimeError):
        run(go())
    assert pool.released == [conn]


def test_shortcut_methods_acquire_scope_and_release():
    conn = FakeConn()
    pool = FakePool(conn)
    sp = ScopedPool(pool, ORG_B)

    async def go():
        return (await sp.fetch("Q1"), await sp.fetchrow("Q2"), await sp.fetchval("Q3"), await sp.execute("Q4"))

    assert run(go()) == ([1, 2], {"a": 1}, 7, None)
    assert pool.acquired == 4 and len(pool.released) == 4
    scoped = [a for s, a in conn.log if s.startswith("SELECT set_config('app.org_id', $1")]
    assert scoped == [(ORG_B,)] * 4


def test_two_requests_for_different_orgs_never_share_a_scope():
    conn = FakeConn()
    pool = FakePool(conn)

    async def go():
        for org in (ORG_A, ORG_B):
            async with ScopedPool(pool, org).acquire() as c:
                await c.fetch("SELECT current")

    run(go())
    kinds = []
    for sql, args in conn.log:
        if "set_config" in sql:
            kinds.append(args[0] if args else "CLEAR")
    assert kinds == [ORG_A, "CLEAR", ORG_B, "CLEAR"]
