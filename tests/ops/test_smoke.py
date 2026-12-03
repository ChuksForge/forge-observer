"""tests/ops/test_smoke.py: the smoke test, run against real local HTTP servers (stdlib)."""

from __future__ import annotations

import json
import os
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "../.."))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "../../scripts"))

import smoke_test as smoke

KEY = "fobs_" + "a" * 43
PROJECT = "acme_chat"


class World:
    """A tiny stand-in for the deployed system. Flags break individual behaviours."""

    def __init__(self, **flags):
        self.flags = {"schema": "ok", "pipeline_ok": True, "auth": True, "visible_after": 0.0, "isolation": True,
                      "ingest_ok": True, **flags}
        self.spans: dict[str, float] = {}
        self.t0 = time.monotonic()


def make_servers(world: World):
    class Api(BaseHTTPRequestHandler):
        def log_message(self, *a): pass

        def _send(self, code, body):
            data = json.dumps(body).encode()
            self.send_response(code); self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data))); self.end_headers(); self.wfile.write(data)

        def do_GET(self):
            path = self.path.split("?")[0]
            if path == "/health":
                return self._send(200, {"status": "ok"})
            if path == "/health/ready":
                if world.flags["schema"] == "pending_migrations":
                    return self._send(503, {"status": "not_ready", "schema": "pending_migrations", "expected": "009_x"})
                return self._send(200, {"status": "ready", "schema": world.flags["schema"]})
            authed = self.headers.get("Authorization", "") == f"Bearer {KEY}"
            if world.flags["auth"] and not authed:
                return self._send(401, {"detail": "no"})
            if path.startswith("/api/v1/traces/"):
                sid = path.rsplit("/", 1)[-1]
                born = world.spans.get(sid)
                if born is not None and time.monotonic() - born >= world.flags["visible_after"]:
                    return self._send(200, {"span_id": sid})
                return self._send(404, {"detail": "not found"})
            return self._send(200, {"traces": []})

    class Ingest(BaseHTTPRequestHandler):
        def log_message(self, *a): pass

        def _send(self, code, body):
            data = json.dumps(body).encode()
            self.send_response(code); self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data))); self.end_headers(); self.wfile.write(data)

        def do_GET(self):
            path = self.path
            if path == "/health":
                return self._send(200, {"status": "ok"})
            if path == "/health/ready":
                return self._send(200 if world.flags["ingest_ok"] else 503, {"ready": world.flags["ingest_ok"]})
            if path == "/health/pipeline":
                ok = world.flags["pipeline_ok"]
                return self._send(200 if ok else 503, {"status": "ok" if ok else "degraded",
                                                       "problems": [] if ok else ["consumer heartbeat missing or stale"]})
            self._send(404, {})

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))) or b"{}")
            if world.flags["auth"] and self.headers.get("Authorization", "") != f"Bearer {KEY}":
                return self._send(401, {"detail": "no"})
            spans = body.get("spans", [])
            if world.flags["isolation"] and any(s["project_id"] != PROJECT for s in spans):
                return self._send(403, {"detail": "wrong project"})
            for s in spans:
                world.spans[s["span_id"]] = time.monotonic()
            self._send(200, {"accepted": len(spans), "rejected": 0})

    servers = []
    for handler in (Api, Ingest):
        srv = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        servers.append(srv)
    return servers


@pytest.fixture
def world():
    w = World()
    api, ingest = make_servers(w)
    w.api = f"http://127.0.0.1:{api.server_address[1]}"
    w.ingest = f"http://127.0.0.1:{ingest.server_address[1]}"
    yield w
    api.shutdown(); ingest.shutdown()


def run(w, **kw):
    kw.setdefault("poll_interval", 0.02)
    kw.setdefault("timeout", 2.0)
    return smoke.run_smoke(w.api, w.ingest, **kw)


def by_name(checks):
    return {c.name: c for c in checks}


def failures(checks):
    return [c.name for c in checks if c.status == "FAIL"]


def test_a_healthy_environment_passes_every_check_end_to_end(world):
    checks = run(world, api_key=KEY, project=PROJECT)
    assert failures(checks) == [] and by_name(checks)["span visible in the API"].status == "PASS"
    assert len(world.spans) == 1                                    # exactly one span was sent


def test_without_a_key_the_end_to_end_check_is_skipped_but_the_rest_run(world):
    checks = run(world)
    assert by_name(checks)["end-to-end span"].status == "SKIP" and failures(checks) == []


def test_pending_migrations_fail_readiness(world):
    world.flags["schema"] = "pending_migrations"
    c = by_name(run(world))["api readiness"]
    assert c.status == "FAIL" and "009_x" in c.detail


def test_a_dead_consumer_fails_the_pipeline_check_unless_explicitly_allowed(world):
    world.flags["pipeline_ok"] = False
    name = "pipeline (consumer alive, queue not backed up)"
    assert by_name(run(world))[name].status == "FAIL"
    assert by_name(run(world, allow_degraded_pipeline=True))[name].status == "WARN"


def test_an_open_api_in_production_is_a_failure(world):
    world.flags["auth"] = False
    f = failures(run(world))
    assert "api refuses unauthenticated requests" in f and "ingest refuses a missing key" in f


def test_auth_checks_can_be_skipped_for_dev_environments(world):
    world.flags["auth"] = False
    assert failures(run(world, expect_auth=False)) == []


def test_a_span_that_never_arrives_fails_with_a_useful_hint(world):
    world.flags["visible_after"] = 999
    c = by_name(run(world, api_key=KEY, project=PROJECT, timeout=0.3))["span visible in the API"]
    assert c.status == "FAIL" and "consumer" in c.detail


def test_slow_delivery_passes_but_warns_about_latency(world):
    world.flags["visible_after"] = 0.0
    clock_vals = iter([0.0, 6.0, 6.0, 6.0, 6.0])            # first poll succeeds, measured as 6 seconds
    checks = smoke.run_smoke(world.api, world.ingest, api_key=KEY, project=PROJECT, timeout=30,
                             clock=lambda: next(clock_vals, 6.0), sleep=lambda s: None)
    c = by_name(checks)
    assert c["span visible in the API"].status == "PASS" and c["end-to-end latency"].status == "WARN"


def test_a_key_that_can_write_to_other_projects_fails_the_isolation_check(world):
    world.flags["isolation"] = False
    assert "key cannot write to another project" in failures(run(world, api_key=KEY, project=PROJECT))


def test_an_unreachable_service_is_reported_not_raised():
    checks = smoke.run_smoke("http://127.0.0.1:1", "http://127.0.0.1:1", timeout=0.1, poll_interval=0.01)
    assert "api liveness" in [c.name for c in checks if c.status == "FAIL"]
    assert all("Error" in c.detail or c.detail for c in checks if c.status == "FAIL")


def test_the_key_never_appears_in_output(world, capsys):
    rc = smoke.main(["--api", world.api, "--ingest", world.ingest, "--api-key", KEY, "--project", PROJECT,
                     "--timeout", "2", "--json"])
    out = capsys.readouterr().out
    assert rc == 0 and KEY not in out


def test_cli_exit_code_is_nonzero_when_a_check_fails(world, capsys):
    world.flags["schema"] = "pending_migrations"
    assert smoke.main(["--api", world.api, "--ingest", world.ingest]) == 1
    assert "FAIL  api readiness" in capsys.readouterr().out
