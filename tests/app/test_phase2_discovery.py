"""Phase 2 orchestration: run_discovery geocodes, merges sources, upserts leads idempotently and gates liveness."""
from __future__ import annotations

import dataclasses
import re
from collections.abc import AsyncIterator, Iterator
from typing import Any

import httpx
import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker
from sqlalchemy.orm import selectinload

from wse.app import geocoding
from wse.app.discovery import DiscoveryError, run_discovery
from wse.app.discovery.base import INACTIVE, PERMANENTLY_CLOSED, RawBusiness, SourceUnavailable
from wse.app.discovery.osm import parse_response
from wse.app.discovery.run import default_adapters, make_slug
from wse.app.geocoding import MinIntervalLimiter, RegionTooLarge
from wse.app.models import BusinessLead, Campaign, CampaignStatus, LeadTransition, WebsiteStatus
from wse.app.previews import facts_from_lead, render_preview
from wse.app.settings import Settings
from wse.app.states import LeadState, ReasonCode, transition
from wse.app.taxonomy import sources_for
from wse.verify.page import parse as parse_html

from .factories import make_campaign, make_lead
from .test_phase2_support import ScriptedAdapter, raw

CITY = {"display_name": "Exampleville, Example County, Ohio, United States",
        "boundingbox": ["39.90", "40.10", "-83.10", "-82.90"]}


@pytest.fixture(autouse=True)
def _no_rate_limit_wait(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setattr(geocoding, "NOMINATIM_LIMITER", MinIntervalLimiter(0.0))
    yield


@pytest.fixture
async def nominatim() -> AsyncIterator[tuple[httpx.AsyncClient, list[httpx.Request]]]:
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(200, json=[CITY])

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        yield client, calls


def overture_records() -> list[RawBusiness]:
    return [
        raw("overture", "o1", "Example Plumbing 1", phone="+16145550101", lat=39.951, confidence=0.9),
        raw("overture", "o2", "Example Plumbing 2", phone="+16145550102", lat=39.952, confidence=0.8,
            operating_status=PERMANENTLY_CLOSED),
        raw("overture", "o3", "Example Plumbing 3", lat=39.953, confidence=0.7, provenance={"brand": "Example Brand"}),
        raw("overture", "o4", "Mr. Rooter Plumbing of Exampleville", lat=39.954, confidence=0.7),
        raw("overture", "o5", "Example Plumbing 5", lat=39.955, confidence=0.6),
    ]


def osm_records() -> list[RawBusiness]:
    return [
        raw("osm", "node/1", "Example Plumbing 1 LLC", phone="+1 614 555 0101", lat=39.9512,
            website="https://example-plumbing-1.invalid"),
        raw("osm", "way/6", "Example Plumbing 6", lat=39.956, operating_status=INACTIVE,
            provenance={"lifecycle": ["disused:craft=plumber"]}),
        raw("osm", "node/7", "Example Plumbing 7", lat=39.957),
    ]


def adapters() -> list[ScriptedAdapter]:
    return [ScriptedAdapter("overture", overture_records()), ScriptedAdapter("osm", osm_records())]


async def new_campaign(session: AsyncSession, **over: object) -> Campaign:
    values: dict[str, object] = {"profession": "plumber", "min_lon": None, "min_lat": None, "max_lon": None,
                                 "max_lat": None, "region_label": None, "limits": {}}
    values.update(over)
    campaign = make_campaign(**values)
    session.add(campaign)
    await session.commit()
    return campaign


async def leads_of_all(session: AsyncSession, campaign: Campaign) -> list[BusinessLead]:
    """Fresh rows (attributes and transitions reloaded)."""
    campaign_id = campaign.id
    session.expire_all()
    return list((await session.scalars(
        select(BusinessLead).where(BusinessLead.campaign_id == campaign_id)
        .options(selectinload(BusinessLead.transitions)).order_by(BusinessLead.created_at))).all())


async def leads_of(session: AsyncSession, campaign: Campaign) -> dict[str, BusinessLead]:
    return {lead.name: lead for lead in await leads_of_all(session, campaign)}


async def transition_count(session: AsyncSession) -> int:
    return int(await session.scalar(select(func.count()).select_from(LeadTransition)) or 0)


async def test_full_run_geocodes_merges_upserts_and_gates(
        session: AsyncSession, settings: Settings,
        nominatim: tuple[httpx.AsyncClient, list[httpx.Request]]) -> None:
    client, calls = nominatim
    campaign = await new_campaign(session)
    sources = adapters()
    report = await run_discovery(session, campaign, settings, adapters=sources, client=client)

    assert len(calls) == 1 and report.geocoded
    assert campaign.bbox == (-83.10, 39.90, -82.90, 40.10) and campaign.region_label == CITY["display_name"]
    assert sources[0].calls[0].bbox == campaign.bbox and sources[0].calls[0].profession.profession == "plumber"
    assert report.raw_total == 8 and report.deduped_total == 7 and report.multi_source == 1
    assert report.inserted == 7 and report.updated == 0
    assert dict(report.disqualified) == {"CLOSED_PERMANENTLY": 1, "CHAIN_OR_FRANCHISE": 2, "INACTIVE_SOURCE": 1}
    assert report.live_total == 3
    assert report.sources["overture"].found == 5 and report.sources["osm"].status == "ok"

    leads = await leads_of(session, campaign)
    assert len(leads) == 7
    merged = leads["Example Plumbing 1"]
    assert merged.state == LeadState.DISCOVERED and merged.profession == "plumber"
    # Regression: the lead's latest reason was NULL although its transition row said DISCOVERED.
    assert all(lead.reason_code == ReasonCode.DISCOVERED for lead in leads.values()
               if lead.state == LeadState.DISCOVERED)
    assert merged.listed_website == "https://example-plumbing-1.invalid" and merged.phone == "+16145550101"
    assert sorted(merged.provenance["sources"]) == ["osm", "overture"]
    assert "src:osm:node/1" in merged.provenance["keys"] and merged.provenance["liveness"] == {"ok": True,
                                                                                                "reason": None}
    assert leads["Example Plumbing 2"].state == LeadState.DISQUALIFIED
    assert leads["Example Plumbing 2"].reason_code == ReasonCode.CLOSED_PERMANENTLY
    assert leads["Example Plumbing 6"].reason_code == ReasonCode.INACTIVE_SOURCE
    assert leads["Example Plumbing 3"].reason_code == ReasonCode.CHAIN_OR_FRANCHISE

    slugs = [lead.slug for lead in leads.values()]
    assert len(set(slugs)) == 7 and all(re.fullmatch(r"[a-z0-9-]+-[0-9a-f]{8}", s) for s in slugs)
    assert merged.slug.startswith("example-plumbing-1-exampleville-")

    history = (await session.scalars(select(LeadTransition).where(
        LeadTransition.lead_id == leads["Example Plumbing 2"].id).order_by(LeadTransition.at))).all()
    assert [(t.from_state, t.to_state, t.reason_code) for t in history] == [
        (None, LeadState.DISCOVERED, ReasonCode.DISCOVERED),
        (LeadState.DISCOVERED, LeadState.DISQUALIFIED, ReasonCode.CLOSED_PERMANENTLY)]
    assert history[1].detail["evidence"][0]["source"] == "overture"
    assert await transition_count(session) == 7 + 4


async def test_rerun_adds_nothing(session: AsyncSession, settings: Settings,
                                  nominatim: tuple[httpx.AsyncClient, list[httpx.Request]]) -> None:
    client, calls = nominatim
    campaign = await new_campaign(session)
    await run_discovery(session, campaign, settings, adapters=adapters(), client=client)
    before = {name: (lead.id, lead.slug, lead.state, lead.updated_at)
              for name, lead in (await leads_of(session, campaign)).items()}
    transitions = await transition_count(session)

    again = await run_discovery(session, campaign, settings, adapters=adapters(), client=client)
    assert len(calls) == 1 and not again.geocoded  # the stored bbox is reused
    assert (again.inserted, again.updated, again.unchanged) == (0, 0, 7)
    assert not again.disqualified and again.live_total == 3
    after = {name: (lead.id, lead.slug, lead.state, lead.updated_at)
             for name, lead in (await leads_of(session, campaign)).items()}
    assert after == before and await transition_count(session) == transitions


async def test_new_source_enriches_existing_lead_and_can_close_it(
        session: AsyncSession, settings: Settings, nominatim: tuple[httpx.AsyncClient, list[httpx.Request]]) -> None:
    client, _ = nominatim
    campaign = await new_campaign(session)
    await run_discovery(session, campaign, settings, adapters=adapters(), client=client)
    google = ScriptedAdapter("google", [
        raw("google", "gp-5", "Example Plumbing 5", lat=39.955, phone="+16145550105",
            operating_status=PERMANENTLY_CLOSED, provenance={"business_status": "CLOSED_PERMANENTLY"}),
        raw("google", "gp-7", "Example Plumbing 7", lat=39.957, phone="+16145550107", operating_status="open",
            provenance={"business_status": "OPERATIONAL"}),
    ], cost_usd=0.07)
    report = await run_discovery(session, campaign, settings, adapters=[*adapters(), google], client=client)
    assert report.inserted == 0 and report.updated == 2 and report.cost_usd == pytest.approx(0.07)
    assert dict(report.disqualified) == {"CLOSED_PERMANENTLY": 1}
    leads = await leads_of(session, campaign)
    five = leads["Example Plumbing 5"]
    assert five.state == LeadState.DISQUALIFIED and five.reason_code == ReasonCode.CLOSED_PERMANENTLY
    closing = (await session.scalars(select(LeadTransition).where(
        LeadTransition.lead_id == five.id, LeadTransition.to_state == LeadState.DISQUALIFIED))).one()
    assert closing.detail["evidence"] == [{"source": "google", "source_id": "gp-5"}]
    seven = leads["Example Plumbing 7"]
    # Google content is used for the run only: the phone it alone knows is not stored, only its place id.
    assert seven.state == LeadState.DISCOVERED and seven.phone is None
    assert seven.provenance["sources"]["google"] == [{"id": "gp-7"}] and "src:google:gp-7" in seven.provenance["keys"]


async def test_google_content_is_not_stored(session: AsyncSession, settings: Settings) -> None:
    # Regression: Google was the canonical record (name, address, phone, rating, types stored indefinitely).
    campaign = await new_campaign(session, min_lon=-83.1, min_lat=39.9, max_lon=-82.9, max_lat=40.1)
    google = ScriptedAdapter("google", [
        raw("google", "gp-1", "Example Plumbing 1 Inc", phone="+16145550101", street="1 Google St", lat=39.9511,
            provenance={"business_status": "OPERATIONAL", "rating": 4.8, "types": ["plumber"]},
            operating_status="open"),
        raw("google", "gp-9", "Example Plumbing 9", phone="+16145550109", lat=39.97, operating_status="open"),
    ])
    overture = ScriptedAdapter("overture", [raw("overture", "o1", "Example Plumbing 1", lat=39.951, confidence=0.9)])
    report = await run_discovery(session, campaign, settings, adapters=[overture, google])
    assert report.inserted == 1 and dict(report.not_stored) == {"transient_only": 1}
    lead = (await leads_of(session, campaign))["Example Plumbing 1"]
    assert (lead.source, lead.phone, lead.street) == ("overture", None, None)
    assert lead.provenance["sources"]["google"] == [{"id": "gp-1"}]
    stored = repr(lead.provenance) + repr([(t.detail, t.reason_code) for t in (await session.scalars(
        select(LeadTransition).where(LeadTransition.lead_id == lead.id))).all()])
    for google_value in ("Google St", "4.8", "OPERATIONAL", "5550101", "Inc"):
        assert google_value not in stored


async def test_listing_pages_and_google_sites_reach_the_lead(session: AsyncSession, settings: Settings) -> None:
    # Regression: a sites.google.com / linktr.ee website was dropped, so the lead had no listed website at
    # all and Phase 3 concluded NO_SITE.
    campaign = await new_campaign(session, min_lon=-83.1, min_lat=39.9, max_lon=-82.9, max_lat=40.1)
    elements = {"elements": [
        {"type": "node", "id": 21, "lat": 39.95, "lon": -83.0,
         "tags": {"craft": "plumber", "name": "Example Plumbing 21",
                  "website": "https://sites.google.com/view/example-plumbing-21"}},
        {"type": "node", "id": 22, "lat": 39.96, "lon": -83.0,
         "tags": {"craft": "plumber", "name": "Example Plumbing 22", "website": "https://linktr.ee/example22",
                  "contact:facebook": "https://www.facebook.com/example22"}}]}
    found, _, _ = parse_response(elements, sources_for("plumber"))
    await run_discovery(session, campaign, settings, adapters=[ScriptedAdapter("osm", found)])
    leads = await leads_of(session, campaign)
    assert leads["Example Plumbing 21"].listed_website == "https://sites.google.com/view/example-plumbing-21"
    assert leads["Example Plumbing 22"].listed_website == "https://linktr.ee/example22"
    assert leads["Example Plumbing 22"].socials == ["https://www.facebook.com/example22"]


async def claimed(session: AsyncSession, lead: BusinessLead, state: LeadState,
                  status: WebsiteStatus = WebsiteStatus.NO_SITE) -> None:
    """Walk a lead through Phase 3+ states the way later phases do (synthetic)."""
    path = [LeadState.VERIFYING, LeadState.ACTIVE_NO_SITE, LeadState.PREVIEW_BUILT, LeadState.ENRICHED,
            LeadState.OUTREACH_QUEUED, LeadState.PITCHED, LeadState.REPLIED]
    for step in path[:path.index(state) + 1]:
        values = {"website_status": status} if step == LeadState.ACTIVE_NO_SITE else None
        assert await transition(session, lead, step, ReasonCode.MANUAL, values=values)
    await session.commit()


async def test_rerun_gates_leads_already_past_discovered(session: AsyncSession, settings: Settings) -> None:
    # Regression: the gate only looked at DISCOVERED leads, so a verified NO_SITE lead that later closed,
    # or that now lists a website, stayed on the outreach path.
    campaign = await new_campaign(session, min_lon=-83.1, min_lat=39.9, max_lon=-82.9, max_lat=40.1)
    base = [raw("overture", f"o{i}", f"Example Plumbing {i}", phone=f"+161455501{i:02d}", lat=39.9 + i / 100)
            for i in range(1, 7)]
    await run_discovery(session, campaign, settings, adapters=[ScriptedAdapter("overture", base)])
    leads = await leads_of(session, campaign)
    await claimed(session, leads["Example Plumbing 1"], LeadState.ACTIVE_NO_SITE)
    await claimed(session, leads["Example Plumbing 2"], LeadState.OUTREACH_QUEUED)
    await claimed(session, leads["Example Plumbing 3"], LeadState.PITCHED)
    await claimed(session, leads["Example Plumbing 4"], LeadState.REPLIED)
    await claimed(session, leads["Example Plumbing 5"], LeadState.PREVIEW_BUILT, WebsiteStatus.SOCIAL_ONLY)

    def g(i: int, **over: Any) -> RawBusiness:
        return raw("google", f"gp-{i}", f"Example Plumbing {i}", phone=f"+161455501{i:02d}", lat=39.9 + i / 100,
                   **over)

    google = ScriptedAdapter("google", [
        g(1, operating_status=PERMANENTLY_CLOSED, website="https://example-1.invalid"),
        g(4, operating_status=PERMANENTLY_CLOSED),
        g(6, operating_status="open", website="https://example-6.invalid"),
    ])
    osm = ScriptedAdapter("osm", [
        raw("osm", "node/2", "Example Plumbing 2", phone="+16145550102", lat=39.92,
            website="https://example-2.invalid"),
        raw("osm", "node/3", "Example Plumbing 3", phone="+16145550103", lat=39.93,
            socials=("https://www.facebook.com/example3",)),
        raw("osm", "node/5", "Example Plumbing 5", phone="+16145550105", lat=39.95, website="https://g.page/ex5"),
    ])
    report = await run_discovery(session, campaign, settings,
                                 adapters=[ScriptedAdapter("overture", base), osm, google])
    assert dict(report.disqualified) == {"CLOSED_PERMANENTLY": 1, "HAS_WEBSITE": 2}
    assert dict(report.review) == {"CLOSED_PERMANENTLY": 1} and report.reverify == 1
    leads = await leads_of(session, campaign)
    one, two, three = leads["Example Plumbing 1"], leads["Example Plumbing 2"], leads["Example Plumbing 3"]
    assert (one.state, one.reason_code) == (LeadState.DISQUALIFIED, ReasonCode.CLOSED_PERMANENTLY)
    assert (two.state, two.reason_code) == (LeadState.DISQUALIFIED, ReasonCode.HAS_WEBSITE)
    assert two.transitions[-1].detail["rule"] == "new_website_listing"
    # a social profile does not contradict "no website", but the NO_SITE claim was made without it
    assert three.state == LeadState.PITCHED and three.website_status == WebsiteStatus.UNRESOLVED
    assert three.provenance["reverify"]["reason"] == "new_listing"
    assert leads["Example Plumbing 4"].state == LeadState.REPLIED  # in conversation: counted for the operator
    five = leads["Example Plumbing 5"]  # a listing page on a SOCIAL_ONLY lead changes nothing
    assert five.state == LeadState.PREVIEW_BUILT and five.listed_website == "https://g.page/ex5"
    six = leads["Example Plumbing 6"]  # Google alone lists its own site: the URL is not stored, the verdict is
    assert (six.state, six.reason_code, six.listed_website) == (LeadState.DISQUALIFIED, ReasonCode.HAS_WEBSITE, None)
    assert six.transitions[-1].detail == {"rule": "transient_website_listing", "pending_reverification": True,
                                          "source": "google", "source_id": "gp-6"}

    again = await run_discovery(session, campaign, settings,
                                adapters=[ScriptedAdapter("overture", base), osm, google])
    assert not again.disqualified and again.reverify == 0 and again.inserted == 0


async def test_bridged_leads_from_earlier_runs_are_merged(session: AsyncSession, settings: Settings) -> None:
    # Regression: a record bridging two existing leads updated one and left the other live, so the same
    # business got two previews and two pitches.
    campaign = await new_campaign(session, min_lon=-83.1, min_lat=39.9, max_lon=-82.9, max_lat=40.1)
    overture = ScriptedAdapter("overture", [raw("overture", "oA", "Example Plumbing", lat=39.9600)])
    osm = ScriptedAdapter("osm", [raw("osm", "node/B", "Example Plumbing", lat=39.9618, phone="+16145550111",
                                      website="https://example-b.invalid")])
    first = await run_discovery(session, campaign, settings, adapters=[overture, osm])
    assert first.inserted == 2 and first.live_total == 2
    older = next(lead for lead in await leads_of_all(session, campaign) if lead.source == "overture")
    await claimed(session, older, LeadState.VERIFYING)  # the overture lead progressed further

    google = ScriptedAdapter("google", [raw("google", "gB", "Example Plumbing", lat=39.9600, phone="+16145550111",
                                            operating_status="open")])
    second = await run_discovery(session, campaign, settings, adapters=[overture, osm, google])
    assert second.deduped_total == 1 and second.inserted == 0
    assert dict(second.disqualified) == {"DUPLICATE": 1} and second.live_total == 0
    leads = await leads_of_all(session, campaign)
    survivor = next(lead for lead in leads if lead.state != LeadState.DISQUALIFIED)
    duplicate = next(lead for lead in leads if lead.state == LeadState.DISQUALIFIED)
    assert survivor.id == older.id and survivor.state == LeadState.VERIFYING
    assert duplicate.reason_code == ReasonCode.DUPLICATE
    assert duplicate.transitions[-1].detail == {"rule": "cross_run_merge", "duplicate_of": survivor.id}
    assert {"src:overture:oA", "src:osm:node/B", "src:google:gB", duplicate.dedupe_key} <= set(
        survivor.provenance["keys"])
    assert survivor.phone == "+16145550111" and survivor.listed_website == "https://example-b.invalid"
    assert survivor.provenance["absorbed"] == [duplicate.id]

    third = await run_discovery(session, campaign, settings, adapters=[overture, osm, google])
    assert (third.inserted, third.updated, third.unchanged) == (0, 0, 1) and not third.disqualified


async def test_partial_source_failure_reports_its_cost(session: AsyncSession, settings: Settings) -> None:
    # Regression: a source failing part-way was reported with cost 0 and its records were lost.
    campaign = await new_campaign(session, min_lon=-83.1, min_lat=39.9, max_lon=-82.9, max_lat=40.1)
    partial = ScriptedAdapter("google", [raw("google", "gp-1", "Example Plumbing 1", phone="+16145550101",
                                             lat=39.951, operating_status=PERMANENTLY_CLOSED)],
                              requests=7, cost_usd=0.21, partial_error="Google Places HTTP 400")
    failed = ScriptedAdapter("osm", error=SourceUnavailable("Overpass HTTP 504", requests=4, cost_usd=0.0))
    report = await run_discovery(session, campaign, settings,
                                 adapters=[ScriptedAdapter("overture", overture_records()), partial, failed])
    google = report.sources["google"]
    assert (google.status, google.requests, google.cost_usd) == ("partial", 7, 0.21) and "400" in (google.error or "")
    assert report.sources["osm"].status == "error" and report.sources["osm"].requests == 4
    assert report.cost_usd == pytest.approx(0.21)
    assert report.disqualified["CLOSED_PERMANENTLY"] == 2  # the partial Google answer still closed a business

    paid = ScriptedAdapter("google", error=SourceUnavailable("Google Places HTTP 403", requests=3, cost_usd=0.07))
    with pytest.raises(DiscoveryError, match="cost USD 0.07"):
        await run_discovery(session, campaign, settings, adapters=[paid])


async def test_max_leads_caps_live_leads_only(session: AsyncSession, settings: Settings,
                                              nominatim: tuple[httpx.AsyncClient, list[httpx.Request]]) -> None:
    client, _ = nominatim
    campaign = await new_campaign(session, limits={"max_leads": 2})
    report = await run_discovery(session, campaign, settings, adapters=adapters(), client=client)
    assert report.live_total == 2 and report.capped == 1
    assert report.inserted == 6 and sum(report.disqualified.values()) == 4
    leads = await leads_of(session, campaign)
    assert "Example Plumbing 1" in leads  # the multi-source business is kept first


async def test_existing_bbox_skips_geocoding_and_large_boxes_are_refused(
        session: AsyncSession, settings: Settings) -> None:
    campaign = await new_campaign(session, min_lon=-83.1, min_lat=39.9, max_lon=-82.9, max_lat=40.1)
    report = await run_discovery(session, campaign, settings, adapters=adapters())
    assert not report.geocoded and report.bbox == (-83.1, 39.9, -82.9, 40.1)
    assert sum(report.disqualified.values()) == 4  # closed, inactive, two chains

    huge = await new_campaign(session, min_lon=-100.0, min_lat=30.0, max_lon=-90.0, max_lat=40.0)
    with pytest.raises(RegionTooLarge):
        await run_discovery(session, huge, settings, adapters=adapters())
    huge.limits = {"allow_large_region": True}
    await session.commit()
    # The first campaign still holds the same 7 businesses (business registry): they are not taken on twice.
    held = await run_discovery(session, huge, settings, adapters=adapters())
    assert (held.inserted, held.registry_known) == (0, 7)
    campaign.status = CampaignStatus.CANCELLED  # its unworked leads are free to be taken on again...
    await session.commit()
    freed = await run_discovery(session, huge, settings, adapters=adapters())
    # ...but its recent verdicts (closed, inactive, chain) still stand for REUSE_DAYS: no second check.
    assert (freed.inserted, freed.registry_known) == (3, 4)


async def test_source_failures_and_selection(session: AsyncSession, settings: Settings) -> None:
    campaign = await new_campaign(session, min_lon=-83.1, min_lat=39.9, max_lon=-82.9, max_lat=40.1)
    broken = ScriptedAdapter("osm", error=SourceUnavailable("Overpass HTTP 504"))
    report = await run_discovery(session, campaign, settings,
                                 adapters=[ScriptedAdapter("overture", overture_records()), broken,
                                           ScriptedAdapter("google", is_enabled=False)])
    assert report.sources["osm"].status == "error" and "504" in (report.sources["osm"].error or "")
    assert report.sources["google"].status == "disabled" and report.inserted == 5

    with pytest.raises(DiscoveryError, match="every discovery source failed"):
        await run_discovery(session, campaign, settings, adapters=[broken])
    with pytest.raises(DiscoveryError, match="no discovery source"):
        await run_discovery(session, campaign, settings, adapters=[ScriptedAdapter("google", is_enabled=False)])

    campaign.limits = {"sources": ["osm"]}
    await session.commit()
    only = ScriptedAdapter("osm", osm_records())
    skipped = ScriptedAdapter("overture", overture_records())
    report = await run_discovery(session, campaign, settings, adapters=[skipped, only])
    assert report.sources["overture"].status == "excluded" and not skipped.calls and only.calls


async def test_slug_collisions_get_a_longer_hash(session: AsyncSession, settings: Settings) -> None:
    campaign = await new_campaign(session, min_lon=-83.1, min_lat=39.9, max_lon=-82.9, max_lat=40.1)
    record = raw("overture", "o1", "Example Plumbing 1", phone="+16145550101")
    expected = make_slug(record.name, record.city, f"{campaign.id}|np:6145550101:exampleplumbing1")
    other = await new_campaign(session, min_lon=-83.1, min_lat=39.9, max_lon=-82.9, max_lat=40.1)
    session.add(make_lead(other, 1, slug=expected))
    await session.commit()
    await run_discovery(session, campaign, settings, adapters=[ScriptedAdapter("overture", [record])])
    lead = (await leads_of(session, campaign))["Example Plumbing 1"]
    assert lead.slug != expected and lead.slug.startswith(expected[:-8]) and len(lead.slug) == len(expected) + 8


async def test_bad_limits_and_profession_are_rejected(session: AsyncSession, settings: Settings) -> None:
    campaign = await new_campaign(session, min_lon=-83.1, min_lat=39.9, max_lon=-82.9, max_lat=40.1,
                                  limits={"max_leads": "many"})
    with pytest.raises(ValueError, match="max_leads"):
        await run_discovery(session, campaign, settings, adapters=adapters())
    other = await new_campaign(session, profession="astronaut", min_lon=-83.1, min_lat=39.9, max_lon=-82.9,
                               max_lat=40.1)
    with pytest.raises(KeyError):
        await run_discovery(session, other, settings, adapters=adapters())


async def test_works_with_a_session_that_expires_on_commit(
        engine: AsyncEngine, settings: Settings, nominatim: tuple[httpx.AsyncClient, list[httpx.Request]]) -> None:
    client, _ = nominatim
    async with async_sessionmaker(engine, expire_on_commit=True)() as session:
        campaign = await new_campaign(session)
        report = await run_discovery(session, campaign, settings, adapters=adapters(), client=client)
    assert report.geocoded and report.inserted == 7 and report.live_total == 3


OSM_HOURS = "Mo-Fr 08:00-17:00; Sa 09:00-12:00"


async def test_osm_opening_hours_reach_the_preview(session: AsyncSession, settings: Settings) -> None:
    # Regression (cross-phase): discovery kept OSM opening_hours at provenance["sources"]["osm"][i], but the
    # preview facts only looked at top-level keys, so listed hours never reached a preview.
    campaign = await new_campaign(session, min_lon=-83.1, min_lat=39.9, max_lon=-82.9, max_lat=40.1)
    elements = {"elements": [
        {"type": "node", "id": 31, "lat": 39.9500, "lon": -83.0,
         "tags": {"craft": "plumber", "name": "Example Plumbing 31", "opening_hours": OSM_HOURS}},
        {"type": "node", "id": 32, "lat": 39.9700, "lon": -83.0,
         "tags": {"craft": "plumber", "name": "Example Plumbing 32", "opening_hours": "Mo-Fr 07:00-15:00"}},
        {"type": "way", "id": 33, "center": {"lat": 39.9701, "lon": -83.0},
         "tags": {"craft": "plumber", "name": "Example Plumbing 32", "opening_hours": "Mo-Sa 06:00-20:00"}}]}
    found, _, _ = parse_response(elements, sources_for("plumber"))
    google_hours = {"regularOpeningHours": {"weekdayDescriptions": ["Monday: 6:00 AM – 11:00 PM"]}}
    google = ScriptedAdapter("google", [raw("google", "gp-31", "Example Plumbing 31", lat=39.9500,
                                            operating_status="open", provenance=google_hours)])
    overture = ScriptedAdapter("overture", [raw("overture", "o31", "Example Plumbing 31", lat=39.9500,
                                                phone="+16145550131")])
    await run_discovery(session, campaign, settings, adapters=[overture, ScriptedAdapter("osm", found), google])
    leads = await leads_of(session, campaign)

    lead = leads["Example Plumbing 31"]
    assert sorted(lead.provenance["sources"]) == ["google", "osm", "overture"]
    assert lead.provenance["sources"]["osm"][0]["opening_hours"] == OSM_HOURS
    assert "11:00 PM" not in repr(lead.provenance)  # Google's hours are never stored
    facts = facts_from_lead(lead)
    assert facts.hours == ("Mon\N{EN DASH}Fri: 08:00 \N{EN DASH} 17:00", "Sat: 09:00 \N{EN DASH} 12:00")
    assert facts.schema_hours == ("Mo-Fr 08:00-17:00", "Sa 09:00-12:00")
    html = render_preview(lead, settings)["index.html"]
    assert "Sat: 09:00 \N{EN DASH} 12:00" in parse_html(html).text and "11:00 PM" not in html

    # Two OSM elements of one business that disagree: no hours are asserted rather than a guess.
    conflicting = leads["Example Plumbing 32"]
    assert len(conflicting.provenance["sources"]["osm"]) == 2
    assert facts_from_lead(conflicting).hours == ()


def test_default_adapters_need_a_key_for_google(settings: Settings) -> None:
    names = {a.name: a.enabled(settings) for a in default_adapters(settings)}
    assert names == {"overture": True, "osm": True, "google": False}
    keyed = dataclasses.replace(settings, google_places_api_key="test-places-key")
    assert {a.name: a.enabled(keyed) for a in default_adapters(keyed)}["google"] is True


async def test_a_new_listing_sends_an_outdated_site_lead_for_a_recheck(session: AsyncSession,
                                                                       settings: Settings) -> None:
    # A POOR_SITE lead was qualified *with* its website: a source that now lists a site (most likely that same
    # outdated one) is not a reason to drop it. It is re-checked before any outreach instead.
    campaign = await new_campaign(session, min_lon=-83.1, min_lat=39.9, max_lon=-82.9, max_lat=40.1)
    base = [raw("overture", "o1", "Example Plumbing 1", phone="+16145550101", lat=39.91)]
    await run_discovery(session, campaign, settings, adapters=[ScriptedAdapter("overture", base)])
    lead = (await leads_of(session, campaign))["Example Plumbing 1"]
    await claimed(session, lead, LeadState.OUTREACH_QUEUED, WebsiteStatus.POOR_SITE)
    osm = ScriptedAdapter("osm", [raw("osm", "node/1", "Example Plumbing 1", phone="+16145550101", lat=39.91,
                                      website="https://example-1.invalid")])
    report = await run_discovery(session, campaign, settings, adapters=[ScriptedAdapter("overture", base), osm])
    assert dict(report.disqualified) == {} and report.reverify == 1
    lead = (await leads_of(session, campaign))["Example Plumbing 1"]
    assert lead.state == LeadState.OUTREACH_QUEUED and lead.website_status == WebsiteStatus.UNRESOLVED
    assert lead.provenance["reverify"]["previous_website_status"] == "POOR_SITE"
