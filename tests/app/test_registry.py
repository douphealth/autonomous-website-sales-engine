"""Cross-campaign business registry (:mod:`wse.app.registry`) and the checks that use it."""
from __future__ import annotations

from collections.abc import AsyncIterator
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from wse.app import registry
from wse.app.models import (
    Business,
    BusinessKey,
    BusinessLead,
    Campaign,
    CampaignStatus,
    Channel,
    OutreachMessage,
    OutreachStatus,
    SuppressionKind,
    utcnow,
)
from wse.app.outreach import guards
from wse.app.previews.suppression import suppression_kind
from wse.app.settings import Settings
from wse.app.states import LeadState, ReasonCode

from .factories import make_campaign, make_lead
from .test_phase6_api import Api, serve


async def add_campaign(session: AsyncSession, **over: Any) -> Campaign:
    over.setdefault("status", CampaignStatus.RUNNING)
    campaign = make_campaign(**over)
    session.add(campaign)
    await session.commit()
    return campaign


async def add_lead(session: AsyncSession, campaign: Campaign, i: int, keys: list[str] | None = None,
                   **over: Any) -> BusinessLead:
    """A lead whose identity is ``fixture:<i>`` plus ``keys``; contact details unique to this lead (so only the
    registry can tie it to a lead of another campaign)."""
    over.setdefault("provenance", {"source": "fixture", "keys": keys or []})
    over.setdefault("email", f"owner{i}-{campaign.id[:6]}@example-plumbing.invalid")
    over.setdefault("phone", None)
    lead = make_lead(campaign, i, **over)
    session.add(lead)
    await session.commit()
    return lead


async def business_count(session: AsyncSession) -> int:
    return int(await session.scalar(select(func.count()).select_from(Business)) or 0)


# ------------------------------------------------------------------------------------------------ linking
async def test_leads_sharing_a_key_across_campaigns_are_one_business(session: AsyncSession) -> None:
    first, second = await add_campaign(session), await add_campaign(session)
    a = await add_lead(session, first, 1, ["src:osm:node/1"])
    b = await add_lead(session, second, 2, ["src:osm:node/1"])
    c = await add_lead(session, second, 3, ["src:osm:node/9"])
    assert await registry.link_unlinked(session) == 3
    for lead in (a, b, c):
        await session.refresh(lead)
    assert a.business_id == b.business_id != c.business_id
    assert await registry.sibling_lead_ids(session, b.id) == [a.id]
    assert await registry.siblings_by_lead(session, [a.id, c.id]) == {a.id: [b.id], c.id: []}
    assert await registry.link_unlinked(session) == 0  # idempotent


async def test_a_lead_bridging_two_businesses_joins_them_into_the_older(session: AsyncSession) -> None:
    first, second = await add_campaign(session), await add_campaign(session)
    a = await add_lead(session, first, 1, ["src:osm:node/1"])
    b = await add_lead(session, first, 2, ["src:overture:abc"])
    await registry.link_unlinked(session)
    await session.refresh(a)
    await session.refresh(b)
    assert a.business_id != b.business_id and await business_count(session) == 2
    # The older business survives (ties, as here within one tick, go to the lower id).
    older = await session.scalar(select(Business.id).order_by(Business.created_at, Business.id).limit(1))
    bridge = await add_lead(session, second, 3, ["src:osm:node/1", "src:overture:abc"])
    assert await registry.link_lead(session, bridge) == older
    await session.commit()
    for lead in (a, b, bridge):
        await session.refresh(lead)
    assert a.business_id == b.business_id == bridge.business_id == older
    assert await business_count(session) == 1
    owners = set(await session.scalars(select(BusinessKey.business_id)))
    assert owners == {older}


async def test_a_concurrent_insert_of_the_same_key_is_retried(session: AsyncSession,
                                                              session_factory: async_sessionmaker[AsyncSession],
                                                              monkeypatch: pytest.MonkeyPatch) -> None:
    first, second = await add_campaign(session), await add_campaign(session)
    other = await add_lead(session, first, 1, ["src:osm:node/1"])
    async with session_factory() as racer:  # another worker registers the key first
        await registry.link_lead(racer, await racer.get(BusinessLead, other.id))  # type: ignore[arg-type]
        await racer.commit()
    real = registry._key_owners
    calls = 0

    async def stale_first_read(s: AsyncSession, keys: Any) -> dict[str, str]:
        nonlocal calls
        calls += 1
        return {} if calls == 1 else await real(s, keys)  # the first read missed the other worker's insert

    monkeypatch.setattr(registry, "_key_owners", stale_first_read)
    lead = await add_lead(session, second, 2, ["src:osm:node/1"])
    business_id = await registry.link_lead(session, lead)
    await session.commit()
    await session.refresh(other)
    assert calls == 2 and business_id == other.business_id


# ------------------------------------------------------------------------------------------------ discovery
@pytest.mark.parametrize(("state", "reason", "age_days", "campaign_status", "blocks"), [
    (LeadState.DISCOVERED, ReasonCode.DISCOVERED, 0, CampaignStatus.RUNNING, True),
    (LeadState.ACTIVE_NO_SITE, ReasonCode.NO_WEBSITE_EVIDENCE, 400, CampaignStatus.COMPLETED, True),
    (LeadState.PITCHED, ReasonCode.SENT, 400, CampaignStatus.COMPLETED, True),
    (LeadState.DISCOVERED, ReasonCode.DISCOVERED, 0, CampaignStatus.CANCELLED, False),
    (LeadState.ACTIVE_NO_SITE, ReasonCode.NO_WEBSITE_EVIDENCE, 0, CampaignStatus.CANCELLED, True),
    (LeadState.DISQUALIFIED, ReasonCode.HAS_WEBSITE, 10, CampaignStatus.COMPLETED, True),
    (LeadState.DISQUALIFIED, ReasonCode.HAS_WEBSITE, registry.REUSE_DAYS + 1, CampaignStatus.COMPLETED, False),
    (LeadState.DISQUALIFIED, ReasonCode.CLOSED_PERMANENTLY, 10, CampaignStatus.COMPLETED, True),
    (LeadState.DISQUALIFIED, ReasonCode.LOW_CONFIDENCE, 1, CampaignStatus.COMPLETED, False),
    (LeadState.DISQUALIFIED, ReasonCode.UNRESOLVED, 1, CampaignStatus.COMPLETED, False),
    (LeadState.DISQUALIFIED, ReasonCode.DUPLICATE, 1, CampaignStatus.COMPLETED, False),
    (LeadState.DISQUALIFIED, ReasonCode.OPTED_OUT, 1000, CampaignStatus.COMPLETED, True),
    (LeadState.DISQUALIFIED, ReasonCode.MANUAL, 1000, CampaignStatus.COMPLETED, True),  # "not interested"
    (LeadState.DISQUALIFIED, ReasonCode.BOUNCED, 1000, CampaignStatus.COMPLETED, True),
])
async def test_which_leads_of_another_campaign_hold_the_business(
        session: AsyncSession, state: LeadState, reason: ReasonCode, age_days: int,
        campaign_status: CampaignStatus, blocks: bool) -> None:
    now = utcnow()
    other = await add_campaign(session, status=campaign_status)
    mine = await add_campaign(session)
    await add_lead(session, other, 1, ["src:osm:node/1"], state=state, reason_code=reason,
                   state_changed_at=now - timedelta(days=age_days))
    await registry.link_unlinked(session)
    held = await registry.blocking_keys(session, ["fixture:7", "src:osm:node/1"], mine.id, now=now)
    assert ("src:osm:node/1" in held) is blocks
    assert "fixture:7" not in held  # a key nobody registered
    # The campaign's own leads never hold a business against itself.
    assert await registry.blocking_keys(session, ["src:osm:node/1"], other.id, now=now) == {}


# ------------------------------------------------------------------------------------------------ outreach
async def test_an_opt_out_in_one_campaign_covers_the_business_in_another(session: AsyncSession) -> None:
    first, second = await add_campaign(session), await add_campaign(session)
    opted = await add_lead(session, first, 1, ["src:osm:node/1"])
    again = await add_lead(session, second, 2, ["src:osm:node/1"])
    # Regression: the opt-out suppressed only the first lead's id, and the second lead (same business, different
    # contact details) was free to be pitched.
    await guards.suppress(session, SuppressionKind.LEAD, opted.id, "opt_out")
    await session.commit()
    assert await guards.suppression_hit(session, lead_id=again.id, email=again.email) is None  # not linked yet
    await registry.link_unlinked(session)
    assert await guards.suppression_hit(session, lead_id=again.id, email=again.email) == SuppressionKind.LEAD
    assert await suppression_kind(session, again) == SuppressionKind.LEAD  # previews: not built or published
    # A paying customer's welcome email is not cancelled by an earlier campaign's opt-out.
    assert await guards.suppression_hit(session, lead_id=again.id, email=again.email, siblings=False) is None


async def test_a_sequence_in_one_campaign_blocks_a_pitch_to_the_business_in_another(session: AsyncSession) -> None:
    first, second = await add_campaign(session), await add_campaign(session)
    pitched = await add_lead(session, first, 1, ["src:osm:node/1"])
    again = await add_lead(session, second, 2, ["src:osm:node/1"])
    await registry.link_unlinked(session)
    session.add(OutreachMessage(lead_id=pitched.id, campaign_id=first.id, channel=Channel.EMAIL,
                                to_address=pitched.email, subject="Preview", body="Hello", touch=1,
                                status=OutreachStatus.SENT_DRY_RUN, dry_run=True, idempotency_key=f"t:{pitched.id}"))
    await session.commit()
    address = again.email or ""
    assert await guards.active_sequence_conflict(session, again, address, Channel.EMAIL, live_only=False) \
        == "business"
    # In live mode only live contact counts: a dry-run rehearsal is not contact.
    assert await guards.active_sequence_conflict(session, again, address, Channel.EMAIL, live_only=True) is None


# ------------------------------------------------------------------------------------------------ dashboard
@pytest.fixture
async def api(settings: Settings, session_factory: async_sessionmaker[AsyncSession], tmp_path: Path
              ) -> AsyncIterator[Api]:
    async with serve(settings, session_factory, tmp_path) as running:
        yield running


async def test_the_lead_page_lists_the_same_business_in_other_campaigns(api: Api) -> None:
    async with api.sf() as session:
        first = await add_campaign(session, name="Plumbers, Austin")
        second = await add_campaign(session, name="Plumbers, Round Rock")
        pitched = await add_lead(session, first, 1, ["src:osm:node/1"], state=LeadState.PITCHED,
                                 reason_code=ReasonCode.SENT_DRY_RUN)
        again = await add_lead(session, second, 2, ["src:osm:node/1"])
        alone = await add_lead(session, second, 3, ["src:osm:node/3"])
        await registry.link_unlinked(session)
    detail = (await api.client.get(f"/api/leads/{again.id}")).json()
    assert [(o["lead_id"], o["campaign_name"], o["state"], o["reason_code"]) for o in detail["same_business"]] \
        == [(pitched.id, "Plumbers, Austin", "PITCHED", "SENT_DRY_RUN")]
    assert (await api.client.get(f"/api/leads/{alone.id}")).json()["same_business"] == []
