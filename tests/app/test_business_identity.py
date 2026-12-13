"""Cross-campaign registry: safe identity, suppression and sequence reuse; offline fixtures only."""
from __future__ import annotations

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from wse.app.business_identity import peers, register_aliases, same_business
from wse.app.models import BusinessIdentityAlias, SuppressionKind
from wse.app.outreach import guards, queue_outreach
from wse.app.previews.cloudflare import load_previews
from wse.app.previews.suppression import suppression_kind
from wse.app.settings import Settings

from .test_phase5_support import dry_settings, seed_lead


async def test_aliases_match_across_sources_and_keep_history(session: AsyncSession) -> None:
    old = await seed_lead(session, source="osm", source_id="node/123", email="old@one.invalid",
                          provenance={"keys": ["src:osm:node/123", "src:overture:stable-xyz"]})
    new = await seed_lead(session, source="overture", source_id="stable-xyz", email="new@two.invalid")
    different = await seed_lead(session, source="osm", source_id="node/123", street="999 Other St")
    await register_aliases(session, [old, new, different])
    await register_aliases(session, [old, new, different])
    await session.commit()
    assert await session.scalar(select(func.count()).select_from(BusinessIdentityAlias)) == 4
    assert same_business(old, new) and not same_business(old, different)
    assert [p.id for p in await peers(session, new)] == [old.id]
    await guards.suppress(session, SuppressionKind.LEAD, old.id, "owner opt-out")
    await session.commit()
    assert await guards.suppression_hit(session, lead_id=new.id, email=new.email) == SuppressionKind.LEAD
    assert await suppression_kind(session, new) == SuppressionKind.LEAD
    assert await suppression_kind(session, different) is None
    exports = await load_previews(session)
    assert {p.lead_id for p in exports} == {different.id}


async def test_changed_contact_cannot_create_second_business_sequence(
        session: AsyncSession, settings: Settings) -> None:
    old = await seed_lead(session, source="osm", source_id="node/456", email="old@one.invalid")
    new = await seed_lead(session, source="osm", source_id="node/456", email="new@two.invalid")
    await queue_outreach(session, old, dry_settings(settings))
    await session.commit()
    from wse.app.models import Channel
    assert await guards.active_sequence_conflict(
        session, new, "new@two.invalid", Channel.EMAIL, live_only=False) == "business"
    # Practice history is not proof of actual contact.
    assert await guards.active_sequence_conflict(
        session, new, "new@two.invalid", Channel.EMAIL, live_only=True) is None


async def test_weak_city_and_name_keys_never_link_businesses(session: AsyncSession) -> None:
    old = await seed_lead(session, source="osm", source_id="node/10", dedupe_key="nc:city:business")
    new = await seed_lead(session, source="osm", source_id="node/11", dedupe_key="nc:city:business")
    assert not same_business(old, new)
    assert await peers(session, new) == []
