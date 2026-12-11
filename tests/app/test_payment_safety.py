"""Payment edge cases found by the pilot-readiness audit: Stripe events out of order, a second payment, bank payments
that settle later or fail, and the welcome email when the business's own address was suppressed. Offline: signed
fixture events."""
from __future__ import annotations

import dataclasses
import json
from collections.abc import Iterator
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from wse import config as engine_config
from wse.app import insights
from wse.app.alerts import Alert
from wse.app.models import (
    BusinessLead,
    ConversionEvent,
    ConversionKind,
    OutreachMessage,
    OutreachStatus,
    SuppressionKind,
    utcnow,
)
from wse.app.outreach import billing, guards, handle_stripe_event, payments
from wse.app.outreach.orchestrator import has_stop_event
from wse.app.outreach.payments import PaymentResult
from wse.app.settings import Settings
from wse.app.states import LeadState

from .test_phase5_support import STRIPE_SECRET, seed_lead, stripe_signature

NOW = 1_800_000_000
STARTER = 49900


@pytest.fixture(autouse=True)
def _pricing() -> Iterator[None]:
    engine_config.settings.cache_clear()
    yield
    engine_config.settings.cache_clear()


@pytest.fixture
def alerts(monkeypatch: pytest.MonkeyPatch) -> list[Alert]:
    seen: list[Alert] = []

    def capture(session: Any, settings: Any, alert: Alert) -> None:
        seen.append(alert)

    monkeypatch.setattr(payments, "notify_after_commit", capture)
    monkeypatch.setattr(billing, "notify_after_commit", capture)
    return seen


async def _deliver(session: AsyncSession, settings: Settings, event_id: str, event_type: str,
                   obj: dict[str, Any]) -> PaymentResult:
    body = json.dumps({"id": event_id, "object": "event", "type": event_type, "livemode": True,
                       "data": {"object": obj}}).encode()
    result = await handle_stripe_event(session, body, stripe_signature(body, STRIPE_SECRET, NOW),
                                       dataclasses.replace(settings, stripe_webhook_secret=STRIPE_SECRET), now=NOW)
    await session.commit()
    return result


def _checkout(lead: BusinessLead, sid: str, **extra: Any) -> dict[str, Any]:
    return {"object": "checkout.session", "id": sid, "client_reference_id": lead.slug, "payment_status": "paid",
            "amount_total": STARTER, "currency": "usd", "mode": "payment", "payment_intent": f"pi_{sid}", **extra}


def _refund(charge: str, payment_intent: str, **extra: Any) -> dict[str, Any]:
    return {"object": "charge", "id": charge, "amount": STARTER, "amount_refunded": STARTER, "refunded": True,
            "currency": "usd", "payment_intent": payment_intent, **extra}


async def _welcome(session: AsyncSession, lead: BusinessLead) -> OutreachMessage | None:
    return await session.scalar(select(OutreachMessage).where(OutreachMessage.lead_id == lead.id))


@pytest.mark.parametrize("tagged", [True, False])
async def test_a_refund_delivered_before_its_payment_does_not_start_the_sale(
        session: AsyncSession, settings: Settings, alerts: list[Alert], tagged: bool) -> None:
    """Regression: Stripe does not deliver events in order. A full refund that arrived before its
    checkout.session.completed was followed by a normal sale: lead CLOSED, welcome email queued, "build their
    website"."""
    lead = await seed_lead(session, state=LeadState.PITCHED)
    await session.commit()
    meta = {"metadata": {"lead_id": lead.id}} if tagged else {}
    refunded = await _deliver(session, settings, "evt_ref", "charge.refunded", _refund("ch_1", "pi_cs_1", **meta))
    assert refunded.status == ("refunded" if tagged else "unmatched")
    paid = await _deliver(session, settings, "evt_paid", "checkout.session.completed", _checkout(lead, "cs_1"))
    assert (paid.status, paid.lead_id) == ("already_refunded", lead.id)
    fresh = await session.get(BusinessLead, lead.id, populate_existing=True)
    assert fresh is not None and fresh.state == LeadState.PITCHED
    assert await _welcome(session, lead) is None
    assert alerts[-1].title == "Payment already refunded"
    # The refund now belongs to the business, so the money nets to zero and nobody is listed to deliver.
    assert (await insights.revenue(session))["total_cents"] == 0
    attention = await insights.attention(session, settings)
    assert not any(item["kind"] == "new_customer" for item in attention["items"])


async def test_a_second_payment_is_reconciled_until_the_extra_money_is_refunded(
        session: AsyncSession, settings: Settings, alerts: list[Alert]) -> None:
    """Regression: a second completed checkout re-ran the sale ("Build their website") and was only flagged, with
    nothing to show the extra money was still held. It now changes nothing but the record, and stays on the attention
    list until the duplicate is refunded."""
    lead = await seed_lead(session, state=LeadState.PITCHED)
    await session.commit()
    first = await _deliver(session, settings, "evt_a", "checkout.session.completed", _checkout(lead, "cs_a"))
    assert first.status == "paid" and not first.review
    assert "confirm the payer runs this business" in alerts[0].message  # ownership check before hand-over
    welcome = await _welcome(session, lead)
    second = await _deliver(session, settings, "evt_b", "checkout.session.completed", _checkout(lead, "cs_b"))
    assert second.status == "duplicate_charge"
    assert any("already paid" in note and "duplicate" in note for note in second.review)
    assert alerts[-1].title == "Possible duplicate payment" and "refund the extra payment" in alerts[-1].message
    assert (await _welcome(session, lead)) is welcome  # no second welcome
    assert (await insights.revenue(session))["total_cents"] == 2 * STARTER  # the money did arrive

    async def duplicate_items() -> list[dict[str, Any]]:
        found = (await insights.attention(session, settings))["items"]
        return [item for item in found if item["kind"] == "duplicate_charge"]

    (item,) = await duplicate_items()
    assert item["lead_id"] == lead.id and item["priority"] == "high"
    await _deliver(session, settings, "evt_r", "charge.refunded",
                   _refund("ch_b", "pi_cs_b", metadata={"lead_id": lead.id}))
    assert await duplicate_items() == []  # reconciled
    assert (await insights.revenue(session))["total_cents"] == STARTER
    attention = await insights.attention(session, settings)
    assert any(i["kind"] == "new_customer" for i in attention["items"])  # the first sale still stands


def test_renewals_never_count_as_duplicate_charges() -> None:
    at = utcnow()
    moves = [insights.MoneyMove(at, "lead", 49900, "usd", False, "payment"),
             insights.MoneyMove(at, "lead", 4900, "usd", False, "renewal"),
             insights.MoneyMove(at, "lead", 4900, "usd", False, "renewal"),
             insights.MoneyMove(at, "test", 49900, "usd", True, "payment"),
             insights.MoneyMove(at, "test", 49900, "usd", True, "payment")]
    assert insights.over_collected(moves) == {}
    twice = [*moves, insights.MoneyMove(at, "lead", 49900, "usd", False, "payment")]
    assert insights.over_collected(twice) == {"lead": (49900, "usd")}


async def test_a_bank_payment_that_settles_later_stops_the_pitches_and_one_that_fails_is_reported(
        session: AsyncSession, settings: Settings, alerts: list[Alert]) -> None:
    """Regression: a completed checkout still settling, and a bank payment that failed, were dropped without a
    record: the business kept getting pitches while paying, and nobody heard that its payment failed."""
    lead = await seed_lead(session, state=LeadState.PITCHED)
    await session.commit()
    pending = await _deliver(session, settings, "evt_pend", "checkout.session.completed",
                             _checkout(lead, "cs_p", payment_status="unpaid"))
    assert (pending.status, pending.lead_id) == ("awaiting_payment", lead.id)
    assert await has_stop_event(session, lead.id)
    failed = await _deliver(session, settings, "evt_fail", "checkout.session.async_payment_failed",
                            _checkout(lead, "cs_p", payment_status="unpaid"))
    assert (failed.status, failed.lead_id) == ("payment_failed", lead.id)
    assert alerts[-1].title == "Payment failed"
    kinds = (await session.scalars(select(ConversionEvent.kind).order_by(ConversionEvent.created_at))).all()
    assert [ConversionKind(k) for k in kinds] == [ConversionKind.PAYMENT_PENDING, ConversionKind.PAYMENT_FAILED]
    assert (await insights.revenue(session))["total_cents"] == 0
    replay = await _deliver(session, settings, "evt_fail", "checkout.session.async_payment_failed",
                            _checkout(lead, "cs_p", payment_status="unpaid"))
    assert replay.status == "duplicate"


async def test_the_welcome_email_uses_the_checkout_address_when_the_listed_one_is_suppressed(
        session: AsyncSession, settings: Settings, alerts: list[Alert]) -> None:
    """Regression: with the lead's own address suppressed, the welcome email was dropped although the customer gave
    another address at checkout, and the owner was told there was no email for them."""
    lead = await seed_lead(session, state=LeadState.PITCHED)
    assert lead.email is not None
    await guards.suppress(session, SuppressionKind.EMAIL, lead.email, "opt_out")
    await session.commit()
    paid = await _deliver(session, settings, "evt_w", "checkout.session.completed",
                          _checkout(lead, "cs_w", customer_details={"email": "owner@fresh-domain.example.com"}))
    assert paid.status == "paid"
    welcome = await _welcome(session, lead)
    assert welcome is not None and welcome.to_address == "owner@fresh-domain.example.com"
    assert welcome.status in (OutreachStatus.QUEUED, OutreachStatus.APPROVED)


async def test_a_business_that_opted_out_entirely_gets_no_welcome(session: AsyncSession, settings: Settings,
                                                                  alerts: list[Alert]) -> None:
    lead = await seed_lead(session, state=LeadState.PITCHED)
    await guards.suppress(session, SuppressionKind.LEAD, lead.id, "opt_out")
    await session.commit()
    await _deliver(session, settings, "evt_o", "checkout.session.completed",
                   _checkout(lead, "cs_o", customer_details={"email": "owner@fresh-domain.example.com"}))
    assert await _welcome(session, lead) is None
