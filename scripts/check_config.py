#!/usr/bin/env python3
"""
scripts/check_config.py: validate production configuration before deploying.

    FORGE_ENV=production python scripts/check_config.py --service api
    python scripts/check_config.py --service ingest --env-file prod.env     # KEY=VALUE lines

Exit 1 if any error; warnings are printed but do not fail. Values are never printed.
"""

import argparse
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from packages.ops.prodcheck import check_config   # noqa: E402


def load_env_file(path: str) -> dict:
    env = {}
    for line in Path(path).read_text().splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            k, _, v = line.partition("=")
            env[k.strip()] = v.strip().strip('"').strip("'")
    return env


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--service", required=True, choices=["api", "ingest", "worker", "beat"])
    ap.add_argument("--env-file")
    args = ap.parse_args()
    env = load_env_file(args.env_file) if args.env_file else dict(os.environ)
    findings = check_config(env, args.service)
    if env.get("FORGE_ENV", "development").lower() not in ("production", "staging"):
        print("FORGE_ENV is not production/staging: nothing to check")
        return 0
    for f in findings:
        print(f)
    errors = [f for f in findings if f.severity == "error"]
    print(f"{args.service}: {len(errors)} error(s), {len(findings) - len(errors)} warning(s)")
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main())
