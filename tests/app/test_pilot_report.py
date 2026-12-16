"""The supervised pilot's report (wse.app.pilot): live data only, per-business counts with intervals, stop rules."""
from __future__ import annotations

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from wse.app.models import (
    BusinessLead,
    Channel,
    ConversionEvent,
    ConversionKind,
    OutreachMessage,
    OutreachStatus,
    utcnow,
)
from wse.app.pilot import pilot_report, record_owner_time

from .factories import make_campaign, make_lead


async def _sent(session: AsyncSession, lead: BusinessLead, *, dry_run: bool = False,
                channel: Channel = Channel.EMAIL) -> None:
    session.add(OutreachMessage(lead_id=lead.id, campaign_id=lead.campaign_id, channel=channel, touch=1,
                                status=OutreachStatus.SENT_DRY_RUN if dry_run else OutreachStatus.SENT,
                                dry_run=dry_run, to_address="owner@example.invalid", subject="s", body="b",
                                idempotency_key=f"k-{lead.id}-{channel}", sent_at=utcnow()))


def _event(lead: BusinessLead, kind: ConversionKind, n: int, **over: object) -> ConversionEvent:
    return ConversionEvent(lead_id=lead.id, campaign_id=lead.campaign_id, kind=kind, source="fixture",
                           external_id=f"e-{lead.id}-{kind}-{n}", **over)


async def test_report_counts_live_businesses_with_intervals_and_ignores_practice_and_test_money(
        session: AsyncSession) -> None:
    campaign = make_campaign()
    session.add(campaign)
    leads = [make_lead(campaign, i) for i in range(1, 6)]
    session.add_all(leads)
    await session.flush()
    for lead in leads[:4]:
        await _sent(session, lead)
    await _sent(session, leads[4], dry_run=True)  # practice: not in the cohort
    session.add_all([
        _event(leads[0], ConversionKind.REPLY, 1, intent="INTERESTED"),
        _event(leads[0], ConversionKind.REPLY, 2, intent="QUESTIONS"),  # same business: counted once
        _event(leads[1], ConversionKind.REPLY, 1, intent="OTHER"),
        _event(leads[2], ConversionKind.PREVIEW_VIEW, 1),
        _event(leads[0], ConversionKind.PAYMENT, 1, payload={"livemode": False}),  # test money: not a sale
        _event(leads[4], ConversionKind.REPLY, 1, intent="INTERESTED"),  # practice lead: not counted
    ])
    await record_owner_time(session, leads[0], 30)
    await session.commit()

    report = await pilot_report(session)
    email = report["channels"]["email"]
    assert email["first_touches"] == 4
    assert email["replied"]["count"] == 2 and email["positive"]["count"] == 1
    assert email["viewed_preview"]["count"] == 1 and email["paid"]["count"] == 0
    low, high = email["positive"]["ci95"]
    assert 0 < low < 0.25 < high < 1  # 1 of 4 carries its uncertainty
    assert report["owner_minutes"] == 30 and report["minutes_per_positive_reply"] == 30.0
    assert report["decision"].startswith("keep going: 4 of 50")


async def test_stop_rules_fire_on_owner_time_per_positive_reply(session: AsyncSession) -> None:
    campaign = make_campaign()
    session.add(campaign)
    lead = make_lead(campaign, 1)
    session.add(lead)
    await session.flush()
    await _sent(session, lead)
    session.add(_event(lead, ConversionKind.REPLY, 1, intent="INTERESTED"))
    await record_owner_time(session, lead, 240)
    await session.commit()
    assert (await pilot_report(session))["decision"].startswith("stop: 240.0 owner minutes per positive reply")


@pytest.mark.parametrize("minutes", [0, 241, -5, True])
async def test_owner_time_must_be_whole_minutes_in_range(session: AsyncSession, minutes: object) -> None:
    campaign = make_campaign()
    session.add(campaign)
    lead = make_lead(campaign, 1)
    session.add(lead)
    await session.flush()
    with pytest.raises(ValueError):
        await record_owner_time(session, lead, minutes)  # type: ignore[arg-type]
