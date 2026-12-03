"""tests/ops/test_migrations.py: migration discovery, planning and the runner (fake connection)."""

from __future__ import annotations

import asyncio
import os
import re
import sys
import tempfile
from pathlib import Path

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "../.."))

from packages.ops.migrations import (
    LOCK_KEY, Migration, MigrationError, checksum, discover, latest_version, make_plan, run,
)

SEED = Path(__file__).resolve().parents[2] / "data" / "seed"


def run_(coro):
    return asyncio.run(coro)


def seed_dir(files: dict[str, str]) -> Path:
    d = Path(tempfile.mkdtemp())
    for name, body in files.items():
        (d / name).write_text(body)
    return d


BASE = {"schema.sql": "CREATE TABLE a (id int);"}


# ── the real migrations in this repo ──────────────────────────────────────────

def test_repository_migrations_are_valid_contiguous_and_self_recording():
    ms = discover(SEED)
    assert [m.version for m in ms][0] == "001_phase1_initial" and len(ms) >= 9
    for m in ms:
        assert not re.search(r"^\\", m.sql, re.M), f"{m.version}: psql meta-command can't run via the driver"
        assert "CONCURRENTLY" not in m.sql.upper(), f"{m.version}: cannot run inside a transaction"
        assert re.search(rf"INSERT INTO schema_migrations.*'{m.version}'", m.sql, re.S), \
            f"{m.version} must record itself"
    assert latest_version(SEED) == ms[-1].version


# ── discovery ─────────────────────────────────────────────────────────────────

def test_discovery_orders_baseline_first_then_by_number():
    d = seed_dir({**BASE, "003_c.sql": "select 3;", "002_b.sql": "select 2;"})
    assert [m.version for m in discover(d)] == ["001_phase1_initial", "002_b", "003_c"]


@pytest.mark.parametrize("files,fragment", [
    ({"002_a.sql": "x"}, "baseline"),
    ({**BASE, "002_a.sql": "x", "002_b.sql": "y"}, "duplicate"),
    ({**BASE, "002_a.sql": "x", "004_c.sql": "y"}, "contiguous"),
    ({**BASE, "003_a.sql": "x"}, "contiguous"),
    ({**BASE, "add_things.sql": "x"}, "named"),
    ({**BASE, "002_Mixed.sql": "x"}, "named"),
    ({**BASE, "002_a.sql": "   \n"}, "empty"),
    ({**BASE, "002_" + "x" * 40 + ".sql": "select 1;"}, "longer than"),
])
def test_invalid_migration_sets_are_rejected(files, fragment):
    with pytest.raises(MigrationError) as exc:
        discover(seed_dir(files))
    assert fragment in str(exc.value)


def test_checksum_ignores_line_endings_but_not_content():
    assert checksum("a\r\nb") == checksum("a\nb") and checksum("a") != checksum("b")


# ── planning ──────────────────────────────────────────────────────────────────

def migs(n=4):
    files = dict(BASE)
    for i in range(2, n + 1):
        files[f"{i:03d}_m{i}.sql"] = f"select {i};"
    return discover(seed_dir(files))


def test_plan_fresh_partial_and_complete():
    ms = migs()
    assert [m.version for m in make_plan(ms, {}).pending] == [m.version for m in ms]
    done = {ms[0].version: ms[0].checksum, ms[1].version: ms[1].checksum}
    assert [m.version for m in make_plan(ms, done).pending] == [ms[2].version, ms[3].version]
    assert make_plan(ms, {m.version: m.checksum for m in ms}).pending == []


def test_plan_detects_edited_applied_migration():
    ms = migs()
    plan = make_plan(ms, {ms[1].version: "0" * 64})
    assert not plan.ok and plan.drifted[0][0] == ms[1].version


def test_plan_adopts_rows_without_a_checksum_instead_of_flagging_drift():
    ms = migs()
    plan = make_plan(ms, {ms[0].version: None, ms[1].version: None})
    assert plan.ok and [m.version for m in plan.adopt] == [ms[0].version, ms[1].version]
    assert [m.version for m in plan.pending] == [ms[2].version, ms[3].version]


def test_plan_reports_versions_applied_in_the_db_but_missing_from_this_checkout():
    ms = migs(3)
    plan = make_plan(ms, {"099_from_a_newer_release": "x" * 64})
    assert plan.unknown_applied == ["099_from_a_newer_release"]


def test_plan_target_limits_pending_and_unknown_target_is_an_error():
    ms = migs()
    assert [m.version for m in make_plan(ms, {}, target=ms[2].version).pending] == [m.version for m in ms[:3]]
    with pytest.raises(MigrationError):
        make_plan(ms, {}, target="nope")


# ── runner ────────────────────────────────────────────────────────────────────

class FakeConn:
    def __init__(self, applied=None, have_table=True, has_checksum=True, lock_free=True, fail_on=None):
        self.applied, self.have_table, self.has_checksum = dict(applied or {}), have_table, has_checksum
        self.lock_free, self.fail_on = lock_free, fail_on
        self.executed, self.events, self.in_tx, self.unlocked = [], [], False, False

    async def fetchval(self, sql, *a):
        if "pg_try_advisory_lock" in sql:
            return self.lock_free
        if "to_regclass" in sql:
            return self.have_table
        if "information_schema.columns" in sql:
            return 1 if self.has_checksum else 0
        raise AssertionError(sql)

    async def fetch(self, sql, *a):
        if "SELECT version, checksum" in sql:
            return [{"version": v, "checksum": c} for v, c in self.applied.items()]
        if "SELECT version FROM" in sql:
            return [{"version": v} for v in self.applied]
        raise AssertionError(sql)

    async def execute(self, sql, *args):
        if "pg_advisory_unlock" in sql:
            self.unlocked = True
            return
        if self.fail_on and self.fail_on in sql:
            raise RuntimeError("syntax error near boom")
        self.executed.append((sql, args, self.in_tx))
        if sql.startswith("INSERT INTO schema_migrations"):
            self.applied[args[0]] = args[1]
            self.events.append(("record", args[0]))
        elif sql.startswith("select"):
            self.events.append(("sql", sql))

    def transaction(self):
        conn = self

        class Tx:
            async def __aenter__(self):
                conn.in_tx = True
                conn.snapshot = dict(conn.applied)

            async def __aexit__(self, et, ev, tb):
                conn.in_tx = False
                if et is not None:                      # rollback: forget what this tx recorded
                    conn.applied = conn.snapshot
                return False
        return Tx()


def test_applies_pending_in_order_each_in_a_transaction_and_records_checksums():
    ms, conn = migs(), FakeConn({migs()[0].version: migs()[0].checksum})
    res = run_(run(conn, ms, log=lambda *_: None))
    assert res.applied == [m.version for m in ms[1:]]
    assert all(in_tx for sql, args, in_tx in conn.executed if sql.startswith(("select", "INSERT INTO schema_migrations")))
    assert conn.applied[ms[3].version] == ms[3].checksum and conn.unlocked


def test_a_failing_migration_rolls_back_stops_the_run_and_still_unlocks():
    ms = migs()
    conn = FakeConn({}, fail_on="select 3;")
    with pytest.raises(MigrationError) as exc:
        run_(run(conn, ms, log=lambda *_: None))
    assert "003_m3" in str(exc.value) and "rolled back" in str(exc.value)
    assert set(conn.applied) == {ms[0].version, ms[1].version}              # 004 never attempted, 003 not recorded
    assert conn.unlocked


def test_drift_blocks_the_run_unless_explicitly_allowed():
    ms = migs()
    conn = FakeConn({ms[1].version: "0" * 64})
    with pytest.raises(MigrationError) as exc:
        run_(run(conn, ms, log=lambda *_: None))
    assert "modified after being applied" in str(exc.value) and conn.executed == [] and conn.unlocked
    conn2 = FakeConn({ms[1].version: "0" * 64})
    assert run_(run(conn2, ms, allow_drift=True, log=lambda *_: None)).applied


def test_dry_run_changes_nothing_and_reports_pending():
    ms, conn = migs(), FakeConn({})
    res = run_(run(conn, ms, dry_run=True))
    assert res.pending == [m.version for m in ms] and conn.executed == [] and conn.unlocked


def test_fresh_database_creates_the_tracking_table_before_applying():
    ms, conn = migs(2), FakeConn(have_table=False)
    run_(run(conn, ms, log=lambda *_: None))
    first = conn.executed[0][0]
    assert first.startswith("CREATE TABLE IF NOT EXISTS schema_migrations")
    assert conn.executed[1][0].startswith("ALTER TABLE schema_migrations ADD COLUMN IF NOT EXISTS checksum")


def test_legacy_database_without_a_checksum_column_gets_one_and_is_adopted_not_reapplied():
    ms = migs(3)
    conn = FakeConn({ms[0].version: None, ms[1].version: None}, has_checksum=False)
    res = run_(run(conn, ms, log=lambda *_: None))
    assert res.applied == [ms[2].version] and res.adopted == [ms[0].version, ms[1].version]
    assert conn.applied[ms[0].version] == ms[0].checksum


def test_a_second_run_after_success_does_nothing():
    ms, conn = migs(), FakeConn({})
    run_(run(conn, ms, log=lambda *_: None))
    again = run_(run(conn, ms, log=lambda *_: None))
    assert again.applied == [] and again.pending == []


def test_lock_contention_times_out_with_a_clear_error(monkeypatch):
    async def no_sleep(_):
        return None
    monkeypatch.setattr(asyncio, "sleep", no_sleep)
    conn = FakeConn(lock_free=False)
    with pytest.raises(MigrationError) as exc:
        run_(run(conn, migs(), lock_timeout_s=3))
    assert "lock" in str(exc.value)
    assert conn.unlocked is False and conn.executed == []        # never acquired, so never released, nothing run


def test_target_stops_after_the_requested_version():
    ms, conn = migs(), FakeConn({})
    res = run_(run(conn, ms, target=ms[1].version, log=lambda *_: None))
    assert res.applied == [ms[0].version, ms[1].version]


def test_lock_key_is_a_bigint_constant():
    assert isinstance(LOCK_KEY, int) and 0 < LOCK_KEY < 2**63
