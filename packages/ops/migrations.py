"""
packages/ops/migrations.py

Migration discovery, planning and execution for deployments.

Files are data/seed/schema.sql (version 001_phase1_initial) and data/seed/NNN_name.sql. A migration
is applied at most once per database: its version and SHA-256 checksum are recorded in
schema_migrations. The runner:

  * takes a session-level advisory lock, so two deploys (or two replicas) never migrate at once;
  * applies each pending migration in its own transaction, so a failure leaves no half-applied file;
  * refuses to continue if an already-applied migration file was edited (checksum drift), because
    that means environments have diverged; --allow-drift overrides;
  * adopts rows written by older tooling (no checksum) without treating them as drift.

Planning is pure (no I/O) and is what the tests exercise; `run()` adds the database calls.
It needs a session-level connection: a direct connection, or a session-mode pooler. In
transaction-mode pooling the advisory lock is not held across statements.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

BASELINE_FILE = "schema.sql"
BASELINE_VERSION = "001_phase1_initial"
MAX_VERSION_LEN = 32                      # schema_migrations.version is VARCHAR(32)
_NAME_RE = re.compile(r"^(\d{3})_[a-z0-9_]+\.sql$")
LOCK_KEY = 7_281_904_551                  # arbitrary constant: pg_advisory_lock(LOCK_KEY)


class MigrationError(Exception):
    """A migration problem that must stop the deploy."""


@dataclass(frozen=True)
class Migration:
    version: str
    path: Path
    checksum: str
    sql: str


@dataclass
class Plan:
    pending: list[Migration] = field(default_factory=list)
    drifted: list[tuple[str, str, str]] = field(default_factory=list)      # (version, recorded, current)
    adopt: list[Migration] = field(default_factory=list)                  # applied, no checksum yet
    unknown_applied: list[str] = field(default_factory=list)              # in DB, no file here

    @property
    def ok(self) -> bool:
        return not self.drifted


def checksum(sql: str) -> str:
    """SHA-256 of the file with line endings normalised, so Windows checkouts match."""
    return hashlib.sha256(sql.replace("\r\n", "\n").encode("utf-8")).hexdigest()


def discover(seed_dir: Path) -> list[Migration]:
    """All migrations in version order. Raises MigrationError on duplicates, gaps or bad names."""
    seed_dir = Path(seed_dir)
    found: list[Migration] = []
    base = seed_dir / BASELINE_FILE
    if not base.is_file():
        raise MigrationError(f"baseline {BASELINE_FILE} not found in {seed_dir}")
    found.append(_load(BASELINE_VERSION, base))

    numbers: dict[str, str] = {}
    for p in sorted(seed_dir.glob("*.sql")):
        if p.name == BASELINE_FILE:
            continue
        m = _NAME_RE.match(p.name)
        if not m:
            raise MigrationError(f"{p.name}: migration files must be named NNN_snake_case.sql")
        if m.group(1) in numbers:
            raise MigrationError(f"duplicate migration number {m.group(1)}: {numbers[m.group(1)]} and {p.name}")
        numbers[m.group(1)] = p.name
        found.append(_load(p.stem, p))

    nums = sorted(int(n) for n in numbers)
    expected = list(range(2, 2 + len(nums)))
    if nums != expected:
        missing = sorted(set(expected) - set(nums))
        raise MigrationError(f"migration numbers must be contiguous from 002; missing {missing}")
    return found


def _load(version: str, path: Path) -> Migration:
    if len(version) > MAX_VERSION_LEN:
        raise MigrationError(f"{version}: version longer than {MAX_VERSION_LEN} characters")
    sql = path.read_text(encoding="utf-8")
    if not sql.strip():
        raise MigrationError(f"{path.name} is empty")
    return Migration(version, path, checksum(sql), sql)


def latest_version(seed_dir: Path) -> str:
    return discover(seed_dir)[-1].version


def make_plan(migrations: list[Migration], applied: dict[str, Optional[str]],
              target: Optional[str] = None) -> Plan:
    """
    `applied` maps version -> recorded checksum (None if recorded by older tooling).
    Pending migrations are those not applied, up to and including `target`.
    """
    known = {m.version for m in migrations}
    if target is not None and target not in known:
        raise MigrationError(f"unknown target version {target!r}")

    plan = Plan(unknown_applied=sorted(set(applied) - known))
    reached_target = False
    for m in migrations:
        if m.version in applied:
            recorded = applied[m.version]
            if recorded is None:
                plan.adopt.append(m)
            elif recorded != m.checksum:
                plan.drifted.append((m.version, recorded, m.checksum))
        elif not reached_target:
            plan.pending.append(m)
        if target is not None and m.version == target:
            reached_target = True
    return plan


# ── Execution ─────────────────────────────────────────────────────────────────

_ENSURE = ("CREATE TABLE IF NOT EXISTS schema_migrations ("
           "version VARCHAR(32) PRIMARY KEY, applied_at TIMESTAMPTZ NOT NULL DEFAULT NOW())")
_ADD_CHECKSUM = "ALTER TABLE schema_migrations ADD COLUMN IF NOT EXISTS checksum CHAR(64)"
_RECORD = ("INSERT INTO schema_migrations (version, checksum) VALUES ($1, $2) "
           "ON CONFLICT (version) DO UPDATE SET checksum = EXCLUDED.checksum")


@dataclass
class RunResult:
    applied: list[str] = field(default_factory=list)
    adopted: list[str] = field(default_factory=list)
    pending: list[str] = field(default_factory=list)       # populated for dry runs
    drifted: list[tuple[str, str, str]] = field(default_factory=list)
    unknown_applied: list[str] = field(default_factory=list)


async def _acquire_lock(conn, timeout_s: float) -> None:
    import asyncio
    waited = 0.0
    while not await conn.fetchval("SELECT pg_try_advisory_lock($1)", LOCK_KEY):
        if waited >= timeout_s:
            raise MigrationError(f"another migration run holds the lock (waited {timeout_s:.0f}s)")
        await asyncio.sleep(1.0)
        waited += 1.0


async def run(conn, migrations: list[Migration], *, dry_run: bool = False, allow_drift: bool = False,
              target: Optional[str] = None, lock_timeout_s: float = 60.0, log=print) -> RunResult:
    """Apply pending migrations on `conn` (an asyncpg connection, session-level)."""
    await _acquire_lock(conn, lock_timeout_s)
    try:
        result = RunResult()
        have_table = await conn.fetchval("SELECT to_regclass('public.schema_migrations') IS NOT NULL")
        applied: dict[str, Optional[str]] = {}
        if have_table:
            cols = await conn.fetchval(
                "SELECT COUNT(*) FROM information_schema.columns "
                "WHERE table_name = 'schema_migrations' AND column_name = 'checksum'")
            if cols:
                applied = {r["version"]: (r["checksum"].strip() if r["checksum"] else None)
                           for r in await conn.fetch("SELECT version, checksum FROM schema_migrations")}
            else:
                applied = {r["version"]: None for r in await conn.fetch("SELECT version FROM schema_migrations")}

        plan = make_plan(migrations, applied, target)
        result.pending = [m.version for m in plan.pending]
        result.drifted, result.unknown_applied = plan.drifted, plan.unknown_applied

        if plan.drifted and not allow_drift:
            lines = "; ".join(f"{v} (recorded {r[:8]}, file {c[:8]})" for v, r, c in plan.drifted)
            raise MigrationError(f"applied migration(s) were modified after being applied: {lines}. "
                                 "Never edit an applied migration; add a new one. (--allow-drift overrides)")
        if dry_run:
            return result

        if not have_table:
            await conn.execute(_ENSURE)
        await conn.execute(_ADD_CHECKSUM)

        for m in plan.pending:
            log(f"applying {m.version} ...")
            try:
                async with conn.transaction():
                    await conn.execute(m.sql)
                    await conn.execute(_RECORD, m.version, m.checksum)
            except Exception as exc:
                raise MigrationError(f"{m.version} failed and was rolled back: {exc}") from exc
            result.applied.append(m.version)
            log(f"applied {m.version}")

        for m in plan.adopt:                              # record checksums for legacy rows
            await conn.execute(_RECORD, m.version, m.checksum)
            result.adopted.append(m.version)
        return result
    finally:
        try:
            await conn.execute("SELECT pg_advisory_unlock($1)", LOCK_KEY)
        except Exception:
            pass
