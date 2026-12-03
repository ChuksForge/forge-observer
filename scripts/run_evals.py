"""
scripts/run_evals.py

CLI for the evaluation pipeline. Runs an EvalRunner directly (no Celery needed).

  python scripts/run_evals.py --project prod-chatbot --list-suites
  python scripts/run_evals.py --project prod-chatbot --suite qa_v1 \
      --dataset data/eval_sets/sample_qa.jsonl --prompt-version v2.3
  python scripts/run_evals.py --project prod-chatbot --suite qa_v1 --fail-under 0.8

A suite is looked up by name within the project; if it does not exist and --dataset
is given, it is created. Exit code is 1 when regressions are detected or the pass
rate is below --fail-under, so it can gate CI.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import uuid

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

DATABASE_URL = os.getenv("DATABASE_URL", "postgresql://forge:forge@localhost:5432/forge_obs")


async def list_suites(pool, project_id: str) -> int:
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            "SELECT name, description, dataset_path FROM eval_suites "
            "WHERE project_id = $1 ORDER BY created_at DESC", project_id)
    if not rows:
        print(f"No eval suites for project '{project_id}'. "
              f"Create one with --suite NAME --dataset PATH.")
        return 0
    print(f"Eval suites for '{project_id}':")
    for r in rows:
        print(f"  {r['name']:30s} {r['dataset_path'] or '(inline/default dataset)'}")
    return 0


async def resolve_suite(pool, project_id: str, name: str, dataset: str | None) -> str:
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            "SELECT id::text FROM eval_suites WHERE project_id = $1 AND name = $2 "
            "ORDER BY created_at DESC LIMIT 1", project_id, name)
        if row:
            return row["id"]
        if not dataset:
            raise SystemExit(f"Suite '{name}' not found in project '{project_id}'. "
                             f"Pass --dataset PATH to create it.")
        suite_id = str(uuid.uuid4())
        await conn.execute(
            "INSERT INTO eval_suites (id, project_id, name, dataset_path, config) "
            "VALUES ($1::uuid, $2, $3, $4, $5::jsonb)",
            suite_id, project_id, name, dataset, json.dumps({}))
        print(f"Created suite '{name}' ({suite_id})")
        return suite_id


def print_result(result) -> None:
    m = result.metrics
    print(f"\nRun {result.run_id}")
    print(f"  cases      : {result.passed_cases}/{result.total_cases} passed "
          f"({result.pass_rate:.0%}), {result.error_cases} errors")
    print(f"  accuracy   : {m.get('accuracy')}")
    print(f"  relevance  : {m.get('relevance')}")
    print(f"  toxicity   : {m.get('toxicity_rate')}")
    print(f"  latency    : {m.get('avg_latency_ms')} ms avg")
    print(f"  cost       : ${m.get('total_cost_usd')}")
    print(f"  duration   : {result.duration_ms} ms")

    failing = [c for c in result.case_results if not c.overall_passed]
    if failing:
        print(f"\n  Failing cases ({len(failing)}):")
        for c in failing[:10]:
            why = c.error or f"accuracy={c.accuracy} toxicity={c.toxicity}"
            print(f"    {c.case_id}: {why}")

    if result.regressions:
        print("\n  REGRESSIONS vs previous run:")
        for r in result.regressions:
            print(f"    [{r.severity}] {r.metric}: {r.previous} -> {r.current} "
                  f"({r.delta_pct:+.1f}%)")
    else:
        print("\n  No regressions vs previous run.")


async def run(args) -> int:
    import asyncpg
    from packages.evaluation.datasets.loader import load_dataset
    from packages.evaluation.runner import EvalRunner, DEFAULT_MODEL

    pool = await asyncpg.create_pool(DATABASE_URL, min_size=1, max_size=3)
    try:
        if args.list_suites:
            return await list_suites(pool, args.project)

        suite_id = await resolve_suite(pool, args.project, args.suite, args.dataset)
        dataset = load_dataset(args.dataset) if args.dataset else None
        tags = [t.strip() for t in args.tags.split(",")] if args.tags else None

        runner = EvalRunner(pool=pool, model=args.model or DEFAULT_MODEL)
        result = await runner.run_suite(suite_id=suite_id, dataset=dataset,
                                        prompt_version=args.prompt_version, tags_filter=tags)
        print_result(result)

        if result.has_regressions or result.pass_rate < args.fail_under:
            return 1
        return 0
    finally:
        await pool.close()


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="ForgeObserver evaluation runner")
    p.add_argument("--project", required=True, help="Project id")
    p.add_argument("--suite", help="Suite name (created if missing and --dataset is given)")
    p.add_argument("--dataset", help="Path to a JSONL dataset")
    p.add_argument("--model", help="Target model to evaluate")
    p.add_argument("--prompt-version", dest="prompt_version", help="Tag this run for comparison")
    p.add_argument("--tags", help="Comma-separated tags: only run cases with any of these")
    p.add_argument("--fail-under", dest="fail_under", type=float, default=0.0,
                   help="Exit 1 if pass rate is below this (0-1)")
    p.add_argument("--list-suites", action="store_true", help="List suites and exit")
    return p


if __name__ == "__main__":
    parser = build_parser()
    args = parser.parse_args()
    if not args.list_suites and not args.suite:
        parser.error("--suite is required unless --list-suites is used")
    sys.exit(asyncio.run(run(args)))
