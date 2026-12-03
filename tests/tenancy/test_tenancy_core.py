"""tests/tenancy/test_tenancy_core.py: API keys, plans, key resolver, usage metering, Stripe, Clerk."""

from __future__ import annotations

import asyncio
import json
import os
import sys
import tempfile
from datetime import datetime, timezone

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "../.."))

from packages.tenancy import (
    AuthError, ClerkVerifier, DEFAULT_PLANS, KeyRecord, KeyResolver, PlanChange, SignatureError,
    StripeClient, UsageMeter, claims_to_identity, count_traces, flush_counters, generate_api_key,
    get_plan, hash_key, load_plans, looks_like_key, next_period_start, period_key, plan_from_event,
    usage_key, verify_signature,
)
from packages.tenancy.billing import parse_event, sign_payload
from packages.tenancy.resolver import CACHE_PREFIX
from packages.tenancy.usage import parse_usage_key


def run(coro):
    return asyncio.run(coro)


# ── keys ──────────────────────────────────────────────────────────────────────

def test_generated_keys_are_unique_well_formed_and_hash_matches():
    raw, prefix, digest = generate_api_key()
    raw2, _, digest2 = generate_api_key()
    assert looks_like_key(raw) and raw.startswith(prefix) and len(prefix) == 12 <= 16
    assert digest == hash_key(raw) and len(digest) == 64 and raw != raw2 and digest != digest2


@pytest.mark.parametrize("bad", ["", None, "fobs_short", "sk-abc", "fobs_" + "a" * 200,
                                 "fobs_" + "a" * 40 + " ", "FOBS_" + "a" * 40, "fobs_" + "a/b" * 20])
def test_malformed_keys_are_rejected(bad):
    assert not looks_like_key(bad)


# ── plans ─────────────────────────────────────────────────────────────────────

def test_default_free_tier_is_ten_thousand_traces():
    assert DEFAULT_PLANS["free"].traces_per_month == 10_000
    assert DEFAULT_PLANS["enterprise"].traces_per_month is None


def test_unknown_plan_falls_back_to_the_most_restrictive_not_unlimited():
    assert get_plan("platinum-typo").name == "free"
    assert get_plan(None).name == "free"
    assert get_plan("pro").name == "pro"


def test_plans_file_overrides_and_adds_plans():
    with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as fh:
        json.dump({"free": {"traces_per_month": 5}, "team": {"traces_per_month": 99, "max_projects": 10}}, fh)
    try:
        plans = load_plans(fh.name)
    finally:
        os.unlink(fh.name)
    assert plans["free"].traces_per_month == 5 and plans["free"].eval_runs_per_month == 100
    assert plans["team"].traces_per_month == 99 and plans["pro"].traces_per_month == 1_000_000


@pytest.mark.parametrize("bad", [[], {"free": 3}, {"free": {"nope": 1}}, {"free": {"traces_per_month": -1}},
                                 {"free": {"traces_per_month": "10"}}, {"free": {"traces_per_month": True}}])
def test_invalid_plans_files_are_rejected(bad):
    with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as fh:
        json.dump(bad, fh)
    try:
        with pytest.raises(ValueError):
            load_plans(fh.name)
    finally:
        os.unlink(fh.name)


def test_period_helpers_cross_year_boundary():
    dec = datetime(2026, 12, 31, 23, 59, tzinfo=timezone.utc)
    assert period_key(dec) == "202612"
    assert next_period_start(dec) == datetime(2027, 1, 1, tzinfo=timezone.utc)
    assert next_period_start(datetime(2026, 2, 10, tzinfo=timezone.utc)).month == 3


# ── key resolver ──────────────────────────────────────────────────────────────

class FakeCache:
    def __init__(self, broken=False):
        self.store, self.ttls, self.broken = {}, {}, broken
        self.gets = self.sets = 0

    async def get(self, key):
        self.gets += 1
        if self.broken:
            raise ConnectionError("redis down")
        return self.store.get(key)

    async def set(self, key, value, ex):
        self.sets += 1
        if self.broken:
            raise ConnectionError("redis down")
        self.store[key], self.ttls[key] = value, ex

    async def delete(self, *keys):
        if self.broken:
            raise ConnectionError("redis down")
        for k in keys:
            self.store.pop(k, None)


def record(**kw):
    base = dict(key_id="k1", org_id="o1", project_id="p-uuid", project_key="acme_chat", plan="free",
                scopes=("ingest", "api"))
    base.update(kw)
    return KeyRecord(**base)


class FakeDB:
    def __init__(self, rec=None, error=None):
        self.rec, self.error, self.calls = rec, error, []

    async def fetch(self, digest):
        self.calls.append(digest)
        if self.error:
            raise self.error
        return self.rec


def resolver(cache, db, **kw):
    return KeyResolver(cache, db.fetch, **kw)


RAW, _, DIGEST = generate_api_key()


def test_resolve_hits_db_once_then_serves_from_cache():
    cache, db = FakeCache(), FakeDB(record())
    r = resolver(cache, db)
    assert run(r.resolve(RAW)).project_key == "acme_chat"
    assert run(r.resolve(RAW)).org_id == "o1"
    assert db.calls == [DIGEST] and cache.ttls[CACHE_PREFIX + DIGEST] == 300


def test_malformed_key_never_touches_cache_or_db():
    cache, db = FakeCache(), FakeDB(record())
    assert run(resolver(cache, db).resolve("not-a-key")) is None
    assert cache.gets == 0 and db.calls == []


def test_unknown_key_is_negatively_cached():
    cache, db = FakeCache(), FakeDB(None)
    r = resolver(cache, db)
    assert run(r.resolve(RAW)) is None and run(r.resolve(RAW)) is None
    assert len(db.calls) == 1 and cache.ttls[CACHE_PREFIX + DIGEST] == 30


def test_revocation_takes_effect_immediately_after_invalidate():
    cache, db = FakeCache(), FakeDB(record())
    r = resolver(cache, db)
    assert run(r.resolve(RAW)) is not None
    db.rec = None                                  # revoked in Postgres
    assert run(r.resolve(RAW)) is not None         # still served from cache until invalidated
    run(r.invalidate(DIGEST))
    assert run(r.resolve(RAW)) is None


def test_expired_key_is_refused_even_from_cache_and_ttl_is_capped():
    now = [1000.0]
    cache, db = FakeCache(), FakeDB(record(expires_at=1100.0))
    r = resolver(cache, db, clock=lambda: now[0])
    assert run(r.resolve(RAW)) is not None
    assert cache.ttls[CACHE_PREFIX + DIGEST] == 100         # min(300, seconds until expiry)
    now[0] = 1100.0
    assert run(r.resolve(RAW)) is None


def test_database_record_that_is_already_expired_is_refused():
    r = resolver(FakeCache(), FakeDB(record(expires_at=500.0)), clock=lambda: 1000.0)
    assert run(r.resolve(RAW)) is None


def test_cache_outage_falls_back_to_the_database():
    db = FakeDB(record())
    assert run(resolver(FakeCache(broken=True), db).resolve(RAW)).org_id == "o1"
    assert len(db.calls) == 1


def test_corrupt_cache_entry_is_ignored():
    cache, db = FakeCache(), FakeDB(record())
    cache.store[CACHE_PREFIX + DIGEST] = "{not json"
    assert run(resolver(cache, db).resolve(RAW)).org_id == "o1"


def test_database_errors_propagate_so_ingest_can_return_503_not_401():
    with pytest.raises(ConnectionError):
        run(resolver(FakeCache(), FakeDB(error=ConnectionError("pg down"))).resolve(RAW))


def test_record_roundtrip_and_scope_check():
    rec = record(expires_at=12.5)
    assert KeyRecord.from_json(rec.to_json()) == rec
    assert rec.allows("ingest") and not rec.allows("admin")


# ── usage metering ────────────────────────────────────────────────────────────

class FakeCounters:
    def __init__(self):
        self.v, self.ttl = {}, {}

    async def incrby(self, key, n):
        self.v[key] = self.v.get(key, 0) + n
        return self.v[key]

    async def get(self, key):
        return None if key not in self.v else str(self.v[key])

    async def expire(self, key, seconds):
        self.ttl[key] = seconds


NOW = datetime(2026, 11, 18, 12, 0, tzinfo=timezone.utc)
FREE, PRO, ENT = DEFAULT_PLANS["free"], DEFAULT_PLANS["pro"], DEFAULT_PLANS["enterprise"]


def meter(counters=None, seed=None):
    return UsageMeter(counters or FakeCounters(), seed=seed, clock=lambda: NOW)


def test_count_traces_counts_only_root_spans():
    spans = [{"span_id": "a"}, {"span_id": "b", "parent_span_id": "a"}, {"span_id": "c", "parent_span_id": None},
             {"span_id": "d", "parent_span_id": ""}]
    assert count_traces(spans) == 3 and count_traces([]) == 0


def test_under_the_cap_is_allowed_and_counted():
    c = FakeCounters()
    d = run(meter(c).check_and_incr("o1", FREE, 100))
    assert d.allowed and d.used == 100 and d.limit == 10_000 and d.remaining == 9_900
    assert c.ttl[usage_key("o1", "202611")] > 30 * 24 * 3600


def test_cap_refuses_and_refused_batches_are_not_counted():
    c = FakeCounters()
    m = meter(c)
    assert run(m.check_and_incr("o1", FREE, 10_000)).allowed           # exactly fills the cap
    d = run(m.check_and_incr("o1", FREE, 5))
    assert not d.allowed and d.used == 10_000 and d.remaining == 0
    assert c.v[usage_key("o1", "202611")] == 10_000                    # the refused 5 were undone
    assert d.resets_at == datetime(2026, 12, 1, tzinfo=timezone.utc)
    assert d.retry_after_seconds == int((d.resets_at - NOW).total_seconds())


def test_batch_that_starts_under_the_cap_is_accepted_whole():
    m = meter()
    run(m.check_and_incr("o1", FREE, 9_990))
    d = run(m.check_and_incr("o1", FREE, 50))
    assert d.allowed and d.used == 10_040                              # overshoot is less than one batch
    assert not run(m.check_and_incr("o1", FREE, 1)).allowed


def test_unlimited_plans_are_never_refused():
    m = meter()
    assert run(m.check_and_incr("o1", ENT, 50_000_000)).allowed
    assert run(m.check_and_incr("o1", PRO, 50)).limit == 1_000_000


def test_organizations_are_counted_separately():
    m = meter()
    run(m.check_and_incr("o1", FREE, 10_000))
    assert not run(m.check_and_incr("o1", FREE, 1)).allowed
    assert run(m.check_and_incr("o2", FREE, 1)).allowed


def test_empty_batch_is_allowed_without_counting():
    c = FakeCounters()
    assert run(meter(c).check_and_incr("o1", FREE, 0)).allowed and c.v == {}


def test_counter_is_reseeded_from_postgres_after_a_redis_loss():
    async def seed(org, period):
        assert (org, period) == ("o1", "202611")
        return 9_999
    m = meter(FakeCounters(), seed=seed)
    d = run(m.check_and_incr("o1", FREE, 1))
    assert d.allowed and d.used == 10_000
    assert not run(m.check_and_incr("o1", FREE, 1)).allowed


def test_new_month_starts_a_new_counter():
    c = FakeCounters()
    nov = UsageMeter(c, clock=lambda: NOW)
    dec = UsageMeter(c, clock=lambda: datetime(2026, 12, 2, tzinfo=timezone.utc))
    run(nov.check_and_incr("o1", FREE, 10_000))
    assert not run(nov.check_and_incr("o1", FREE, 1)).allowed
    assert run(dec.check_and_incr("o1", FREE, 1)).allowed


def test_usage_key_roundtrip_and_foreign_keys_ignored():
    org = "11111111-1111-1111-1111-111111111111"
    assert parse_usage_key(usage_key(org, "202611")) == (org, "202611", "traces")
    assert parse_usage_key("forge:ingest:spans") is None and parse_usage_key("forge:usage:x:1:traces") is None


def test_flush_copies_counters_and_skips_foreign_or_missing_keys():
    org = "11111111-1111-1111-1111-111111111111"
    store = {usage_key(org, "202611"): "42", "forge:ingest:spans": "9"}
    written = []

    async def get(k):
        return store.get(k)

    async def upsert(o, p, n):
        written.append((o, p, n))

    n = run(flush_counters([usage_key(org, "202611"), "forge:ingest:spans", usage_key(org, "202610")], get, upsert))
    assert n == 1 and written == [(org, "202611", 42)]


# ── Stripe ────────────────────────────────────────────────────────────────────

SECRET = "whsec_test"
BODY = b'{"id":"evt_1","type":"checkout.session.completed"}'


def test_valid_signature_passes():
    verify_signature(BODY, sign_payload(BODY, SECRET, ts=1000), SECRET, now=1000)


@pytest.mark.parametrize("make", [
    lambda: ("", 1000),                                                       # missing header
    lambda: (sign_payload(BODY, "whsec_other", ts=1000), 1000),               # wrong secret
    lambda: (sign_payload(BODY + b" ", SECRET, ts=1000), 1000),               # body tampered
    lambda: (sign_payload(BODY, SECRET, ts=1000), 1000 + 301),                # stale (replay)
    lambda: (sign_payload(BODY, SECRET, ts=1000), 1000 - 301),                # from the future
    lambda: ("t=abc,v1=deadbeef", 1000),                                      # bad timestamp
    lambda: ("t=1000", 1000),                                                 # no v1
    lambda: ("v1=deadbeef", 1000),                                            # no timestamp
])
def test_bad_signatures_are_rejected(make):
    header, now = make()
    with pytest.raises(SignatureError):
        verify_signature(BODY, header, SECRET, now=now)


def test_unconfigured_secret_rejects_everything():
    with pytest.raises(SignatureError):
        verify_signature(BODY, sign_payload(BODY, "", ts=1000), "", now=1000)


def test_any_matching_v1_signature_is_accepted_during_secret_rotation():
    good = sign_payload(BODY, SECRET, ts=1000).split(",")[1]
    verify_signature(BODY, f"t=1000,v1=deadbeef,{good}", SECRET, now=1000)


PRICES = {"price_pro": "pro"}


def evt(type_, **obj):
    return {"id": "evt_1", "type": type_, "data": {"object": obj}}


def test_checkout_completed_sets_plan_from_metadata_and_org_from_reference():
    pc = plan_from_event(evt("checkout.session.completed", mode="subscription", client_reference_id="org-1",
                             customer="cus_1", subscription="sub_1", metadata={"plan": "pro"}), PRICES)
    assert pc == PlanChange("pro", "active", "org-1", "cus_1", "sub_1")


def test_checkout_with_unknown_plan_or_non_subscription_is_ignored():
    assert plan_from_event(evt("checkout.session.completed", mode="subscription", metadata={"plan": "gold"}), PRICES) is None
    assert plan_from_event(evt("checkout.session.completed", mode="payment", metadata={"plan": "pro"}), PRICES) is None


def sub(status, price="price_pro", etype="customer.subscription.updated"):
    return evt(etype, id="sub_1", customer="cus_1", status=status, items={"data": [{"price": {"id": price}}]})


def test_active_trialing_and_past_due_subscriptions_keep_the_paid_plan():
    for status in ("active", "trialing", "past_due"):
        assert plan_from_event(sub(status), PRICES).plan == "pro"


def test_ended_subscriptions_drop_to_free():
    for status in ("canceled", "unpaid", "incomplete_expired"):
        assert plan_from_event(sub(status), PRICES).plan == "free"
    assert plan_from_event(sub("active", etype="customer.subscription.deleted"), PRICES).plan == "free"


def test_unknown_price_or_incomplete_status_changes_nothing():
    assert plan_from_event(sub("active", price="price_unknown"), PRICES) is None
    assert plan_from_event(sub("incomplete"), PRICES) is None
    assert plan_from_event(sub("paused"), PRICES) is None
    assert plan_from_event(evt("invoice.paid"), PRICES) is None


def test_parse_event_validation():
    assert parse_event(BODY)["id"] == "evt_1"
    for bad in (b"not json", b"[]", b'{"id": "x"}'):
        with pytest.raises(ValueError):
            parse_event(bad)


class FakeHTTP:
    def __init__(self, status=200, body=None):
        self.calls, self.status, self.body = [], status, body or {"id": "cs_1", "url": "https://pay.test"}

    def post(self, url, content=None, headers=None):
        self.calls.append((url, content, headers))
        return type("R", (), {"status_code": self.status, "text": json.dumps(self.body),
                              "json": lambda s: self.body})()


def test_checkout_session_request_is_form_encoded_with_org_reference():
    http = FakeHTTP()
    out = StripeClient("sk_test", client=http).create_checkout_session(
        "org-1", "pro", "price_pro", "https://app/ok", "https://app/no", customer_email="a@b.co")
    url, content, headers = http.calls[0]
    assert url.endswith("/checkout/sessions") and headers["Authorization"] == "Bearer sk_test"
    assert "client_reference_id=org-1" in content and "metadata%5Bplan%5D=pro" in content
    assert "line_items%5B0%5D%5Bprice%5D=price_pro" in content and "customer_email=a%40b.co" in content
    assert out["url"] == "https://pay.test"


def test_existing_customer_is_reused_instead_of_email():
    http = FakeHTTP()
    StripeClient("sk_test", client=http).create_checkout_session(
        "org-1", "pro", "price_pro", "u", "u", customer_id="cus_9", customer_email="a@b.co")
    assert "customer=cus_9" in http.calls[0][1] and "customer_email" not in http.calls[0][1]


def test_stripe_errors_raise_with_the_message_and_missing_key_is_refused():
    http = FakeHTTP(400, {"error": {"message": "No such price"}})
    with pytest.raises(RuntimeError) as exc:
        StripeClient("sk_test", client=http).create_portal_session("cus_1", "https://app")
    assert "No such price" in str(exc.value)
    with pytest.raises(ValueError):
        StripeClient("")


# ── Clerk identity ────────────────────────────────────────────────────────────

def test_v1_claims_map_to_identity_and_admin_role():
    i = claims_to_identity({"sub": "user_1", "org_id": "org_1", "org_slug": "acme", "org_role": "org:admin"})
    assert (i.user_id, i.clerk_org_id, i.org_slug, i.role) == ("user_1", "org_1", "acme", "admin")


def test_v2_nested_claims_are_supported():
    i = claims_to_identity({"sub": "user_1", "o": {"id": "org_2", "slg": "beta", "rol": "member"}})
    assert (i.clerk_org_id, i.org_slug, i.role) == ("org_2", "beta", "member")


def test_unknown_roles_are_members_not_admins():
    assert claims_to_identity({"sub": "u", "org_id": "o", "org_role": "org:billing"}).role == "member"
    assert claims_to_identity({"sub": "u", "org_id": "o"}).role == "member"


def test_missing_subject_or_organization_is_refused_with_the_right_status():
    with pytest.raises(AuthError) as no_sub:
        claims_to_identity({"org_id": "o"})
    assert no_sub.value.status == 401
    with pytest.raises(AuthError) as no_org:
        claims_to_identity({"sub": "u"})
    assert no_org.value.status == 403


def test_verifier_maps_decode_failures_to_401_and_checks_authorized_party():
    def boom(token):
        raise ValueError("signature expired")
    with pytest.raises(AuthError) as exc:
        ClerkVerifier("u", "iss", decode=boom).verify("t")
    assert exc.value.status == 401 and "expired" not in str(exc.value)        # no internals leaked

    claims = {"sub": "u", "org_id": "o", "azp": "https://evil.example"}
    with pytest.raises(AuthError):
        ClerkVerifier("u", "iss", authorized_parties=["https://app.example"], decode=lambda t: claims).verify("t")
    assert ClerkVerifier("u", "iss", authorized_parties=["https://evil.example"], decode=lambda t: claims).verify("t").user_id == "u"
    assert ClerkVerifier("u", "iss", decode=lambda t: claims).verify("t").clerk_org_id == "o"
