"""Payments: Stripe Checkout (hosted; card data never touches this system) or a
local sandbox provider. Live keys are refused unless WSE_PAYMENTS_LIVE=1.
Sandbox payments are recorded with source='sandbox' and are excluded from all
learning, so test transactions can never become training labels."""
from __future__ import annotations

import hashlib
from datetime import datetime, timezone
import hmac
import json
import os
import time
import uuid
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from .. import config
from ..net import CircuitBreaker
from ..store import Store, now_iso

STRIPE_API = "https://api.stripe.com/v1/checkout/sessions"
WEBHOOK_TOLERANCE_S = 300
_breaker = CircuitBreaker(threshold=3, cooldown_s=600)


def _stripe_key() -> tuple[str | None, str]:
    key = os.environ.get("STRIPE_SECRET_KEY", "")
    if not key:
        return None, "sandbox"
    if key.startswith("sk_test_") or key.startswith("rk_test_"):
        return key, "test"
    if os.environ.get("WSE_PAYMENTS_LIVE") == "1":
        return key, "live"
    raise RuntimeError("Live Stripe key present but WSE_PAYMENTS_LIVE != 1; refusing to charge real cards")


CHECKOUT_TTL_H = 23


def _age_hours(ts: str) -> float:
    created = datetime.strptime(ts, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    return (datetime.now(timezone.utc) - created).total_seconds() / 3600


def create_order(store: Store, business_id: str, offer: str) -> dict:
    offers = config.settings()["pricing"]["offers"]
    if offer not in offers:
        raise ValueError(f"unknown offer {offer}")
    o = offers[offer]
    site = store.one("SELECT MAX(version) v FROM sites WHERE business_id=? AND status='qa_passed'", (business_id,))
    if not site or not site["v"]:
        raise ValueError("No QA-passed site for this business")
    key, mode = _stripe_key()
    mode = mode if key else "sandbox"
    # The key is scoped to mode, so a sandbox or test checkout is never replayed after going live.
    idem = hashlib.sha256(f"{business_id}|{offer}|{site['v']}|{mode}".encode()).hexdigest()[:32]
    existing = store.one("SELECT * FROM orders WHERE idempotency_key=?", (idem,))
    if existing and existing["status"] == "pending" and _age_hours(existing["created_at"]) > CHECKOUT_TTL_H:
        with store.tx() as db:  # Stripe Checkout sessions expire after 24 h
            db.execute("UPDATE orders SET status='expired' WHERE id=?", (existing["id"],))
        idem = hashlib.sha256(f"{idem}|{now_iso()}".encode()).hexdigest()[:32]
        existing = None
    if existing:
        return {"order": existing["id"], "status": existing["status"], "checkout_url": existing["checkout_url"], "idempotent_replay": True}
    # Deterministic id: a retry after a crash sends identical parameters under the same Idempotency-Key.
    order_id = "ord_" + idem[:16]
    currency = config.settings()["pricing"]["currency"]
    if key:
        if not _breaker.allow():
            raise RuntimeError("Stripe circuit open; retry later")
        params = {"mode": "subscription" if o["monthly_cents"] else "payment",
                  "success_url": os.environ.get("WSE_CHECKOUT_SUCCESS_URL", "https://example.invalid/thanks"),
                  "cancel_url": os.environ.get("WSE_CHECKOUT_CANCEL_URL", "https://example.invalid/cancel"),
                  "client_reference_id": order_id, "metadata[order_id]": order_id}
        items = []
        if o["monthly_cents"]:
            items.append((o["monthly_cents"], o["label"] + " (monthly)", True))
        if o["setup_cents"]:
            items.append((o["setup_cents"], o["label"] + (" (setup)" if o["monthly_cents"] else ""), False))
        for n, (cents, name, recurring) in enumerate(items):
            params[f"line_items[{n}][quantity]"] = 1
            params[f"line_items[{n}][price_data][currency]"] = currency
            params[f"line_items[{n}][price_data][unit_amount]"] = cents
            params[f"line_items[{n}][price_data][product_data][name]"] = name
            if recurring:  # one-time items in subscription mode are billed on the first invoice
                params[f"line_items[{n}][price_data][recurring][interval]"] = "month"
        req = Request(STRIPE_API, data=urlencode(params).encode(), method="POST",
                      headers={"Authorization": f"Bearer {key}", "Idempotency-Key": idem})
        start = time.monotonic()
        try:
            with urlopen(req, timeout=20) as resp:
                session = json.loads(resp.read(1_000_000))
            _breaker.success()
        except (HTTPError, URLError, TimeoutError) as exc:
            _breaker.failure()
            store.record_call("stripe", "checkout.create", "error", latency_ms=int((time.monotonic() - start) * 1000),
                              error=type(exc).__name__)
            raise RuntimeError("Stripe request failed") from None
        store.record_call("stripe", "checkout.create", "ok", latency_ms=int((time.monotonic() - start) * 1000))
        provider, ref, url = "stripe", session.get("id"), session.get("url")
    else:
        provider, ref, url = "sandbox", "sbx_" + order_id, f"sandbox://checkout/{order_id}"
    with store.tx() as db:
        db.execute("""INSERT INTO orders(id,business_id,offer,amount_cents,recurring_cents,currency,status,provider,mode,
                      provider_ref,checkout_url,idempotency_key,created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                   (order_id, business_id, offer, o["setup_cents"], o["monthly_cents"], currency, "pending", provider, mode,
                    ref, url, idem, now_iso()))
        db.execute("UPDATE crm SET stage='proposal', updated_at=? WHERE business_id=?", (now_iso(), business_id))
    store.log("payments", "order_created", order_id, {"provider": provider, "mode": mode, "offer": offer})
    return {"order": order_id, "status": "pending", "provider": provider, "mode": mode, "checkout_url": url}


def _mark_paid(store: Store, order_id: str, source: str) -> dict:
    row = store.one("SELECT * FROM orders WHERE id=?", (order_id,))
    if not row:
        raise ValueError("unknown order")
    if row["status"] == "paid":
        return {"order": order_id, "status": "paid", "idempotent_replay": True}
    with store.tx() as db:
        db.execute("UPDATE orders SET status='paid', paid_at=? WHERE id=?", (now_iso(), order_id))
        db.execute("INSERT INTO outcomes(business_id,kind,value,source,ts,detail) VALUES(?,?,?,?,?,?)",
                   (row["business_id"], "paid", row["amount_cents"] / 100, source, now_iso(), json.dumps({"order": order_id})))
        db.execute("UPDATE crm SET stage='won', updated_at=? WHERE business_id=?", (now_iso(), row["business_id"]))
    store.log("payments", "order_paid", order_id, {"source": source})
    return {"order": order_id, "status": "paid"}


def mark_paid_sandbox(store: Store, order_id: str) -> dict:
    row = store.one("SELECT provider FROM orders WHERE id=?", (order_id,))
    if not row or row["provider"] != "sandbox":
        raise ValueError("Only sandbox orders can be marked paid manually")
    return _mark_paid(store, order_id, "sandbox")


def verify_signature(payload: bytes, header: str, secret: str, now: float | None = None) -> bool:
    try:
        parts = dict(item.split("=", 1) for item in header.split(","))
        ts = int(parts["t"])
    except (ValueError, KeyError):
        return False
    if abs((now or time.time()) - ts) > WEBHOOK_TOLERANCE_S:
        return False
    expected = hmac.new(secret.encode(), f"{ts}.".encode() + payload, hashlib.sha256).hexdigest()
    candidates = [v for k, v in (i.split("=", 1) for i in header.split(",") if "=" in i) if k == "v1"]
    return any(hmac.compare_digest(expected, c) for c in candidates)


def handle_webhook(store: Store, payload: bytes, signature: str) -> dict:
    secret = os.environ.get("STRIPE_WEBHOOK_SECRET", "")
    if not secret or not verify_signature(payload, signature, secret):
        store.log("payments", "webhook_rejected", None, {})
        raise PermissionError("Invalid webhook signature")
    event = json.loads(payload)
    if event.get("type") != "checkout.session.completed":
        return {"ignored": event.get("type")}
    session = event["data"]["object"]
    order_id = (session.get("metadata") or {}).get("order_id") or session.get("client_reference_id")
    if session.get("payment_status") not in ("paid", "no_payment_required"):
        return {"order": order_id, "status": "awaiting_payment"}
    return _mark_paid(store, order_id, "stripe_live" if session.get("livemode") else "stripe_test")
