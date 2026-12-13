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
  send gate applies) and alerts the owner once the transaction commits. Replays are no-ops. Renewals, failed
  renewals, cancellations, refunds and chargebacks go to :mod:`.billing`.
"""
from __future__ import annotations

import hashlib
import json
import logging
import re
import time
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
from .billing import BILLING_EVENTS, apply_billing_event
from .errors import ChannelError, ConfigError, WebhookAuthError
from .fulfilment import open_order
from .orchestrator import latest_preview
from .templates import preview_url_for

log = logging.getLogger("wse.app.outreach")

STRIPE_API = "https://api.stripe.com"
#: The offer the claim page quotes and its checkout sells (``wse.config`` ``pricing.offers``).
DEFAULT_OFFER = "starter"
PAID_EVENTS = frozenset({"checkout.session.completed", "checkout.session.async_payment_succeeded"})
#: A bank payment (ACH, SEPA, ...) that was started at checkout and then failed: nothing was paid.
ASYNC_FAILED = "checkout.session.async_payment_failed"
PAYMENT_EVENTS = PAID_EVENTS | {ASYNC_FAILED}
_CLIENT_REFERENCE = re.compile(r"^[A-Za-z0-9_-]{1,200}$")


@dataclass(frozen=True, slots=True)
class CheckoutResult:
    url: str
    provider: str  # "stripe" | "payment_link"
    session_id: str | None = None
    mode: str | None = None  # "test" | "live" for Stripe sessions


@dataclass(frozen=True, slots=True)
class PaymentResult:
    """``status`` is paid | duplicate_charge (a second payment by a customer) | duplicate | ignored |
    awaiting_payment | payment_failed | already_refunded | unmatched | test_payment, or a billing status
    after the sale (:class:`.billing.BillingResult`: renewal, refunded, dispute, ...). ``review`` lists what
    did not match the order (a paid result with problems: the owner is alerted to check it before building)."""

    status: str
    event_id: str | None = None
    lead_id: str | None = None
    lead_moved: bool = False
    review: tuple[str, ...] = ()
    #: A billing event (wse.app.outreach.billing) that refunded a payment in full or lost it to a chargeback.
    full_refund: bool = False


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


def _offer(offer: str) -> tuple[dict[str, Any], str]:
    pricing = engine_config.settings()["pricing"]
    offers = pricing["offers"]
    if offer not in offers:
        raise ConfigError(f"unknown offer {offer!r}")
    return offers[offer], str(pricing["currency"]).lower()


def _money(cents: int, currency: str) -> str:
    return f"${cents / 100:,.2f}" if currency == "usd" else f"{cents / 100:,.2f} {currency.upper()}"


def offer_terms(offer: str = DEFAULT_OFFER) -> tuple[str, str]:
    """The offer's name and price in words, as the claim page shows them before checkout: ("Launch site",
    "$499.00, paid once") or ("Site + hosting & updates", "$999.00 to set up, then $49.00 a month")."""
    spec, currency = _offer(offer)
    setup, monthly = int(spec["setup_cents"]), int(spec["monthly_cents"])
    if monthly and setup:
        price = f"{_money(setup, currency)} to set up, then {_money(monthly, currency)} a month"
    elif monthly:
        price = f"{_money(monthly, currency)} a month"
    else:
        price = f"{_money(setup, currency)}, paid once"
    return str(spec["label"]), price


def expected_charge(offer: str) -> tuple[int, str]:
    """What a completed checkout for ``offer`` charges at once, in minor units, and its currency: the setup fee plus
    the first month (Stripe's ``amount_total`` for a subscription checkout includes the first period)."""
    spec, currency = _offer(offer)
    return int(spec["setup_cents"]) + int(spec["monthly_cents"]), currency


def _line_items(offer: str) -> tuple[str, list[tuple[str, str]]]:
    spec, currency = _offer(offer)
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


CHECKOUT_TTL_S = 2 * 3600


def checkout_expiry(now_ts: int) -> int:
    """When a Checkout Session expires: the start of the current hour + 2 h (always 1-2 h ahead, inside Stripe's
    30 min - 24 h window)."""
    return now_ts - now_ts % 3600 + CHECKOUT_TTL_S


async def create_checkout(session: AsyncSession, lead: BusinessLead, settings: Settings, *,
                          offer: str = DEFAULT_OFFER, http: httpx.AsyncClient | None = None,
                          success_url: str | None = None,
                          cancel_url: str | None = None, now_ts: int | None = None) -> CheckoutResult:
    """A checkout URL for ``lead``: a Stripe Checkout Session when STRIPE_SECRET_KEY is set, else the payment
    link. A created session is recorded as a CHECKOUT_STARTED event (idempotent). Does not commit."""
    reference = client_reference(lead)
    now_ts = int(time.time()) if now_ts is None else now_ts
    key = settings.stripe_secret_key
    if not key:
        if settings.stripe_payment_link:
            return CheckoutResult(url=payment_link_url(settings.stripe_payment_link, reference),
                                  provider="payment_link")
        raise ConfigError("set STRIPE_SECRET_KEY or STRIPE_PAYMENT_LINK to take payments")
    mode = _key_mode(key, settings)
    if lead.source == SELF_TEST_SOURCE and mode != "test":
        raise ConfigError("the self-test accepts Stripe test keys only")
    checkout_mode, items = _line_items(offer)
    amount_total, currency = expected_charge(offer)
    monthly_cents = int(_offer(offer)[0]["monthly_cents"])
    preview = await latest_preview(session, lead.id)
    params: list[tuple[str, str]] = [
        ("mode", checkout_mode),
        ("success_url", success_url or f"{settings.public_base_url}/checkout/success"),
        ("cancel_url", cancel_url or preview_url_for(lead, preview, settings)),
        ("client_reference_id", reference),
        ("metadata[lead_id]", lead.id),
        ("metadata[offer]", offer),
        # Regression: a session never expired (Stripe's default is 24 h), so one opened before the business paid stayed
        # payable and caused duplicate charges. It expires 1-2 h after creation; the time is rounded to the hour so a
        # retry within the hour keeps the same parameters and idempotency key.
        ("expires_at", str(checkout_expiry(now_ts))),
        # The same tags on the payment (one-time) or subscription (monthly), so a later refund, renewal, failed
        # renewal, cancellation or chargeback names its business (wse.app.outreach.billing).
        (f"{'subscription_data' if checkout_mode == 'subscription' else 'payment_intent_data'}[metadata][lead_id]",
         lead.id),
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
                                            payload={"offer": offer, "mode": mode, "checkout_mode": checkout_mode,
                                                     "terms_version": 1, "amount_total": amount_total,
                                                     "currency": currency, "monthly_cents": monthly_cents,
                                                     "public_base_url": settings.public_base_url.rstrip("/")}))
        except IntegrityError:
            pass
    return CheckoutResult(url=checkout_url, provider="stripe", session_id=session_id, mode=mode)


#: Leads made by the self-test (wse.app.selftest.SOURCE): the only ones a Stripe test-mode payment may close.
SELF_TEST_SOURCE = "self_test"


def _metadata(obj: dict[str, Any]) -> dict[str, Any]:
    meta = obj.get("metadata")
    return meta if isinstance(meta, dict) else {}


async def _checkout_record(session: AsyncSession, obj: dict[str, Any],
                           lead: BusinessLead) -> ConversionEvent | None:
    session_id = obj.get("id")
    if not isinstance(session_id, str):
        return None
    return await session.scalar(select(ConversionEvent).where(
        ConversionEvent.lead_id == lead.id, ConversionEvent.kind == ConversionKind.CHECKOUT_STARTED,
        ConversionEvent.source == "stripe", ConversionEvent.external_id == f"stripe:{session_id}"))


def _review(obj: dict[str, Any], checkout: ConversionEvent | None, livemode: bool) -> list[str]:
    """Compare new checkouts to their persisted terms; old records retain the legacy review path."""
    problems: list[str] = []
    amount, currency = obj.get("amount_total"), str(obj.get("currency") or "").lower()
    offer = _metadata(obj).get("offer")
    snapshot = checkout.payload if checkout is not None else {}
    if snapshot.get("terms_version") == 1:
        if offer != snapshot.get("offer"):
            problems.append("checkout offer does not match the recorded offer")
        if (type(amount) is not int or amount != snapshot.get("amount_total")
                or currency != snapshot.get("currency")):
            problems.append("checkout amount or currency does not match the recorded terms")
        if obj.get("mode") != snapshot.get("checkout_mode"):
            problems.append("checkout type does not match the recorded terms")
        if snapshot.get("mode") != ("live" if livemode else "test"):
            problems.append("payment mode does not match the recorded checkout")
        return problems
    if isinstance(offer, str):
        try:
            expected = [(offer, *expected_charge(offer))]
        except ConfigError:
            return [f"the order names an offer this engine does not sell ({offer[:40]!r})"]
        if checkout is None:
            problems.append("this engine did not start that checkout for this business")
    else:
        offers = engine_config.settings()["pricing"]["offers"]
        expected = [(name, *expected_charge(name)) for name in offers]
    if not isinstance(amount, int) or isinstance(amount, bool) or not any(
            amount == cents and currency == code for _, cents, code in expected):
        prices = " or ".join(f"{name} {_money(cents, code)}" for name, cents, code in expected)
        problems.append(f"the amount charged{_amount_text(amount, currency)} does not match the offer ({prices})")
    mode = obj.get("mode")
    if isinstance(offer, str) and isinstance(mode, str):
        want = "subscription" if int(_offer(offer)[0]["monthly_cents"]) else "payment"
        if mode != want:
            problems.append(f"the checkout was a {mode}, but the {offer} offer is a {want}")
    return problems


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
    if event.get("type") in BILLING_EVENTS:
        billed = await apply_billing_event(session, event, settings)
        return PaymentResult(status=billed.status, event_id=billed.event_id, lead_id=billed.lead_id,
                             full_refund=billed.full_refund)
    return await apply_payment_event(session, event, settings, authenticated_webhook=True)


async def apply_payment_event(session: AsyncSession, event: dict[str, Any], settings: Settings, *,
                              source: str = "stripe", authenticated_webhook: bool = False) -> PaymentResult:
    """Apply an authenticated Stripe event (``id``, ``type``, ``livemode``, ``data.object``): record the payment,
    close the lead, queue the welcome email and alert the owner. ``source`` names where the event came from (the
    self-test passes ``"self_test"`` with a test-mode event). Does not commit."""
    event_id, event_type = str(event["id"]), str(event.get("type") or "")
    if event_type not in PAYMENT_EVENTS:
        return PaymentResult(status="ignored", event_id=event_id)
    obj = (event.get("data") or {}).get("object") or {}
    if not isinstance(obj, dict):
        raise ValueError("Stripe event has no data.object")
    external_id = f"{source}:{event_id}"
    if await session.scalar(select(ConversionEvent.id).where(ConversionEvent.external_id == external_id)) is not None:
        return PaymentResult(status="duplicate", event_id=event_id)
    reference = obj.get("client_reference_id")
    lead: BusinessLead | None = None
    if isinstance(reference, str) and _CLIENT_REFERENCE.fullmatch(reference):
        lead = await session.scalar(select(BusinessLead).where(BusinessLead.slug == reference))
    named = _metadata(obj).get("lead_id")
    mismatch = lead is not None and isinstance(named, str) and named != lead.id
    if mismatch:
        lead = None  # the order names another business than the reference: held for the owner, never applied
    livemode = event.get("livemode")
    if not isinstance(livemode, bool):
        raise ValueError("Stripe payment event requires an explicit boolean livemode")
    test_payment = not livemode and lead is not None and lead.source != SELF_TEST_SOURCE
    unpaid = event_type == "checkout.session.completed" and obj.get("payment_status") not in (
        "paid", "no_payment_required")
    if unpaid or event_type == ASYNC_FAILED:
        # Regression: a bank payment still settling, or one that failed, was dropped without a record: the business
        # kept getting pitches while paying, and nobody heard that its payment failed.
        return await _record_unsettled(session, settings, obj, lead, external_id, event_id, event_type, source,
                                       livemode=livemode, test_payment=test_payment)
    checkout = await _checkout_record(session, obj, lead) if lead is not None else None
    checks = _review(obj, checkout, livemode) if lead is not None else []
    review = [] if test_payment else checks
    earlier = None if lead is None or test_payment else await _earlier_payment(session, lead.id)
    if earlier is not None:
        # Regression: a second completed checkout for a business that had already paid was recorded as an
        # ordinary sale; it is usually a duplicate charge to refund.
        review.append(f"this business had already paid on {earlier:%Y-%m-%d}, so this may be a duplicate charge "
                      "to refund")
    payload: dict[str, Any] = {"type": event_type, "session_id": obj.get("id"), "amount_total": obj.get("amount_total"),
                               "currency": obj.get("currency"), "livemode": livemode,
                               "payment_status": obj.get("payment_status"), "offer": _metadata(obj).get("offer")}
    # Stripe's ids for this customer: billing events after the sale are matched to the lead through them.
    for key in ("payment_intent", "subscription", "customer"):
        value = obj.get(key)
        value = value.get("id") if isinstance(value, dict) else value
        if isinstance(value, str) and value:
            payload[key] = value
    if review:
        payload["review"] = review
    snapshot = checkout.payload if checkout is not None else {}
    if snapshot.get("terms_version") == 1 and not checks:
        payload["checkout_terms"] = {key: snapshot[key] for key in
                                     ("offer", "amount_total", "currency", "monthly_cents", "checkout_mode")}
        # Only the authenticated HTTP path can attest an engine-created, paid sandbox checkout.
        # The local self-test calls this function directly and can never create this evidence.
        if (authenticated_webhook and source == "stripe" and not livemode
                and lead is not None and lead.source == SELF_TEST_SOURCE
                and obj.get("payment_status") == "paid"
                and snapshot.get("public_base_url") == settings.public_base_url.rstrip("/")):
            payload["sandbox_checkout_verified"] = True
            payload["verified_checkout_base_url"] = snapshot["public_base_url"]
    # A test payment is kept off the business: any PAYMENT event on a lead stops its pitches and counts it as a
    # customer (orchestrator.STOP_EVENT_KINDS, the welcome email's check, Mark delivered).
    owner = None if lead is None or test_payment else lead
    if test_payment and lead is not None:
        payload["test_for_lead"] = lead.id
    record = ConversionEvent(lead_id=owner.id if owner else None, campaign_id=owner.campaign_id if owner else None,
                             kind=ConversionKind.PAYMENT, source=source, external_id=external_id, payload=payload)
    try:
        async with session.begin_nested():
            session.add(record)
    except IntegrityError:
        return PaymentResult(status="duplicate", event_id=event_id)
    amount = _amount_text(obj.get("amount_total"), obj.get("currency"))
    if lead is None:
        log.warning("stripe payment without a matching lead (recorded for review)")
        why = ("names two different businesses" if mismatch else "matches no lead")
        notify_after_commit(session, settings, Alert(
            "payment", "Payment received", f"A payment{amount} arrived that {why}. Check it in Stripe."))
        return PaymentResult(status="unmatched", event_id=event_id)
    if test_payment:
        # Regression: a Stripe test-mode payment closed a real business and queued its welcome email. Test money is
        # recorded (insights report it apart from revenue) and changes nothing else; the self-test is the place to
        # practise a sale.
        log.warning("stripe test-mode payment for a real lead: recorded, lead unchanged")
        notify_after_commit(session, settings, Alert(
            "payment", "Test payment recorded",
            f"A Stripe test-mode payment{amount} arrived for {lead.name}. Test payments never close a real business "
            "or email it: use the Self-test page to practise a sale."))
        return PaymentResult(status="test_payment", event_id=event_id, lead_id=lead.id)
    taken_back = await _claim_earlier_refunds(session, lead, payload.get("payment_intent"))
    if taken_back:
        # Regression: Stripe does not deliver events in order; a refund (or lost chargeback) that arrived before its
        # payment left the sale standing: the business was closed, its welcome email queued and the owner told to
        # build the website. The money is recorded (it moved), but the sale is not acted on.
        log.warning("stripe payment arrived after its refund: recorded, lead unchanged")
        notify_after_commit(session, settings, Alert(
            "payment", "Payment already refunded",
            f"{lead.name} paid{_amount_text(obj.get('amount_total'), obj.get('currency'))}, but that payment was "
            f"already {taken_back}. Nothing was queued for them: don't build their website unless you agree "
            "otherwise."))
        return PaymentResult(status="already_refunded", event_id=event_id, lead_id=lead.id, review=tuple(review))
    if earlier is not None:
        # Regression: a duplicate charge re-ran the sale (welcome, "Build their website") and was only flagged. It is
        # recorded (the money moved), changes nothing else, and stays on the owner's attention list until the extra
        # money is refunded (insights.over_collected).
        log.warning("second stripe payment for an existing customer: recorded as a possible duplicate charge")
        notify_after_commit(session, settings, Alert(
            "payment", "Possible duplicate payment",
            f"{lead.name} paid{amount} again; they had already paid on {earlier:%Y-%m-%d}. Unless they meant to buy "
            "twice, refund the extra payment in Stripe. It stays on your attention list until the refund arrives."))
        return PaymentResult(status="duplicate_charge", event_id=event_id, lead_id=lead.id, review=tuple(review))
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
    # The order that tracks delivery, step by step with evidence (wse.app.outreach.fulfilment).
    amount_total = obj.get("amount_total")
    await open_order(session, lead, payment_ref=external_id,
                     amount_cents=amount_total if isinstance(amount_total, int) else None,
                     currency=obj.get("currency") if isinstance(obj.get("currency"), str) else None)
    owner_check = (" Before you hand it over, confirm the payer runs this business (call the phone number on its "
                   "listing): anyone with the preview link can pay.")
    next_step = ("A welcome email is waiting for your approval." if welcome is not None
                 and welcome.status == OutreachStatus.QUEUED else
                 "A welcome email is queued." if welcome is not None else
                 "There is no email address for them: contact them by phone.")
    if review:
        # Real money arrived, so the sale stands; delivery is manual, so the owner checks it before building.
        notify_after_commit(session, settings, Alert(
            "payment", "Payment needs a check",
            f"{lead.name} paid{amount}, but {'; '.join(review)}. Check it in Stripe before you build their website. "
            f"{next_step}{owner_check}"))
    else:
        notify_after_commit(session, settings, Alert(
            "payment", "Payment received",
            f"{lead.name} paid{amount}. {next_step} Build their website, then mark it delivered in the dashboard."
            f"{owner_check}"))
    return PaymentResult(status="paid", event_id=event_id, lead_id=lead.id, lead_moved=moved, review=tuple(review))


async def _earlier_payment(session: AsyncSession, lead_id: str) -> Any:
    """When the lead's earliest real payment was recorded, or None."""
    return await session.scalar(
        select(ConversionEvent.created_at).where(
            ConversionEvent.lead_id == lead_id, ConversionEvent.kind == ConversionKind.PAYMENT,
            ConversionEvent.payload["livemode"].as_boolean().is_(True))
        .order_by(ConversionEvent.created_at).limit(1))


async def _claim_earlier_refunds(session: AsyncSession, lead: BusinessLead, payment_intent: Any) -> str | None:
    """Attach refunds and chargebacks recorded for ``payment_intent`` before its payment arrived (unmatched until
    now) to ``lead``; "refunded in full" / "lost to a chargeback" when that money already went back, else None."""
    if not isinstance(payment_intent, str) or not payment_intent:
        return None
    rows = (await session.scalars(select(ConversionEvent).where(
        ConversionEvent.kind.in_([ConversionKind.REFUND, ConversionKind.DISPUTE]),
        ConversionEvent.payload["payment_intent"].as_string() == payment_intent))).all()
    outcome: str | None = None
    for row in rows:
        data = row.payload if isinstance(row.payload, dict) else {}
        if data.get("test_for_lead"):
            continue
        if row.lead_id is None:
            row.lead_id, row.campaign_id = lead.id, lead.campaign_id
        if row.kind == ConversionKind.REFUND and data.get("full"):
            outcome = "refunded in full"
        elif row.kind == ConversionKind.DISPUTE and data.get("closed") and data.get("status") == "lost":
            outcome = outcome or "lost to a chargeback"
    await session.flush()
    return outcome


async def _record_unsettled(session: AsyncSession, settings: Settings, obj: dict[str, Any],
                            lead: BusinessLead | None, external_id: str, event_id: str, event_type: str, source: str,
                            *, livemode: bool, test_payment: bool) -> PaymentResult:
    """A completed checkout whose bank payment is still settling (PAYMENT_PENDING: the business is not pitched
    again meanwhile) or one that failed (PAYMENT_FAILED: the owner is told)."""
    failed = event_type == ASYNC_FAILED
    owner = None if lead is None or test_payment else lead
    payload: dict[str, Any] = {"type": event_type, "session_id": obj.get("id"), "amount_total": obj.get("amount_total"),
                               "currency": obj.get("currency"), "livemode": livemode,
                               "payment_status": obj.get("payment_status"), "offer": _metadata(obj).get("offer")}
    if test_payment and lead is not None:
        payload["test_for_lead"] = lead.id
    try:
        async with session.begin_nested():
            session.add(ConversionEvent(
                lead_id=owner.id if owner else None, campaign_id=owner.campaign_id if owner else None,
                kind=ConversionKind.PAYMENT_FAILED if failed else ConversionKind.PAYMENT_PENDING, source=source,
                external_id=external_id, payload=payload))
    except IntegrityError:
        return PaymentResult(status="duplicate", event_id=event_id)
    if failed and owner is not None:
        notify_after_commit(session, settings, Alert(
            "payment", "Payment failed",
            f"{owner.name}'s bank payment{_amount_text(obj.get('amount_total'), obj.get('currency'))} failed, so "
            "nothing was paid. You may want to contact them to try again."))
    return PaymentResult(status="payment_failed" if failed else "awaiting_payment", event_id=event_id,
                         lead_id=owner.id if owner else None)


def _amount_text(amount: Any, currency: Any) -> str:
    """" (99.00 USD)" for Stripe's minor units, or "" when unknown."""
    if not isinstance(amount, int) or isinstance(amount, bool) or amount < 0:
        return ""
    code = str(currency or "").upper()[:3]
    return f" {amount / 100:,.2f} {code}".rstrip() if code else f" {amount / 100:,.2f}"


__all__ = ["DEFAULT_OFFER", "CheckoutResult", "PaymentResult", "apply_payment_event", "client_reference",
           "create_checkout", "expected_charge", "handle_stripe_event", "offer_terms", "payment_link_url"]
