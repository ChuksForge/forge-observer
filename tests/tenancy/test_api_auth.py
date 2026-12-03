"""
tests/tenancy/test_api_auth.py: API authentication, project access and admin checks (FastAPI).
Postgres is replaced by a fake pool; Clerk verification by an injected decoder.
"""

from __future__ import annotations

import os
import sys

import pytest

pytest.importorskip("fastapi")
from fastapi import Depends, FastAPI, Request   # noqa: E402
from fastapi.testclient import TestClient       # noqa: E402

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "../.."))

from apps.api.dependencies.auth import AdminDep, AuthDep, require_auth   # noqa: E402
from apps.api.dependencies import auth as auth_mod, tenancy as ten_mod    # noqa: E402
from apps.api.dependencies.tenancy import Principal, principal_of         # noqa: E402
from packages.tenancy import ClerkVerifier, KeyRecord, KeyResolver, generate_api_key  # noqa: E402

RAW, _, _ = generate_api_key()
ORG = "11111111-1111-1111-1111-111111111111"


class FakeCache:
    def __init__(self): self.d = {}
    async def get(self, k): return self.d.get(k)
    async def set(self, k, v, ex): self.d[k] = v
    async def delete(self, *ks): [self.d.pop(k, None) for k in ks]


class FakeConn:
    def __init__(self, projects): self.projects = projects
    async def fetchrow(self, sql, *a):
        assert "forge_resolve_clerk_org" in sql
        return {"r_org_id": ORG, "r_plan": "free"}
    async def fetchval(self, sql, *a):
        assert "FROM projects" in sql
        key, org = a
        return 1 if (org, key) in self.projects else None


class Acquire:
    def __init__(self, conn): self.conn = conn
    async def __aenter__(self): return self.conn
    async def __aexit__(self, *a): return False
    def __await__(self):
        async def f(): return self.conn
        return f().__await__()


class FakePool:
    def __init__(self, projects): self.conn = FakeConn(projects)
    def acquire(self): return Acquire(self.conn)


def make_app(rec=None, claims=None, projects=()):
    app = FastAPI()

    async def fetch(digest): return rec
    app.state.key_resolver = KeyResolver(FakeCache(), fetch)
    app.state.clerk = ClerkVerifier("u", "iss", decode=lambda t: claims) if claims is not None else None
    app.state.db = FakePool(set(projects))

    @app.get("/who", dependencies=[AuthDep])
    async def who(request: Request, project_id: str = None):
        p = principal_of(request)
        return {"kind": p.kind, "org": p.org_id, "role": p.role, "project": p.project_key}

    @app.post("/admin")
    async def admin(p: Principal = AdminDep):
        return {"ok": True}

    return app


def rec(**kw):
    base = dict(key_id="k", org_id=ORG, project_id="pid", project_key="acme_chat", plan="free", scopes=("ingest", "api"))
    base.update(kw)
    return KeyRecord(**base)


@pytest.fixture(autouse=True)
def enforced(monkeypatch):
    monkeypatch.setenv("FORGE_AUTH_MODE", "enforced")
    auth_mod._identity_cache.clear()
    ten_mod._project_cache.clear()


def get(app, path="/who", token=RAW, **params):
    h = {"Authorization": f"Bearer {token}"} if token else {}
    return TestClient(app).get(path, headers=h, params=params)


def test_dev_mode_acts_as_default_org_admin_without_a_token(monkeypatch):
    monkeypatch.setenv("FORGE_AUTH_MODE", "dev")
    r = get(make_app(), token=None)
    assert r.status_code == 200 and r.json()["kind"] == "dev" and r.json()["role"] == "admin"


def test_legacy_auth_required_flag_means_enforced(monkeypatch):
    monkeypatch.delenv("FORGE_AUTH_MODE", raising=False)
    monkeypatch.setenv("FORGE_AUTH_REQUIRED", "true")
    assert get(make_app(rec()), token=None).status_code == 401


def test_enforced_requires_a_bearer_token():
    assert get(make_app(rec()), token=None).status_code == 401


def test_valid_api_key_authenticates_as_a_member_bound_to_its_project():
    r = get(make_app(rec()))
    assert r.status_code == 200 and r.json() == {"kind": "api_key", "org": ORG, "role": "member", "project": "acme_chat"}


def test_unknown_or_revoked_key_is_401():
    assert get(make_app(None)).status_code == 401


def test_key_without_api_scope_is_403():
    assert get(make_app(rec(scopes=("ingest",)))).status_code == 403


def test_api_key_cannot_query_another_project():
    app = make_app(rec())
    assert get(app, project_id="acme_chat").status_code == 200
    r = get(app, project_id="other_project")
    assert r.status_code == 403 and "acme_chat" in r.json()["detail"]


def test_session_token_without_clerk_configured_is_refused_clearly():
    r = get(make_app(None, claims=None), token="eyJ.session.token")
    assert r.status_code == 401 and "Clerk is not configured" in r.json()["detail"]


def test_clerk_user_maps_to_org_and_role():
    app = make_app(claims={"sub": "u1", "org_id": "org_c", "org_slug": "acme", "org_role": "org:admin"})
    r = get(app, token="eyJ.session.token")
    assert r.status_code == 200 and r.json()["kind"] == "user" and r.json()["org"] == ORG and r.json()["role"] == "admin"


def test_clerk_user_without_an_active_org_is_403():
    assert get(make_app(claims={"sub": "u1"}), token="eyJ.x.y").status_code == 403


def test_user_can_only_query_projects_of_their_org():
    app = make_app(claims={"sub": "u1", "org_id": "org_c", "org_role": "org:member"}, projects=[(ORG, "mine")])
    assert get(app, token="eyJ.x.y", project_id="mine").status_code == 200
    assert get(app, token="eyJ.x.y", project_id="theirs").status_code == 404


def test_admin_endpoints_need_an_admin_user():
    admin = make_app(claims={"sub": "u1", "org_id": "o", "org_role": "org:admin"})
    member = make_app(claims={"sub": "u1", "org_id": "o", "org_role": "org:member"})
    keyed = make_app(rec())
    h = lambda t: {"Authorization": f"Bearer {t}"}                                 # noqa: E731
    assert TestClient(admin).post("/admin", headers=h("eyJ.x.y")).status_code == 200
    assert TestClient(member).post("/admin", headers=h("eyJ.x.y")).status_code == 403
    assert TestClient(keyed).post("/admin", headers=h(RAW)).status_code == 403     # keys never administer
