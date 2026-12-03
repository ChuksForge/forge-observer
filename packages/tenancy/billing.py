"""
packages/tenancy/billing.py

Stripe integration without the Stripe SDK: webhook signature verification, mapping subscription
events to a plan change, and a thin REST client for Checkout and the billing portal.

Webhook rules
  * Verify the signature against the RAW request body before parsing it.
  * Process each event id once (the API records ids in stripe_events).
  * Events can arrive out of order or repeat; plan changes here are idempotent "set plan to X".

Plan mapping uses price ids from configuration (STRIPE_PRICE_PRO), not the display names.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import time
from dataclasses import dataclass
from typing import Any, Optional
from urllib.parse import urlencode

STRIPE_API = "https://api.stripe.com/v1"
ACTIVE_STATUSES = {"active", "trialing", "past_due"}     # past_due keeps access while Stripe retries
ENDED_STATUSES = {"canceled", "unpaid", "incomplete_expired"}


class SignatureError(ValueError):
    """The webhook signature is missing, malformed, stale or wrong."""


def verify_signature(payload: bytes, header: str, secret: str, tolerance: int = 300,
                     now: Optional[float] = None) -> None:
    """Raise SignatureError unless `header` (Stripe-Signature) matches `payload`."""
    if not secret:
        raise SignatureError("webhook secret is not configured")
    parts: dict[str, list[str]] = {}
    for item in (header or "").split(","):
        k, _, v = item.strip().partition("=")
        if k and v:
            parts.setdefault(k, []).append(v)
    try:
        ts = int(parts["t"][0])
    except (KeyError, ValueError, IndexError):
        raise SignatureError("missing or invalid timestamp")
    sigs = parts.get("v1", [])
    if not sigs:
        raise SignatureError("no v1 signature")
    if abs((now if now is not None else time.time()) - ts) > tolerance:
        raise SignatureError("timestamp outside tolerance")
    expected = hmac.new(secret.encode(), f"{ts}.".encode() + payload, hashlib.sha256).hexdigest()
    if not any(hmac.compare_digest(expected, s) for s in sigs):
        raise SignatureError("signature mismatch")


def sign_payload(payload: bytes, secret: str, ts: Optional[int] = None) -> str:
    """Build a Stripe-Signature header (used by tests and local webhook simulation)."""
    ts = int(time.time()) if ts is None else ts
    sig = hmac.new(secret.encode(), f"{ts}.".encode() + payload, hashlib.sha256).hexdigest()
    return f"t={ts},v1={sig}"


@dataclass(frozen=True)
class PlanChange:
    plan: str
    status: str
    org_id: Optional[str] = None             # known from checkout (client_reference_id)
    customer_id: Optional[str] = None
    subscription_id: Optional[str] = None


def plan_from_event(event: dict, price_to_plan: dict[str, str]) -> Optional[PlanChange]:
    """
    Translate a Stripe event into a plan change, or None if it is not one we act on.

    checkout.session.completed       first purchase: org from client_reference_id
    customer.subscription.updated    upgrade, downgrade, status change
    customer.subscription.deleted    cancelled: back to free
    """
    etype = event.get("type", "")
    obj: dict[str, Any] = (event.get("data") or {}).get("object") or {}

    if etype == "checkout.session.completed":
        if obj.get("mode") != "subscription":
            return None
        plan = (obj.get("metadata") or {}).get("plan")
        if plan not in set(price_to_plan.values()):
            return None
        return PlanChange(plan=plan, status="active", org_id=obj.get("client_reference_id"),
                          customer_id=obj.get("customer"), subscription_id=obj.get("subscription"))

    if etype in ("customer.subscription.updated", "customer.subscription.deleted"):
        status = obj.get("status", "")
        customer, sub_id = obj.get("customer"), obj.get("id")
        if etype.endswith("deleted") or status in ENDED_STATUSES:
            return PlanChange(plan="free", status=status or "canceled", customer_id=customer, subscription_id=sub_id)
        if status in ACTIVE_STATUSES:
            for item in ((obj.get("items") or {}).get("data") or []):
                price = (item.get("price") or {}).get("id")
                if price in price_to_plan:
                    return PlanChange(plan=price_to_plan[price], status=status, customer_id=customer,
                                      subscription_id=sub_id)
        return None                          # incomplete / paused / unknown price: change nothing
    return None


class StripeClient:
    """Minimal REST client. `client` is an httpx.Client (injected in tests)."""

    def __init__(self, secret_key: str, client=None, timeout: float = 10.0):
        if not secret_key:
            raise ValueError("STRIPE_SECRET_KEY is not configured")
        if client is None:
            import httpx
            client = httpx.Client(timeout=timeout)
        self._client, self._key = client, secret_key

    def _post(self, path: str, form: dict[str, str]) -> dict:
        r = self._client.post(STRIPE_API + path, content=urlencode(form),
                              headers={"Authorization": f"Bearer {self._key}",
                                       "Content-Type": "application/x-www-form-urlencoded"})
        if r.status_code >= 300:
            try:
                msg = r.json().get("error", {}).get("message", "")
            except Exception:
                msg = ""
            raise RuntimeError(f"Stripe HTTP {r.status_code}: {msg or r.text[:200]}")
        return r.json()

    def create_checkout_session(self, org_id: str, plan: str, price_id: str, success_url: str,
                                cancel_url: str, customer_id: Optional[str] = None,
                                customer_email: Optional[str] = None) -> dict:
        form = {"mode": "subscription", "client_reference_id": org_id,
                "line_items[0][price]": price_id, "line_items[0][quantity]": "1",
                "success_url": success_url, "cancel_url": cancel_url,
                "metadata[plan]": plan, "metadata[org_id]": org_id,
                "subscription_data[metadata][org_id]": org_id}
        if customer_id:
            form["customer"] = customer_id
        elif customer_email:
            form["customer_email"] = customer_email
        return self._post("/checkout/sessions", form)

    def create_portal_session(self, customer_id: str, return_url: str) -> dict:
        return self._post("/billing_portal/sessions", {"customer": customer_id, "return_url": return_url})


def parse_event(payload: bytes) -> dict:
    try:
        event = json.loads(payload)
    except json.JSONDecodeError as exc:
        raise ValueError(f"invalid JSON: {exc.msg}")
    if not isinstance(event, dict) or "id" not in event or "type" not in event:
        raise ValueError("not a Stripe event")
    return event
