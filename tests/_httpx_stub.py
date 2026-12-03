"""Installs a minimal httpx stand-in ONLY when httpx is not installed (offline sandboxes).
CI and dev machines have the real httpx, in which case this does nothing."""

from __future__ import annotations

import sys
import types


def install() -> None:
    try:
        import httpx  # noqa: F401
        return
    except ImportError:
        pass

    class Client:
        def __init__(self, *a, **k): pass
        def __enter__(self): return self
        def __exit__(self, *a): return False

    stub = types.ModuleType("httpx")
    stub.Client = stub.AsyncClient = Client
    stub.ConnectError = type("ConnectError", (Exception,), {})
    stub.TimeoutException = type("TimeoutException", (Exception,), {})
    sys.modules["httpx"] = stub
