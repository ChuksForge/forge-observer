#!/usr/bin/env python3
"""
scripts/replay_dead_letter.py: put dead-lettered spans back on the ingest queue.

    python scripts/replay_dead_letter.py --dry-run             # what is in the dead letter list
    python scripts/replay_dead_letter.py --limit 500            # replay up to 500 spans
    python scripts/replay_dead_letter.py --drop-malformed       # also discard items that cannot be replayed

Spans land in the dead letter list (forge:ingest:dead_letter) when the consumer could not write them for a
non-infrastructure reason, with the error recorded. FIX THE CAUSE FIRST (a bad migration, a too-long field,
a schema mismatch), otherwise they fail again and come straight back. Replay is safe to repeat: the
consumer inserts with ON CONFLICT (span_id) DO NOTHING.

Items are removed from the dead letter list only after they are re-queued; on any error the batch is put back.
Uses REDIS_URL. Never prints span contents (they hold prompts), only counts and error summaries.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from collections import Counter

QUEUE_KEY = "forge:ingest:spans"
DEAD_KEY = "forge:ingest:dead_letter"


def classify(item: str):
    """-> ('span', envelope_json, error) or ('malformed', None, reason)."""
    try:
        d = json.loads(item)
    except ValueError:
        return "malformed", None, "not JSON"
    if not isinstance(d, dict) or not isinstance(d.get("span"), dict):
        return "malformed", None, (d.get("error", "no span") if isinstance(d, dict) else "not an object")
    return "span", json.dumps({"span": d["span"], "replayed": True}), str(d.get("error", ""))[:80]


async def replay(redis, *, limit: int, dry_run: bool, drop_malformed: bool, batch: int = 100) -> dict:
    stats = {"replayed": 0, "malformed": 0, "dropped": 0, "remaining": 0, "errors": Counter()}
    if dry_run:
        for item in await redis.lrange(DEAD_KEY, 0, limit - 1):
            kind, _, err = classify(item)
            stats["errors"][err or kind] += 1
            stats["replayed" if kind == "span" else "malformed"] += 1
        stats["remaining"] = await redis.llen(DEAD_KEY)
        return stats

    # Snapshot how many to process: items we keep are appended to the same list and must not be re-popped.
    total = min(limit, await redis.llen(DEAD_KEY))
    done = 0
    while done < total:
        items = await redis.lpop(DEAD_KEY, min(batch, total - done))
        if not items:
            break
        spans, keep = [], []
        for item in items:
            kind, envelope, err = classify(item)
            if kind == "span":
                spans.append(envelope)
                stats["errors"][err or "unknown"] += 1
            elif drop_malformed:
                stats["dropped"] += 1
            else:
                keep.append(item)
                stats["malformed"] += 1
        try:
            if spans:
                await redis.rpush(QUEUE_KEY, *spans)
            if keep:
                await redis.rpush(DEAD_KEY, *keep)
        except Exception:
            await redis.lpush(DEAD_KEY, *reversed(items))            # put everything back, in order
            raise
        stats["replayed"] += len(spans)
        done += len(items)
    stats["remaining"] = await redis.llen(DEAD_KEY)
    return stats


async def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--limit", type=int, default=1000)
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--drop-malformed", action="store_true")
    args = ap.parse_args(argv)
    import redis.asyncio as aioredis
    client = aioredis.from_url(os.getenv("REDIS_URL", "redis://localhost:6379/0"), decode_responses=True)
    try:
        s = await replay(client, limit=args.limit, dry_run=args.dry_run, drop_malformed=args.drop_malformed)
    finally:
        await client.aclose()
    verb = "would replay" if args.dry_run else "replayed"
    print(f"{verb} {s['replayed']} spans; malformed {s['malformed']}; dropped {s['dropped']}; remaining in dead letter: {s['remaining']}")
    for err, n in s["errors"].most_common(8):
        print(f"  {n:>6}  {err}")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main(sys.argv[1:])))
