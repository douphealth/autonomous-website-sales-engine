"""Phase 7 autopilot and after-sale, fully offline.

The autonomy test drives the real scheduler tick (``run_tick``) with a fake clock: a fixture discovery adapter (two
fictional businesses per region, 555-01xx numbers, ``.invalid`` emails), the Phase 3 verifier against a loopback web
server with a scripted resolver and a mocked search API, and a recording job queue whose campaign jobs the test runs
like a worker would. Live channels are booby-trapped: building one fails the test.
"""
from __future__ import annotations

import dataclasses
import io
import json
import zipfile
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from datetime import timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from api.routes import orders as orders_routes
from tests.app.factories import make_campaign, make_lead
from tests.app.test_fulfilment import FakeHttp
from tests.app.test_phase3_support import FakeResolver, LocalWeb, make_client
from tests.app.test_phase5_support import LIVE_NOW, STRIPE_SECRET, live_settings, seed_lead
from tests.app.test_phase6_api import RecordingQueue, add_lead, add_message, lead_state, serve
from tests.app.test_phase6_api import _signed as signed
from wse.app import alerts, autopilot, pipeline
from wse.app.autopilot import AutopilotConfig, history_items, update_config
from wse.app.discovery.base import AdapterResult, DiscoveryRequest, RawBusiness
from wse.app.models import (
    AppEvent,
    AutopilotRun,
    BusinessLead,
    Campaign,
    CampaignStatus,
    Channel,
    ConversionEvent,
    ConversionKind,
    OutreachMessage,
    OutreachStatus,
    PreviewSite,
    Suppression,
    SuppressionKind,
    SystemState,
)
from wse.app.outreach import guards, orchestrator, pitch
from wse.app.outreach.aftersale import WELCOME_VARIANT, delivered_lead_ids
from wse.app.outreach.channels import OutboundMessage, SendResult
from wse.app.outreach.orchestrator import FOLLOWUP_AFTER_DAYS
from wse.app.pipeline import CAMPAIGN_RUN_JOB, PipelineDeps, run_campaign
from wse.app.scheduler import run_tick
from wse.app.settings import Settings
from wse.app.settings_store import effective_settings
from wse.app.states import LeadState, ReasonCode
from wse.app.verify.search import SerperSearch

REGIONS = ["-97.80,30.20,-97.60,30.40", "-97.80,30.40,-97.60,30.60", "-97.60,30.20,-97.40,30.40"]
T0 = LIVE_NOW  # Tuesday 10:00 in New York
ALERT_URL = "https://alerts.example.com/hook/fixture-topic"


# ------------------------------------------------------------------------------------------------ fixtures
@dataclass
class RegionAdapter:
    """Two fictional businesses per discovery call, placed inside the requested box (no network)."""

    name: str = "osm"
    calls: list[DiscoveryRequest] = field(default_factory=list)

    def enabled(self, settings: Settings) -> bool:
        return True

    async def discover(self, request: DiscoveryRequest) -> AdapterResult:
        self.calls.append(request)
        n = len(self.calls)
        min_lon, min_lat, max_lon, max_lat = request.bbox
        lat, lon = (min_lat + max_lat) / 2, (min_lon + max_lon) / 2
        common: dict[str, Any] = {"source": "osm", "category": "plumber", "city": "Austin", "region": "TX",
                                  "postcode": "78701", "country": "US", "operating_status": "open"}
        return AdapterResult(self.name, requests=1, businesses=[
            RawBusiness(source_id=f"node/{9100 + 2 * n}", name=f"Fixture Pipe Works {n}", street=f"{n}00 Example Ave",
                        lat=lat, lon=lon, phone=f"(512) 555-01{2 * n:02d}",
                        email=f"office@fixturepipeworks{n}.invalid", **common),
            RawBusiness(source_id=f"node/{9101 + 2 * n}", name=f"Sample Drain Co {n}", street=f"{n}10 Example Ave",
                        lat=lat + 0.001, lon=lon + 0.001, phone=f"(512) 555-01{2 * n + 1:02d}", **common),
        ])


@dataclass
class StableAdapter:
    """The same two fictional businesses on every call (a region whose listings did not change), placed inside the
    requested box; the first ``failures`` calls fail like a network outage."""

    name: str = "osm"
    failures: int = 0
    calls: list[DiscoveryRequest] = field(default_factory=list)

    def enabled(self, settings: Settings) -> bool:
        return True

    async def discover(self, request: DiscoveryRequest) -> AdapterResult:
        self.calls.append(request)
        if len(self.calls) <= self.failures:
            raise httpx.ConnectError("network is unreachable")
        min_lon, min_lat, max_lon, max_lat = request.bbox
        lat, lon = (min_lat + max_lat) / 2, (min_lon + max_lon) / 2
        common: dict[str, Any] = {"source": "osm", "category": "plumber", "city": "Austin", "region": "TX",
                                  "postcode": "78701", "country": "US", "operating_status": "open"}
        return AdapterResult(self.name, requests=1, businesses=[
            RawBusiness(source_id="node/9800", name="Steady Pipe Works", street="800 Example Ave", lat=lat, lon=lon,
                        phone="(512) 555-0180", email="office@steadypipeworks.invalid", **common),
            RawBusiness(source_id="node/9801", name="Constant Drain Co", street="810 Example Ave", lat=lat + 0.001,
                        lon=lon + 0.001, phone="(512) 555-0181", **common),
        ])


@dataclass
class FakeEmail:
    """A live email channel that records instead of sending (no provider is ever contacted)."""

    provider: str = "fake-live"
    channels: frozenset[Channel] = frozenset({Channel.EMAIL})
    cold_outreach: bool = True
    sent: list[str] = field(default_factory=list)

    async def send(self, message: OutboundMessage) -> SendResult:
        self.sent.append(message.to)
        return SendResult(self.provider, f"fake-{len(self.sent)}")


class CountingSearch:
    """A Serper-shaped search API (mocked transport) answering with directory pages only; counts its calls."""

    def __init__(self) -> None:
        self.calls = 0
        self.api = httpx.AsyncClient(transport=httpx.MockTransport(self._handle))
        self.provider = SerperSearch("serper-fixture-key", client=self.api)

    def _handle(self, request: httpx.Request) -> httpx.Response:
        self.calls += 1
        return httpx.Response(200, json={"organic": [{"title": "Yelp", "link": "https://www.yelp.com/biz/fixture"}]})


class AlertSink:
    """Captures alert POSTs (installed with :func:`wse.app.alerts.use_client`)."""

    def __init__(self) -> None:
        self.posts: list[tuple[str, dict[str, Any]]] = []
        self.client = httpx.AsyncClient(transport=httpx.MockTransport(self._handle))

    def _handle(self, request: httpx.Request) -> httpx.Response:
        self.posts.append((str(request.url), json.loads(request.content)))
        return httpx.Response(200, json={"ok": True})

    def kinds(self) -> list[str]:
        return [body["kind"] for _, body in self.posts]


@pytest.fixture
async def sink() -> AsyncIterator[AlertSink]:
    captured = AlertSink()
    previous = alerts.use_client(captured.client)
    yield captured
    await alerts.drain()
    alerts.use_client(previous)
    await captured.client.aclose()


@pytest.fixture
def no_live_channels(monkeypatch: pytest.MonkeyPatch) -> None:
    """Building a live sender fails the test: nothing may ever reach a provider here."""
    def refuse(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("a live channel was built")

    monkeypatch.setattr(pitch, "build_channels", refuse)
    monkeypatch.setattr(orchestrator, "build_channels", refuse)


@dataclass
class Engine:
    settings: Settings
    sf: async_sessionmaker[AsyncSession]
    deps: PipelineDeps
    queue: RecordingQueue
    data: Path
    adapter: RegionAdapter
    search: CountingSearch
    max_seen_running: int = 0

    async def tick(self, now: Any, settings: Settings | None = None) -> None:
        await run_tick(settings or self.settings, self.sf, self.queue, now=now, data_dir=self.data)
        self.max_seen_running = max(self.max_seen_running, len(await self.running()))
        await self.work(settings)

    async def work(self, settings: Settings | None = None) -> None:
        """Run the queued campaign jobs, as the worker would (with the dashboard values on top)."""
        while True:
            pending = {jid: kw for name, jid, kw in self.queue.jobs
                       if name == CAMPAIGN_RUN_JOB and jid in self.queue.active}
            if not pending:
                return
            for jid, kw in pending.items():
                self.queue.active.discard(jid)
                effective = await effective_settings(self.sf, settings or self.settings, data_dir=self.data)
                await run_campaign(effective, self.sf, kw["campaign_id"], deps=self.deps)

    async def running(self) -> list[str]:
        async with self.sf() as session:
            return await autopilot.running_ids(session)

    async def started_regions(self) -> list[str]:
        async with self.sf() as session:
            return list(await session.scalars(select(AutopilotRun.region).order_by(AutopilotRun.started_at)))

    async def history(self) -> list[dict[str, Any]]:
        async with self.sf() as session:
            return list(reversed(await history_items(session, 200)))


@pytest.fixture
async def engine_rig(settings: Settings, session_factory: async_sessionmaker[AsyncSession], app_env: Path,
                     no_live_channels: None) -> AsyncIterator[Engine]:
    web = LocalWeb()
    await web.start()
    search = CountingSearch()
    adapter = RegionAdapter()
    try:
        async with search.api, make_client(settings, web, FakeResolver()) as verifier:
            deps = PipelineDeps(adapters=[adapter], verify_client=verifier, search=search.provider, domain_index=None)
            yield Engine(settings, session_factory, deps, RecordingQueue(), app_env, adapter, search)
    finally:
        await web.stop()


async def configure(sf: async_sessionmaker[AsyncSession], **over: Any) -> AutopilotConfig:
    values: dict[str, Any] = {"enabled": True, "regions": list(REGIONS), "professions": ["plumber"],
                              "max_running": 1, "daily_new_campaigns": 2, "refresh_days": 7, "auto_approve": True,
                              "paid_budget_usd_per_day": 5.0, "max_leads_per_campaign": 20}
    values.update(over)
    return await update_config(sf, values, now=T0 - timedelta(minutes=5))


async def messages(sf: async_sessionmaker[AsyncSession]) -> list[OutreachMessage]:
    async with sf() as session:
        return list(await session.scalars(select(OutreachMessage)))


# ------------------------------------------------------------------------------------------------ autonomy
async def test_autopilot_runs_end_to_end_with_a_fake_clock(engine_rig: Engine, sink: AlertSink,
                                                           monkeypatch: pytest.MonkeyPatch) -> None:
    rig = engine_rig
    await configure(rig.sf)

    # Day 0: the first pair starts, completes, is pitched (practice mode) and the second pair starts.
    await rig.tick(T0)
    assert await rig.started_regions() == REGIONS[:1]
    await rig.tick(T0 + timedelta(minutes=1))
    assert await rig.started_regions() == REGIONS[:2]
    await rig.tick(T0 + timedelta(minutes=2))
    assert await rig.started_regions() == REGIONS[:2]  # today's limit of two new campaigns is reached
    async with rig.sf() as session:
        status = (await autopilot.describe(session, rig.settings, now=T0 + timedelta(minutes=3)))["status"]
    assert status["state"] == "waiting" and "limit of 2" in status["message"]
    assert status["next_run_at"] == T0.replace(hour=0, minute=0) + timedelta(days=1)
    assert status["today"]["campaigns_started"] == 2 and status["today"]["messages_sent"] == 0

    sent = await messages(rig.sf)
    assert sent and all(m.dry_run for m in sent)
    assert {m.status for m in sent if m.channel == Channel.EMAIL} == {OutreachStatus.SENT_DRY_RUN}
    assert all(m.status != OutreachStatus.SENT for m in sent)
    assert rig.search.calls > 0  # within the paid budget, web search confirms the "no website" claims

    # Day 1: a tick crashes inside the start transaction: nothing of it is kept, and the next tick starts the pair once.
    t1 = T0 + timedelta(days=1)
    real_create = getattr(autopilot, "create_campaign")  # noqa: B009 - the name the autopilot module calls

    async def crash(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("simulated crash mid-tick")

    monkeypatch.setattr(autopilot, "create_campaign", crash)
    await rig.tick(t1)
    assert await rig.started_regions() == REGIONS[:2]
    monkeypatch.setattr(autopilot, "create_campaign", real_create)

    # The process dies between committing a start and enqueueing it: the scheduler resumes the campaign later.
    real_enqueue = getattr(autopilot, "enqueue_campaign")  # noqa: B009

    async def lost(*args: Any, **kwargs: Any) -> bool:
        raise ConnectionError("simulated queue outage")

    monkeypatch.setattr(autopilot, "enqueue_campaign", lost)
    await rig.tick(t1 + timedelta(minutes=1))
    monkeypatch.setattr(autopilot, "enqueue_campaign", real_enqueue)
    assert await rig.started_regions() == REGIONS
    assert len(await rig.running()) == 1  # created, not lost
    await rig.tick(t1 + timedelta(minutes=2))  # resumes it (no second campaign for the pair: max_running)
    await rig.tick(t1 + timedelta(minutes=3))  # pitches it; nothing else is due until day 7
    assert await rig.started_regions() == REGIONS
    async with rig.sf() as session:
        status = (await autopilot.describe(session, rig.settings, now=t1 + timedelta(minutes=4)))["status"]
        assert await session.scalar(select(func.count()).select_from(Campaign)) == 3
    assert status["state"] == "waiting" and status["next_run_at"] == T0 + timedelta(days=7)

    # Day 8: a crashed process left its lease behind; ticks wait until it expires, then the oldest pairs re-run.
    t8 = T0 + timedelta(days=8)
    async with rig.sf() as session:
        await session.execute(update(SystemState).where(SystemState.key == autopilot.RUNTIME_KEY).values(
            value={"lease_owner": "dead-worker", "lease_until": (t8 + timedelta(minutes=10)).isoformat()},
            version=SystemState.version + 1))
        await session.commit()
    await rig.tick(t8)
    assert await rig.started_regions() == REGIONS
    await rig.tick(t8 + timedelta(minutes=11))
    await rig.tick(t8 + timedelta(minutes=12))
    assert await rig.started_regions() == [*REGIONS, REGIONS[0], REGIONS[1]]  # refresh_days: oldest first
    assert rig.max_seen_running <= 1

    # Live is wanted (DRY_RUN off in the environment) but blocked: pitches are rehearsed, nothing goes out live.
    live_wanted = dataclasses.replace(rig.settings, dry_run=False, alert_webhook_url=ALERT_URL)
    await rig.tick(t8 + timedelta(minutes=13), live_wanted)
    await rig.tick(t8 + timedelta(minutes=14), live_wanted)
    await alerts.drain()
    everything = await messages(rig.sf)
    assert everything and all(m.dry_run for m in everything) and all(m.status != OutreachStatus.SENT
                                                                    for m in everything)
    assert sink.kinds().count("autopilot_blocked") == 1  # told once, not on every tick

    history = await rig.history()
    kinds = [h["kind"] for h in history]
    assert kinds[0] == "resumed" and kinds.count("started") == 5 and kinds.count("completed") == 5
    assert kinds.count("pitched") == 4 and "blocked" in kinds
    assert any(h["kind"] == "blocked" and "Rehearsed" in h["message"] for h in history)
    async with rig.sf() as session:
        outcomes = {cid: outcome or "" for cid, outcome in
                    (await session.execute(select(AutopilotRun.campaign_id, AutopilotRun.outcome))).all()}
        errors = list(await session.scalars(select(AppEvent.message).where(AppEvent.source == "error")))
        campaigns = list(await session.scalars(select(Campaign)))
    # Practice-mode pitches are "rehearsed" (pitched again, live, once the owner goes live); live was wanted but
    # blocked for the last one.
    assert sorted(outcomes.values()) == ["blocked", "rehearsed", "rehearsed", "rehearsed", "rehearsed"]
    assert any("autopilot start failed (RuntimeError)" in e for e in errors)
    assert all(c.dry_run and c.name.endswith("(autopilot)") and c.limits["max_leads"] == 20 for c in campaigns)
    assert all(c.limits["_autopilot"]["paid"] is True and "sources" not in c.limits for c in campaigns)
    # Regression: every event of one tick shared the tick's clock and sorted by a random id, so "finished" could be
    # listed after "pitched". Per campaign the history reads started, finished, then pitched (or blocked).
    for campaign in campaigns:
        order = [h["kind"] for h in history if h["campaign_id"] == campaign.id]
        assert order[:2] == ["started", "completed"] and order[2] in ("pitched", "blocked"), order


async def test_without_a_paid_budget_autopilot_spends_nothing(engine_rig: Engine,
                                                              monkeypatch: pytest.MonkeyPatch) -> None:
    rig = engine_rig
    rig.settings = dataclasses.replace(rig.settings, hunter_api_key="hunter-fixture-key",
                                       google_places_api_key="places-fixture-key", brave_api_key="brave-fixture-key")
    run_settings: list[Settings] = []
    real_discover = getattr(pipeline, "_discover")  # noqa: B009 - the step every campaign run starts with

    async def spy(run: Any, campaign_settings: Settings) -> bool:
        run_settings.append(run.settings)  # what verification, enrichment and queueing of this run use
        return bool(await real_discover(run, campaign_settings))

    monkeypatch.setattr(pipeline, "_discover", spy)
    await configure(rig.sf, paid_budget_usd_per_day=0, regions=REGIONS[:1])
    await rig.tick(T0)
    async with rig.sf() as session:
        campaign = await session.scalar(select(Campaign))
        assert campaign is not None and campaign.status == CampaignStatus.COMPLETED
    assert campaign.limits["sources"] == ["osm", "overture"] and campaign.limits["_autopilot"]["paid"] is False
    assert rig.search.calls == 0  # web search (Brave/Serper) is a paid lookup: not used without a budget
    # Regression: Hunter (billed per lookup) was still used with a $0 budget: no step of the run gets a paid key.
    assert run_settings and all((s.hunter_api_key, s.brave_api_key, s.google_places_api_key) == (None, None, None)
                                for s in run_settings)


async def test_budget_is_rechecked_on_every_run(settings: Settings,
                                                session_factory: async_sessionmaker[AsyncSession]) -> None:
    await configure(session_factory, paid_budget_usd_per_day=0.01, regions=REGIONS[:1])
    async with session_factory() as session:
        assert await autopilot.paid_lookups_allowed(session, now=T0) is True
        campaign = make_campaign(limits={"max_leads": 5, "_autopilot": {"paid": True},
                                         "_run": {"discovery": {"ok": True, "cost_usd": 0.02, "at": T0.isoformat()}}})
        session.add(campaign)
        await session.flush()
        session.add(AutopilotRun(campaign_id=campaign.id, region="x", region_key="x", profession="plumber",
                                 started_at=T0))
        await session.commit()
        assert await autopilot.paid_cost_today(session, T0) == pytest.approx(0.02)
        assert await autopilot.paid_lookups_allowed(session, now=T0) is False
        assert await autopilot.paid_lookups_allowed(session, now=T0 + timedelta(days=1)) is True
    stripped = autopilot.without_paid(dataclasses.replace(settings, brave_api_key="b", serper_api_key="s",
                                                          google_places_api_key="g", hunter_api_key="h",
                                                          anthropic_api_key="a"))
    assert (stripped.brave_api_key, stripped.serper_api_key, stripped.google_places_api_key,
            stripped.hunter_api_key) == (None, None, None, None)
    assert stripped.anthropic_api_key == "a"  # AI copywriting is outside the budget (documented)


def use_adapter(rig: Engine, adapter: StableAdapter) -> None:
    rig.deps = dataclasses.replace(rig.deps, adapters=[adapter])


async def run_outcomes(sf: async_sessionmaker[AsyncSession]) -> list[tuple[str, str | None, bool]]:
    """(campaign status, autopilot outcome, campaign dry_run) in start order."""
    async with sf() as session:
        rows = (await session.execute(
            select(Campaign.status, AutopilotRun.outcome, Campaign.dry_run)
            .join(Campaign, Campaign.id == AutopilotRun.campaign_id).order_by(AutopilotRun.started_at))).all()
    return [(CampaignStatus(status).value, outcome, bool(dry)) for status, outcome, dry in rows]


async def test_businesses_found_in_practice_mode_are_contacted_once_live(engine_rig: Engine,
                                                                         monkeypatch: pytest.MonkeyPatch) -> None:
    """Regression: a practice-mode pitch ended as "pitched", so after going live nobody it found was ever emailed;
    later campaigns stayed dry runs and a refresh disqualified every known business as a DUPLICATE."""
    rig = engine_rig
    adapter = StableAdapter()
    use_adapter(rig, adapter)
    await configure(rig.sf, regions=REGIONS[:1], refresh_days=7)
    await rig.tick(T0)  # found and built
    await rig.tick(T0 + timedelta(minutes=1))  # rehearsed in practice mode
    assert await run_outcomes(rig.sf) == [("COMPLETED", "rehearsed", True)]
    rehearsed = await messages(rig.sf)
    assert rehearsed and all(m.dry_run for m in rehearsed)
    searches, previews = rig.search.calls, await preview_count(rig.sf)
    assert searches > 0 and previews == 2

    # The owner finishes Setup and switches practice mode off: the rehearsed campaign is pitched for real.
    fake = FakeEmail()
    monkeypatch.setattr(pitch, "build_channels", lambda *a, **k: {Channel.EMAIL: fake})
    monkeypatch.setattr(orchestrator, "build_channels", lambda *a, **k: {Channel.EMAIL: fake})
    # The fixture addresses are .invalid, which live sending refuses; the fake channel only records them.
    monkeypatch.setattr(guards, "is_reserved_destination", lambda address, channel: False)
    live = live_settings(rig.settings, require_approval=True)
    await rig.tick(T0 + timedelta(minutes=2), live)
    # The practice backlog is queued live but never sent on its own, even with auto-approve: the owner approves it.
    assert fake.sent == []
    assert await run_outcomes(rig.sf) == [("COMPLETED", "pitched", False)]
    history = await rig.history()
    assert any("You are live: the businesses of 1 campaign rehearsed" in h["message"] for h in history)
    async with rig.sf() as session:
        backlog = list(await session.scalars(select(OutreachMessage.id).where(
            OutreachMessage.error == orchestrator.PRACTICE_BACKLOG, OutreachMessage.dry_run.is_(False))))
        assert len(backlog) == 1
        assert await orchestrator.approve(session, backlog) == 1
        await session.commit()
    await rig.tick(T0 + timedelta(minutes=2, seconds=30), live)
    assert fake.sent == ["office@steadypipeworks.invalid"]
    await rig.tick(T0 + timedelta(minutes=3), live)  # nothing is pitched twice
    assert fake.sent == ["office@steadypipeworks.invalid"]

    # The refresh a week later is a live campaign and skips the businesses it already knows: nothing is verified,
    # rebuilt or disqualified as a duplicate, and the known business keeps its live conversation.
    await rig.tick(T0 + timedelta(days=8), live)
    await rig.tick(T0 + timedelta(days=8, minutes=1), live)
    assert await run_outcomes(rig.sf) == [("COMPLETED", "pitched", False), ("COMPLETED", "pitched", False)]
    assert rig.search.calls == searches and await preview_count(rig.sf) == previews
    async with rig.sf() as session:
        leads = list(await session.scalars(select(BusinessLead)))
        refresh = (await session.scalars(select(Campaign).order_by(Campaign.created_at.desc()))).first()
    assert len(leads) == 2 and not any(lead.reason_code == ReasonCode.DUPLICATE for lead in leads)
    assert refresh is not None and refresh.limits["_run"]["discovery"]["known"] == 2
    live_messages = [m for m in await messages(rig.sf) if not m.dry_run and m.channel == Channel.EMAIL]
    assert {m.status for m in live_messages} == {OutreachStatus.SENT}
    assert sorted(m.touch for m in live_messages) == [1, 2]  # the follow-up was approved and sent by itself


async def preview_count(sf: async_sessionmaker[AsyncSession]) -> int:
    async with sf() as session:
        return int(await session.scalar(select(func.count()).select_from(PreviewSite)) or 0)


async def test_a_failed_search_is_retried_within_hours(engine_rig: Engine) -> None:
    """Regression: a few minutes of network outage failed the campaign and parked the pair for refresh_days."""
    rig = engine_rig
    adapter = StableAdapter(failures=3)
    use_adapter(rig, adapter)
    await configure(rig.sf, regions=REGIONS[:1], refresh_days=30)
    for minute in range(4):
        await rig.tick(T0 + timedelta(minutes=minute))
    assert await run_outcomes(rig.sf) == [("FAILED", "failed", True)]
    async with rig.sf() as session:
        doc = await autopilot.describe(session, rig.settings, now=T0 + timedelta(minutes=5))
    assert doc["queue"][0]["next_due_at"] == T0 + autopilot.RETRY_AFTER[0]
    assert doc["status"]["state"] == "waiting" and "failed" in doc["status"]["message"]
    assert "tried again" in doc["status"]["message"]
    await rig.tick(T0 + timedelta(minutes=50))
    assert len(await run_outcomes(rig.sf)) == 1  # not before the retry delay
    await rig.tick(T0 + timedelta(hours=1, minutes=1))
    await rig.tick(T0 + timedelta(hours=1, minutes=2))
    assert [o[:2] for o in await run_outcomes(rig.sf)] == [("FAILED", "failed"), ("COMPLETED", "rehearsed")]
    history = await rig.history()
    assert any(h["kind"] == "started" and "after the last one failed" in h["message"] for h in history)


async def test_a_resumed_campaign_is_pitched_and_approved(engine_rig: Engine) -> None:
    """Regression: an autopilot campaign the owner resumed after a failure was never pitched or auto-approved."""
    rig = engine_rig
    use_adapter(rig, StableAdapter(failures=3))
    await configure(rig.sf, regions=REGIONS[:1])
    for minute in range(4):
        await rig.tick(T0 + timedelta(minutes=minute))
    [(status, outcome, _)] = await run_outcomes(rig.sf)
    assert (status, outcome) == ("FAILED", "failed")
    async with rig.sf() as session:
        campaign_id = (await session.scalars(select(Campaign.id))).one()
        assert await pipeline.resume_campaign(session, campaign_id)  # the owner presses Resume
        await session.commit()
    await rig.tick(T0 + timedelta(minutes=5))  # runs it to completion
    await rig.tick(T0 + timedelta(minutes=6))  # pitches it
    assert await run_outcomes(rig.sf) == [("COMPLETED", "rehearsed", True)]
    emails = [m for m in await messages(rig.sf) if m.channel == Channel.EMAIL]
    assert emails and {m.status for m in emails} == {OutreachStatus.SENT_DRY_RUN}  # auto-approved, not waiting
    kinds = [h["kind"] for h in await rig.history() if h["campaign_id"] == campaign_id]
    assert kinds == ["started", "failed", "completed", "pitched"]


async def test_follow_ups_are_approved_when_auto_approve_is_on(engine_rig: Engine) -> None:
    """Regression: "approve messages automatically" covered first touches only; every follow-up waited."""
    rig = engine_rig
    use_adapter(rig, StableAdapter())
    await configure(rig.sf, regions=REGIONS[:1], refresh_days=30)
    await rig.tick(T0)
    await rig.tick(T0 + timedelta(minutes=1))  # pitched (practice mode), first touches approved by the pitch
    await update_config(rig.sf, {"auto_approve": False}, now=T0 + timedelta(days=1))
    followup_day = T0 + timedelta(days=FOLLOWUP_AFTER_DAYS + 2)  # a Monday, inside the send window
    await rig.tick(followup_day)
    second = [m for m in await messages(rig.sf) if m.touch == 2]
    assert [m.status for m in second] == [OutreachStatus.QUEUED]  # auto-approve off: it waits for the owner
    await update_config(rig.sf, {"auto_approve": True}, now=followup_day)
    await rig.tick(followup_day + timedelta(minutes=1))
    second = [m for m in await messages(rig.sf) if m.touch == 2]
    assert [m.status for m in second] == [OutreachStatus.SENT_DRY_RUN] and second[0].dry_run


async def test_a_customer_of_a_cancelled_campaign_still_gets_the_welcome_email(
        settings: Settings, session_factory: async_sessionmaker[AsyncSession], tmp_path: Path,
        no_live_channels: None) -> None:
    """Regression: the scheduler skipped every message of a CANCELLED campaign, the welcome email included."""
    configured = dataclasses.replace(settings, stripe_webhook_secret=STRIPE_SECRET, require_approval=False)
    async with serve(configured, session_factory, tmp_path) as api:
        campaign = make_campaign(status=CampaignStatus.COMPLETED)
        async with api.sf() as session:
            session.add(campaign)
            await session.commit()
        lead = await add_lead(api.sf, campaign, 1, state=LeadState.PITCHED)
        other = await add_lead(api.sf, campaign, 2, state=LeadState.PITCHED)
        pitch_left = await add_message(api.sf, other, touch=2, status=OutreachStatus.APPROVED,
                                       body="unsubscribe commercial message", idempotency_key="fixture:other")
        assert (await api.client.post(f"/api/campaigns/{campaign.id}/cancel")).json()["status"] == "CANCELLED"
        raw, headers = signed(checkout_event(lead.slug, "evt_cancelled_campaign"), STRIPE_SECRET, "Stripe-Signature")
        assert (await api.client.post("/api/webhooks/stripe", content=raw, headers=headers)).json()["status"] == "paid"
        await run_tick(configured, api.sf, RecordingQueue(), now=LIVE_NOW, data_dir=tmp_path)
        async with api.sf() as session:
            welcome = await session.scalar(select(OutreachMessage).where(OutreachMessage.variant == WELCOME_VARIANT))
            left = await session.get(OutreachMessage, pitch_left.id)
        assert welcome is not None and welcome.status == OutreachStatus.SENT_DRY_RUN
        assert left is not None and left.status == OutreachStatus.APPROVED and left.sent_at is None  # still stopped


# ------------------------------------------------------------------------------------------------ API
async def test_autopilot_api_validation_and_run_now(settings: Settings,
                                                    session_factory: async_sessionmaker[AsyncSession],
                                                    tmp_path: Path) -> None:
    async with serve(settings, session_factory, tmp_path) as api:
        doc = (await api.client.get("/api/autopilot")).json()
        assert {k: doc[k] for k in ("enabled", "regions", "professions", "max_leads_per_campaign", "max_running",
                                    "daily_new_campaigns", "refresh_days", "pitch_after_complete", "auto_approve",
                                    "paid_budget_usd_per_day")} == {
            "enabled": False, "regions": [], "professions": [], "max_leads_per_campaign": 60, "max_running": 1,
            "daily_new_campaigns": 3, "refresh_days": 30, "pitch_after_complete": True, "auto_approve": False,
            "paid_budget_usd_per_day": 0.0}
        assert doc["status"]["state"] == "off" and doc["queue"] == [] and doc["history"] == []
        assert set(doc["status"]["today"]) == {"campaigns_started", "leads_found", "previews_built",
                                               "messages_sent", "messages_sent_dry_run", "cost_usd"}

        bad: list[dict[str, Any]] = [{"professions": ["astronaut"]}, {"professions": ["Plumbers"]},
                                     {"regions": ["   "]}, {"regions": ["x" * 121]}, {"regions": ["12.5"]},
                                     {"regions": ["Austin, TX"] * 51}, {"max_running": 4}, {"max_running": 0},
                                     {"daily_new_campaigns": 21}, {"refresh_days": 181}, {"enabled": "yes"},
                                     {"paid_budget_usd_per_day": -1}, {"max_leads_per_campaign": 1.5},
                                     {"unknown": 1}]
        for body in bad:
            response = await api.client.patch("/api/autopilot", json=body)
            assert response.status_code == 422, (body, response.text)
            assert response.json()["detail"][0]["loc"][0] == "body"

        updated = await api.client.patch("/api/autopilot", json={
            "regions": ["  Austin,   TX ", "austin, tx", "78701"], "professions": ["plumber", "electrician", "plumber"],
            "daily_new_campaigns": 5, "paid_budget_usd_per_day": 2})
        assert updated.status_code == 200, updated.text
        body = updated.json()
        assert body["regions"] == ["Austin, TX", "78701"] and body["professions"] == ["plumber", "electrician"]
        assert body["paid_budget_usd_per_day"] == 2.0 and body["enabled"] is False
        assert [(q["region"], q["profession"], q["profession_label"]) for q in body["queue"]] == [
            ("Austin, TX", "plumber", "Plumber"), ("Austin, TX", "electrician", "Electrician"),
            ("78701", "plumber", "Plumber"), ("78701", "electrician", "Electrician")]
        assert all(q["last_run_at"] is None and q["next_due_at"] is not None for q in body["queue"])

        on = (await api.client.patch("/api/autopilot", json={"enabled": True})).json()
        assert on["status"]["state"] == "idle" and on["history"][0]["kind"] == "resumed"

        started = await api.client.post("/api/autopilot/run-now")
        assert started.status_code == 200
        result = started.json()
        assert len(result["started"]) == 1 and "Started 1 campaign" in result["message"]  # max_running is 1
        assert [job[0] for job in api.queue.jobs] == [CAMPAIGN_RUN_JOB]
        again = (await api.client.post("/api/autopilot/run-now")).json()
        assert again["started"] == [] and "already running" in again["message"]
        doc = (await api.client.get("/api/autopilot")).json()
        assert doc["status"]["state"] == "running" and doc["status"]["running_campaign_ids"] == result["started"]
        first = next(q for q in doc["queue"] if (q["region"], q["profession"]) == ("Austin, TX", "plumber"))
        assert first["last_campaign_id"] == result["started"][0] and first["last_status"] == "CREATED"
        assert doc["queue"][-1] == first  # a running pair is listed last
        created = (await api.client.get(f"/api/campaigns/{result['started'][0]}")).json()
        assert created["dry_run"] is True and created["limits"] == {"max_leads": 60}  # "_autopilot" stays hidden

        off = (await api.client.patch("/api/autopilot", json={"enabled": False})).json()
        assert off["status"]["state"] == "off" and off["history"][0]["kind"] == "paused"
        async with session_factory() as session:
            audit = list(await session.scalars(select(AppEvent).where(AppEvent.source == "audit")))
        assert {tuple(a.keys) for a in audit} >= {("enabled",)}


# ------------------------------------------------------------------------------------------------ after a sale
def checkout_event(slug: str, event_id: str = "evt_fixture_paid") -> dict[str, Any]:
    return {"id": event_id, "type": "checkout.session.completed", "livemode": True,
            "data": {"object": {"id": "cs_live_fixture", "payment_status": "paid", "client_reference_id": slug,
                                "amount_total": 49900, "currency": "usd",
                                "customer_details": {"email": "billing@example-customer.invalid"}}}}


async def test_after_a_sale(settings: Settings, session_factory: async_sessionmaker[AsyncSession], tmp_path: Path,
                            sink: AlertSink, no_live_channels: None, monkeypatch: pytest.MonkeyPatch) -> None:
    configured = dataclasses.replace(settings, stripe_webhook_secret=STRIPE_SECRET, alert_webhook_url=ALERT_URL,
                                     operator_business_name="Fixture Web Studio")
    async with serve(configured, session_factory, tmp_path) as api:
        campaign = make_campaign(status=CampaignStatus.COMPLETED)
        async with api.sf() as session:
            session.add(campaign)
            await session.commit()
        lead = await add_lead(api.sf, campaign, 1, state=LeadState.PITCHED)
        follow_up = await add_message(api.sf, lead, touch=2, status=OutreachStatus.APPROVED)
        raw, headers = signed(checkout_event(lead.slug), STRIPE_SECRET, "Stripe-Signature")

        paid = await api.client.post("/api/webhooks/stripe", content=raw, headers=headers)
        assert paid.json() == {"received": True, "status": "paid"}
        assert await lead_state(api.sf, lead.id) == (LeadState.CLOSED, ReasonCode.PAID)
        async with api.sf() as session:
            stored = await session.get(OutreachMessage, follow_up.id)
            welcome = list(await session.scalars(select(OutreachMessage).where(
                OutreachMessage.variant == WELCOME_VARIANT)))
            assert await delivered_lead_ids(session) == set()
        assert stored is not None and stored.status == OutreachStatus.CANCELLED  # the pitch stops
        assert len(welcome) == 1
        message = welcome[0]
        assert message.status == OutreachStatus.QUEUED and message.dry_run is True  # approval and dry run apply
        assert message.to_address == lead.email and message.subject == "Your new website: next steps"
        assert "domain" in message.body and "Thank you for your payment" in message.body
        assert "unsubscribe" in message.body.lower() and "100 Example" not in message.body
        await alerts.drain()
        assert sink.kinds() == ["payment"]
        payment_alert = sink.posts[0][1]
        assert set(payment_alert) == {"title", "message", "text", "content", "kind", "url", "allowed_mentions"}
        assert "Example Plumbing 1 paid 499.00 USD" in payment_alert["message"]
        assert payment_alert["text"].endswith(payment_alert["message"])

        attention = await api.client.get("/api/attention")
        if attention.status_code == 200:  # the insights routes list the open "deliver their website" item
            kinds = [(i["kind"], i["lead_id"]) for i in attention.json()["items"]]
            assert ("new_customer", lead.id) in kinds

        replay = await api.client.post("/api/webhooks/stripe", content=raw, headers=headers)
        assert replay.json()["status"] == "duplicate"
        await alerts.drain()
        assert sink.kinds() == ["payment"]
        async with api.sf() as session:
            assert await session.scalar(select(func.count()).select_from(OutreachMessage).where(
                OutreachMessage.variant == WELCOME_VARIANT)) == 1

        # Once approved, the scheduler sends it like any message (a dry run here); the customer stays CLOSED.
        approved = await api.client.post("/api/messages/approve", json={"ids": [message.id]})
        assert approved.json() == {"approved": 1}
        await run_tick(configured, api.sf, RecordingQueue(), now=LIVE_NOW, data_dir=tmp_path)
        async with api.sf() as session:
            sent = await session.get(OutreachMessage, message.id, populate_existing=True)
        assert sent is not None and sent.status == OutreachStatus.SENT_DRY_RUN
        assert await lead_state(api.sf, lead.id) == (LeadState.CLOSED, ReasonCode.PAID)

        # "Delivered" is never just a click: the order's steps, the final site and a check of the live site come first.
        refused = await api.client.post(f"/api/leads/{lead.id}/delivered")
        assert refused.status_code == 409 and "live site" in refused.json()["detail"]
        order = (await api.client.get(f"/api/leads/{lead.id}/order")).json()
        assert (order["stage"], order["next"], order["amount_cents"]) == ("PAID", "OWNERSHIP_VERIFIED", 49900)
        early = await api.client.post(f"/api/leads/{lead.id}/order/final-site")
        assert early.status_code == 409
        for step in ({"stage": "OWNERSHIP_VERIFIED", "method": "listed_phone_call",
                      "note": "Called the listed number and spoke to the owner"},
                     {"stage": "FACTS_APPROVED", "reference": "their reply of 12 Dec",
                      "note": "Hours and services confirmed"}):
            stepped = await api.client.post(f"/api/leads/{lead.id}/order/steps", json=step)
            assert stepped.status_code == 200, stepped.text
        built = await api.client.post(f"/api/leads/{lead.id}/order/final-site")
        assert built.status_code == 200 and built.json()["stage"] == "SITE_BUILT"
        package = await api.client.get(f"/api/leads/{lead.id}/order/package")
        assert package.status_code == 200 and package.headers["content-type"] == "application/zip"
        with zipfile.ZipFile(io.BytesIO(package.content)) as archive:
            final_html = archive.read("index.html").decode()
        assert "unofficial" not in final_html.lower()
        monkeypatch.setattr(orders_routes, "delivery_http", lambda _settings: FakeHttp("<html>parked domain</html>"))
        missing = await api.client.post(f"/api/leads/{lead.id}/order/verify-delivery",
                                        json={"url": "https://customer-plumbing.com/"})
        assert missing.status_code == 422 and "Not delivered yet" in missing.json()["detail"]
        monkeypatch.setattr(orders_routes, "delivery_http", lambda _settings: FakeHttp(final_html))
        verified = await api.client.post(f"/api/leads/{lead.id}/order/verify-delivery",
                                         json={"url": "https://customer-plumbing.com/"})
        assert verified.status_code == 200 and verified.json()["stage"] == "DELIVERED"
        for _ in range(2):  # idempotent
            done = await api.client.post(f"/api/leads/{lead.id}/delivered", json={"note": "Live on their domain"})
            assert done.status_code == 200 and done.json() == {"ok": True}
        assert (await api.client.post(f"/api/leads/{lead.id}/delivered")).json() == {"ok": True}
        assert (await api.client.post("/api/leads/" + "0" * 32 + "/delivered")).status_code == 404
        async with api.sf() as session:
            assert await delivered_lead_ids(session) == {lead.id}
            assert await session.scalar(select(func.count()).select_from(ConversionEvent).where(
                ConversionEvent.kind == ConversionKind.DELIVERED)) == 1
        attention = await api.client.get("/api/attention")
        if attention.status_code == 200:
            assert ("new_customer", lead.id) not in [(i["kind"], i["lead_id"]) for i in attention.json()["items"]]


async def test_welcome_uses_the_checkout_email_and_respects_suppression(
        settings: Settings, session_factory: async_sessionmaker[AsyncSession], tmp_path: Path) -> None:
    configured = dataclasses.replace(settings, stripe_webhook_secret=STRIPE_SECRET)
    async with serve(configured, session_factory, tmp_path) as api:
        campaign = make_campaign(status=CampaignStatus.COMPLETED)
        async with api.sf() as session:
            session.add(campaign)
            await session.commit()
        phone_only = await add_lead(api.sf, campaign, 1, state=LeadState.PITCHED, email=None)
        raw, headers = signed(checkout_event(phone_only.slug, "evt_phone_only"), STRIPE_SECRET, "Stripe-Signature")
        assert (await api.client.post("/api/webhooks/stripe", content=raw, headers=headers)).json()["status"] == "paid"
        async with api.sf() as session:
            welcome = await session.scalar(select(OutreachMessage).where(OutreachMessage.lead_id == phone_only.id))
        assert welcome is not None and welcome.to_address == "billing@example-customer.invalid"


async def test_welcome_is_never_sent_to_someone_who_did_not_pay(
        settings: Settings, session_factory: async_sessionmaker[AsyncSession]) -> None:
    campaign = make_campaign(status=CampaignStatus.COMPLETED)
    async with session_factory() as session:
        session.add(campaign)
        await session.commit()
    lead = await add_lead(session_factory, campaign, 1, state=LeadState.PITCHED)
    await add_message(session_factory, lead, variant=WELCOME_VARIANT, status=OutreachStatus.APPROVED,
                      idempotency_key=f"welcome:{lead.id}", body="unsubscribe commercial message")
    async with session_factory() as session:
        report = await orchestrator.send_due(session, settings, now=LIVE_NOW)
        stored = await session.scalar(select(OutreachMessage).where(OutreachMessage.lead_id == lead.id))
    assert report.cancelled == 1 and stored is not None and stored.error == "not_a_customer"
    async with session_factory() as session:
        lead_now = await session.get(BusinessLead, lead.id)
    assert lead_now is not None and lead_now.state == LeadState.PITCHED


# ------------------------------------------------------------------------------------------- replies handled by hand
async def replied_lead(sf: async_sessionmaker[AsyncSession], campaign: Campaign, i: int, text: str) -> BusinessLead:
    lead = await add_lead(sf, campaign, i, state=LeadState.REPLIED, history=(LeadState.PITCHED,))
    await add_message(sf, lead, status=OutreachStatus.SENT_DRY_RUN, idempotency_key=f"fixture:reply:{i}")
    async with sf() as session:
        session.add(ConversionEvent(lead_id=lead.id, campaign_id=campaign.id, kind=ConversionKind.REPLY,
                                    source="reply_webhook", intent="INTERESTED", external_id=f"reply-fixture-{i}",
                                    payload={"text": text}))
        await session.commit()
    return lead


async def test_replies_can_be_read_and_closed_from_the_dashboard(
        settings: Settings, session_factory: async_sessionmaker[AsyncSession], tmp_path: Path) -> None:
    """Regression: a "Reply from X" inbox item could never be cleared (REPLIED only left through a Stripe payment)
    and the lead page did not show what the prospect wrote."""
    async with serve(settings, session_factory, tmp_path) as api:
        campaign = make_campaign(status=CampaignStatus.COMPLETED)
        async with api.sf() as session:
            session.add(campaign)
            await session.commit()
        answered = await replied_lead(api.sf, campaign, 1, "Yes please,\n  how much would it cost?")
        won = await replied_lead(api.sf, campaign, 2, "Let's do it, I'll send a check.")
        declined = await replied_lead(api.sf, campaign, 3, "No thanks.")
        detail = (await api.client.get(f"/api/leads/{answered.id}")).json()
        assert detail["conversions"][0]["text"] == "Yes please, how much would it cost?"

        async def outcome(lead: BusinessLead, name: str, **extra: Any) -> httpx.Response:
            return await api.client.post(f"/api/leads/{lead.id}/reply-outcome", json={"outcome": name, **extra})

        handled = await outcome(answered, "handled", note="Sent them the price")
        assert handled.status_code == 200 and handled.json() == {"ok": True, "state": "PITCHED", "changed": True,
                                                                 "suppressed": 0}
        assert (await outcome(answered, "handled")).json()["changed"] is False  # idempotent
        assert (await outcome(won, "won")).json()["state"] == "CLOSED"
        refused = await outcome(declined, "not_interested")
        assert refused.json()["state"] == "DISQUALIFIED" and refused.json()["suppressed"] >= 2
        async with api.sf() as session:  # the business itself, not just this lead id (regression)
            kinds = {s.kind for s in await session.scalars(select(Suppression).where(
                Suppression.reason == "not_interested"))}
        assert {SuppressionKind.LEAD, SuppressionKind.EMAIL} <= kinds
        fresh = await add_lead(api.sf, campaign, 4, state=LeadState.ENRICHED)
        assert (await outcome(fresh, "handled")).status_code == 409
        assert (await outcome(fresh, "maybe")).status_code == 422
        assert (await api.client.post("/api/leads/" + "0" * 32 + "/reply-outcome",
                                      json={"outcome": "won"})).status_code == 404

        async with api.sf() as session:
            assert await delivered_lead_ids(session) == set()
            payments = list(await session.scalars(select(ConversionEvent).where(
                ConversionEvent.kind == ConversionKind.PAYMENT)))
            audits = list(await session.scalars(select(AppEvent).where(AppEvent.source == "audit")))
        assert [(p.lead_id, p.source) for p in payments] == [(won.id, "dashboard")]  # "deliver their website" opens
        assert sorted(a.keys[0] for a in audits) == ["handled", "not_interested", "won"]
        assert all("Example Plumbing" not in a.message for a in audits)
        attention = await api.client.get("/api/attention")
        if attention.status_code == 200:  # the insights routes: no reply item is left, the new customer is listed
            items = [(i["kind"], i["lead_id"]) for i in attention.json()["items"]]
            assert not [i for i in items if i[0] == "reply"] and ("new_customer", won.id) in items
        # Follow-ups stay stopped for the answered lead: the reply is a stop event.
        async with api.sf() as session:
            drafted = await orchestrator.schedule_followups(session, settings, now=LIVE_NOW + timedelta(days=30))
        assert [m.lead_id for m in drafted if m.lead_id == answered.id] == []


async def test_an_unsubscribe_received_by_hand_is_recorded(
        settings: Settings, session_factory: async_sessionmaker[AsyncSession], tmp_path: Path) -> None:
    """Regression: the dashboard had no way to record an email opt-out (only "do not contact" on call tasks)."""
    async with serve(settings, session_factory, tmp_path) as api:
        campaign = make_campaign(status=CampaignStatus.COMPLETED)
        async with api.sf() as session:
            session.add(campaign)
            await session.commit()
        lead = await add_lead(api.sf, campaign, 1, state=LeadState.PITCHED)
        follow_up = await add_message(api.sf, lead, touch=2, status=OutreachStatus.APPROVED)
        first = await api.client.post(f"/api/leads/{lead.id}/opt-out", json={"note": "Asked by phone"})
        assert first.status_code == 200 and first.json()["state"] == "DISQUALIFIED"
        assert first.json()["suppressed"] >= 3  # the lead, its email and its phone
        assert (await api.client.post(f"/api/leads/{lead.id}/opt-out")).json()["changed"] is False
        async with api.sf() as session:
            stored = await session.get(OutreachMessage, follow_up.id)
            assert stored is not None and stored.status == OutreachStatus.CANCELLED
            assert await guards.suppression_hit(session, lead_id=None, email=lead.email) is not None
        assert await lead_state(api.sf, lead.id) == (LeadState.DISQUALIFIED, ReasonCode.OPTED_OUT)
        customer = await add_lead(api.sf, campaign, 2, state=LeadState.CLOSED)  # a customer stays a customer
        closed = await api.client.post(f"/api/leads/{customer.id}/opt-out")
        assert closed.json()["state"] == "CLOSED" and closed.json()["suppressed"] >= 1


# ------------------------------------------------------------------------------------------------ pitch while waiting
async def waiting_campaign(sf: async_sessionmaker[AsyncSession], settings: Settings
                           ) -> tuple[Campaign, BusinessLead, BusinessLead]:
    """A RUNNING autopilot campaign as a run leaves it when one website did not answer: one business queued for its
    pitch, one VERIFYING with its retry ten minutes away."""
    async with sf() as session:
        campaign = make_campaign(status=CampaignStatus.RUNNING, limits={
            "max_leads": 5, "_autopilot": {"paid": False},
            "_run": {"discovery": {"ok": True, "at": T0.isoformat()}}})
        session.add(campaign)
        await session.flush()
        session.add(AutopilotRun(campaign_id=campaign.id, region="Austin, TX", region_key="austin-tx",
                                 profession="plumber", started_at=T0))
        ready = await seed_lead(session, campaign=campaign, i=1)
        waiting = make_lead(campaign, 2, state=LeadState.VERIFYING, email=None,
                            next_attempt_at=T0 + timedelta(minutes=10))
        session.add(waiting)
        await session.flush()
        await pitch.queue_lead_outreach(session, ready, pipeline.campaign_settings(campaign, settings), now=T0)
        await session.commit()
    return campaign, ready, waiting


async def test_ready_businesses_are_pitched_while_a_website_retry_waits(
        settings: Settings, session_factory: async_sessionmaker[AsyncSession], no_live_channels: None) -> None:
    """Regression: the autopilot pitched only COMPLETED campaigns, and a campaign stays RUNNING until its last website
    retry settles (up to ~35 minutes), so in the Austin run 7 websites that never answered held the 5 ready
    businesses back for about 35 minutes. Now they are pitched on the next tick."""
    await configure(session_factory, regions=REGIONS[:1], max_running=1, auto_approve=True)
    campaign, ready, waiting = await waiting_campaign(session_factory, settings)

    async with session_factory() as session:
        wait = await pipeline.waiting_on_retries(session, campaign, settings, T0)
    assert wait is not None and wait.ready == (ready.id,) and wait.waiting == 1

    result = await autopilot.autopilot_tick(settings, session_factory, RecordingQueue(), now=T0 + timedelta(minutes=1))
    assert result.pitched == 1 and result.started == []  # the running campaign keeps the one running slot
    sent = [m for m in await messages(session_factory) if m.lead_id == ready.id]
    assert [m.status for m in sent] == [OutreachStatus.SENT_DRY_RUN]
    assert await run_outcomes(session_factory) == [("RUNNING", None, True)]  # still pitched again on completion
    async with session_factory() as session:
        history = await history_items(session, 50)
    assert any("while 1 business waits for a website check to be retried" in h["message"] for h in history)

    # Nothing new to pitch: the next tick records nothing.
    await autopilot.autopilot_tick(settings, session_factory, RecordingQueue(), now=T0 + timedelta(minutes=2))
    async with session_factory() as session:
        assert len(await history_items(session, 50)) == len(history)

    # Once the retry is due the run is still working, so nothing is pitched early.
    async with session_factory() as session:
        assert await pipeline.waiting_on_retries(session, campaign, settings, T0 + timedelta(minutes=11)) is None

    # The campaign completes (the website was ruled out): the finished pitch runs as before, without repeats.
    async with session_factory() as session:
        await session.execute(update(BusinessLead).where(BusinessLead.id == waiting.id).values(
            state=LeadState.DISQUALIFIED, reason_code=ReasonCode.UNRESOLVED, next_attempt_at=None))
        await session.execute(update(Campaign).where(Campaign.id == campaign.id).values(
            status=CampaignStatus.COMPLETED))
        await session.commit()
    await autopilot.autopilot_tick(settings, session_factory, RecordingQueue(), now=T0 + timedelta(minutes=40))
    # (The freed slot also lets the autopilot start its next campaign.)
    assert (await run_outcomes(session_factory))[0] == ("COMPLETED", "rehearsed", True)
    assert len([m for m in await messages(session_factory) if m.lead_id == ready.id]) == 1


async def test_nothing_is_pitched_early_when_pitching_after_completion_is_off(
        settings: Settings, session_factory: async_sessionmaker[AsyncSession], no_live_channels: None) -> None:
    await configure(session_factory, regions=REGIONS[:1], pitch_after_complete=False, auto_approve=True)
    _, ready, _ = await waiting_campaign(session_factory, settings)
    result = await autopilot.autopilot_tick(settings, session_factory, RecordingQueue(), now=T0 + timedelta(minutes=1))
    assert result.pitched == 0
    assert [m.status for m in await messages(session_factory) if m.lead_id == ready.id] == [OutreachStatus.QUEUED]
