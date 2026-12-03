#!/usr/bin/env python3
"""
scripts/smoke_test.py: post-deploy smoke test for a running ForgeObserver environment.

    python scripts/smoke_test.py --api https://api.example.com --ingest https://ingest.example.com
    python scripts/smoke_test.py --api ... --ingest ... --api-key fobs_... --project acme_chat

Without a key it checks health, readiness (including "migrations applied"), pipeline liveness, and that
unauthenticated requests are refused. With a key and project it also sends one span through ingest and
waits for it to appear in the API (the "trace within 2 seconds" promise, measured), and checks
the key cannot write into another project. The test span counts as ONE trace against the plan.

Standard library only. Exit 0 if no check failed, 1 otherwise. Never prints the key.
"""

from __future__ import annotations

import argparse
import json
import sys
import time
import uuid
import urllib.error
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Optional


@dataclass
class Check:
    name: str
    status: str            # PASS | FAIL | WARN | SKIP
    detail: str = ""


def http(method: str, url: str, headers: Optional[dict] = None, body: Optional[dict] = None,
         timeout: float = 10.0) -> tuple[int, Any]:
    """(status, parsed JSON or text). Network errors return status 0."""
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method,
                                 headers={"Content-Type": "application/json", "User-Agent": "forge-smoke/1", **(headers or {})})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            raw, status = r.read().decode("utf-8", "replace"), r.status
    except urllib.error.HTTPError as e:
        raw, status = e.read().decode("utf-8", "replace"), e.code
    except Exception as e:                                         # DNS, refused, timeout, TLS
        return 0, f"{type(e).__name__}: {e}"
    try:
        return status, json.loads(raw)
    except ValueError:
        return status, raw


def _span(project: str, span_id: str) -> dict:
    now = datetime.now(timezone.utc).isoformat()
    return {"span_id": span_id, "trace_id": str(uuid.uuid4()), "project_id": project, "name": "smoke_test",
            "kind": "llm", "status": "ok", "model": "smoke-test", "provider": "forge", "prompt": "smoke test",
            "response": "ok", "latency_ms": 1, "metadata": {"smoke_test": True}, "started_at": now, "ended_at": now}


def run_smoke(api: str, ingest: str, *, api_key: Optional[str] = None, project: Optional[str] = None,
              timeout: float = 30.0, poll_interval: float = 0.5, expect_auth: bool = True,
              allow_degraded_pipeline: bool = False, request=http, sleep=time.sleep,
              clock=time.monotonic) -> list[Check]:
    api, ingest = api.rstrip("/"), ingest.rstrip("/")
    out: list[Check] = []

    def add(name, ok, detail="", warn=False):
        out.append(Check(name, "PASS" if ok else ("WARN" if warn else "FAIL"), detail))

    s, b = request("GET", f"{api}/health")
    add("api liveness", s == 200, f"HTTP {s}")
    s, b = request("GET", f"{api}/health/ready")
    schema = b.get("schema") if isinstance(b, dict) else None
    add("api readiness", s == 200 and schema in ("ok", "skipped"),
        f"HTTP {s}" + (f", schema={schema}" if schema else "") + (f", expected {b.get('expected')}" if isinstance(b, dict) and b.get("expected") else ""))
    s, b = request("GET", f"{ingest}/health")
    add("ingest liveness", s == 200, f"HTTP {s}")
    s, b = request("GET", f"{ingest}/health/ready")
    add("ingest readiness", s == 200, f"HTTP {s}")
    s, b = request("GET", f"{ingest}/health/pipeline")
    detail = f"HTTP {s}" + (f", {b.get('problems')}" if isinstance(b, dict) and b.get("problems") else "")
    add("pipeline (consumer alive, queue not backed up)", s == 200, detail, warn=allow_degraded_pipeline)

    if expect_auth:
        s, _ = request("GET", f"{api}/api/v1/traces?project_id=smoke")
        add("api refuses unauthenticated requests", s in (401, 403), f"HTTP {s} (expected 401/403)")
        s, _ = request("POST", f"{ingest}/ingest/spans", body={"spans": []})
        add("ingest refuses a missing key", s == 401, f"HTTP {s} (expected 401)")
        s, _ = request("POST", f"{ingest}/ingest/spans", {"Authorization": "Bearer fobs_" + "x" * 40}, {"spans": []})
        add("ingest refuses an invalid key", s == 401, f"HTTP {s} (expected 401)")

    if not (api_key and project):
        out.append(Check("end-to-end span", "SKIP", "no --api-key/--project given"))
        return out

    auth = {"Authorization": f"Bearer {api_key}"}
    span_id = str(uuid.uuid4())
    s, b = request("POST", f"{ingest}/ingest/spans", auth, {"spans": [_span(project, span_id)]})
    accepted = isinstance(b, dict) and b.get("accepted", 0) >= 1
    add("ingest accepts a span with the key", s == 200 and accepted, f"HTTP {s}")
    if s == 200 and accepted:
        t0, seen = clock(), None
        while clock() - t0 < timeout:
            st, _ = request("GET", f"{api}/api/v1/traces/{span_id}?project_id={project}", auth)
            if st == 200:
                seen = clock() - t0
                break
            sleep(poll_interval)
        add("span visible in the API", seen is not None,
            f"after {seen:.1f}s" if seen is not None else f"not found within {timeout:.0f}s (consumer down or queue backed up?)")
        if seen is not None and seen > 5:
            add("end-to-end latency", False, f"{seen:.1f}s is slower than expected (target: a few seconds)", warn=True)

    s, _ = request("POST", f"{ingest}/ingest/spans", auth, {"spans": [_span(project + "_other", str(uuid.uuid4()))]})
    add("key cannot write to another project", s == 403, f"HTTP {s} (expected 403)")
    return out


def main(argv: Optional[list[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--api", required=True)
    ap.add_argument("--ingest", required=True)
    ap.add_argument("--api-key")
    ap.add_argument("--project")
    ap.add_argument("--timeout", type=float, default=30.0)
    ap.add_argument("--no-expect-auth", action="store_true", help="skip auth checks (dev environments)")
    ap.add_argument("--allow-degraded-pipeline", action="store_true")
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args(argv)
    checks = run_smoke(a.api, a.ingest, api_key=a.api_key, project=a.project, timeout=a.timeout,
                       expect_auth=not a.no_expect_auth, allow_degraded_pipeline=a.allow_degraded_pipeline)
    if a.json:
        print(json.dumps([c.__dict__ for c in checks], indent=2))
    else:
        for c in checks:
            print(f"{c.status:<5} {c.name}" + (f": {c.detail}" if c.detail else ""))
    failed = [c for c in checks if c.status == "FAIL"]
    print(f"\n{len(checks) - len(failed)} ok/skipped, {len(failed)} failed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
