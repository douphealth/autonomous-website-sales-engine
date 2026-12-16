"""Stripe billing after the sale (wse.app.outreach.billing): renewals, failed renewals, cancellations, refunds and
chargebacks, and what they do to net revenue, monthly recurring revenue, the activity feed and the delivery list.
Offline: signed fixture events, fake ids."""
from __future__ import annotations

import dataclasses
import json
from collections.abc import Iterator
from typing import Any
from urllib.parse import parse_qs

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from wse import config as engine_config
from wse.app import insights
from wse.app.models import BusinessLead, ConversionEvent, ConversionKind, OutreachMessage, OutreachStatus
from wse.app.outreach import create_checkout, handle_stripe_event
from wse.app.outreach.aftersale import WELCOME_VARIANT
from wse.app.outreach.payments import PaymentResult
from wse.app.settings import Settings
from wse.app.states import LeadState

from .test_phase5_support import STRIPE_SECRET, Recorder, seed_lead, stripe_signature

NOW = 1_800_000_000
STARTER, GROWTH_FIRST, GROWTH_MONTH = 49900, 99900 + 4900, 4900


@pytest.fixture(autouse=True)
def _engine_pricing() -> Iterator[None]:
    engine_config.settings.cache_clear()
    yield
    engine_config.settings.cache_clear()


async def _deliver(session: AsyncSession, settings: Settings, event_id: str, event_type: str, obj: dict[str, Any], *,
                   livemode: bool = True) -> PaymentResult:
    body = json.dumps({"id": event_id, "object": "event", "type": event_type, "livemode": livemode,
                       "data": {"object": obj}}).encode()
    result = await handle_stripe_event(session, body, stripe_signature(body, STRIPE_SECRET, NOW),
                                       dataclasses.replace(settings, stripe_webhook_secret=STRIPE_SECRET), now=NOW)
    await session.commit()
    return result


async def _sell(session: AsyncSession, settings: Settings, lead: BusinessLead, event_id: str, *, amount: int,
                offer: str | None = None, livemode: bool = True, **ids: str) -> PaymentResult:
    obj: dict[str, Any] = {"object": "checkout.session", "id": f"cs_{event_id}", "client_reference_id": lead.slug,
                           "payment_status": "paid", "amount_total": amount, "currency": "usd", **ids}
    if offer:
        obj["metadata"] = {"offer": offer}
    return await _deliver(session, settings, event_id, "checkout.session.completed", obj, livemode=livemode)


def _charge(charge_id: str, *, refunded: int, amount: int = STARTER, **extra: Any) -> dict[str, Any]:
    return {"object": "charge", "id": charge_id, "amount": amount, "amount_refunded": refunded,
            "refunded": refunded >= amount, "currency": "usd", **extra}


async def _kinds(session: AsyncSession) -> list[tuple[str, str | None]]:
    rows = await session.execute(select(ConversionEvent.kind, ConversionEvent.lead_id)
                                 .order_by(ConversionEvent.created_at, ConversionEvent.id))
    return [(ConversionKind(k).value, lead_id) for k, lead_id in rows]


async def test_checkouts_tag_the_payment_or_subscription_with_the_business(session: AsyncSession,
                                                                           settings: Settings) -> None:
    """A refund or renewal names only the payment intent or subscription; the tag ties it to the business."""
    lead = await seed_lead(session, state=LeadState.REPLIED)
    s = dataclasses.replace(settings, stripe_secret_key="sk_test_fixture")
    recorder = Recorder(lambda request: httpx.Response(200, json={
        "id": "cs_test_tag", "object": "checkout.session", "url": "https://checkout.stripe.com/c/pay/cs_test_tag"}))
    await create_checkout(session, lead, s, offer="starter", http=recorder.client())
    once = parse_qs(recorder.requests[-1].content.decode())
    assert once["payment_intent_data[metadata][lead_id]"] == [lead.id]
    assert "subscription_data[metadata][lead_id]" not in once
    await create_checkout(session, lead, s, offer="growth", http=recorder.client())
    monthly = parse_qs(recorder.requests[-1].content.decode())
    assert monthly["subscription_data[metadata][lead_id]"] == [lead.id]
    assert "payment_intent_data[metadata][lead_id]" not in monthly


async def test_a_monthly_plan_renews_fails_and_ends(session: AsyncSession, settings: Settings) -> None:
    """Regression: only completed checkouts were handled, so renewals, failed renewals and cancellations were
    ignored, and the dashboard had no monthly recurring revenue."""
    lead = await seed_lead(session, state=LeadState.PITCHED)
    sold = await _sell(session, settings, lead, "evt_sale", amount=GROWTH_FIRST, offer="growth",
                       subscription="sub_fixture", customer="cus_fixture")
    assert sold.status == "paid"
    stored = await session.scalar(select(ConversionEvent).where(ConversionEvent.external_id == "stripe:evt_sale"))
    assert stored is not None and (stored.payload["subscription"], stored.payload["customer"]) == (
        "sub_fixture", "cus_fixture")
    data = await insights.revenue(session)
    assert (data["active_subscriptions"], data["mrr_cents"], data["total_cents"]) == (1, GROWTH_MONTH, GROWTH_FIRST)

    # The checkout's own invoice is the sale itself: not counted again.
    first = await _deliver(session, settings, "evt_inv_0", "invoice.paid", {
        "object": "invoice", "id": "in_0", "billing_reason": "subscription_create", "amount_paid": GROWTH_FIRST,
        "currency": "usd", "subscription": "sub_fixture", "customer": "cus_fixture"})
    assert first.status == "ignored"

    # A later month, in Stripe's newer invoice shape (subscription under parent.subscription_details).
    month = {"object": "invoice", "id": "in_1", "billing_reason": "subscription_cycle", "amount_paid": GROWTH_MONTH,
             "currency": "usd", "customer": "cus_fixture",
             "parent": {"type": "subscription_details", "subscription_details": {"subscription": "sub_fixture"}}}
    renewal = await _deliver(session, settings, "evt_inv_1", "invoice.paid", month)
    assert (renewal.status, renewal.lead_id) == ("renewal", lead.id)
    assert (await _deliver(session, settings, "evt_inv_1", "invoice.paid", month)).status == "duplicate"
    data = await insights.revenue(session)
    assert (data["total_cents"], data["renewal_count"], data["renewal_cents"]) == (
        GROWTH_FIRST + GROWTH_MONTH, 1, GROWTH_MONTH)

    failed = await _deliver(session, settings, "evt_inv_2", "invoice.payment_failed", {
        "object": "invoice", "id": "in_2", "billing_reason": "subscription_cycle", "amount_due": GROWTH_MONTH,
        "currency": "usd", "subscription": "sub_fixture", "attempt_count": 1})
    assert (failed.status, failed.lead_id) == ("renewal_failed", lead.id)

    ended = await _deliver(session, settings, "evt_sub_end", "customer.subscription.deleted", {
        "object": "subscription", "id": "sub_fixture", "customer": "cus_fixture", "status": "canceled",
        "metadata": {"lead_id": lead.id}})
    assert (ended.status, ended.lead_id) == ("subscription_ended", lead.id)
    data = await insights.revenue(session)
    assert (data["active_subscriptions"], data["mrr_cents"]) == (0, 0)
    assert data["total_cents"] == GROWTH_FIRST + GROWTH_MONTH  # money already paid stays revenue

    feed = [item["title"] for item in (await insights.activity(session))["items"]]
    assert any(t.startswith("Renewal paid by") for t in feed)
    assert any(t.startswith("Renewal payment failed for") for t in feed)
    assert any(t.startswith("Monthly plan ended for") for t in feed)
    # Sorted: events recorded within the same clock tick share a timestamp, so their stored order is not defined.
    assert sorted(k for k, _ in await _kinds(session)) == sorted(
        ["PAYMENT", "RENEWAL", "RENEWAL_FAILED", "SUBSCRIPTION_ENDED"])


async def test_refunds_come_off_revenue_once_and_a_full_refund_ends_the_sale(session: AsyncSession,
                                                                             settings: Settings) -> None:
    """Regression: refunds were ignored, so refunded money stayed in revenue and the customer stayed on the "deliver
    their website" list with their welcome email still queued."""
    lead = await seed_lead(session, state=LeadState.PITCHED)
    await _sell(session, settings, lead, "evt_sale", amount=STARTER, offer="starter", payment_intent="pi_fixture")
    welcome = await session.scalar(select(OutreachMessage).where(OutreachMessage.lead_id == lead.id,
                                                                 OutreachMessage.variant == WELCOME_VARIANT))
    assert welcome is not None and welcome.status in (OutreachStatus.QUEUED, OutreachStatus.APPROVED)
    attention = await insights.attention(session, settings)
    assert any(i["kind"] == "new_customer" for i in attention["items"])

    partial = await _deliver(session, settings, "evt_ref_1", "charge.refunded",
                             _charge("ch_fixture", refunded=10000, payment_intent="pi_fixture"))
    assert (partial.status, partial.lead_id, partial.full_refund) == ("refunded", lead.id, False)
    assert (await insights.revenue(session))["total_cents"] == STARTER - 10000

    full = await _deliver(session, settings, "evt_ref_2", "charge.refunded",
                          _charge("ch_fixture", refunded=STARTER, payment_intent="pi_fixture"))
    assert (full.status, full.full_refund) == ("refunded", True)
    # A late redelivery of the first refund (Stripe sends events out of order) subtracts nothing more.
    late = await _deliver(session, settings, "evt_ref_1_again", "charge.refunded",
                          _charge("ch_fixture", refunded=10000, payment_intent="pi_fixture"))
    assert late.status == "refunded"
    data = await insights.revenue(session)
    assert (data["total_cents"], data["gross_cents"], data["refunded_cents"], data["refunded_customers"]) == (
        0, STARTER, STARTER, 1)

    status = await session.scalar(select(OutreachMessage.status).where(OutreachMessage.id == welcome.id))
    assert status == OutreachStatus.CANCELLED
    attention = await insights.attention(session, settings)
    assert not any(i["kind"] == "new_customer" for i in attention["items"])
    overview = await insights.overview(session)
    assert overview["totals"]["revenue_cents"] == 0
    feed = [item["title"] for item in (await insights.activity(session))["items"]]
    assert any(t.startswith("Full refund for") for t in feed) and any(t.startswith("Partial refund for") for t in feed)


async def test_a_lost_chargeback_comes_off_revenue(session: AsyncSession, settings: Settings) -> None:
    lead = await seed_lead(session, state=LeadState.PITCHED)
    await _sell(session, settings, lead, "evt_sale", amount=STARTER, offer="starter", payment_intent="pi_fixture")
    dispute = {"object": "dispute", "id": "dp_fixture", "charge": "ch_fixture", "payment_intent": "pi_fixture",
               "amount": STARTER, "currency": "usd", "reason": "fraudulent"}
    opened = await _deliver(session, settings, "evt_dp_1", "charge.dispute.created",
                            {**dispute, "status": "needs_response"})
    assert (opened.status, opened.lead_id) == ("dispute", lead.id)
    assert (await insights.revenue(session))["total_cents"] == STARTER  # not lost yet
    lost = await _deliver(session, settings, "evt_dp_2", "charge.dispute.closed", {**dispute, "status": "lost"})
    assert lost.full_refund
    data = await insights.revenue(session)
    assert (data["total_cents"], data["chargeback_cents"]) == (0, STARTER)


async def test_a_won_chargeback_keeps_the_money(session: AsyncSession, settings: Settings) -> None:
    lead = await seed_lead(session, state=LeadState.PITCHED)
    await _sell(session, settings, lead, "evt_sale", amount=STARTER, offer="starter", payment_intent="pi_fixture")
    await _deliver(session, settings, "evt_dp", "charge.dispute.closed", {
        "object": "dispute", "id": "dp_fixture", "payment_intent": "pi_fixture", "amount": STARTER,
        "currency": "usd", "status": "won"})
    assert (await insights.revenue(session))["total_cents"] == STARTER


async def test_billing_events_are_matched_by_metadata_or_customer(session: AsyncSession, settings: Settings) -> None:
    tagged = await seed_lead(session, i=1, state=LeadState.PITCHED)
    by_meta = await _deliver(session, settings, "evt_a", "charge.refunded",
                             _charge("ch_a", refunded=1000, metadata={"lead_id": tagged.id}))
    assert by_meta.lead_id == tagged.id
    other = await seed_lead(session, i=2, state=LeadState.PITCHED)
    await _sell(session, settings, other, "evt_sale_b", amount=STARTER, customer="cus_b")
    by_customer = await _deliver(session, settings, "evt_b", "charge.refunded", _charge("ch_b", refunded=500,
                                                                                         customer="cus_b"))
    assert by_customer.lead_id == other.id


async def test_test_mode_billing_never_touches_a_real_business(session: AsyncSession, settings: Settings) -> None:
    """Same rule as test payments: Stripe test money is kept off real businesses and out of revenue."""
    lead = await seed_lead(session, state=LeadState.PITCHED)
    await _sell(session, settings, lead, "evt_sale", amount=STARTER, payment_intent="pi_live")
    result = await _deliver(session, settings, "evt_test_ref", "charge.refunded",
                            _charge("ch_t", refunded=STARTER, metadata={"lead_id": lead.id}), livemode=False)
    assert (result.status, result.lead_id) == ("test_event", lead.id)
    stored = await session.scalar(select(ConversionEvent).where(ConversionEvent.external_id == "stripe:evt_test_ref"))
    assert stored is not None and stored.lead_id is None and stored.payload["test_for_lead"] == lead.id
    assert (await insights.revenue(session))["total_cents"] == STARTER


async def test_an_unmatched_billing_event_is_recorded_for_review(session: AsyncSession, settings: Settings) -> None:
    result = await _deliver(session, settings, "evt_x", "charge.refunded", _charge("ch_x", refunded=STARTER,
                                                                                    customer="cus_unknown"))
    assert result.status == "unmatched" and result.lead_id is None
    assert await _kinds(session) == [("REFUND", None)]
    # Zero-money and unrelated events are ignored.
    assert (await _deliver(session, settings, "evt_y", "charge.refunded", _charge("ch_y", refunded=0))).status == (
        "ignored")
    assert (await _deliver(session, settings, "evt_z", "invoice.paid", {
        "object": "invoice", "id": "in_z", "billing_reason": "subscription_cycle", "amount_paid": 0})).status == (
        "ignored")
