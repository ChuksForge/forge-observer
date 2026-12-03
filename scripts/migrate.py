#!/usr/bin/env python3
"""
scripts/migrate.py: apply database migrations (deploy step).

    python scripts/migrate.py              apply everything pending
    python scripts/migrate.py --status     show applied / pending / drifted, change nothing
    python scripts/migrate.py --check      exit 2 if anything is pending (CI drift gate)
    python scripts/migrate.py --dry-run    same as --status
    python scripts/migrate.py --target 006_phase6_prompts

Connects as the table OWNER: DATABASE_ADMIN_URL, falling back to DATABASE_URL. Never run it with
the restricted forge_app role. Needs a direct or session-mode connection (see packages/ops/migrations.py).

Exit codes: 0 success, 1 failure, 2 pending migrations (--check only).
"""

from __future__ import annotations

import argparse
import asyncio
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from packages.ops.migrations import MigrationError, discover, run   # noqa: E402

SEED_DIR = Path(os.getenv("FORGE_MIGRATIONS_DIR", Path(__file__).resolve().parents[1] / "data" / "seed"))


def _dsn() -> str:
    dsn = os.getenv("DATABASE_ADMIN_URL") or os.getenv("DATABASE_URL")
    if not dsn:
        raise MigrationError("set DATABASE_ADMIN_URL (or DATABASE_URL) to the owner connection string")
    return dsn


async def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--status", "--dry-run", dest="dry_run", action="store_true")
    ap.add_argument("--check", action="store_true", help="exit 2 if migrations are pending")
    ap.add_argument("--allow-drift", action="store_true")
    ap.add_argument("--target")
    ap.add_argument("--lock-timeout", type=float, default=60.0)
    args = ap.parse_args(argv)

    try:
        migrations = discover(SEED_DIR)
        import asyncpg
        conn = await asyncpg.connect(_dsn(), timeout=30)
    except MigrationError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    except Exception as exc:
        print(f"error: cannot connect to the database: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1

    try:
        res = await run(conn, migrations, dry_run=args.dry_run or args.check, allow_drift=args.allow_drift,
                        target=args.target, lock_timeout_s=args.lock_timeout)
    except MigrationError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    finally:
        await conn.close()

    if args.dry_run or args.check:
        print(f"pending: {', '.join(res.pending) or 'none'}")
        if res.unknown_applied:
            print(f"note: applied in the database but not in this checkout: {', '.join(res.unknown_applied)}")
        return 2 if (args.check and res.pending) else 0
    print(f"done. applied: {', '.join(res.applied) or 'nothing to do'}"
          + (f"; adopted checksums: {', '.join(res.adopted)}" if res.adopted else ""))
    if res.unknown_applied:
        print(f"note: applied in the database but not in this checkout (rolling back a deploy?): "
              f"{', '.join(res.unknown_applied)}")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main(sys.argv[1:])))
