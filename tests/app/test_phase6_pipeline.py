"""Phase 6 pipeline, scheduler and worker wiring. Fully offline.

Discovery uses a fixture adapter (deterministic RawBusiness records), the Phase 3 verifier runs against a loopback web
server through its test hook with a scripted resolver and a mocked search API, previews use the deterministic
copywriter, and enrichment never calls a provider (no Hunter key). Fixture data is synthetic.
"""
from __future__ import annotations

import asyncio
import dataclasses
from collections import Counter
from collections.abc import AsyncIterator
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
import sqlalchemy as sa
from sqlalchemy import select, update
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from tests.app.factories import make_campaign, make_lead
from tests.app.test_phase3_support import FakeResolver, LocalWeb, business_page, make_client
from tests.app.test_phase5_support import INDEPENDENT_SEARCH, LIVE_NOW, WEEKEND, live_settings, seed_lead
from tests.app.test_phase6_api import RecordingQueue
from tests.app.test_phase6_e2e import (
    BBOX,
    CLOSED,
    HAS_SITE,
    NO_SITE_EMAIL,
    NO_SITE_PHONE,
    FixtureAdapter,
    directory_only_search,
    fixture_records,
)
from wse.app import db, pipeline
from wse.app.discovery.base import AdapterResult, DiscoveryRequest
from wse.app.enrich import enrich_lead
from wse.app.models import (
    BusinessLead,
    Campaign,
    CampaignStatus,
    Channel,
    OutreachMessage,
    OutreachStatus,
    PreviewSite,
    VerificationEvidence,
    WebsiteStatus,
    utcnow,
)
from wse.app.outreach import guards, orchestrator
from wse.app.outreach.calls import CallNotWorkable, record_call_outcome, render_call_script
from wse.app.outreach.channels import OutboundMessage, SendResult
from wse.app.outreach.orchestrator import (
    DELIVERY_UNKNOWN,
    LIVE_KEY_SUFFIX,
    approve,
    queue_outreach,
    release_stale_claims,
    resolve_unknown_delivery,
    schedule_followups,
    send_due,
)
from wse.app.outreach.pitch import pitch_campaign, queue_lead_outreach
from wse.app.pipeline import (
    PipelineDeps,
    acquire_run_lease,
    campaign_job_id,
    campaign_settings,
    cancel_campaign,
    create_campaign,
    enqueue_campaign,
    ensure_schema,
    parse_region,
    profession_key,
    rebuild_preview,
    release_run_lease,
    resume_campaign,
    run_campaign,
    safe_error,
    validate_limits,
)
from wse.app.queue import InProcessQueue, autodiscover, registry
from wse.app.scheduler import SCHEDULER_JOB, SCHEDULER_JOB_ID, run_scheduler, run_tick
from wse.app.settings import Settings
from wse.app.states import LeadState, ReasonCode
from wse.app.verify.service import verify_lead
from wse.app.worker import build_cron_jobs, build_functions, cron_schedule

SECRET = "gp-fixture-secret-value-9f8e7d"
DONE_DISCOVERY = {"_run": {"discovery": {"ok": True}}}


# ------------------------------------------------------------------------------------------------ fixtures
@dataclasses.dataclass
class Rig:
    settings: Settings
    sf: async_sessionmaker[AsyncSession]
    deps: PipelineDeps
    adapter: FixtureAdapter


@pytest.fixture
async def web() -> AsyncIterator[LocalWeb]:
    server = LocalWeb()
    server.page("demoplumbing.test", business_page(HAS_SITE, phone="(512) 555-0103", city="Austin"))
    await server.start()
    yield server
    await server.stop()


@pytest.fixture
async def rig(settings: Settings, session_factory: async_sessionmaker[AsyncSession], web: LocalWeb
              ) -> AsyncIterator[Rig]:
    search, search_api = directory_only_search()
    adapter = FixtureAdapter(fixture_records())
    async with search_api, make_client(settings, web, FakeResolver()) as verifier:
        deps = PipelineDeps(adapters=[adapter], verify_client=verifier, search=search, domain_index=None)
        yield Rig(settings, session_factory, deps, adapter)


async def new_campaign(sf: async_sessionmaker[AsyncSession], **over: Any) -> str:
    async with sf() as session:
        campaign = await create_campaign(session, region=over.pop("region", BBOX), profession="plumber", **over)
        await session.commit()
        return campaign.id


async def seeded_campaign(sf: async_sessionmaker[AsyncSession], status: CampaignStatus = CampaignStatus.RUNNING,
                          **over: Any) -> Campaign:
    over.setdefault("limits", {"max_leads": 50, **DONE_DISCOVERY})
    campaign = make_campaign(status=status, profession="plumber", **over)
    async with sf() as session:
        session.add(campaign)
        await session.commit()
    return campaign


async def seeded_lead(sf: async_sessionmaker[AsyncSession], campaign: Campaign, i: int, *, preview: bool = False,
                      **over: Any) -> BusinessLead:
    values: dict[str, Any] = {"profession": "plumber", "category": "plumber", "city": "Austin", "region": "TX",
                              "postcode": "78701", "lat": 30.27, "lon": -97.74}
    values.update(over)
    lead = make_lead(campaign, i, **values)
    async with sf() as session:
        session.add(lead)
        await session.flush()
        if preview:
            session.add(PreviewSite(lead_id=lead.id, slug=lead.slug, version=1, template="home_service",
                                    files={"index.html": "<html></html>"}, qa_passed=True))
        await session.commit()
    return lead


async def states(sf: async_sessionmaker[AsyncSession], campaign_id: str) -> dict[str, tuple[str, str | None]]:
    async with sf() as session:
        rows = await session.execute(select(BusinessLead.name, BusinessLead.state, BusinessLead.reason_code)
                                     .where(BusinessLead.campaign_id == campaign_id))
        return {name: (LeadState(state).value, reason) for name, state, reason in rows}


async def campaign_row(sf: async_sessionmaker[AsyncSession], campaign_id: str) -> Campaign:
    async with sf() as session:
        campaign = await session.get(Campaign, campaign_id)
        assert campaign is not None
        return campaign


# ------------------------------------------------------------------------------------------------ input
def test_campaign_input_validation() -> None:
    assert profession_key("Plumbers") == "plumber" and profession_key("dentist") == "dentist"
    with pytest.raises(ValueError, match="unknown profession"):
        profession_key("astronaut")
    text, region = parse_region("  -97.80, 30.20,-97.60,30.40 ")
    assert text == "-97.80, 30.20,-97.60,30.40" and region is not None and region.bbox == (-97.8, 30.2, -97.6, 30.4)
    assert parse_region("Austin,   TX") == ("Austin, TX", None)
    assert parse_region("78701") == ("78701", None)
    for bad in ("", "   ", "12.5", "-200,0,1,1", "x" * 201, "Austin\x00", "!!!"):
        with pytest.raises(ValueError):
            parse_region(bad)
    with pytest.raises(ValueError):
        parse_region("-120,20,-70,50")  # larger than the default area limit
    assert parse_region("-120,20,-70,50", {"allow_large_region": True})[1] is not None
    assert validate_limits({"max_leads": 40, "sources": ["OSM", "osm", "overture"]}) == {
        "max_leads": 40, "sources": ["osm", "overture"]}
    bad_inputs: list[dict[str, Any]] = [{"max_leads": 0}, {"max_leads": True}, {"max_leads": "40"}, {"nope": 1},
                                        {"sources": ["yelp"]}, {"sources": []}, {"min_confidence": 101},
                                        {"max_area_sq_deg": float("nan")}]
    for bad_limits in bad_inputs:
        with pytest.raises(ValueError):
            validate_limits(bad_limits)


def test_safe_error_masks_secrets(settings: Settings) -> None:
    configured = dataclasses.replace(settings, google_places_api_key=SECRET)
    message = safe_error(RuntimeError(f"rejected {SECRET} at https://user:pw@api.example/x?key=abc&q=1\nline 2"),
                         configured)
    assert SECRET not in message and "pw@" not in message and "key=abc" not in message and "line 2" not in message
    assert message.startswith("RuntimeError: rejected ***")


def test_dry_run_campaigns_force_dry_run(settings: Settings) -> None:
    live = dataclasses.replace(settings, dry_run=False)
    assert campaign_settings(make_campaign(dry_run=True), live).dry_run is True
    assert campaign_settings(make_campaign(dry_run=False), live).dry_run is False
    assert campaign_settings(make_campaign(dry_run=False), settings) is settings


# ------------------------------------------------------------------------------------------------ runs
async def test_campaign_run_completes_and_reruns_are_no_ops(rig: Rig) -> None:
    campaign_id = await new_campaign(rig.sf, limits={"max_leads": 10})
    report = await run_campaign(rig.settings, rig.sf, campaign_id, deps=rig.deps)
    assert report.status == "COMPLETED" and report.pending == 0 and report.rounds >= 1
    assert await states(rig.sf, campaign_id) == {
        NO_SITE_EMAIL: ("OUTREACH_QUEUED", ReasonCode.QUEUED), NO_SITE_PHONE: ("OUTREACH_QUEUED", ReasonCode.QUEUED),
        HAS_SITE: ("DISQUALIFIED", ReasonCode.HAS_WEBSITE), CLOSED: ("DISQUALIFIED", ReasonCode.CLOSED_PERMANENTLY)}
    async with rig.sf() as session:
        channels = sorted(Channel(c).value for c in await session.scalars(select(OutreachMessage.channel)))
        assert channels == ["call", "email"]
        previews = list(await session.scalars(select(PreviewSite)))
        assert len(previews) == 2 and all(p.qa_passed for p in previews)
        assert all("/claim/" in p.files["index.html"] for p in previews)
        stored_campaign = await session.get(Campaign, campaign_id)
        assert stored_campaign is not None
        snapshot = (await pipeline.campaign_snapshots(session, [stored_campaign]))[0]
    assert snapshot["funnel"]["outreach_queued"] == 2 and snapshot["stages"]["preview_built"] == 2
    assert snapshot["messages"]["queued"] == 1 and snapshot["messages"]["call_tasks"] == 1
    assert "_run" not in snapshot["limits"]
    stored = await campaign_row(rig.sf, campaign_id)
    assert stored.started_at is not None and stored.finished_at is not None and stored.error is None

    again = await run_campaign(rig.settings, rig.sf, campaign_id, deps=rig.deps)
    assert again.status == "COMPLETED" and again.rounds == 0 and len(rig.adapter.calls) == 1
    assert (await run_campaign(rig.settings, rig.sf, "0" * 32, deps=rig.deps)).status == "missing"


async def test_jobs_run_on_the_in_process_queue_with_deterministic_ids(rig: Rig) -> None:
    autodiscover()
    assert {"campaign_run", "preview_rebuild", "scheduler_tick"} <= set(registry())
    campaign_id = await new_campaign(rig.sf)
    queue = InProcessQueue(rig.settings, session_factory=rig.sf, http=rig.deps)
    assert await enqueue_campaign(queue, campaign_id) is True
    assert await enqueue_campaign(queue, campaign_id) is False  # same id while queued: a no-op
    assert campaign_job_id(campaign_id) == f"campaign_run:{campaign_id}"
    async with queue:
        await queue.join(60)
    assert (await campaign_row(rig.sf, campaign_id)).status == CampaignStatus.COMPLETED
    assert len(rig.adapter.calls) == 1 and queue.stats()["failed"] == 0


async def test_discovery_failures_retry_then_fail_without_secrets(settings: Settings,
                                                                  session_factory: async_sessionmaker[AsyncSession]
                                                                  ) -> None:
    @dataclasses.dataclass
    class Broken:
        name: str = "osm"

        def enabled(self, settings: Settings) -> bool:
            return True

        async def discover(self, request: DiscoveryRequest) -> AdapterResult:
            raise RuntimeError(f"upstream rejected credential {SECRET}")

    configured = dataclasses.replace(settings, google_places_api_key=SECRET)
    campaign_id = await new_campaign(session_factory)
    deps = PipelineDeps(adapters=[Broken()])
    for attempt in (1, 2):
        report = await run_campaign(configured, session_factory, campaign_id, deps=deps)
        assert report.status == "discovery_pending", attempt
        stored = await campaign_row(session_factory, campaign_id)
        assert stored.status == CampaignStatus.RUNNING and stored.error is None
    assert (await run_campaign(configured, session_factory, campaign_id, deps=deps)).status == "discovery_pending"
    failed = await campaign_row(session_factory, campaign_id)
    assert failed.status == CampaignStatus.FAILED and failed.finished_at is not None
    assert failed.error is not None and failed.error.startswith("discovery failed:") and SECRET not in failed.error

    @dataclasses.dataclass
    class Disabled(Broken):
        def enabled(self, settings: Settings) -> bool:
            return False

    other = await new_campaign(session_factory)
    await run_campaign(configured, session_factory, other, deps=PipelineDeps(adapters=[Disabled()]))
    permanent = await campaign_row(session_factory, other)
    assert permanent.status == CampaignStatus.FAILED and "no discovery source is enabled" in (permanent.error or "")


async def test_cancel_stops_work_and_resume_continues(rig: Rig) -> None:
    campaign_id = await new_campaign(rig.sf)

    class CancelDuringDiscovery(FixtureAdapter):
        async def discover(self, request: DiscoveryRequest) -> AdapterResult:
            async with rig.sf() as session:
                assert await cancel_campaign(session, campaign_id)
                await session.commit()
            return await super().discover(request)

    adapter = CancelDuringDiscovery(fixture_records())
    deps = dataclasses.replace(rig.deps, adapters=[adapter])
    report = await run_campaign(rig.settings, rig.sf, campaign_id, deps=deps)
    assert report.status == "CANCELLED" and report.rounds == 0
    assert set(await states(rig.sf, campaign_id)) == {NO_SITE_EMAIL, NO_SITE_PHONE, HAS_SITE, CLOSED}
    assert {s for s, _ in (await states(rig.sf, campaign_id)).values()} <= {"DISCOVERED", "DISQUALIFIED"}
    assert (await run_campaign(rig.settings, rig.sf, campaign_id, deps=deps)).status == "CANCELLED"

    async with rig.sf() as session:
        assert await cancel_campaign(session, campaign_id) is False  # already finished
        assert await resume_campaign(session, campaign_id) is True
        await session.commit()
        assert await resume_campaign(session, campaign_id) is False  # already running
    resumed = await run_campaign(rig.settings, rig.sf, campaign_id, deps=deps)
    assert resumed.status == "COMPLETED" and len(adapter.calls) == 1  # discovery is not repeated
    assert (await states(rig.sf, campaign_id))[NO_SITE_EMAIL][0] == "OUTREACH_QUEUED"


async def test_a_failing_lead_is_isolated(rig: Rig, monkeypatch: pytest.MonkeyPatch) -> None:
    original = enrich_lead
    attempts: list[str] = []

    async def flaky_enrich(session: AsyncSession, lead: BusinessLead, settings: Settings, **kw: Any) -> Any:
        if lead.name == NO_SITE_EMAIL:
            attempts.append(lead.id)
            raise RuntimeError(f"provider said {SECRET}")
        return await original(session, lead, settings, **kw)

    monkeypatch.setattr(pipeline, "enrich_lead", flaky_enrich)
    configured = dataclasses.replace(rig.settings, max_retries=1, google_places_api_key=SECRET)
    campaign_id = await new_campaign(rig.sf, limits={"step_retry_base_s": 0})  # no backoff between retries
    report = await run_campaign(configured, rig.sf, campaign_id, deps=rig.deps)
    assert report.status == "COMPLETED" and report.outcomes["error"] == 2 and len(attempts) == 2
    assert report.stalled == 1
    found = await states(rig.sf, campaign_id)
    assert found[NO_SITE_EMAIL][0] == "PREVIEW_BUILT"  # left for the operator after max_retries + 1 failures
    assert found[NO_SITE_PHONE][0] == "OUTREACH_QUEUED"  # the other lead was not affected
    stored = await campaign_row(rig.sf, campaign_id)  # the operator sees that a lead stopped, without details
    assert stored.error is not None and stored.error.startswith("1 lead(s) stopped after repeated errors")
    async with rig.sf() as session:
        lead = (await session.scalars(select(BusinessLead).where(BusinessLead.name == NO_SITE_EMAIL))).one()
    info = lead.provenance["pipeline"]
    assert info["failures"] == 2 and info["last_error"]["step"] == "enrich"
    assert SECRET not in info["last_error"]["error"] and info["last_error"]["error"].startswith("RuntimeError")

    # A rebuild clears the failure count and continues the lead once enrichment works again.
    monkeypatch.setattr(pipeline, "enrich_lead", original)
    assert await rebuild_preview(configured, rig.sf, lead.id, deps=rig.deps) == "built"
    assert (await states(rig.sf, campaign_id))[NO_SITE_EMAIL][0] == "OUTREACH_QUEUED"


async def test_verify_retries_wait_until_due(rig: Rig) -> None:
    campaign = await seeded_campaign(rig.sf)
    lead = await seeded_lead(rig.sf, campaign, 2, name=NO_SITE_PHONE, phone="(512) 555-0102", email=None,
                             state=LeadState.VERIFYING, reason_code=ReasonCode.RETRY_TRANSIENT,
                             next_attempt_at=utcnow() + timedelta(hours=1))
    waiting = await run_campaign(rig.settings, rig.sf, campaign.id, deps=rig.deps)
    assert waiting.status == "RUNNING" and waiting.pending == 1 and waiting.rounds == 0
    async with rig.sf() as session:
        assert await session.scalar(select(sa.func.count()).select_from(VerificationEvidence)) == 0
        await session.execute(update(BusinessLead).where(BusinessLead.id == lead.id)
                              .values(next_attempt_at=utcnow() - timedelta(seconds=1)))
        await session.commit()
    done = await run_campaign(rig.settings, rig.sf, campaign.id, deps=rig.deps)
    assert done.status == "COMPLETED"
    assert (await states(rig.sf, campaign.id))[NO_SITE_PHONE] == ("OUTREACH_QUEUED", ReasonCode.QUEUED)


async def test_flagged_leads_are_rechecked_before_any_outreach(rig: Rig) -> None:
    campaign = await seeded_campaign(rig.sf)
    flag = {"source": "fixture", "reverify": {"reason": "a new listing named a website"}}
    found_site = await seeded_lead(rig.sf, campaign, 3, name=HAS_SITE, phone="(512) 555-0103",
                                   listed_website="http://demoplumbing.test/", state=LeadState.OUTREACH_QUEUED,
                                   reason_code=ReasonCode.QUEUED, website_status=WebsiteStatus.UNRESOLVED,
                                   provenance=flag, preview=True)
    confirmed = await seeded_lead(rig.sf, campaign, 2, name=NO_SITE_PHONE, phone="(512) 555-0102", email=None,
                                  state=LeadState.ENRICHED, reason_code=ReasonCode.CONTACT_FOUND,
                                  website_status=WebsiteStatus.UNRESOLVED, provenance=flag, preview=True)
    async with rig.sf() as session:
        pending = OutreachMessage(lead_id=found_site.id, campaign_id=campaign.id, channel=Channel.EMAIL,
                                  to_address="owner3@example-plumbing.invalid", subject="Preview", body="Hello",
                                  touch=1, status=OutreachStatus.APPROVED, dry_run=True,
                                  idempotency_key="fixture:flagged")
        session.add(pending)
        await session.commit()
        lead = await session.get(BusinessLead, confirmed.id)
        assert lead is not None
        held = await queue_lead_outreach(session, lead, rig.settings)  # never queued while the claim is withdrawn
        assert (held.kind, held.reason) == ("held", "reverify_pending")
        await session.rollback()
        sent = await send_due(session, rig.settings, now=LIVE_NOW, campaign_id=campaign.id)  # never sent either
        await session.commit()
        assert sent.sent_dry_run == 0
        unsent = await session.get(OutreachMessage, pending.id, populate_existing=True)
        assert unsent is not None and unsent.status == OutreachStatus.APPROVED

    report = await run_campaign(rig.settings, rig.sf, campaign.id, deps=rig.deps)
    assert report.status == "COMPLETED"
    found = await states(rig.sf, campaign.id)
    assert found[HAS_SITE] == ("DISQUALIFIED", ReasonCode.HAS_WEBSITE)
    assert found[NO_SITE_PHONE] == ("OUTREACH_QUEUED", ReasonCode.QUEUED)  # confirmed, then a call task
    async with rig.sf() as session:
        message = await session.get(OutreachMessage, pending.id)
        assert message is not None and message.status == OutreachStatus.CANCELLED
        restored = await session.get(BusinessLead, confirmed.id)
        assert restored is not None and "reverify" not in restored.provenance
        assert restored.provenance["reverified"]["status"] == "NO_SITE"
        assert restored.website_status == WebsiteStatus.NO_SITE
        call = (await session.scalars(select(OutreachMessage).where(OutreachMessage.lead_id == confirmed.id))).one()
        assert call.channel == Channel.CALL and call.status == OutreachStatus.QUEUED


async def test_rebuild_continues_unless_cancelled(rig: Rig) -> None:
    done = await seeded_campaign(rig.sf, status=CampaignStatus.COMPLETED)
    lead = await seeded_lead(rig.sf, done, 1, name=NO_SITE_EMAIL, state=LeadState.ACTIVE_NO_SITE,
                             reason_code=ReasonCode.PREVIEW_QA_FAILED, website_status=WebsiteStatus.NO_SITE)
    assert await rebuild_preview(rig.settings, rig.sf, lead.id, deps=rig.deps) == "built"
    assert (await states(rig.sf, done.id))[NO_SITE_EMAIL] == ("OUTREACH_QUEUED", ReasonCode.QUEUED)
    cancelled = await seeded_campaign(rig.sf, status=CampaignStatus.CANCELLED)
    other = await seeded_lead(rig.sf, cancelled, 2, name=NO_SITE_PHONE, state=LeadState.ACTIVE_NO_SITE,
                              reason_code=ReasonCode.PREVIEW_QA_FAILED, website_status=WebsiteStatus.NO_SITE)
    assert await rebuild_preview(rig.settings, rig.sf, other.id, deps=rig.deps) == "built"
    assert (await states(rig.sf, cancelled.id))[NO_SITE_PHONE][0] == "PREVIEW_BUILT"
    assert await rebuild_preview(rig.settings, rig.sf, "0" * 32, deps=rig.deps) == "missing"
    fresh = await seeded_lead(rig.sf, done, 3, state=LeadState.DISCOVERED, reason_code=ReasonCode.DISCOVERED)
    assert await rebuild_preview(rig.settings, rig.sf, fresh.id, deps=rig.deps) == "state"


# ------------------------------------------------------------------------------------------------ scheduler
async def test_scheduler_tick_resumes_campaigns_and_sends_due_messages(
        settings: Settings, session_factory: async_sessionmaker[AsyncSession]) -> None:
    sf = session_factory
    running = await seeded_campaign(sf)
    created = await seeded_campaign(sf, status=CampaignStatus.CREATED)
    await seeded_campaign(sf, status=CampaignStatus.COMPLETED)
    cancelled = await seeded_campaign(sf, status=CampaignStatus.CANCELLED)
    ids: dict[str, str] = {}
    for campaign, i in ((running, 1), (cancelled, 2)):
        lead = await seeded_lead(sf, campaign, i, state=LeadState.ENRICHED, reason_code=ReasonCode.CONTACT_FOUND,
                                 website_status=WebsiteStatus.NO_SITE, preview=True,
                                 email=f"owner{i}@plumbing-{i}.invalid")
        async with sf() as session:
            stored = await session.get(BusinessLead, lead.id)
            assert stored is not None
            message = await queue_outreach(session, stored, settings, now=LIVE_NOW)
            assert await approve(session, [message.id]) == 1
            await session.commit()
            ids[campaign.id] = message.id

    queue = RecordingQueue()
    report = await run_tick(settings, sf, queue, now=LIVE_NOW)
    assert report.campaigns_enqueued == 2 and report.errors == 0
    assert sorted(job_id or "" for _, job_id, _ in queue.jobs) == sorted(
        [campaign_job_id(running.id), campaign_job_id(created.id)])
    assert report.sent_dry_run == 1 and report.sent == 0
    async with sf() as session:
        sent = await session.get(OutreachMessage, ids[running.id])
        held = await session.get(OutreachMessage, ids[cancelled.id])
        assert sent is not None and sent.status == OutreachStatus.SENT_DRY_RUN and sent.provider == "dry_run"
        assert held is not None and held.status == OutreachStatus.APPROVED  # a cancelled campaign sends nothing
    again = await run_tick(settings, sf, queue, now=LIVE_NOW)
    assert again.campaigns_enqueued == 0 and again.sent_dry_run == 0  # queued runs are not duplicated


async def test_scheduler_loop_enqueues_ticks_until_stopped(settings: Settings) -> None:
    seen: list[tuple[str, str | None]] = []

    class Counting:
        async def enqueue(self, name: str, /, *, job_id: str | None = None, defer_s: float = 0.0,
                          **kwargs: Any) -> bool:
            seen.append((name, job_id))
            return True

    stop = asyncio.Event()
    task = asyncio.create_task(run_scheduler(Counting(), settings, stop, interval_s=0.01))  # type: ignore[arg-type]
    await asyncio.sleep(0.1)
    stop.set()
    await asyncio.wait_for(task, 5)
    assert len(seen) >= 2 and set(seen) == {(SCHEDULER_JOB, SCHEDULER_JOB_ID)}


def test_worker_registers_pipeline_jobs_and_the_scheduler_cron(settings: Settings) -> None:
    functions = {f.name: f for f in build_functions(settings)}
    assert {"campaign_run", "preview_rebuild", "scheduler_tick"} <= set(functions)
    assert functions["campaign_run"].timeout_s == pipeline.JOB_TIMEOUTS["campaign_run"]
    crons = {c.name: c for c in build_cron_jobs(dataclasses.replace(settings, scheduler_interval_s=15))}
    assert "cron:scheduler_tick" in crons and crons["cron:scheduler_tick"].unique is True
    assert cron_schedule(15) == {"second": {0, 15, 30, 45}}
    assert cron_schedule(60) == {"minute": set(range(60)), "second": 0}
    assert cron_schedule(300) == {"minute": set(range(0, 60, 5)), "second": 0}
    assert cron_schedule(0.2) == {"second": set(range(60))}


# ------------------------------------------------------------------------------------------------ schema
async def test_ensure_schema_migrates_or_stamps_sqlite(settings: Settings, tmp_path: Path) -> None:
    fresh = dataclasses.replace(settings, database_url="sqlite+aiosqlite:///" + (tmp_path / "new" / "a.db").as_posix())
    assert await ensure_schema(fresh) == "upgraded"
    assert await ensure_schema(fresh) == "upgraded"  # already at head: a no-op upgrade
    legacy_url = "sqlite+aiosqlite:///" + (tmp_path / "legacy.db").as_posix()
    engine = db.create_engine_for(settings, url=legacy_url)
    await db.init_models(engine)
    await engine.dispose()
    assert await ensure_schema(dataclasses.replace(settings, database_url=legacy_url)) == "stamped"
    memory = dataclasses.replace(settings, database_url="sqlite+aiosqlite:///:memory:")
    assert await ensure_schema(memory) == "skipped"
    assert await ensure_schema(dataclasses.replace(settings, database_url="postgresql+asyncpg://u@h/db")) == "skipped"
    check = sa.create_engine("sqlite:///" + (tmp_path / "new" / "a.db").as_posix())
    try:
        tables = set(sa.inspect(check).get_table_names())
    finally:
        check.dispose()
    assert {"campaigns", "business_leads", "outreach_messages", "alembic_version"} <= tables


# ------------------------------------------------------------------------------------------------ outreach safety
@pytest.fixture
def deliverable(monkeypatch: pytest.MonkeyPatch) -> None:
    """Let the reserved fixture addresses pass the live deliverability gate (the sender is a recorder anyway)."""
    monkeypatch.setattr(guards, "is_reserved_destination", lambda address, channel: False)


class LiveRecorder:
    """A live sender that records instead of sending (stands in for Resend; no network). ``delay_s`` keeps a send
    in flight."""

    provider = "recorder"
    channels = frozenset({Channel.EMAIL, Channel.SMS})
    cold_outreach = True

    def __init__(self, delay_s: float = 0.0) -> None:
        self.sent: list[str] = []
        self.delay_s = delay_s

    async def send(self, message: OutboundMessage) -> SendResult:
        self.sent.append(message.message_id)
        if self.delay_s:
            await asyncio.sleep(self.delay_s)
        return SendResult(provider="recorder", provider_message_id=f"rec-{message.message_id}", dry_run=False)


@pytest.fixture
def recorder(monkeypatch: pytest.MonkeyPatch) -> LiveRecorder:
    """The scheduler's live channels (built from the settings) are this recorder."""
    rec = LiveRecorder()
    monkeypatch.setattr(orchestrator, "build_channels", lambda settings, **kw: {Channel.EMAIL: rec, Channel.SMS: rec})
    return rec


async def outreach_campaign(sf: async_sessionmaker[AsyncSession], n: int, *, dry_run: bool = False,
                            status: CampaignStatus = CampaignStatus.COMPLETED, **lead_over: Any) -> str:
    """A campaign with ``n`` ENRICHED leads that have a QA-passed preview and an independent absence check."""
    async with sf() as session:
        campaign = make_campaign(dry_run=dry_run, status=status)
        session.add(campaign)
        await session.flush()
        for i in range(1, n + 1):
            await seed_lead(session, campaign=campaign, i=i, evidence=[INDEPENDENT_SEARCH], **lead_over)
        await session.commit()
        return campaign.id


async def message_states(sf: async_sessionmaker[AsyncSession], campaign_id: str) -> Counter[tuple[str, bool]]:
    async with sf() as session:
        rows = await session.execute(select(OutreachMessage.status, OutreachMessage.dry_run)
                                     .where(OutreachMessage.campaign_id == campaign_id))
        return Counter((OutreachStatus(status).value, bool(dry)) for status, dry in rows)


async def test_a_dry_run_pitch_never_feeds_live_sends(settings: Settings,
                                                      session_factory: async_sessionmaker[AsyncSession],
                                                      deliverable: None, recorder: LiveRecorder) -> None:
    """Regression: with REQUIRE_APPROVAL off, a dry-run pitch on a live campaign left cap-deferred messages APPROVED
    and the next scheduler tick sent them LIVE."""
    live = live_settings(settings)  # DRY_RUN false, REQUIRE_APPROVAL false
    campaign_id = await outreach_campaign(session_factory, 8)  # went live earlier (campaign.dry_run false)
    summary = await pitch_campaign(session_factory, campaign_id, live, mode="dry_run", now=LIVE_NOW)
    assert (summary.queued, summary.sent, summary.sent_dry_run) == (8, 0, 5)  # warm-up day 1: 5 dry-run records
    assert summary.held["DEFERRED"] == 3
    assert await message_states(session_factory, campaign_id) == {("SENT_DRY_RUN", True): 5, ("QUEUED", True): 3}
    tick = await run_tick(live, session_factory, RecordingQueue(), now=LIVE_NOW)
    assert (tick.sent, recorder.sent) == (0, [])

    # Even approved by hand, a message rendered during DRY_RUN is never sent live as it is (BLOCKED for a re-render).
    async with session_factory() as session:
        ids = list(await session.scalars(select(OutreachMessage.id).where(
            OutreachMessage.status == OutreachStatus.QUEUED)))
        assert await approve(session, ids) == 3
        await session.commit()
    tick = await run_tick(live, session_factory, RecordingQueue(), now=LIVE_NOW)
    assert (tick.sent, tick.blocked, recorder.sent) == (0, 3, [])
    async with session_factory() as session:
        errors = set(await session.scalars(select(OutreachMessage.error).where(
            OutreachMessage.status == OutreachStatus.BLOCKED)))
    assert all(orchestrator.DRY_RUN_RENDERED in (e or "") for e in errors)

    # A live pitch re-renders them and gives every rehearsed lead its own live first touch, but the practice backlog
    # waits for the owner's own approval even with REQUIRE_APPROVAL off; approved, it goes out (cap: 5 on day 1).
    live_run = await pitch_campaign(session_factory, campaign_id, live, mode="live", channels=recorder, now=LIVE_NOW)
    assert (live_run.sent, live_run.approved, live_run.sent_dry_run, recorder.sent) == (0, 0, 0, [])
    async with session_factory() as session:
        backlog = list(await session.scalars(select(OutreachMessage.id).where(
            OutreachMessage.dry_run.is_(False), OutreachMessage.status == OutreachStatus.QUEUED,
            OutreachMessage.error == orchestrator.PRACTICE_BACKLOG)))
        assert len(backlog) == 8
        assert await approve(session, backlog) == 8
        await session.commit()
    tick = await run_tick(live, session_factory, RecordingQueue(), now=LIVE_NOW)
    assert tick.sent == 5 and len(recorder.sent) == 5


async def test_a_dry_run_pitch_leaves_live_messages_alone(settings: Settings,
                                                          session_factory: async_sessionmaker[AsyncSession],
                                                          deliverable: None, recorder: LiveRecorder) -> None:
    """Regression: a dry-run pitch with approve=true approved live messages waiting for the operator, recorded some
    as dry runs (using up their live pitch) and left the rest for the scheduler to send live."""
    live = live_settings(settings, require_approval=True)
    campaign_id = await outreach_campaign(session_factory, 7)
    first = await pitch_campaign(session_factory, campaign_id, live, mode="live", channels=recorder, now=LIVE_NOW)
    assert first.queued == 7 and first.held["AWAITING_APPROVAL"] == 7 and recorder.sent == []
    dry = await pitch_campaign(session_factory, campaign_id, live, mode="dry_run", approve_messages=True, now=LIVE_NOW)
    assert (dry.queued, dry.approved, dry.sent_dry_run) == (0, 0, 0)
    assert await message_states(session_factory, campaign_id) == {("QUEUED", False): 7}
    tick = await run_tick(live, session_factory, RecordingQueue(), now=LIVE_NOW)
    assert (tick.sent, tick.sent_dry_run, recorder.sent) == (0, 0, [])


async def test_a_live_pitch_after_a_rehearsal_reaches_the_rehearsed_leads(
        settings: Settings, session_factory: async_sessionmaker[AsyncSession], deliverable: None,
        recorder: LiveRecorder) -> None:
    """Regression: a dry-run pitch moved its leads to PITCHED and a later live pitch then sent them nothing."""
    live = live_settings(settings, require_approval=True)
    campaign_id = await outreach_campaign(session_factory, 1, dry_run=True)
    rehearsal = await pitch_campaign(session_factory, campaign_id, live, mode="dry_run", approve_messages=True,
                                     now=LIVE_NOW)
    assert rehearsal.sent_dry_run == 1
    summary = await pitch_campaign(session_factory, campaign_id, live, mode="live", approve_messages=True,
                                   channels=recorder, now=LIVE_NOW)
    # The rehearsed lead's live first touch is queued but never approved automatically (a practice backlog).
    assert (summary.queued, summary.approved, summary.sent) == (1, 0, 0) and recorder.sent == []
    async with session_factory() as session:
        backlog = list(await session.scalars(select(OutreachMessage.id).where(
            OutreachMessage.error == orchestrator.PRACTICE_BACKLOG)))
        assert await approve(session, backlog) == 1
        await session.commit()
    summary = await pitch_campaign(session_factory, campaign_id, live, mode="live", channels=recorder, now=LIVE_NOW)
    assert summary.sent == 1 and len(recorder.sent) == 1
    async with session_factory() as session:
        messages = list(await session.scalars(select(OutreachMessage).order_by(OutreachMessage.created_at)))
        lead = (await session.scalars(select(BusinessLead))).one()
    assert [(m.status, m.dry_run, m.touch) for m in messages] == [
        (OutreachStatus.SENT_DRY_RUN, True, 1), (OutreachStatus.SENT, False, 1)]
    assert messages[1].idempotency_key == messages[0].idempotency_key + LIVE_KEY_SUFFIX
    assert lead.state == LeadState.PITCHED and lead.reason_code == ReasonCode.SENT
    again = await pitch_campaign(session_factory, campaign_id, live, mode="live", approve_messages=True,
                                 channels=recorder, now=LIVE_NOW)
    assert (again.queued, again.sent) == (0, 0) and len(recorder.sent) == 1  # idempotent

    later = LIVE_NOW + timedelta(days=5)  # each mode drafts its own follow-up; neither blocks the other
    async with session_factory() as session:
        dry_follow = await schedule_followups(session, dataclasses.replace(live, dry_run=True), now=later)
        live_follow = await schedule_followups(session, live, now=later)
        await session.commit()
    assert [(m.touch, m.dry_run) for m in dry_follow] == [(2, True)]
    assert [(m.touch, m.dry_run) for m in live_follow] == [(2, False)]
    assert live_follow[0].idempotency_key.endswith(":2" + LIVE_KEY_SUFFIX)


async def test_cancel_stops_a_finished_campaigns_outreach(settings: Settings,
                                                          session_factory: async_sessionmaker[AsyncSession],
                                                          deliverable: None, recorder: LiveRecorder) -> None:
    """Regression: cancel was a no-op on a COMPLETED campaign, so an approved live batch kept going out."""
    live = live_settings(settings, require_approval=True)
    campaign_id = await outreach_campaign(session_factory, 3)
    weekend = await pitch_campaign(session_factory, campaign_id, live, mode="live", approve_messages=True,
                                   channels=recorder, now=WEEKEND)
    assert weekend.approved == 3 and weekend.held["OUTSIDE_SEND_WINDOW"] == 3
    async with session_factory() as session:
        assert await cancel_campaign(session, campaign_id) is True  # COMPLETED -> CANCELLED
        await session.commit()
    stored = await campaign_row(session_factory, campaign_id)
    assert stored.status == CampaignStatus.CANCELLED and stored.finished_at is not None
    monday = WEEKEND + timedelta(days=2)
    tick = await run_tick(live, session_factory, RecordingQueue(), now=monday)
    assert (tick.sent, recorder.sent) == (0, [])
    async with session_factory() as session:
        assert await resume_campaign(session, campaign_id) is True
        await session.commit()
    resumed = await run_tick(live, session_factory, RecordingQueue(), now=monday)
    assert resumed.sent == 3 and len(recorder.sent) == 3


async def test_transient_errors_back_off_instead_of_stranding_leads(rig: Rig, monkeypatch: pytest.MonkeyPatch) -> None:
    """Regression: four scheduler ticks during a short outage used up every lead's retries (COMPLETED with leads
    stuck in DISCOVERED), and the failure count never reset after a step worked."""
    real_verify = verify_lead
    outage = {"on": True}

    async def flaky_verify(*args: Any, **kwargs: Any) -> Any:
        if outage["on"]:
            raise OperationalError("UPDATE business_leads", {}, Exception("database is locked"))
        return await real_verify(*args, **kwargs)

    monkeypatch.setattr(pipeline, "verify_lead", flaky_verify)
    campaign_id = await new_campaign(rig.sf)  # default backoff: 60 s doubling
    first = await run_campaign(rig.settings, rig.sf, campaign_id, deps=rig.deps)
    assert first.status == "RUNNING" and first.outcomes["error"] == 3 and first.pending == 3
    for _ in range(4):  # the next ticks inside the backoff do not burn retries
        tick = await run_campaign(rig.settings, rig.sf, campaign_id, deps=rig.deps)
        assert tick.status == "RUNNING" and tick.rounds == 0
    async with rig.sf() as session:
        rows = list(await session.scalars(select(BusinessLead).where(BusinessLead.state == LeadState.DISCOVERED)))
    assert [r.provenance["pipeline"]["failures"] for r in rows] == [1, 1, 1]
    assert all(r.provenance["pipeline"]["retry_at"] > utcnow().isoformat() for r in rows)

    outage["on"] = False
    async with rig.sf() as session:  # the backoff is over
        for row in rows:
            lead = await session.get(BusinessLead, row.id)
            assert lead is not None
            lead.provenance = {**lead.provenance, "pipeline": {**lead.provenance["pipeline"],
                                                               "retry_at": utcnow().isoformat()}}
        await session.commit()
    done = await run_campaign(rig.settings, rig.sf, campaign_id, deps=rig.deps)
    assert done.status == "COMPLETED" and done.stalled == 0
    found = await states(rig.sf, campaign_id)
    assert found[NO_SITE_EMAIL][0] == "OUTREACH_QUEUED" and found[HAS_SITE] == ("DISQUALIFIED", ReasonCode.HAS_WEBSITE)
    async with rig.sf() as session:
        provenances = list(await session.scalars(select(BusinessLead.provenance)))
    assert not any("failures" in (p.get("pipeline") or {}) for p in provenances)  # reset by the step that worked
    assert (await campaign_row(rig.sf, campaign_id)).error is None


async def test_one_failure_per_step_never_stalls_a_lead(rig: Rig, monkeypatch: pytest.MonkeyPatch) -> None:
    seen: Counter[str] = Counter()

    def once(name: str) -> Any:
        original = getattr(pipeline, name)

        async def wrapper(*args: Any, **kwargs: Any) -> Any:
            seen[name] += 1
            if seen[name] == 1:
                raise OperationalError("x", {}, Exception("database is locked"))
            return await original(*args, **kwargs)
        return wrapper

    for name in ("verify_lead", "build_preview", "enrich_lead", "queue_lead_outreach"):
        monkeypatch.setattr(pipeline, name, once(name))
    rig.adapter.records[:] = [r for r in rig.adapter.records if r.name == NO_SITE_EMAIL]
    campaign_id = await new_campaign(rig.sf, limits={"step_retry_base_s": 0})
    for _ in range(6):
        report = await run_campaign(rig.settings, rig.sf, campaign_id, deps=rig.deps)
        if report.status == "COMPLETED":
            break
    assert report.status == "COMPLETED" and report.stalled == 0  # four failures, never four in a row
    assert (await states(rig.sf, campaign_id))[NO_SITE_EMAIL] == ("OUTREACH_QUEUED", ReasonCode.QUEUED)


async def test_resume_retries_leads_that_stopped_after_errors(rig: Rig, monkeypatch: pytest.MonkeyPatch) -> None:
    outage = {"on": True}
    real_verify = verify_lead

    async def flaky_verify(*args: Any, **kwargs: Any) -> Any:
        if outage["on"]:
            raise OperationalError("x", {}, Exception("database is locked"))
        return await real_verify(*args, **kwargs)

    monkeypatch.setattr(pipeline, "verify_lead", flaky_verify)
    strict = dataclasses.replace(rig.settings, max_retries=0)
    campaign_id = await new_campaign(rig.sf, limits={"step_retry_base_s": 0})
    stopped = await run_campaign(strict, rig.sf, campaign_id, deps=rig.deps)
    assert stopped.status == "COMPLETED" and stopped.stalled == 3
    assert "3 lead(s) stopped after repeated errors" in ((await campaign_row(rig.sf, campaign_id)).error or "")
    outage["on"] = False
    async with rig.sf() as session:
        assert await resume_campaign(session, campaign_id) is True  # clears the per-lead counters too
        await session.commit()
    again = await run_campaign(strict, rig.sf, campaign_id, deps=rig.deps)
    assert again.status == "COMPLETED" and again.stalled == 0
    assert (await states(rig.sf, campaign_id))[NO_SITE_PHONE] == ("OUTREACH_QUEUED", ReasonCode.QUEUED)
    assert (await campaign_row(rig.sf, campaign_id)).error is None


async def test_one_process_runs_a_campaign_at_a_time(settings: Settings, web: LocalWeb) -> None:
    """Regression: the API and a CLI run (two processes, one database) ran the same campaign twice, doubling paid
    lookups. Two engines on one SQLite file stand in for the two processes."""
    e1, e2 = db.create_engine_for(url=settings.database_url), db.create_engine_for(url=settings.database_url)
    await db.init_models(e1)
    sf1, sf2 = db.session_factory(engine=e1), db.session_factory(engine=e2)
    search, search_api = directory_only_search()
    adapter = FixtureAdapter(fixture_records())
    try:
        async with search_api, make_client(settings, web, FakeResolver(delay_s=0.05)) as verifier:
            deps = PipelineDeps(adapters=[adapter], verify_client=verifier, search=search, domain_index=None)
            campaign_id = await new_campaign(sf1)
            first, second = await asyncio.gather(run_campaign(settings, sf1, campaign_id, deps=deps),
                                                 run_campaign(settings, sf2, campaign_id, deps=deps))
        assert sorted([first.status, second.status]) == ["COMPLETED", "leased"]
        assert len(adapter.calls) == 1
        async with sf1() as session:
            lost = await session.scalar(select(sa.func.count()).select_from(VerificationEvidence)
                                        .where(VerificationEvidence.outcome == "lost_race"))
        assert lost == 0
        assert "lease" not in (await campaign_row(sf1, campaign_id)).limits["_run"]  # released when done

        # The lease itself: one owner at a time, renewable by its owner, taken over once it expires.
        assert await acquire_run_lease(sf1, campaign_id, "a") is True
        assert await acquire_run_lease(sf2, campaign_id, "b") is False
        assert await acquire_run_lease(sf1, campaign_id, "a") is True
        assert await acquire_run_lease(sf2, campaign_id, "b", now=utcnow() + timedelta(minutes=5)) is True
        await release_run_lease(sf1, campaign_id, "a")  # not the holder any more: nothing changes
        assert await acquire_run_lease(sf1, campaign_id, "a") is False
        await release_run_lease(sf2, campaign_id, "b")
        assert await acquire_run_lease(sf1, campaign_id, "a") is True
    finally:
        await e1.dispose()
        await e2.dispose()


async def test_an_interrupted_live_send_can_be_resolved(settings: Settings,
                                                        session_factory: async_sessionmaker[AsyncSession],
                                                        deliverable: None) -> None:
    """Regression: a shutdown while the provider call was in flight left the message APPROVED with sent_at set:
    never sent again, never resolvable, the lead stuck."""
    live = live_settings(settings)
    campaign_id = await outreach_campaign(session_factory, 1)
    async with session_factory() as session:
        lead = (await session.scalars(select(BusinessLead))).one()
        message = await queue_outreach(session, lead, live, now=LIVE_NOW)
        await session.commit()
    slow = LiveRecorder(delay_s=30)

    async def send() -> Any:
        async with session_factory() as session:
            return await send_due(session, live, channel=slow, now=LIVE_NOW, campaign_id=campaign_id)

    task = asyncio.create_task(send())
    for _ in range(200):
        if slow.sent:
            break
        await asyncio.sleep(0.01)
    task.cancel()  # uvicorn/ARQ shutdown cancels the running scheduler tick
    with pytest.raises(asyncio.CancelledError):
        await task
    async with session_factory() as session:
        stored = await session.get(OutreachMessage, message.id)
        assert stored is not None and stored.status == OutreachStatus.FAILED and stored.sent_at is not None
        assert (stored.error or "").startswith(DELIVERY_UNKNOWN)
        requeued = await resolve_unknown_delivery(session, message.id, delivered=False)
        assert requeued.status == OutreachStatus.QUEUED and requeued.sent_at is None
        await session.commit()


async def test_stale_claims_are_settled_by_the_scheduler(settings: Settings,
                                                         session_factory: async_sessionmaker[AsyncSession]) -> None:
    """A process killed mid-send leaves a claim nothing else settles: the scheduler turns a live one into FAILED
    "delivery unknown" (the operator resolves it) and releases a dry-run one."""
    campaign_id = await outreach_campaign(session_factory, 3, status=CampaignStatus.RUNNING)
    async with session_factory() as session:
        leads = list(await session.scalars(select(BusinessLead).order_by(BusinessLead.name)))
        values: dict[str, Any] = {"campaign_id": campaign_id, "channel": Channel.EMAIL, "subject": "s", "body": "b",
                                  "touch": 1, "status": OutreachStatus.APPROVED}
        rows = [OutreachMessage(lead_id=leads[0].id, to_address="a@x.invalid", dry_run=False, idempotency_key="k1",
                                sent_at=LIVE_NOW - timedelta(hours=1), **values),
                OutreachMessage(lead_id=leads[1].id, to_address="b@x.invalid", dry_run=True, idempotency_key="k2",
                                sent_at=LIVE_NOW - timedelta(hours=1), scheduled_at=LIVE_NOW + timedelta(days=1),
                                **values),
                OutreachMessage(lead_id=leads[2].id, to_address="c@x.invalid", dry_run=False, idempotency_key="k3",
                                sent_at=LIVE_NOW - timedelta(seconds=20), **values)]  # still in flight
        session.add_all(rows)
        await session.commit()
        ids = [r.id for r in rows]
    report = await run_tick(settings, session_factory, RecordingQueue(), now=LIVE_NOW)
    assert report.stale_claims == 2
    async with session_factory() as session:
        stale_live, stale_dry, in_flight = [await session.get(OutreachMessage, i, populate_existing=True) for i in ids]
        assert stale_live is not None and stale_live.status == OutreachStatus.FAILED
        assert (stale_live.error or "").startswith(DELIVERY_UNKNOWN)
        assert stale_dry is not None and stale_dry.status == OutreachStatus.APPROVED and stale_dry.sent_at is None
        assert in_flight is not None and in_flight.status == OutreachStatus.APPROVED and in_flight.sent_at is not None
        assert await release_stale_claims(session, now=LIVE_NOW) == 0


async def test_call_tasks_follow_the_dry_run_and_live_gates(settings: Settings,
                                                            session_factory: async_sessionmaker[AsyncSession]) -> None:
    """Regression: a dry-run pitch's call task (with an operator placeholder) could be worked and moved the lead to
    PITCHED; tasks of flagged or paid leads stayed workable and counted."""
    live = live_settings(settings)
    campaign_id = await outreach_campaign(session_factory, 2, email=None)
    rehearsal = await pitch_campaign(session_factory, campaign_id, settings, mode="dry_run")  # no operator identity
    assert rehearsal.call_tasks == 2
    async with session_factory() as session:
        tasks = list(await session.scalars(select(OutreachMessage).order_by(OutreachMessage.to_address)))
        assert all(t.dry_run and "[OPERATOR BUSINESS NAME]" in t.body for t in tasks)
        with pytest.raises(CallNotWorkable) as refused:
            await record_call_outcome(session, tasks[0].id, "reached", settings)
        assert refused.value.reason == "not_workable" and len(refused.value.problems) >= 2
        await session.rollback()

    # A live pitch (every live gate clear) turns the rehearsal tasks into workable ones.
    summary = await pitch_campaign(session_factory, campaign_id, live, mode="live", channels=LiveRecorder(),
                                   now=LIVE_NOW)
    assert summary.call_tasks == 2 and +summary.held == Counter()
    async with session_factory() as session:
        tasks = list(await session.scalars(select(OutreachMessage).order_by(OutreachMessage.to_address)))
        lead_one = await session.get(BusinessLead, tasks[0].lead_id)
        assert lead_one is not None
        assert [(t.dry_run, t.status) for t in tasks] == [(False, OutreachStatus.QUEUED)] * 2
        assert "[OPERATOR" not in tasks[0].body and "Fixture Web Studio" in tasks[0].body
        assert f"https://app.example.com/preview/{lead_one.slug}" in tasks[0].body
        task_ids, lead_ids = [t.id for t in tasks], [t.lead_id for t in tasks]
        # A lead flagged for re-verification is not called (an opt-out is still recorded).
        flagged = await session.get(BusinessLead, lead_ids[1])
        assert flagged is not None
        flagged.provenance = {**flagged.provenance, "reverify": {"reason": "a new listing named a website"}}
        flagged.website_status = WebsiteStatus.UNRESOLVED
        await session.commit()
        with pytest.raises(CallNotWorkable) as held:
            await record_call_outcome(session, task_ids[1], "reached", live)
        assert held.value.reason == "reverify_pending"
        await session.rollback()
        stored = await session.get(Campaign, campaign_id)
        assert stored is not None
        snapshot = (await pipeline.campaign_snapshots(session, [stored]))[0]
        assert snapshot["messages"]["call_tasks"] == 1  # the flagged lead's task is off the call list
        done = await record_call_outcome(session, task_ids[0], "reached", live)
        await session.commit()
        assert done.status == OutreachStatus.SENT and done.provider == "manual_call"
        refreshed = await session.get(BusinessLead, lead_ids[0], populate_existing=True)
        assert refreshed is not None and refreshed.state == LeadState.PITCHED
        dnc = await record_call_outcome(session, task_ids[1], "do_not_contact", live)  # an opt-out always counts
        await session.commit()
        assert dnc.status == OutreachStatus.SENT
    assert "[OPERATOR BUSINESS NAME]" in render_call_script("u", "b", "c", settings)[1]  # no identity: placeholder


async def test_rebuild_errors_are_recorded_without_secrets(rig: Rig, monkeypatch: pytest.MonkeyPatch) -> None:
    campaign = await seeded_campaign(rig.sf, status=CampaignStatus.COMPLETED)
    lead = await seeded_lead(rig.sf, campaign, 1, name=NO_SITE_EMAIL, state=LeadState.ACTIVE_NO_SITE,
                             reason_code=ReasonCode.PREVIEW_QA_FAILED, website_status=WebsiteStatus.NO_SITE)

    async def broken(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError(f"renderer failed for Example Plumbing with key {SECRET}")

    monkeypatch.setattr(pipeline, "build_preview", broken)
    configured = dataclasses.replace(rig.settings, google_places_api_key=SECRET)
    assert await rebuild_preview(configured, rig.sf, lead.id, deps=rig.deps) == "error"
    async with rig.sf() as session:
        stored = await session.get(BusinessLead, lead.id)
    assert stored is not None
    info = stored.provenance["pipeline"]
    assert info["last_error"]["step"] == "rebuild" and SECRET not in info["last_error"]["error"]
    assert "failures" not in info  # an operator's rebuild never counts towards stalling the lead


async def test_previews_get_screenshots_that_the_pitch_links(rig: Rig, tmp_path: Path) -> None:
    captured: list[Path] = []

    def write(folder: Path) -> tuple[Path, Path]:
        folder.mkdir(parents=True, exist_ok=True)
        shots = (folder / "desk.png", folder / "phone.png")
        for shot in shots:
            shot.write_bytes(b"\x89PNG\r\n\x1a\nfixture")
        return shots

    async def shooter(html: str, folder: Path) -> tuple[Path, Path]:
        assert "Claim this website" in html
        captured.append(folder)
        return await asyncio.to_thread(write, folder)

    deps = dataclasses.replace(rig.deps, screenshots=shooter, screenshot_root=tmp_path)
    campaign_id = await new_campaign(rig.sf)
    assert (await run_campaign(rig.settings, rig.sf, campaign_id, deps=deps)).status == "COMPLETED"
    assert len(captured) == 2
    async with rig.sf() as session:
        previews = list(await session.scalars(select(PreviewSite)))
        email = (await session.scalars(select(OutreachMessage).where(OutreachMessage.channel == Channel.EMAIL))).one()
    for preview in previews:
        assert preview.screenshot_desktop == f"preview/{preview.slug}/screenshot-desktop.png"
        assert preview.screenshot_mobile == f"preview/{preview.slug}/screenshot-mobile.png"
        assert (tmp_path / preview.screenshot_desktop).is_file() and (tmp_path / preview.screenshot_mobile).is_file()
    slugs = {p.slug for p in previews}
    assert any(f"{rig.settings.public_base_url}/preview/{slug}/screenshot-desktop.png" in email.body for slug in slugs)

    async def no_browser(html: str, folder: Path) -> None:
        return None

    other = await new_campaign(rig.sf)
    plain = dataclasses.replace(rig.deps, screenshots=no_browser, screenshot_root=tmp_path / "other")
    assert (await run_campaign(rig.settings, rig.sf, other, deps=plain)).status == "COMPLETED"  # never required
    assert pipeline.default_deps().screenshots == "auto" and PipelineDeps().screenshots is False


class StaleAwareQueue(RecordingQueue):
    """A Redis-like queue: records which job ids the scheduler releases as left behind by a killed worker."""

    def __init__(self) -> None:
        super().__init__()
        self.released: list[str] = []

    async def release_stale(self, job_id: str) -> bool:
        self.released.append(job_id)
        return True


async def test_scheduler_resumes_a_campaign_whose_worker_died(
        settings: Settings, session_factory: async_sessionmaker[AsyncSession]) -> None:
    """Regression: ARQ kept a killed worker's in-progress marker for 6 h, so the campaign stalled. The scheduler now
    clears it, but only for a campaign whose run lease expired (a live run renews it every 30 s)."""
    dead = await seeded_campaign(session_factory)
    alive = await seeded_campaign(session_factory)
    idle = await seeded_campaign(session_factory)
    async with session_factory() as session:
        for campaign, until in ((dead, LIVE_NOW - timedelta(minutes=5)), (alive, LIVE_NOW + timedelta(seconds=90))):
            row = await session.get(Campaign, campaign.id)
            assert row is not None
            row.limits = {**(row.limits or {}), "_run": {"lease": {"owner": "w1", "until": until.isoformat()}}}
        await session.commit()
    queue = StaleAwareQueue()
    report = await run_tick(settings, session_factory, queue, now=LIVE_NOW)
    assert queue.released == [campaign_job_id(dead.id)] and report.stale_runs == 1
    assert {job_id for _, job_id, _ in queue.jobs} >= {campaign_job_id(c.id) for c in (dead, alive, idle)}
    # The in-process queue has no such marker: nothing to release, nothing breaks.
    assert (await run_tick(settings, session_factory, RecordingQueue(), now=LIVE_NOW)).stale_runs == 0


async def test_lead_rows_read_only_the_provenance_work_picking_needs(
        session_factory: async_sessionmaker[AsyncSession]) -> None:
    """Every scheduler tick reads a running campaign's lead rows: they carry the retry bookkeeping and the
    re-check flag, not the whole evidence trail (which made each tick re-read about 1.5 KB per lead)."""
    campaign = make_campaign()
    async with session_factory() as session:
        session.add(campaign)
        await session.flush()
        session.add(make_lead(campaign, 1, state=LeadState.PITCHED, provenance={
            "reverify": True, "pipeline": {"failures": 1, "retry_at": "2026-01-01T00:00:00+00:00"},
            "evidence": ["x" * 2000]}))
        session.add(make_lead(campaign, 2, state=LeadState.PITCHED, provenance={"evidence": ["y" * 2000]}))
        await session.commit()
        rows = {row.provenance.get("pipeline", {}).get("failures"): row
                for row in await pipeline.lead_rows(session, campaign.id)}
    flagged, plain = rows[1], rows[None]
    assert set(flagged.provenance) == {"reverify", "pipeline"} and bool(flagged.provenance["reverify"])
    assert flagged.pipeline["retry_at"] == "2026-01-01T00:00:00+00:00"
    assert plain.provenance == {}
    assert pipeline.needs_reverify(flagged.state, flagged.website_status, flagged.provenance)
    assert not pipeline.needs_reverify(plain.state, plain.website_status, plain.provenance)
