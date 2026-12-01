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
from wse.app.models import BusinessLead, ConversionEvent, ConversionKind
from wse.app.outreach import (
    ChannelError,
    ConfigError,
    WebhookAuthError,
    create_checkout,
    handle_stripe_event,
)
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


def _event(event_id: str, event_type: str, obj: dict[str, Any]) -> bytes:
    return json.dumps({"id": event_id, "object": "event", "type": event_type, "livemode": False,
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
    result = await create_checkout(session, lead, s, http=recorder.client())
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
    first_key = request.headers["Idempotency-Key"]

    again = await create_checkout(session, lead, s, http=recorder.client())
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
