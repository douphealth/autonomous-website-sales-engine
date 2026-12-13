"""Phase 5: Stripe webhooks (signature, idempotency, lead CLOSED/PAID) and checkout creation (Checkout
Session through a mocked Stripe API, or the payment link with client_reference_id). Offline, fake keys."""
from __future__ import annotations

import base64
import dataclasses
import json
from collections.abc import Iterator
from typing import Any
from urllib.parse import parse_qs

import httpx
import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from wse import config as engine_config
from wse.app.models import BusinessLead, ConversionEvent, ConversionKind, OutreachMessage
from wse.app.outreach import (
    ChannelError,
    ConfigError,
    WebhookAuthError,
    create_checkout,
    handle_stripe_event,
)
from wse.app.outreach.aftersale import WELCOME_VARIANT
from wse.app.outreach.orchestrator import has_stop_event
from wse.app.outreach.payments import expected_charge, offer_terms
from wse.app.settings import Settings
from wse.app.states import LeadState, ReasonCode

from .test_phase5_support import STRIPE_SECRET, Recorder, seed_lead, stripe_signature

NOW = 1_800_000_000


@pytest.fixture(autouse=True)
def _engine_pricing() -> Iterator[None]:
    """The engine's offer table is read from the (temporary, empty) data dir: committed defaults."""
    engine_config.settings.cache_clear()
    yield
    engine_config.settings.cache_clear()


def _event(event_id: str, event_type: str, obj: dict[str, Any], *, livemode: bool = True) -> bytes:
    return json.dumps({"id": event_id, "object": "event", "type": event_type, "livemode": livemode,
                       "data": {"object": {"object": "checkout.session", **obj}}}).encode()


def _with_secret(settings: Settings, **over: Any) -> Settings:
    return dataclasses.replace(settings, stripe_webhook_secret=STRIPE_SECRET, **over)


async def _count(session: AsyncSession, kind: ConversionKind) -> int:
    return int(await session.scalar(select(func.count()).select_from(ConversionEvent).where(
        ConversionEvent.kind == kind)) or 0)


async def test_stripe_webhook_signature_is_required(session: AsyncSession, settings: Settings) -> None:
    body = _event("evt_fixture_0", "checkout.session.completed", {"payment_status": "paid"})
    good = stripe_signature(body, STRIPE_SECRET, NOW)
    with pytest.raises(WebhookAuthError):
        await handle_stripe_event(session, body, good, settings, now=NOW)  # no secret configured
    s = _with_secret(settings)
    for header, now in [(None, NOW), ("", NOW), ("t=1,v1=abc", NOW), (stripe_signature(body, "whsec_other", NOW), NOW),
                        (good, NOW + 301)]:
        with pytest.raises(WebhookAuthError):
            await handle_stripe_event(session, body, header, s, now=now)
    with pytest.raises(WebhookAuthError):
        await handle_stripe_event(session, body + b"\n", good, s, now=NOW)
    # Extra entries in the header (v0, debug metadata) are accepted, per Stripe's docs.
    extended = f"{good},v0=deadbeef,destination=we_fixture"
    assert (await handle_stripe_event(session, body, extended, s, now=NOW)).status == "unmatched"


async def test_paid_checkout_closes_the_lead_once(session: AsyncSession, settings: Settings) -> None:
    s = _with_secret(settings)
    lead = await seed_lead(session, state=LeadState.PITCHED)
    body = _event("evt_fixture_1", "checkout.session.completed", {
        "id": "cs_test_fixture", "client_reference_id": lead.slug, "payment_status": "paid",
        "amount_total": 49900, "currency": "usd"})
    signature = stripe_signature(body, STRIPE_SECRET, NOW)
    result = await handle_stripe_event(session, body, signature, s, now=NOW)
    await session.commit()
    assert (result.status, result.event_id, result.lead_id, result.lead_moved) == (
        "paid", "evt_fixture_1", lead.id, True)
    fresh = await session.get(BusinessLead, lead.id, populate_existing=True)
    assert fresh is not None and fresh.state == LeadState.CLOSED and fresh.reason_code == ReasonCode.PAID
    event = await session.scalar(select(ConversionEvent).where(ConversionEvent.external_id == "stripe:evt_fixture_1"))
    assert event is not None and event.kind == ConversionKind.PAYMENT and event.payload["amount_total"] == 49900
    replay = await handle_stripe_event(session, body, signature, s, now=NOW)
    assert replay.status == "duplicate"
    assert await _count(session, ConversionKind.PAYMENT) == 1


async def test_other_payment_events(session: AsyncSession, settings: Settings) -> None:
    s = _with_secret(settings)

    async def deliver(body: bytes) -> Any:
        return await handle_stripe_event(session, body, stripe_signature(body, STRIPE_SECRET, NOW), s, now=NOW)

    replied = await seed_lead(session, i=1, state=LeadState.REPLIED)
    unpaid = await deliver(_event("evt_2", "checkout.session.completed", {
        "client_reference_id": replied.slug, "payment_status": "unpaid"}))
    assert unpaid.status == "awaiting_payment" and await _count(session, ConversionKind.PAYMENT) == 0
    settled = await deliver(_event("evt_3", "checkout.session.async_payment_succeeded", {
        "client_reference_id": replied.slug, "payment_status": "paid"}))
    assert settled.status == "paid" and settled.lead_moved
    assert (await deliver(_event("evt_4", "payment_intent.succeeded", {}))).status == "ignored"

    unknown = await deliver(_event("evt_5", "checkout.session.completed", {
        "client_reference_id": "no-such-lead", "payment_status": "paid"}))
    assert unknown.status == "unmatched" and unknown.lead_id is None

    early = await seed_lead(session, i=2, state=LeadState.ENRICHED)
    paid_early = await deliver(_event("evt_6", "checkout.session.completed", {
        "client_reference_id": early.slug, "payment_status": "paid"}))
    assert paid_early.status == "paid" and not paid_early.lead_moved  # recorded; ENRICHED cannot jump to CLOSED
    assert await _count(session, ConversionKind.PAYMENT) == 3
    with pytest.raises(ValueError):
        await deliver(b"not json")


async def test_checkout_via_payment_link(session: AsyncSession, settings: Settings) -> None:
    lead = await seed_lead(session)
    with pytest.raises(ConfigError):
        await create_checkout(session, lead, settings)
    s = dataclasses.replace(settings, stripe_payment_link="https://buy.stripe.com/test_fixture?utm_source=email")
    result = await create_checkout(session, lead, s)
    assert result.provider == "payment_link" and result.session_id is None
    query = parse_qs(result.url.split("?", 1)[1])
    assert query == {"utm_source": ["email"], "client_reference_id": [lead.slug]}
    assert result.url.startswith("https://buy.stripe.com/test_fixture?")
    with pytest.raises(ConfigError):
        await create_checkout(session, lead, dataclasses.replace(s, stripe_payment_link="http://buy.stripe.com/x"))


async def test_checkout_session_via_stripe_api(session: AsyncSession, settings: Settings) -> None:
    lead = await seed_lead(session, state=LeadState.REPLIED)
    s = dataclasses.replace(settings, stripe_secret_key="sk_test_fixture")
    recorder = Recorder(lambda request: httpx.Response(200, json={
        "id": "cs_test_fixture", "object": "checkout.session",
        "url": "https://checkout.stripe.com/c/pay/cs_test_fixture"}))
    now = 1_800_000_123  # 2027-01-15 08:02:03 UTC
    result = await create_checkout(session, lead, s, http=recorder.client(), now_ts=now)
    assert (result.provider, result.session_id, result.mode) == ("stripe", "cs_test_fixture", "test")
    assert result.url == "https://checkout.stripe.com/c/pay/cs_test_fixture"
    (request,) = recorder.requests
    assert request.method == "POST" and str(request.url) == "https://api.stripe.com/v1/checkout/sessions"
    assert request.headers["Authorization"] == "Basic " + base64.b64encode(b"sk_test_fixture:").decode()
    form = parse_qs(request.content.decode())
    starter = engine_config.settings()["pricing"]["offers"]["starter"]
    assert form["mode"] == ["payment"] and form["client_reference_id"] == [lead.slug]
    assert form["metadata[lead_id]"] == [lead.id]
    assert form["line_items[0][price_data][unit_amount]"] == [str(starter["setup_cents"])]
    assert form["line_items[0][price_data][currency]"] == ["usd"]
    assert form["success_url"] == ["http://localhost:8000/checkout/success"]
    assert form["cancel_url"] == [f"http://localhost:8000/preview/{lead.slug}"]
    # Regression: sessions never expired, so one opened before the business paid stayed payable for 24 h.
    assert form["expires_at"] == [str(1_800_000_000 - 1_800_000_000 % 3600 + 2 * 3600)]
    assert 3600 <= int(form["expires_at"][0]) - now <= 7200
    first_key = request.headers["Idempotency-Key"]

    again = await create_checkout(session, lead, s, http=recorder.client(), now_ts=now + 600)
    assert again.session_id == "cs_test_fixture" and recorder.requests[-1].headers["Idempotency-Key"] == first_key
    assert await _count(session, ConversionKind.CHECKOUT_STARTED) == 1

    growth = await create_checkout(session, lead, s, offer="growth", http=recorder.client())
    form = parse_qs(recorder.requests[-1].content.decode())
    assert growth.provider == "stripe" and form["mode"] == ["subscription"]
    assert form["line_items[0][price_data][recurring][interval]"] == ["month"]


async def test_checkout_guards(session: AsyncSession, settings: Settings) -> None:
    lead = await seed_lead(session)
    live_key = dataclasses.replace(settings, stripe_secret_key="sk_live_fixture")
    with pytest.raises(ConfigError, match="DRY_RUN"):
        await create_checkout(session, lead, live_key)
    with pytest.raises(ConfigError):
        await create_checkout(session, lead, dataclasses.replace(settings, stripe_secret_key="pk_test_fixture"))
    s = dataclasses.replace(settings, stripe_secret_key="sk_test_fixture")
    with pytest.raises(ConfigError):
        await create_checkout(session, lead, s, offer="platinum")
    declined = Recorder(lambda request: httpx.Response(402, json={"error": {"code": "card_declined"}}))
    with pytest.raises(ChannelError) as err:
        await create_checkout(session, lead, s, http=declined.client())
    assert not err.value.transient and "card_declined" in str(err.value)
    bad_slug = await seed_lead(session, i=2, slug="has spaces/and slashes")
    with pytest.raises(ConfigError):
        await create_checkout(session, bad_slug, s)
    live = dataclasses.replace(live_key, dry_run=False)
    ok = Recorder(lambda request: httpx.Response(200, json={"id": "cs_live_fixture", "url": "https://checkout.stripe.com/x"}))
    assert (await create_checkout(session, lead, live, http=ok.client())).mode == "live"


# --- the order behind a payment ---------------------------------------------------------------------------------

async def _pay(session: AsyncSession, settings: Settings, event_id: str, obj: dict[str, Any], *,
               livemode: bool = True) -> Any:
    body = _event(event_id, "checkout.session.completed", {"payment_status": "paid", **obj}, livemode=livemode)
    result = await handle_stripe_event(session, body, stripe_signature(body, STRIPE_SECRET, NOW),
                                       _with_secret(settings), now=NOW)
    await session.commit()
    return result


async def _stored(session: AsyncSession, event_id: str) -> ConversionEvent:
    event = await session.scalar(select(ConversionEvent).where(ConversionEvent.external_id == f"stripe:{event_id}"))
    assert event is not None
    return event


async def test_a_test_mode_payment_never_closes_a_real_business(session: AsyncSession, settings: Settings) -> None:
    """Regression: a Stripe test-mode payment closed a real business and queued its welcome email."""
    lead = await seed_lead(session, state=LeadState.PITCHED)
    result = await _pay(session, settings, "evt_test_mode", {
        "id": "cs_test_1", "client_reference_id": lead.slug, "amount_total": 49900, "currency": "usd"},
        livemode=False)
    assert (result.status, result.lead_id, result.lead_moved) == ("test_payment", lead.id, False)
    fresh = await session.get(BusinessLead, lead.id, populate_existing=True)
    assert fresh is not None and fresh.state == LeadState.PITCHED
    stored = await _stored(session, "evt_test_mode")
    assert stored.payload["livemode"] is False  # reported as test money
    # Kept off the business: a payment on a lead would stop its pitches and count it as a customer.
    assert stored.lead_id is None and stored.payload["test_for_lead"] == lead.id
    assert not await has_stop_event(session, lead.id)
    assert await session.scalar(select(func.count()).select_from(OutreachMessage).where(
        OutreachMessage.variant == WELCOME_VARIANT)) == 0


async def test_a_payment_whose_order_names_two_businesses_is_held(session: AsyncSession,
                                                                  settings: Settings) -> None:
    lead = await seed_lead(session, i=1, state=LeadState.PITCHED)
    other = await seed_lead(session, i=2, state=LeadState.PITCHED)
    result = await _pay(session, settings, "evt_two_names", {
        "id": "cs_live_2", "client_reference_id": lead.slug, "amount_total": 49900, "currency": "usd",
        "metadata": {"lead_id": other.id, "offer": "starter"}})
    assert result.status == "unmatched" and result.lead_id is None
    for business in (lead, other):
        fresh = await session.get(BusinessLead, business.id, populate_existing=True)
        assert fresh is not None and fresh.state == LeadState.PITCHED
    assert (await _stored(session, "evt_two_names")).lead_id is None


@pytest.mark.parametrize(("obj", "problem"), [
    ({"amount_total": 100, "currency": "usd"}, "amount charged 1.00 USD does not match"),
    ({"amount_total": 49900, "currency": "eur"}, "does not match the offer"),
    ({"amount_total": 0, "currency": "usd", "payment_status": "no_payment_required"}, "amount charged 0.00 USD"),
    ({"amount_total": 49900, "currency": "usd", "metadata": {"offer": "starter"}}, "did not start that checkout"),
    ({"amount_total": 49900, "currency": "usd", "metadata": {"offer": "platinum"}}, "does not sell"),
])
async def test_a_payment_that_does_not_match_the_offer_is_flagged(session: AsyncSession, settings: Settings,
                                                                   obj: dict[str, Any], problem: str) -> None:
    """Real money arrived, so the sale stands (delivery is manual); the owner is told what to check."""
    lead = await seed_lead(session, state=LeadState.PITCHED)
    result = await _pay(session, settings, "evt_mismatch", {"id": "cs_live_3", "client_reference_id": lead.slug,
                                                           **obj})
    assert result.status == "paid" and result.lead_moved
    assert any(problem in item for item in result.review), result.review
    assert (await _stored(session, "evt_mismatch")).payload["review"] == list(result.review)


async def test_a_checkout_the_engine_started_is_checked_against_its_offer(session: AsyncSession,
                                                                          settings: Settings) -> None:
    lead = await seed_lead(session, state=LeadState.PITCHED)
    session.add(ConversionEvent(lead_id=lead.id, campaign_id=lead.campaign_id, kind=ConversionKind.CHECKOUT_STARTED,
                                source="stripe", external_id="stripe:cs_live_ours", payload={"offer": "growth"}))
    await session.commit()
    order = {"id": "cs_live_ours", "client_reference_id": lead.slug, "currency": "usd",
             "metadata": {"lead_id": lead.id, "offer": "growth"}}
    wrong_mode = await _pay(session, settings, "evt_mode", {**order, "amount_total": 104800, "mode": "payment"})
    assert wrong_mode.review == ("the checkout was a payment, but the growth offer is a subscription",)
    lead2 = await seed_lead(session, i=2, state=LeadState.PITCHED)
    session.add(ConversionEvent(lead_id=lead2.id, campaign_id=lead2.campaign_id,
                                kind=ConversionKind.CHECKOUT_STARTED, source="stripe",
                                external_id="stripe:cs_live_ours_2", payload={"offer": "growth"}))
    await session.commit()
    right = await _pay(session, settings, "evt_right", {
        "id": "cs_live_ours_2", "client_reference_id": lead2.slug, "currency": "usd", "mode": "subscription",
        "amount_total": 104800, "metadata": {"lead_id": lead2.id, "offer": "growth"}})
    assert right.status == "paid" and right.review == ()  # $999 setup + the first $49 month
    assert "review" not in (await _stored(session, "evt_right")).payload


def test_offer_terms_and_expected_charge() -> None:
    assert offer_terms("starter") == ("Launch site", "$499.00, paid once")
    assert offer_terms("growth") == ("Site + hosting & updates", "$999.00 to set up, then $49.00 a month")
    assert offer_terms("care") == ("Managed site, no setup fee", "$99.00 a month")
    assert expected_charge("growth") == (104800, "usd")
    with pytest.raises(ConfigError):
        offer_terms("platinum")


@pytest.mark.parametrize("event_type", ["checkout.session.completed", "invoice.paid"])
@pytest.mark.parametrize("mode", [None, "false", 1])
async def test_signed_webhook_requires_explicit_boolean_mode(
        session: AsyncSession, settings: Settings, event_type: str, mode: object) -> None:
    event: dict[str, Any] = {"id": "evt_invalid_mode", "type": event_type,
                             "data": {"object": {"id": "obj_fixture", "amount_paid": 49900,
                                                 "amount_total": 49900, "currency": "usd",
                                                 "payment_status": "paid", "billing_reason": "subscription_cycle"}}}
    if mode is not None:
        event["livemode"] = mode
    raw = json.dumps(event).encode()
    with pytest.raises(ValueError, match="explicit boolean livemode"):
        await handle_stripe_event(session, raw, stripe_signature(raw, STRIPE_SECRET, NOW),
                                  _with_secret(settings), now=NOW)
    assert await _count(session, ConversionKind.PAYMENT) == 0
    assert await _count(session, ConversionKind.RENEWAL) == 0


async def test_checkout_terms_are_immutable_at_review(
        session: AsyncSession, settings: Settings, monkeypatch: pytest.MonkeyPatch) -> None:
    from wse.app.outreach import payments

    lead = await seed_lead(session, state=LeadState.PITCHED)
    s = _with_secret(settings, stripe_secret_key="sk_test_fixture")
    recorder = Recorder(lambda request: httpx.Response(200, json={
        "id": "cs_test_immutable", "url": "https://checkout.stripe.com/c/pay/cs_test_immutable"}))
    await create_checkout(session, lead, s, http=recorder.client())
    await session.commit()
    monkeypatch.setattr(payments, "expected_charge", lambda offer: (999999, "eur"))
    # The original agreed USD terms must remain valid after changing the current offer.
    body = _event("evt_immutable", "checkout.session.completed", {
        "id": "cs_test_immutable", "client_reference_id": lead.slug, "payment_status": "paid",
        "mode": "payment", "amount_total": 49900, "currency": "usd",
        "metadata": {"offer": "starter", "lead_id": lead.id}}, livemode=False)
    result = await handle_stripe_event(session, body, stripe_signature(body, STRIPE_SECRET, NOW), s, now=NOW)
    assert result.status == "test_payment"
    stored = await session.scalar(select(ConversionEvent).where(
        ConversionEvent.external_id == "stripe:evt_immutable"))
    assert stored is not None
    assert stored.payload["checkout_terms"]["amount_total"] == 49900
    assert stored.payload["checkout_terms"]["currency"] == "usd"
    assert not stored.payload.get("sandbox_checkout_verified")
