"""packages/tenancy: API keys, plans, usage metering, Stripe and Clerk helpers."""

from .billing import PlanChange, SignatureError, StripeClient, plan_from_event, verify_signature
from .identity import AuthError, ClerkVerifier, Identity, claims_to_identity
from .keys import generate_api_key, hash_key, looks_like_key
from .plans import DEFAULT_PLANS, Plan, get_plan, load_plans, next_period_start, period_key
from .resolver import KeyRecord, KeyResolver, RedisCache
from .scope import ScopedPool
from .usage import Decision, UsageMeter, count_traces, flush_counters, usage_key

__all__ = [
    "AuthError", "ClerkVerifier", "DEFAULT_PLANS", "Decision", "Identity", "KeyRecord", "KeyResolver",
    "Plan", "PlanChange", "RedisCache", "ScopedPool", "SignatureError", "StripeClient", "UsageMeter",
    "claims_to_identity", "count_traces", "flush_counters", "generate_api_key", "get_plan",
    "hash_key", "load_plans", "looks_like_key", "next_period_start", "period_key",
    "plan_from_event", "usage_key", "verify_signature",
]
