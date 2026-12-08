"""Stripe checkout and payment webhooks for leads.

* :func:`create_checkout`: with STRIPE_SECRET_KEY, a hosted Checkout Session (``POST /v1/checkout/sessions``,
  https://docs.stripe.com/api/checkout/sessions/create) with ``client_reference_id`` = the lead slug; without
  a key, STRIPE_PAYMENT_LINK with ``?client_reference_id=<slug>`` appended
  (https://docs.stripe.com/payment-links/url-parameters: alphanumerics, dashes, underscores, up to 200 chars).
  Prices come from the engine's offer table (``wse.config`` ``pricing.offers``). A live secret key is refused
  while DRY_RUN is on.
* :func:`handle_stripe_event`: verifies ``Stripe-Signature`` with the engine's verifier
  (:func:`wse.sales.payments.verify_signature`, https://docs.stripe.com/webhooks/signature); a paid
  ``checkout.session.completed`` (or ``checkout.session.async_payment_succeeded``) records a PAYMENT
  ConversionEvent (``external_id = "stripe:" + event id``) and moves the lead to CLOSED/PAID (when the state
  machine allows). After the sale it queues the customer's welcome email (:mod:`.aftersale`; DRY_RUN aware, every
  send gate applies) and alerts the owner once the transaction commits. Replays are no-ops.
"""
from __future__ import annotations

import hashlib
import json
import logging
import re
from dataclasses import dataclass
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import httpx
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from ... import config as engine_config
from ...sales.payments import verify_signature
from ..alerts import Alert, notify_after_commit
from ..models import BusinessLead, ConversionEvent, ConversionKind, OutreachStatus
from ..settings import Settings
from ..states import InvalidTransition, LeadState, ReasonCode, transition
from .aftersale import queue_welcome
from .errors import ChannelError, ConfigError, WebhookAuthError
from .orchestrator import latest_preview
from .templates import preview_url_for

log = logging.getLogger("wse.app.outreach")

STRIPE_API = "https://api.stripe.com"
PAID_EVENTS = frozenset({"checkout.session.completed", "checkout.session.async_payment_succeeded"})
_CLIENT_REFERENCE = re.compile(r"^[A-Za-z0-9_-]{1,200}$")


@dataclass(frozen=True, slots=True)
class CheckoutResult:
    url: str
    provider: str  # "stripe" | "payment_link"
    session_id: str | None = None
    mode: str | None = None  # "test" | "live" for Stripe sessions


@dataclass(frozen=True, slots=True)
class PaymentResult:
    """``status`` is paid | duplicate | ignored | awaiting_payment | unmatched."""

    status: str
    event_id: str | None = None
    lead_id: str | None = None
    lead_moved: bool = False


def client_reference(lead: BusinessLead) -> str:
    if not _CLIENT_REFERENCE.fullmatch(lead.slug or ""):
        raise ConfigError("lead slug is not a valid Stripe client_reference_id")
    return lead.slug


def _key_mode(key: str, settings: Settings) -> str:
    if key.startswith(("sk_test_", "rk_test_")):
        return "test"
    if key.startswith(("sk_live_", "rk_live_")):
        if settings.dry_run:
            raise ConfigError("live Stripe key refused while DRY_RUN is on")
        return "live"
    raise ConfigError("STRIPE_SECRET_KEY must be an sk_/rk_ test or live key")


def payment_link_url(link: str, reference: str) -> str:
    parts = urlsplit(link)
    if parts.scheme != "https" or not parts.netloc:
        raise ConfigError("STRIPE_PAYMENT_LINK must be an https URL")
    query = [(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True) if k != "client_reference_id"]
    query.append(("client_reference_id", reference))
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(query), parts.fragment))


def _line_items(offer: str) -> tuple[str, list[tuple[str, str]]]:
    pricing = engine_config.settings()["pricing"]
    offers = pricing["offers"]
    if offer not in offers:
        raise ConfigError(f"unknown offer {offer!r}")
    spec = offers[offer]
    currency = str(pricing["currency"])
    monthly, setup, label = int(spec["monthly_cents"]), int(spec["setup_cents"]), str(spec["label"])
    items: list[tuple[int, str, bool]] = []
    if monthly:
        items.append((monthly, label + " (monthly)", True))
    if setup:
        items.append((setup, label + (" (setup)" if monthly else ""), False))
    if not items:
        raise ConfigError(f"offer {offer!r} has no price")
    params: list[tuple[str, str]] = []
    for n, (cents, name, recurring) in enumerate(items):
        params += [(f"line_items[{n}][quantity]", "1"), (f"line_items[{n}][price_data][currency]", currency),
                   (f"line_items[{n}][price_data][unit_amount]", str(cents)),
                   (f"line_items[{n}][price_data][product_data][name]", name)]
        if recurring:
            params.append((f"line_items[{n}][price_data][recurring][interval]", "month"))
    return ("subscription" if monthly else "payment"), params


async def create_checkout(session: AsyncSession, lead: BusinessLead, settings: Settings, *, offer: str = "starter",
                          http: httpx.AsyncClient | None = None, success_url: str | None = None,
                          cancel_url: str | None = None) -> CheckoutResult:
    """A checkout URL for ``lead``: a Stripe Checkout Session when STRIPE_SECRET_KEY is set, else the payment
    link. A created session is recorded as a CHECKOUT_STARTED event (idempotent). Does not commit."""
    reference = client_reference(lead)
    key = settings.stripe_secret_key
    if not key:
        if settings.stripe_payment_link:
            return CheckoutResult(url=payment_link_url(settings.stripe_payment_link, reference),
                                  provider="payment_link")
        raise ConfigError("set STRIPE_SECRET_KEY or STRIPE_PAYMENT_LINK to take payments")
    mode = _key_mode(key, settings)
    checkout_mode, items = _line_items(offer)
    preview = await latest_preview(session, lead.id)
    params: list[tuple[str, str]] = [
        ("mode", checkout_mode),
        ("success_url", success_url or f"{settings.public_base_url}/checkout/success"),
        ("cancel_url", cancel_url or preview_url_for(lead, preview, settings)),
        ("client_reference_id", reference),
        ("metadata[lead_id]", lead.id),
        ("metadata[offer]", offer),
        *items,
    ]
    body = urlencode(params)
    # Same parameters -> same key, so a retry within Stripe's 24 h idempotency window returns the same session.
    idem = hashlib.sha256(f"wse-checkout|{lead.id}|{mode}|{body}".encode()).hexdigest()[:48]
    headers = {"Idempotency-Key": idem, "Content-Type": "application/x-www-form-urlencoded"}
    url = f"{STRIPE_API}/v1/checkout/sessions"
    try:
        if http is not None:
            response = await http.post(url, content=body, headers=headers, auth=(key, ""),
                                       timeout=max(settings.http_timeout_s, 10.0))
        else:
            async with httpx.AsyncClient(timeout=max(settings.http_timeout_s, 10.0)) as client:
                response = await client.post(url, content=body, headers=headers, auth=(key, ""))
    except httpx.HTTPError as exc:
        raise ChannelError(f"stripe unreachable ({type(exc).__name__})", transient=True) from None
    data: Any = response.json() if response.headers.get("content-type", "").startswith("application/json") else {}
    if response.status_code >= 300 or not isinstance(data, dict):
        code = (data.get("error") or {}).get("code") if isinstance(data, dict) else None
        raise ChannelError(f"stripe HTTP {response.status_code}" + (f" ({code})" if code else ""),
                           transient=response.status_code == 429 or response.status_code >= 500,
                           status_code=response.status_code)
    session_id, checkout_url = data.get("id"), data.get("url")
    if not isinstance(session_id, str) or not isinstance(checkout_url, str):
        raise ChannelError("stripe response has no session id/url", transient=False)
    external_id = f"stripe:{session_id}"
    if await session.scalar(select(ConversionEvent.id).where(ConversionEvent.external_id == external_id)) is None:
        try:
            async with session.begin_nested():
                session.add(ConversionEvent(lead_id=lead.id, campaign_id=lead.campaign_id,
                                            kind=ConversionKind.CHECKOUT_STARTED, source="stripe",
                                            external_id=external_id,
                                            payload={"offer": offer, "mode": mode, "checkout_mode": checkout_mode}))
        except IntegrityError:
            pass
    return CheckoutResult(url=checkout_url, provider="stripe", session_id=session_id, mode=mode)


async def handle_stripe_event(session: AsyncSession, raw_body: bytes | str, signature_header: str | None,
                              settings: Settings, *, now: float | None = None) -> PaymentResult:
    """Verify and apply a Stripe webhook. Raises :class:`WebhookAuthError` (no secret / bad or stale
    signature) and ``ValueError`` (body not a JSON event). Does not commit."""
    raw = raw_body.encode("utf-8") if isinstance(raw_body, str) else bytes(raw_body)
    secret = settings.stripe_webhook_secret
    if not secret:
        raise WebhookAuthError("STRIPE_WEBHOOK_SECRET is not configured")
    if not signature_header or not verify_signature(raw, signature_header, secret, now=now):
        raise WebhookAuthError("invalid Stripe signature")
    try:
        event = json.loads(raw)
    except ValueError:
        raise ValueError("Stripe webhook body is not JSON") from None
    if not isinstance(event, dict) or not isinstance(event.get("id"), str):
        raise ValueError("Stripe webhook body is not an event")
    return await apply_payment_event(session, event, settings)


async def apply_payment_event(session: AsyncSession, event: dict[str, Any], settings: Settings, *,
                              source: str = "stripe") -> PaymentResult:
    """Apply an authenticated Stripe event (``id``, ``type``, ``livemode``, ``data.object``): record the payment,
    close the lead, queue the welcome email and alert the owner. ``source`` names where the event came from (the
    self-test passes ``"self_test"`` with a test-mode event). Does not commit."""
    event_id, event_type = str(event["id"]), str(event.get("type") or "")
    if event_type not in PAID_EVENTS:
        return PaymentResult(status="ignored", event_id=event_id)
    obj = (event.get("data") or {}).get("object") or {}
    if not isinstance(obj, dict):
        raise ValueError("Stripe event has no data.object")
    if event_type == "checkout.session.completed" and obj.get("payment_status") not in ("paid", "no_payment_required"):
        return PaymentResult(status="awaiting_payment", event_id=event_id)  # async methods settle later
    external_id = f"{source}:{event_id}"
    if await session.scalar(select(ConversionEvent.id).where(ConversionEvent.external_id == external_id)) is not None:
        return PaymentResult(status="duplicate", event_id=event_id)
    reference = obj.get("client_reference_id")
    lead: BusinessLead | None = None
    if isinstance(reference, str) and _CLIENT_REFERENCE.fullmatch(reference):
        lead = await session.scalar(select(BusinessLead).where(BusinessLead.slug == reference))
    payload = {"type": event_type, "session_id": obj.get("id"), "amount_total": obj.get("amount_total"),
               "currency": obj.get("currency"), "livemode": bool(event.get("livemode")),
               "payment_status": obj.get("payment_status")}
    record = ConversionEvent(lead_id=lead.id if lead else None, campaign_id=lead.campaign_id if lead else None,
                             kind=ConversionKind.PAYMENT, source=source, external_id=external_id, payload=payload)
    try:
        async with session.begin_nested():
            session.add(record)
    except IntegrityError:
        return PaymentResult(status="duplicate", event_id=event_id)
    amount = _amount_text(obj.get("amount_total"), obj.get("currency"))
    if lead is None:
        log.warning("stripe payment without a matching lead (recorded for review)")
        notify_after_commit(session, settings, Alert(
            "payment", "Payment received", f"A payment{amount} arrived that matches no lead. Check it in Stripe."))
        return PaymentResult(status="unmatched", event_id=event_id)
    moved = False
    try:
        moved = await transition(session, lead, LeadState.CLOSED, ReasonCode.PAID, detail={"event": external_id})
    except InvalidTransition:
        log.warning("payment recorded; lead state does not allow CLOSED")
    # After the sale: a welcome email (every send gate applies) and an open "deliver their website" item until the
    # owner marks it delivered (wse.app.outreach.aftersale).
    details = obj.get("customer_details")
    customer_email = details.get("email") if isinstance(details, dict) else None
    if not isinstance(customer_email, str):
        customer_email = obj.get("customer_email") if isinstance(obj.get("customer_email"), str) else None
    welcome = await queue_welcome(session, lead, settings, customer_email=customer_email)
    next_step = ("A welcome email is waiting for your approval." if welcome is not None
                 and welcome.status == OutreachStatus.QUEUED else
                 "A welcome email is queued." if welcome is not None else
                 "There is no email address for them: contact them by phone.")
    notify_after_commit(session, settings, Alert(
        "payment", "Payment received",
        f"{lead.name} paid{amount}. {next_step} Build their website, then mark it delivered in the dashboard."))
    return PaymentResult(status="paid", event_id=event_id, lead_id=lead.id, lead_moved=moved)


def _amount_text(amount: Any, currency: Any) -> str:
    """" (99.00 USD)" for Stripe's minor units, or "" when unknown."""
    if not isinstance(amount, int) or isinstance(amount, bool) or amount < 0:
        return ""
    code = str(currency or "").upper()[:3]
    return f" {amount / 100:,.2f} {code}".rstrip() if code else f" {amount / 100:,.2f}"


__all__ = ["CheckoutResult", "PaymentResult", "apply_payment_event", "client_reference", "create_checkout",
           "handle_stripe_event", "payment_link_url"]
