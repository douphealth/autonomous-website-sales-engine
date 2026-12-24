"""Phase 7 dashboard insights: /api/overview, /api/activity, /api/attention, /api/leads, /api/messages, /api/revenue.

Fully offline: the app runs in-process (``httpx.ASGITransport``) on the per-test SQLite database from conftest, with a
job queue that does nothing and an outbound client that refuses every request. The clock of the insights module is
frozen at :data:`NOW`, so day buckets are deterministic. Fixture data is synthetic (fictional businesses, 555-01xx
numbers, .invalid domains) and built with :mod:`tests.app.factories`.
"""
from __future__ import annotations

import dataclasses
import json
import time as clock
import types
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, cast

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import create_mock_engine, insert
from sqlalchemy.engine import Dialect
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from api.main import create_app
from api.routes import insights as insights_routes
from tests.app.factories import make_campaign, make_lead
from tests.app.test_phase5_support import STRIPE_SECRET, live_settings, stripe_signature
from wse.app import insights
from wse.app.discovery.base import DiscoveryError
from wse.app.geocoding import GeocodeError, GeocodeUnavailable, RegionNotFound, RegionTooLarge
from wse.app.models import (
    BusinessLead,
    Campaign,
    CampaignStatus,
    Channel,
    ConversionEvent,
    ConversionKind,
    LeadTransition,
    OutreachMessage,
    OutreachStatus,
    PreviewSite,
    SpendEntry,
    VerificationEvidence,
    WebsiteStatus,
    new_id,
)
from wse.app.outreach.orchestrator import DELIVERY_UNKNOWN
from wse.app.pipeline import safe_error
from wse.app.settings import Settings
from wse.app.states import LeadState, ReasonCode

NOW = datetime(2026, 11, 30, 12, 0, tzinfo=UTC)
TOKEN = "fixture-insights-token-0123456789"
LOOPBACK = ("127.0.0.1", 50000)
REMOTE = ("203.0.113.9", 50000)
BASE = "http://127.0.0.1:8000"
ENDPOINTS = ("/api/overview", "/api/activity", "/api/attention", "/api/leads", "/api/messages", "/api/revenue")
LEAD_KEYS = {"id", "slug", "name", "city", "region", "postcode", "phone", "email", "listed_website", "state",
             "reason_code", "website_status", "confidence_score", "commercial_score", "preview_url", "updated_at",
             "absence_check",
             "campaign_id", "campaign_name", "profession", "profession_label"}
MESSAGE_KEYS = {"id", "lead_id", "lead_name", "channel", "to_address", "subject", "body", "variant", "touch",
                "status", "dry_run", "provider", "error", "scheduled_at", "sent_at", "created_at", "campaign_id",
                "campaign_name"}
ATTENTION_KEYS = {"id", "kind", "priority", "title", "detail", "at", "campaign_id", "lead_id", "message_ids",
                  "action"}
ACTIVITY_KEYS = {"id", "at", "kind", "title", "detail", "campaign_id", "lead_id"}

_S = LeadState


def day(n: int, *, h: int = 0, m: int = 0) -> datetime:
    """``n`` days before NOW, plus ``h`` hours and ``m`` minutes."""
    return NOW - timedelta(days=n) + timedelta(hours=h, minutes=m)


def iso_day(n: int) -> str:
    return (NOW - timedelta(days=n)).date().isoformat()


def parse(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


# ------------------------------------------------------------------------------------------------ app harness
class NullQueue:
    """A job queue that accepts and drops every job (nothing runs in the background)."""

    async def enqueue(self, name: str, /, *, job_id: str | None = None, defer_s: float = 0.0, **kwargs: Any) -> bool:
        return True

    async def start(self) -> None:
        return None

    async def stop(self) -> None:
        return None

    async def join(self, timeout: float | None = None) -> None:  # noqa: ASYNC109 - protocol signature
        return None


def _refuse(request: httpx.Request) -> httpx.Response:
    raise AssertionError(f"unexpected network call to {request.url.host}")


def with_insights(app: FastAPI) -> FastAPI:
    """Register the insights router unless api.main already does."""
    if not any(getattr(route, "path", None) == "/api/overview" for route in app.routes):
        app.include_router(insights_routes.router)
    return app


@dataclass
class Running:
    app: FastAPI
    client: httpx.AsyncClient
    extra: list[httpx.AsyncClient] = field(default_factory=list)

    def as_client(self, addr: tuple[str, int]) -> httpx.AsyncClient:
        client = httpx.AsyncClient(transport=httpx.ASGITransport(app=self.app, client=addr), base_url=BASE)
        self.extra.append(client)
        return client

    async def get(self, path: str, **params: Any) -> Any:
        response = await self.client.get(path, params=params or None)
        assert response.status_code == 200, (path, response.status_code, response.text)
        return response.json()


@asynccontextmanager
async def serve(settings: Settings, sf: async_sessionmaker[AsyncSession], tmp: Path) -> AsyncIterator[Running]:
    outbound = httpx.AsyncClient(transport=httpx.MockTransport(_refuse))
    app = with_insights(create_app(settings, session_factory=sf, queue=NullQueue(), http=outbound, background=False,
                                   static_dir=tmp / "no-static", data_dir=tmp))
    try:
        async with app.router.lifespan_context(app):
            transport = httpx.ASGITransport(app=app, client=LOOPBACK)
            async with httpx.AsyncClient(transport=transport, base_url=BASE) as client:
                running = Running(app, client)
                try:
                    yield running
                finally:
                    for extra in running.extra:
                        await extra.aclose()
    finally:
        await outbound.aclose()


REAL_HOOK_MODULES = insights._hook_modules


@pytest.fixture(autouse=True)
def frozen_insights(monkeypatch: pytest.MonkeyPatch) -> None:
    """Freeze the insights clock at NOW and hide the optional hook modules (autopilot, after-sale), so these tests
    do not depend on another module's state; tests that need hooks install a fake or the real ones."""
    monkeypatch.setattr(insights, "utcnow", lambda: NOW)
    monkeypatch.setattr(insights, "_hook_modules", lambda: [])


def fake_autopilot(monkeypatch: pytest.MonkeyPatch, **functions: Any) -> None:
    module = types.SimpleNamespace(**functions)
    monkeypatch.setattr(insights, "_hook_modules", lambda: [module])


@pytest.fixture
async def api(settings: Settings, session_factory: async_sessionmaker[AsyncSession], tmp_path: Path
              ) -> AsyncIterator[Running]:
    async with serve(settings, session_factory, tmp_path) as running:
        yield running


# ------------------------------------------------------------------------------------------------ fixture world
@dataclass
class World:
    campaigns: dict[str, Campaign] = field(default_factory=dict)
    leads: dict[str, BusinessLead] = field(default_factory=dict)
    messages: dict[str, str] = field(default_factory=dict)


Path_ = Sequence[tuple[LeadState, datetime]]


def qualified(start: int, *, m: int = 0) -> list[tuple[LeadState, datetime]]:
    return [(_S.DISCOVERED, day(start, m=m)), (_S.VERIFYING, day(start, m=m + 1)),
            (_S.ACTIVE_NO_SITE, day(start, m=m + 2))]


def add_lead(session: AsyncSession, world: World, key: str, campaign: Campaign, i: int, path: Path_, *,
             preview: bool | None = None, **over: Any) -> BusinessLead:
    state = path[-1][0]
    over.setdefault("website_status", WebsiteStatus.VERIFIED_SITE if key == "A4" else WebsiteStatus.NO_SITE)
    lead = make_lead(campaign, i, state=state, created_at=path[0][1], state_changed_at=path[-1][1],
                     updated_at=path[-1][1], reason_code="MANUAL", **over)
    session.add(lead)
    previous: LeadState | None = None
    for to_state, at in path:
        session.add(LeadTransition(lead_id=lead.id, from_state=previous, to_state=to_state, reason_code="MANUAL",
                                   detail={}, at=at))
        previous = to_state
    reached = any(to_state == _S.PREVIEW_BUILT for to_state, _ in path)
    if preview if preview is not None else reached:
        session.add(PreviewSite(lead_id=lead.id, slug=lead.slug, version=1, template="home_service", files={},
                                qa_passed=True, qa_report={"passed": True}))
    world.leads[key] = lead
    return lead


def add_message(session: AsyncSession, world: World, key: str, lead: BusinessLead, *, channel: Channel,
                status: OutreachStatus, touch: int = 1, dry_run: bool = False, created_at: datetime,
                sent_at: datetime | None = None, **over: Any) -> OutreachMessage:
    message = OutreachMessage(
        id=new_id(), lead_id=lead.id, campaign_id=lead.campaign_id, channel=channel,
        to_address=lead.phone if channel == Channel.CALL else lead.email, subject=f"A website for {lead.name}",
        body="Hello", touch=touch, status=status, dry_run=dry_run, idempotency_key=f"fixture:{key}",
        created_at=created_at, sent_at=sent_at, **over)
    session.add(message)
    world.messages[key] = message.id
    return message


def payment_payload(amount: Any, currency: str | None, *, livemode: bool) -> dict[str, Any]:
    return {"type": "checkout.session.completed", "session_id": "cs_fixture", "amount_total": amount,
            "currency": currency, "livemode": livemode, "payment_status": "paid"}


async def build_world(sf: async_sessionmaker[AsyncSession]) -> World:
    """Four campaigns (three professions, three areas), fifteen leads across every state, emails, call tasks,
    replies, an opt-out, payments (matched, unmatched, foreign currency, unknown amount) and paid lookups."""
    world = World()
    async with sf() as session:
        a = make_campaign(name="Plumbers in Exampleville", profession="plumber", status=CampaignStatus.COMPLETED,
                          created_at=day(6), started_at=day(5), finished_at=day(4),
                          limits={"max_leads": 50, "_run": {"discovery": {"cost_usd": 0.25}}})
        b = make_campaign(name="Electricians in Sampletown", profession="electrician",
                          region_query="Sampletown, OH", region_label="Sampletown, Ohio (fixture)",
                          status=CampaignStatus.RUNNING, created_at=day(1, h=-1), started_at=day(1, h=-1),
                          limits={"max_leads": 50, "_run": {"discovery": {"cost_usd": 0.5}}})
        c = make_campaign(name="Diners in Exampleville", profession="restaurant", status=CampaignStatus.FAILED,
                          created_at=day(2), started_at=day(2), finished_at=day(2, h=1),
                          error="GeocodeError: region not found")
        d = make_campaign(name="Plumbers in Oldtown", profession="plumber", region_query="Oldtown, OH",
                          region_label="Oldtown, Ohio (fixture)", status=CampaignStatus.FAILED, created_at=day(40),
                          started_at=day(40), finished_at=day(30), error="RuntimeError: fixture failure")
        for key, campaign in (("A", a), ("B", b), ("C", c), ("D", d)):
            session.add(campaign)
            world.campaigns[key] = campaign

        built = [(_S.PREVIEW_BUILT, day(4)), (_S.ENRICHED, day(4, m=1))]
        a1 = add_lead(session, world, "A1", a, 1, [*qualified(5), *built, (_S.OUTREACH_QUEUED, day(4, m=2)),
                                                   (_S.PITCHED, day(3)), (_S.REPLIED, day(2)),
                                                   (_S.CLOSED, day(1, h=2))], commercial_score=90)
        a2 = add_lead(session, world, "A2", a, 2, [*qualified(5), (_S.PREVIEW_BUILT, day(4)),
                                                   (_S.PREVIEW_BUILT, day(3)), (_S.ENRICHED, day(3, m=1)),
                                                   (_S.OUTREACH_QUEUED, day(3, m=2)), (_S.PITCHED, day(3, m=3)),
                                                   (_S.REPLIED, day(1, h=1))], commercial_score=80)
        a3 = add_lead(session, world, "A3", a, 3, [*qualified(5), *built, (_S.OUTREACH_QUEUED, day(4, m=2)),
                                                   (_S.PITCHED, day(3)), (_S.PITCHED, day(1))], commercial_score=70)
        add_lead(session, world, "A4", a, 4, [(_S.DISCOVERED, day(5)), (_S.VERIFYING, day(5, m=1)),
                                              (_S.DISQUALIFIED, day(5, m=2))], listed_website="https://a4.invalid")
        a5 = add_lead(session, world, "A5", a, 5, [*qualified(5), *built, (_S.OUTREACH_QUEUED, day(2))],
                      email=None)
        a6 = add_lead(session, world, "A6", a, 6, [*qualified(5), *built, (_S.OUTREACH_QUEUED, day(2))])
        a7 = add_lead(session, world, "A7", a, 7, [*qualified(5), *built, (_S.OUTREACH_QUEUED, day(4, m=2)),
                                                   (_S.PITCHED, day(3)), (_S.DISQUALIFIED, day(2))])
        a8 = add_lead(session, world, "A8", a, 8, [*qualified(5), *built, (_S.OUTREACH_QUEUED, day(3)),
                                                   (_S.PITCHED, day(2)), (_S.REPLIED, day(2, m=1))], email=None)
        session.add(PreviewSite(lead_id=a2.id, slug=a2.slug, version=2, template="home_service", files={},
                                qa_passed=True, qa_report={"passed": True}))

        def electric(i: int) -> dict[str, Any]:
            return {"name": f"Example Electric {i}", "slug": f"example-electric-{i}-{b.id[:8]}",
                    "email": f"owner{i}@example-electric.invalid", "profession": "electrician",
                    "source_id": f"fx-b{i}", "dedupe_key": f"fixture:b{i}"}

        queued_b = [*qualified(1), (_S.PREVIEW_BUILT, day(1, m=3)), (_S.ENRICHED, day(1, m=4)),
                    (_S.OUTREACH_QUEUED, day(1, m=5))]
        b1 = add_lead(session, world, "B1", b, 1, qualified(1), commercial_score=95, **electric(1))
        session.add(PreviewSite(lead_id=b1.id, slug=b1.slug, version=1, template="home_service", files={},
                                qa_passed=False, qa_report={"passed": False}))
        add_lead(session, world, "B2", b, 2, [(_S.DISCOVERED, day(1))], **electric(2))
        b3 = add_lead(session, world, "B3", b, 3, queued_b, **electric(3))
        b4 = add_lead(session, world, "B4", b, 4, queued_b, **{**electric(4), "email": None})
        b5 = add_lead(session, world, "B5", b, 5, queued_b, **{**electric(5), "email": None})
        b6 = add_lead(session, world, "B6", b, 6, [*queued_b, (_S.PITCHED, day(1, m=6))], **electric(6))
        add_lead(session, world, "C1", c, 1, [(_S.DISCOVERED, day(2))], name="Example Diner 1",
                 slug=f"example-diner-1-{c.id[:8]}", email="owner1@example-diner.invalid", profession="restaurant",
                 source_id="fx-c1", dedupe_key="fixture:c1")

        email, call = Channel.EMAIL, Channel.CALL
        sent, dry_sent, queued = OutreachStatus.SENT, OutreachStatus.SENT_DRY_RUN, OutreachStatus.QUEUED
        add_message(session, world, "a1-1", a1, channel=email, status=sent, created_at=day(4, m=2), sent_at=day(3))
        add_message(session, world, "a2-1", a2, channel=email, status=sent, created_at=day(3, m=2),
                    sent_at=day(3, m=3))
        add_message(session, world, "a3-1", a3, channel=email, status=sent, created_at=day(4, m=2), sent_at=day(3))
        add_message(session, world, "a3-2", a3, channel=email, status=sent, touch=2, created_at=day(1, m=-1),
                    sent_at=day(1))
        add_message(session, world, "a7-1", a7, channel=email, status=dry_sent, dry_run=True, created_at=day(4, m=2),
                    sent_at=day(3))
        add_message(session, world, "a6-1", a6, channel=email, status=queued, dry_run=True, created_at=day(2, m=10))
        add_message(session, world, "a5-call", a5, channel=call, status=queued, created_at=day(2, m=5),
                    scheduled_at=NOW - timedelta(hours=1))
        a8_call = add_message(session, world, "a8-call", a8, channel=call, status=sent, created_at=day(3),
                              sent_at=day(2), provider="manual_call")
        add_message(session, world, "b3-1", b3, channel=email, status=queued, created_at=day(1, m=5))
        add_message(session, world, "b4-call", b4, channel=call, status=queued, created_at=day(1, m=5),
                    scheduled_at=NOW + timedelta(days=1))
        add_message(session, world, "b5-call", b5, channel=call, status=queued, dry_run=True, created_at=day(1, m=5))
        add_message(session, world, "b6-1", b6, channel=email, status=sent, created_at=day(1, m=5),
                    sent_at=day(1, m=6))
        add_message(session, world, "b6-2", b6, channel=email, status=OutreachStatus.FAILED, touch=2,
                    created_at=NOW - timedelta(hours=1), sent_at=NOW - timedelta(hours=1),
                    error=f"{DELIVERY_UNKNOWN}: provider timeout (not retried; check the provider before re-sending)")
        await session.flush()  # conversions have no ORM relationship to order them after their leads

        def event(kind: ConversionKind, at: datetime, lead: BusinessLead | None, external_id: str, *,
                  source: str = "stripe", intent: str | None = None, payload: dict[str, Any] | None = None) -> None:
            session.add(ConversionEvent(kind=kind, created_at=at, lead_id=lead.id if lead else None,
                                        campaign_id=lead.campaign_id if lead else None, source=source,
                                        external_id=external_id, intent=intent, payload=payload or {}))

        event(ConversionKind.CHECKOUT_STARTED, day(2, m=30), a1, "stripe:cs_fixture_1")
        event(ConversionKind.CHECKOUT_STARTED, day(1, h=2), a2, "stripe:cs_fixture_2")
        event(ConversionKind.PAYMENT, day(1, h=2), a1, "stripe:evt_fixture_1",
              payload=payment_payload(49900, "usd", livemode=True))
        event(ConversionKind.PAYMENT, NOW - timedelta(hours=3), None, "stripe:evt_fixture_2",
              payload=payment_payload(None, "usd", livemode=True))
        event(ConversionKind.PAYMENT, NOW - timedelta(hours=2), None, "stripe:evt_fixture_3",
              payload=payment_payload(1000, "eur", livemode=False))
        event(ConversionKind.REPLY, day(1, h=1), a2, "reply:fixture-a2", source="generic", intent="INTERESTED",
              payload={"channel": "email", "intent": "INTERESTED", "text": "Yes, I am interested.\n\nPlease call me."})
        event(ConversionKind.REPLY, NOW - timedelta(minutes=30), a3, "reply:fixture-a3", source="generic",
              intent="OTHER", payload={"channel": "email", "intent": "OTHER", "text": "Who is this?"})
        event(ConversionKind.OPT_OUT, day(2), a7, "unsubscribe:fixture-a7", source="unsubscribe", intent="OPT_OUT")
        event(ConversionKind.INTENT, day(2, m=1), a8, f"call:{a8_call.id}:interested", source="call",
              intent="INTERESTED", payload={"channel": "call", "message_id": a8_call.id})

        session.add(VerificationEvidence(lead_id=a1.id, kind="search_query", source="serper", outcome="ok",
                                         cost_usd=0.01, created_at=day(5)))
        session.add(VerificationEvidence(lead_id=b1.id, kind="search_query", source="serper", outcome="ok",
                                         cost_usd=0.02, created_at=day(1)))
        await session.commit()
    return world


@pytest.fixture
async def world(session_factory: async_sessionmaker[AsyncSession]) -> World:
    return await build_world(session_factory)


# ------------------------------------------------------------------------------------------------ overview
async def test_overview_numbers_on_a_fixture_database(api: Running, world: World) -> None:
    body = await api.get("/api/overview", days=7)
    assert set(body) == {"generated_at", "totals", "funnel", "rates", "series", "by_profession", "by_region",
                         "provider_spend"}
    assert parse(body["generated_at"]) == NOW
    assert body["totals"] == {
        "campaigns": 4, "campaigns_running": 1, "leads": 15, "active_no_site": 1, "previews": 11, "pitched": 2,
        "pitched_dry_run": 0,
        "replied": 2, "closed": 1, "disqualified": 2, "emails_sent": 5, "emails_sent_dry_run": 1,
        "call_tasks_open": 3, "revenue_cents": 49900, "currency": "USD", "cost_usd": 0.78,
        "test_payments": 1, "test_revenue_cents": 0}  # the test payment is in EUR: not added to the USD total
    assert body["funnel"] == {"discovered": 15, "active_no_site": 12, "preview_built": 11, "pitched": 6,
                              "replied": 3, "closed": 1, "pitched_dry_run": 0}
    assert body["rates"] == {"no_site_rate": 0.8, "preview_rate": 0.9167, "reply_rate": 0.5, "close_rate": 0.1667}

    series = body["series"]
    assert [p["date"] for p in series] == [iso_day(n) for n in range(6, -1, -1)]
    by_date = {p["date"]: p for p in series}
    zero = {"discovered": 0, "previews": 0, "pitched": 0, "replied": 0, "paid": 0, "revenue_cents": 0, "cost_usd": 0.0}
    assert by_date[iso_day(6)] == {"date": iso_day(6), **zero}  # zero-filled
    assert by_date[iso_day(5)] == {"date": iso_day(5), **zero, "discovered": 8, "cost_usd": 0.26}
    # First preview per lead only: A2's rebuild on day 3 is not counted again.
    assert by_date[iso_day(4)] == {"date": iso_day(4), **zero, "previews": 7}
    assert by_date[iso_day(3)] == {"date": iso_day(3), **zero, "pitched": 4}
    assert by_date[iso_day(2)] == {"date": iso_day(2), **zero, "discovered": 1, "pitched": 1, "replied": 2}
    # A3's follow-up on day 1 is not a new pitch.
    assert by_date[iso_day(1)] == {"date": iso_day(1), **zero, "discovered": 6, "previews": 4, "pitched": 1,
                                   "replied": 1, "paid": 1, "revenue_cents": 49900, "cost_usd": 0.52}
    # Two payments today: a real one without an amount (counted, not added) and a Stripe test-mode one (not money).
    assert by_date[iso_day(0)] == {"date": iso_day(0), **zero, "paid": 1}

    assert body["by_profession"] == [
        {"profession": "plumber", "label": "Plumber", "leads": 8, "previews": 7, "pitched": 5, "replied": 3,
         "closed": 1},
        {"profession": "electrician", "label": "Electrician", "leads": 6, "previews": 4, "pitched": 1, "replied": 0,
         "closed": 0},
        {"profession": "restaurant", "label": "Restaurant", "leads": 1, "previews": 0, "pitched": 0, "replied": 0,
         "closed": 0}]
    assert body["by_region"] == [
        {"region_label": "Exampleville, Ohio (fixture)", "leads": 9, "previews": 7, "pitched": 5},
        {"region_label": "Sampletown, Ohio (fixture)", "leads": 6, "previews": 4, "pitched": 1}]


async def test_overview_on_an_empty_database_is_zero_filled_with_null_rates(api: Running) -> None:
    body = await api.get("/api/overview")
    assert len(body["series"]) == 30 and body["series"][-1]["date"] == iso_day(0)
    assert body["series"][0]["date"] == iso_day(29)
    assert all(p["discovered"] == p["paid"] == p["revenue_cents"] == 0 and p["cost_usd"] == 0.0
               for p in body["series"])
    assert body["rates"] == {"no_site_rate": None, "preview_rate": None, "reply_rate": None, "close_rate": None}
    assert body["funnel"] == dict.fromkeys(("discovered", "active_no_site", "preview_built", "pitched", "replied",
                                            "closed", "pitched_dry_run"), 0)
    totals = body["totals"]
    assert totals["currency"] == "USD" and totals["revenue_cents"] == 0 and totals["cost_usd"] == 0.0
    assert all(v == 0 for k, v in totals.items() if k not in ("currency", "cost_usd"))
    assert body["by_profession"] == [] and body["by_region"] == []


async def test_overview_rates_are_null_only_where_the_denominator_is_zero(
        api: Running, session_factory: async_sessionmaker[AsyncSession]) -> None:
    async with session_factory() as session:
        campaign = make_campaign(profession="plumber")
        session.add(campaign)
        world = World()
        add_lead(session, world, "X1", campaign, 1, qualified(1))
        add_lead(session, world, "X2", campaign, 2, [(_S.DISCOVERED, day(1))])
        await session.commit()
    body = await api.get("/api/overview", days=1)
    assert body["rates"] == {"no_site_rate": 0.5, "preview_rate": 0.0, "reply_rate": None, "close_rate": None}
    assert body["series"] == [{"date": iso_day(0), "discovered": 0, "previews": 0, "pitched": 0, "replied": 0,
                               "paid": 0, "revenue_cents": 0, "cost_usd": 0.0}]


async def test_practice_pitches_are_not_counted_as_pitched(
        api: Running, session_factory: async_sessionmaker[AsyncSession]) -> None:
    """A DRY_RUN send moves the lead to PITCHED (SENT_DRY_RUN) without sending anything: the funnel, the series,
    the totals and the rates count real pitches only, and the practice ones apart."""
    async with session_factory() as session:
        campaign = make_campaign(profession="plumber")
        session.add(campaign)
        await session.flush()
        for i, reason in ((1, ReasonCode.SENT_DRY_RUN), (2, ReasonCode.SENT_DRY_RUN), (3, "MANUAL")):
            path = [(_S.DISCOVERED, day(1)), (_S.VERIFYING, day(1, m=1)), (_S.ACTIVE_NO_SITE, day(1, m=2)),
                    (_S.PREVIEW_BUILT, day(1, m=3)), (_S.ENRICHED, day(1, m=4)), (_S.PITCHED, day(1, m=5))]
            lead = make_lead(campaign, i, state=_S.PITCHED, reason_code=reason, created_at=day(1),
                             state_changed_at=day(1, m=5))
            session.add(lead)
            previous: LeadState | None = None
            for to_state, at in path:
                session.add(LeadTransition(lead_id=lead.id, from_state=previous, to_state=to_state, at=at, detail={},
                                           reason_code=reason if to_state == _S.PITCHED else "MANUAL"))
                previous = to_state
        await session.commit()
    body = await api.get("/api/overview", days=7)
    assert body["funnel"]["pitched"] == 1 and body["funnel"]["pitched_dry_run"] == 2
    assert body["totals"]["pitched"] == 1 and body["totals"]["pitched_dry_run"] == 2
    assert sum(p["pitched"] for p in body["series"]) == 1
    assert body["rates"]["reply_rate"] == 0.0  # 0 replies of 1 real pitch, not of 3


@pytest.mark.parametrize("days", ["0", "366", "-1", "abc"])
async def test_overview_days_out_of_range_is_422(api: Running, days: str) -> None:
    assert (await api.client.get("/api/overview", params={"days": days})).status_code == 422


async def test_overview_365_days(api: Running, world: World) -> None:
    body = await api.get("/api/overview", days=365)
    assert len(body["series"]) == 365 and body["series"][0]["date"] == iso_day(364)
    assert sum(p["discovered"] for p in body["series"]) == 15
    assert sum(p["pitched"] for p in body["series"]) == 6


# ------------------------------------------------------------------------------------------------ activity
async def collect_activity(api: Running, limit: int) -> list[list[dict[str, Any]]]:
    pages: list[list[dict[str, Any]]] = []
    params: dict[str, Any] = {"limit": limit}
    for _ in range(100):
        body = await api.get("/api/activity", **params)
        assert set(body) == {"items", "next_before"}
        pages.append(body["items"])
        if body["next_before"] is None:
            return pages
        params = {"limit": limit, "before": body["next_before"]}
    raise AssertionError("activity pagination did not end")


async def test_activity_feed_titles_kinds_and_order(api: Running, world: World) -> None:
    body = await api.get("/api/activity", limit=200)
    items = body["items"]
    assert body["next_before"] is None and len(items) == 44
    assert all(set(item) == ACTIVITY_KEYS for item in items)
    assert all(len(item["id"]) == 32 and int(item["id"], 16) >= 0 for item in items)
    assert len({item["id"] for item in items}) == 44
    stamps = [(parse(item["at"]), item["id"]) for item in items]
    assert stamps == sorted(stamps, reverse=True)
    kinds: dict[str, int] = {}
    for item in items:
        kinds[item["kind"]] = kinds.get(item["kind"], 0) + 1
    assert kinds == {"campaign_started": 4, "campaign_completed": 1, "campaign_failed": 2, "lead_qualified": 12,
                     "preview_built": 12, "email_sent": 5, "email_sent_dry_run": 1, "call_outcome": 1, "reply": 2,
                     "payment": 3, "opt_out": 1}

    assert items[0]["title"] == "Reply from Example Plumbing 3: needs a look"
    assert items[0]["detail"] == "Who is this?" and items[0]["lead_id"] == world.leads["A3"].id
    titles = {item["title"] for item in items}
    a, b = world.campaigns["A"], world.campaigns["B"]
    assert {"Preview website built for Example Plumbing 3", "Preview website rebuilt for Example Plumbing 2",
            "Found a business with no website: Example Electric 1", "Reply from Example Plumbing 2: interested",
            "Call with Example Plumbing 8: interested", "Email sent to Example Electric 6",
            "Practice email for Example Plumbing 7 (dry run: nothing was sent)",
            "Payment received from Example Plumbing 1", "Payment received from an unmatched customer",
            "Example Plumbing 7 asked not to be contacted again", "Campaign started: Plumbers in Exampleville",
            "Campaign finished: Plumbers in Exampleville", "Campaign stopped with a problem: Diners in Exampleville",
            "Test payment from an unmatched customer (Stripe test mode)"} <= titles
    by_title = {item["title"]: item for item in items}
    assert by_title["Payment received from Example Plumbing 1"]["detail"] == "499.00 USD"
    assert by_title["Test payment from an unmatched customer (Stripe test mode)"]["detail"] == (
        "10.00 EUR, not real money")
    assert by_title["Reply from Example Plumbing 2: interested"]["detail"] == "Yes, I am interested. Please call me."
    started = [i for i in items if i["kind"] == "campaign_started" and i["campaign_id"] == b.id][0]
    assert started["detail"] == "Looking for electricians in Sampletown, Ohio (fixture)"
    # Known failures are told in plain words; anything else keeps the stored error, as one sentence.
    assert by_title["Campaign stopped with a problem: Diners in Exampleville"]["detail"] == (
        'The area "Exampleville, OH" could not be found on the map.')
    assert by_title["Campaign stopped with a problem: Plumbers in Oldtown"]["detail"] == (
        "RuntimeError: fixture failure.")
    completed = by_title["Campaign finished: Plumbers in Exampleville"]
    assert completed["campaign_id"] == a.id and completed["lead_id"] is None and parse(completed["at"]) == day(4)
    # Call results are told by the call item: the call's INTENT conversion is not a second "reply".
    assert not any(i["kind"] == "reply" and i["lead_id"] == world.leads["A8"].id for i in items)
    preview_a1 = [i for i in items if i["kind"] == "preview_built" and i["lead_id"] == world.leads["A1"].id]
    assert len(preview_a1) == 1 and preview_a1[0]["campaign_id"] == a.id


@pytest.mark.parametrize("limit", [1, 3, 5, 7, 13])
async def test_activity_pagination_is_stable_across_ties(api: Running, world: World, limit: int) -> None:
    everything = (await api.get("/api/activity", limit=200))["items"]
    pages = await collect_activity(api, limit)
    flat = [item for page in pages for item in page]
    assert [i["id"] for i in flat] == [i["id"] for i in everything]  # no gap, no repeat, same order
    for older, newer in zip(pages[1:], pages[:-1], strict=True):
        if older and newer:
            assert parse(older[0]["at"]) < parse(newer[-1]["at"])  # pages never share a timestamp
    # Seven previews share one instant (day 4): a page never splits them, so some page is longer than the limit.
    if limit < 7:
        assert any(len(page) > limit for page in pages)


async def test_activity_before_and_limit_validation(api: Running, world: World) -> None:
    page = await api.get("/api/activity", limit=3, before=day(3).isoformat())
    assert page["items"] and all(parse(i["at"]) < day(3) for i in page["items"])
    for bad in ({"limit": "0"}, {"limit": "201"}, {"before": "yesterday"}):
        assert (await api.client.get("/api/activity", params=bad)).status_code == 422
    empty = await api.get("/api/activity", before=day(400).isoformat())
    assert empty == {"items": [], "next_before": None}


async def test_activity_includes_autopilot_history(api: Running, world: World,
                                                   monkeypatch: pytest.MonkeyPatch) -> None:
    a = world.campaigns["A"]
    # One entry with a datetime, one with an ISO string: both shapes are accepted.
    history: list[dict[str, Any]] = [
        {"at": NOW - timedelta(minutes=5), "kind": "started", "message": "Autopilot started Plumbers in Exampleville",
         "campaign_id": a.id},
        {"at": day(10).isoformat(), "kind": "blocked", "message": "Autopilot could not go live yet",
         "campaign_id": None},
    ]
    calls: list[tuple[int, datetime | None]] = []

    def when(entry: dict[str, Any]) -> datetime:
        at = entry["at"]
        return at if isinstance(at, datetime) else parse(str(at))

    async def history_items(session: AsyncSession, limit: int, before: datetime | None) -> list[dict[str, Any]]:
        calls.append((limit, before))
        return [h for h in history if before is None or when(h) < before][:limit]

    fake_autopilot(monkeypatch, history_items=history_items)
    items = (await api.get("/api/activity", limit=200))["items"]
    auto = [i for i in items if i["kind"] == "autopilot"]
    assert [i["title"] for i in auto] == ["Autopilot started Plumbers in Exampleville",
                                          "Autopilot could not go live yet"]
    assert auto[0]["campaign_id"] == a.id and items[0]["id"] == auto[0]["id"]
    assert calls and calls[0] == (200, None)
    pages = await collect_activity(api, 4)
    assert sum(1 for page in pages for i in page if i["kind"] == "autopilot") == 2


async def test_activity_and_setup_with_the_real_autopilot_module(
        settings: Settings, session_factory: async_sessionmaker[AsyncSession], tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch) -> None:
    """Integration with wse.app.autopilot (skipped until it exists): its stored history shows up as activity, and its
    configuration (off by default) keeps the go-live setup item away."""
    pytest.importorskip("wse.app.autopilot")
    from wse.app import models

    event_table = getattr(models, "AppEvent", None)
    if event_table is None:
        pytest.skip("the app_events table does not exist yet")
    monkeypatch.setattr(insights, "_hook_modules", REAL_HOOK_MODULES)
    world = await build_world(session_factory)
    async with session_factory() as session:
        session.add(event_table(source="autopilot", kind="started", campaign_id=world.campaigns["A"].id,
                                message="Autopilot started a campaign", at=NOW - timedelta(minutes=1)))
        await session.commit()
    async with serve(dataclasses.replace(settings, dry_run=False), session_factory, tmp_path) as running:
        items = (await running.get("/api/activity", limit=5))["items"]
        assert (items[0]["kind"], items[0]["title"]) == ("autopilot", "Autopilot started a campaign")
        assert items[0]["campaign_id"] == world.campaigns["A"].id
        pages = await collect_activity(running, 6)
        assert len([i for page in pages for i in page]) == 45
        async with session_factory() as session:
            assert await insights.autopilot_enabled(session) is False
        assert not any(i["kind"] == "setup" for i in (await running.get("/api/attention"))["items"])


async def test_activity_survives_a_failing_autopilot_module(api: Running, world: World,
                                                            monkeypatch: pytest.MonkeyPatch,
                                                            caplog: pytest.LogCaptureFixture) -> None:
    async def history_items(session: AsyncSession, limit: int, before: datetime | None) -> list[dict[str, Any]]:
        raise RuntimeError("Example Plumbing 1 secret detail")

    fake_autopilot(monkeypatch, history_items=history_items)
    items = (await api.get("/api/activity", limit=200))["items"]
    assert len(items) == 44
    assert "RuntimeError" in caplog.text and "Example Plumbing" not in caplog.text


# ------------------------------------------------------------------------------------------------ attention
async def test_attention_priorities_grouping_and_order(api: Running, world: World) -> None:
    body = await api.get("/api/attention")
    items = body["items"]
    assert body["count"] == len(items) == 9
    assert all(set(item) == ATTENTION_KEYS for item in items)
    leads, campaigns, msgs = world.leads, world.campaigns, world.messages
    summary = [(i["kind"], i["priority"], i["action"], i["lead_id"] or i["campaign_id"]) for i in items]
    assert summary == [
        ("reply", "high", "open_lead", leads["A3"].id),                       # unclear reply, 30 min ago
        ("delivery_unknown", "high", "resolve_message", leads["B6"].id),      # 1 h ago
        ("new_customer", "high", "mark_delivered", leads["A1"].id),           # day 1 + 2 h
        ("reply", "high", "open_lead", leads["A2"].id),                       # day 1 + 1 h
        ("campaign_failed", "high", "open_campaign", campaigns["C"].id),      # day 2 + 1 h (D is too old)
        ("reply", "high", "open_lead", leads["A8"].id),                       # interested on a call
        ("approval", "normal", "approve", campaigns["B"].id),
        ("approval", "normal", "approve", campaigns["A"].id),
        ("call", "normal", "open_calls", campaigns["A"].id),                  # B's calls: future and rehearsal
    ]
    by_id = {i["id"]: i for i in items}
    assert by_id[f"approval:{campaigns['B'].id}"]["message_ids"] == [msgs["b3-1"]]
    assert by_id[f"approval:{campaigns['B'].id}"]["title"] == "1 email is waiting for your approval"
    assert "Read them, then approve" in by_id[f"approval:{campaigns['B'].id}"]["detail"]
    practice = by_id[f"approval:{campaigns['A'].id}"]
    assert practice["message_ids"] == [msgs["a6-1"]] and "practice emails (dry run)" in practice["detail"]
    call = by_id[f"call:{campaigns['A'].id}"]
    assert call["title"] == "1 business to call" and call["message_ids"] == [msgs["a5-call"]]
    unknown = by_id[f"delivery_unknown:{msgs['b6-2']}"]
    assert unknown["message_ids"] == [msgs["b6-2"]] and unknown["campaign_id"] == campaigns["B"].id
    assert unknown["title"] == "Check whether the email to Example Electric 6 was delivered"
    customer = by_id[f"new_customer:{leads['A1'].id}"]
    assert customer["title"] == "New customer: deliver the website for Example Plumbing 1"
    assert customer["detail"].startswith("Paid 499.00 USD.") and customer["campaign_id"] == campaigns["A"].id
    interested = by_id[f"reply:{leads['A2'].id}"]
    assert interested["title"] == "Reply from Example Plumbing 2: interested"
    assert '"Yes, I am interested. Please call me."' in interested["detail"]
    assert by_id[f"reply:{leads['A8'].id}"]["title"] == "Reply from Example Plumbing 8: interested"
    failed = by_id[f"campaign_failed:{campaigns['C'].id}"]
    # Resuming re-runs the same unknown region: the advice is a new campaign, not "resume it".
    assert failed["detail"] == ('The area "Exampleville, OH" could not be found on the map. Start a new campaign '
                                "with a city, county or ZIP code that exists.")
    assert parse(failed["at"]) == day(2, h=1)
    assert not any(i["kind"] == "setup" for i in items)  # dry run: nothing to unblock


async def test_attention_hides_delivered_customers(api: Running, world: World,
                                                   monkeypatch: pytest.MonkeyPatch) -> None:
    delivered = world.leads["A1"].id

    async def delivered_lead_ids(session: AsyncSession) -> set[str]:
        return {delivered}

    fake_autopilot(monkeypatch, delivered_lead_ids=delivered_lead_ids)
    kinds = [i["kind"] for i in (await api.get("/api/attention"))["items"]]
    assert "new_customer" not in kinds and len(kinds) == 8


async def test_attention_with_the_real_after_sale_marker(
        api: Running, world: World, session_factory: async_sessionmaker[AsyncSession],
        monkeypatch: pytest.MonkeyPatch) -> None:
    """Integration with the after-sale module (skipped until it exists): a DELIVERED conversion closes the item."""
    pytest.importorskip("wse.app.outreach.aftersale")
    delivered_kind = getattr(ConversionKind, "DELIVERED", None)
    if delivered_kind is None:
        pytest.skip("ConversionKind.DELIVERED does not exist yet")
    monkeypatch.setattr(insights, "_hook_modules", REAL_HOOK_MODULES)
    customer = world.leads["A1"]
    assert "new_customer" in [i["kind"] for i in (await api.get("/api/attention"))["items"]]
    async with session_factory() as session:
        session.add(ConversionEvent(kind=delivered_kind, lead_id=customer.id, campaign_id=customer.campaign_id,
                                    source="dashboard", external_id=f"delivered:{customer.id}", payload={},
                                    created_at=NOW))
        await session.commit()
    kinds = [i["kind"] for i in (await api.get("/api/attention"))["items"]]
    assert "new_customer" not in kinds and len(kinds) == 8
    # A DELIVERED marker is bookkeeping, not an activity item.
    assert len((await api.get("/api/activity", limit=200))["items"]) == 44


async def test_setup_item_reads_the_stored_autopilot_switch(
        settings: Settings, session_factory: async_sessionmaker[AsyncSession], tmp_path: Path) -> None:
    """Without an autopilot hook, the stored ``system_state`` row decides (skipped until that table exists)."""
    from wse.app import models

    table = getattr(models, "SystemState", None)
    if table is None:
        pytest.skip("the system_state table does not exist yet")
    async with serve(dataclasses.replace(settings, dry_run=False), session_factory, tmp_path) as running:
        assert (await running.get("/api/attention"))["count"] == 1  # nothing stored: shown
        async with session_factory() as session:
            session.add(table(key="autopilot", value={"enabled": False}))
            await session.commit()
        assert (await running.get("/api/attention"))["count"] == 0


async def test_attention_on_an_empty_database(api: Running) -> None:
    assert await api.get("/api/attention") == {"count": 0, "items": []}


async def test_attention_setup_item_when_live_is_wanted_but_blocked(
        settings: Settings, session_factory: async_sessionmaker[AsyncSession], tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch) -> None:
    blocked = dataclasses.replace(settings, dry_run=False)
    async with serve(blocked, session_factory, tmp_path) as running:
        items = (await running.get("/api/attention"))["items"]
        assert [i["kind"] for i in items] == ["setup"]
        setup = items[0]
        assert setup["id"] == "setup:go_live" and setup["priority"] == "normal" and setup["action"] == "open_setup"
        assert "OPERATOR_BUSINESS_NAME" in setup["detail"] and "and " in setup["detail"]
        assert setup["detail"].endswith("Until then, outreach runs as a dry run.")

        async def autopilot_enabled(session: AsyncSession) -> bool:
            return False

        fake_autopilot(monkeypatch, autopilot_enabled=autopilot_enabled)
        assert (await running.get("/api/attention"))["count"] == 0
        fake_autopilot(monkeypatch, get_config=lambda session: {"enabled": True})
        assert (await running.get("/api/attention"))["count"] == 1
    async with serve(live_settings(settings), session_factory, tmp_path) as ready:
        assert (await ready.get("/api/attention"))["count"] == 0  # live and nothing blocks it


# ------------------------------------------------------------------------------------------------ leads
async def test_leads_across_campaigns_filters_and_sorting(api: Running, world: World) -> None:
    body = await api.get("/api/leads")
    assert body["total"] == 15 and len(body["items"]) == 15
    assert all(set(item) == LEAD_KEYS for item in body["items"])
    assert [i["name"] for i in body["items"][:3]] == ["Example Electric 1", "Example Plumbing 1",
                                                      "Example Plumbing 2"]  # commercial score
    first = body["items"][0]
    assert first["campaign_id"] == world.campaigns["B"].id and first["campaign_name"] == "Electricians in Sampletown"
    assert (first["profession"], first["profession_label"]) == ("electrician", "Electrician")
    by_name = {i["name"]: i for i in body["items"]}
    assert by_name["Example Plumbing 3"]["preview_url"]  # QA-passed preview
    assert by_name["Example Plumbing 7"]["preview_url"] is None  # disqualified: never served
    assert by_name["Example Electric 1"]["preview_url"] is None  # QA failed

    async def names(**params: Any) -> tuple[int, list[str]]:
        page = await api.get("/api/leads", **params)
        return page["total"], [i["name"] for i in page["items"]]

    assert await names(state="pitched") == (2, ["Example Plumbing 3", "Example Electric 6"])
    assert (await names(state="PITCHED,replied"))[0] == 4
    assert (await names(q="electric"))[0] == 6
    assert await names(q="diner") == (1, ["Example Diner 1"])
    assert (await names(q="555-0103"))[0] == 2  # A3 and B3 share the fixture phone pattern
    assert (await names(profession="electrician"))[0] == 6
    assert (await names(profession="Electricians"))[0] == 6  # free text resolves to the registry key
    assert (await names(profession="plumbing"))[0] == 8
    assert (await names(campaign_id=world.campaigns["C"].id)) == (1, ["Example Diner 1"])
    assert (await names(campaign_id=world.campaigns["B"].id, state="outreach_queued"))[0] == 3
    total, by_alpha = await names(sort="name", limit=3)
    assert total == 15 and by_alpha == ["Example Diner 1", "Example Electric 1", "Example Electric 2"]
    _, second = await names(sort="name", limit=3, offset=3)
    assert second == ["Example Electric 3", "Example Electric 4", "Example Electric 5"]
    _, recent = await names(sort="updated_at", limit=1)
    assert recent == ["Example Plumbing 1"]  # closed on day 1 + 2 h, the latest move
    for bad in ({"state": "nope"}, {"sort": "random"}, {"limit": "0"}, {"limit": "2001"}, {"offset": "-1"}):
        assert (await api.client.get("/api/leads", params=bad)).status_code == 422


async def test_lead_detail_route_still_answers(api: Running, world: World) -> None:
    lead = world.leads["A1"]
    detail = await api.get(f"/api/leads/{lead.id}")
    assert detail["lead"]["id"] == lead.id


# ------------------------------------------------------------------------------------------------ messages
async def test_messages_across_campaigns(api: Running, world: World) -> None:
    body = await api.get("/api/messages")
    assert body["total"] == 13 and all(set(item) == MESSAGE_KEYS for item in body["items"])
    created = [parse(i["created_at"]) for i in body["items"]]
    assert created == sorted(created, reverse=True)
    newest = body["items"][0]
    assert newest["id"] == world.messages["b6-2"] and newest["campaign_name"] == "Electricians in Sampletown"
    assert newest["campaign_id"] == world.campaigns["B"].id and newest["lead_name"] == "Example Electric 6"

    async def ids(**params: Any) -> set[str]:
        page = await api.get("/api/messages", **params)
        assert page["total"] == len(page["items"])
        return {i["id"] for i in page["items"]}

    m = world.messages
    assert await ids(status="queued") == {m["a6-1"], m["b3-1"], m["a5-call"], m["b4-call"], m["b5-call"]}
    assert await ids(channel="call") == {m["a5-call"], m["b4-call"], m["b5-call"], m["a8-call"]}
    assert await ids(status="QUEUED", channel="email") == {m["a6-1"], m["b3-1"]}
    assert await ids(status="sent,sent_dry_run", channel="EMAIL") == {m["a1-1"], m["a2-1"], m["a3-1"], m["a3-2"],
                                                                     m["b6-1"], m["a7-1"]}
    assert await ids(campaign_id=world.campaigns["B"].id) == {m["b3-1"], m["b4-call"], m["b5-call"], m["b6-1"],
                                                              m["b6-2"]}
    page = await api.get("/api/messages", limit=2, offset=12)
    assert page["total"] == 13 and len(page["items"]) == 1
    for bad in ({"status": "lost"}, {"channel": "fax"}, {"limit": "0"}):
        assert (await api.client.get("/api/messages", params=bad)).status_code == 422


# ------------------------------------------------------------------------------------------------ revenue
async def test_revenue_from_fixture_stripe_payloads(api: Running, world: World) -> None:
    body = await api.get("/api/revenue")
    assert {k: v for k, v in body.items() if k != "items"} == {
        "total_cents": 49900, "currency": "USD", "paid_count": 2, "checkouts_started": 2, "test_total_cents": 0,
        "average_sale_cents": 49900, "average_sale_count": 1,
        "test_paid_count": 1, "test_checkouts_started": 0,
        "gross_cents": 49900, "refunded_cents": 0, "chargeback_cents": 0, "renewal_count": 0, "renewal_cents": 0,
        "active_subscriptions": 0, "mrr_cents": 0, "refunded_customers": 0, "unverified_payments": 0}
    items = body["items"]
    assert [(i["amount_cents"], i["currency"], i["test_mode"], i["lead_name"]) for i in items] == [
        (1000, "EUR", True, None), (None, "USD", False, None), (49900, "USD", False, "Example Plumbing 1")]
    assert [parse(i["at"]) for i in items] == [NOW - timedelta(hours=2), NOW - timedelta(hours=3), day(1, h=2)]
    assert items[2]["lead_id"] == world.leads["A1"].id and items[2]["campaign_id"] == world.campaigns["A"].id
    assert all(i["source"] == "stripe" for i in items)


async def test_average_sale_uses_all_comparable_live_payments_not_the_recent_list(
        api: Running, session_factory: async_sessionmaker[AsyncSession]) -> None:
    async with session_factory() as session:
        for i in range(201):
            session.add(ConversionEvent(kind=ConversionKind.PAYMENT, source="stripe", external_id=f"avg:{i}",
                                        created_at=NOW - timedelta(minutes=i),
                                        payload={"livemode": True, "currency": "usd",
                                                 "amount_total": 21100 if i == 200 else 1000}))
        for i, payload in enumerate([
                {"livemode": True, "currency": "eur", "amount_total": 90000},
                {"livemode": True, "amount_total": 30000},
                {"livemode": False, "currency": "usd", "amount_total": 80000},
                {"livemode": True, "currency": "usd"}]):
            session.add(ConversionEvent(kind=ConversionKind.PAYMENT, source="stripe", external_id=f"other:{i}",
                                        created_at=NOW, payload=payload))
        await session.commit()
    body = await api.get("/api/revenue")
    assert len(body["items"]) == 200
    assert body["currency"] == "USD"
    assert body["average_sale_cents"] == 1100 and body["average_sale_count"] == 201


async def test_payment_mode_and_currency_are_never_assumed(
        api: Running, session_factory: async_sessionmaker[AsyncSession]) -> None:
    """Regression: a payment with no ``livemode`` counted as live revenue, and one with no currency was totalled in
    the main currency. Both are now shown as unverified and totalled nowhere; an operator-recorded win still counts."""
    async with session_factory() as session:
        for i, payload in enumerate([
                {"livemode": True, "currency": "usd", "amount_total": 49900},  # live: counted
                {"currency": "usd", "amount_total": 70000},                    # mode not stated: unverified
                {"livemode": True, "amount_total": 30000},                     # live, no currency: unverified
                {"manual": True, "outcome": "won"}]):                          # operator-recorded win: real
            session.add(ConversionEvent(kind=ConversionKind.PAYMENT, source="stripe" if i < 3 else "manual",
                                        external_id=f"mode:{i}", created_at=NOW - timedelta(minutes=i),
                                        payload=payload))
        await session.commit()
    body = await api.get("/api/revenue")
    assert body["total_cents"] == 49900 and body["gross_cents"] == 49900
    assert body["paid_count"] == 3  # live + live-without-currency + manual; the unstated-mode one is not paid
    assert body["test_paid_count"] == 0 and body["test_total_cents"] == 0
    assert body["unverified_payments"] == 2
    assert body["average_sale_cents"] == 49900 and body["average_sale_count"] == 1


async def test_overview_exposes_tracked_provider_budget_separately_from_legacy_cost(
        api: Running, session_factory: async_sessionmaker[AsyncSession]) -> None:
    async with session_factory() as session:
        session.add_all([
            SpendEntry(day=iso_day(0), provider="anthropic", purpose="copy", status="settled", amount_usd=0.1),
            SpendEntry(day=iso_day(0), provider="serper", purpose="search", status="unknown", amount_usd=0.02),
            SpendEntry(day=iso_day(1), provider="hunter", purpose="lookup", status="reserved", amount_usd=0.03),
        ])
        await session.commit()
    body = await api.get("/api/overview", days=2)
    ledger = body["provider_spend"]
    assert body["totals"]["cost_usd"] == 0  # no discovery/evidence rows; do not silently combine overlapping costs
    assert ledger["today"]["counted_usd"] == 0.12
    assert ledger["today"]["unknown_usd"] == 0.02
    assert ledger["period"]["counted_usd"] == 0.15
    assert [row["provider"] for row in ledger["by_provider"]] == ["anthropic", "hunter", "serper"]


async def test_revenue_on_an_empty_database(api: Running) -> None:
    assert await api.get("/api/revenue") == {
        "total_cents": 0, "currency": "USD", "paid_count": 0, "checkouts_started": 0, "test_total_cents": 0,
        "average_sale_cents": None, "average_sale_count": 0,
        "test_paid_count": 0, "test_checkouts_started": 0,
        "gross_cents": 0, "refunded_cents": 0, "chargeback_cents": 0, "renewal_count": 0, "renewal_cents": 0,
        "active_subscriptions": 0, "mrr_cents": 0, "refunded_customers": 0, "unverified_payments": 0, "items": []}


async def test_billing_after_the_sale_reaches_the_dashboard(api: Running, settings: Settings,
                                                            session_factory: async_sessionmaker[AsyncSession]) -> None:
    """Regression: the API's response models listed only the older fields and activity kinds, so monthly recurring
    revenue, refunds and renewals never reached the dashboard, and the first billing event made /api/activity fail
    response validation (HTTP 500)."""
    async with session_factory() as session:
        campaign = make_campaign()
        session.add(campaign)
        await session.flush()
        lead = make_lead(campaign, 1, state=LeadState.CLOSED)
        session.add(lead)
        await session.flush()
        base = {"livemode": True, "currency": "usd"}
        session.add_all([
            ConversionEvent(lead_id=lead.id, campaign_id=campaign.id, kind=ConversionKind.PAYMENT, source="stripe",
                            external_id="stripe:evt_sale", payload={**base, "amount_total": 104800, "offer": "growth",
                                                                    "subscription": "sub_1"}),
            ConversionEvent(lead_id=lead.id, campaign_id=campaign.id, kind=ConversionKind.RENEWAL, source="stripe",
                            external_id="stripe:evt_renew", payload={**base, "amount_total": 4900,
                                                                     "subscription": "sub_1"}),
            ConversionEvent(lead_id=lead.id, campaign_id=campaign.id, kind=ConversionKind.RENEWAL_FAILED,
                            source="stripe", external_id="stripe:evt_fail", payload={**base, "amount_total": 4900}),
            ConversionEvent(lead_id=lead.id, campaign_id=campaign.id, kind=ConversionKind.REFUND, source="stripe",
                            external_id="stripe:evt_refund", payload={**base, "charge": "ch_1",
                                                                      "amount_refunded": 900, "full": False}),
            ConversionEvent(lead_id=lead.id, campaign_id=campaign.id, kind=ConversionKind.DISPUTE, source="stripe",
                            external_id="stripe:evt_dispute", payload={**base, "dispute": "dp_1", "amount": 4900,
                                                                       "status": "needs_response", "closed": False}),
        ])
        await session.commit()
    body = await api.get("/api/revenue")
    assert {k: body[k] for k in ("total_cents", "gross_cents", "refunded_cents", "renewal_count", "renewal_cents",
                                 "active_subscriptions", "mrr_cents")} == {
        "total_cents": 104800 + 4900 - 900, "gross_cents": 104800 + 4900, "refunded_cents": 900, "renewal_count": 1,
        "renewal_cents": 4900, "active_subscriptions": 1, "mrr_cents": 4900}
    kinds = {item["kind"] for item in (await api.get("/api/activity"))["items"]}
    assert {"payment", "renewal", "renewal_failed", "refund", "chargeback"} <= kinds
    async with session_factory() as session:
        session.add(ConversionEvent(lead_id=lead.id, campaign_id=campaign.id, kind=ConversionKind.SUBSCRIPTION_ENDED,
                                    source="stripe", external_id="stripe:evt_end",
                                    payload={"livemode": True, "subscription": "sub_1"}))
        await session.commit()
    assert "subscription_ended" in {item["kind"] for item in (await api.get("/api/activity"))["items"]}
    assert (await api.get("/api/revenue"))["mrr_cents"] == 0


def test_payload_parsing_helpers() -> None:
    assert [insights.payload_amount({"amount_total": v}) for v in (49900, 0, 12.0, "250", True, -5, 1.5, "x", None)
            ] == [49900, 0, 12, 250, None, None, None, None, None]
    assert insights.payload_amount(None) is None and insights.payload_amount({}) is None
    assert [insights.payload_currency({"currency": v}) for v in ("usd", " EUR ", "dollars", 3, None)] == [
        "USD", "EUR", None, None, None]
    assert (insights.rate(1, 0), insights.rate(0, 3), insights.rate(2, 3), insights.rate(5, 3)) == (
        None, 0.0, 0.6667, 1.0)
    assert insights.snippet("  a \n b  ") == "a b" and insights.snippet("") is None and insights.snippet(3) is None
    assert insights.snippet("x" * 400, 20) == "x" * 17 + "..."
    assert insights.money(49900, "USD") == "499.00 USD" and insights.money(None, "USD") is None
    assert insights.discovery_cost({"_run": {"discovery": {"cost_usd": 0.5}}}) == 0.5
    assert insights.discovery_cost({"_run": {"discovery": {"cost_usd": "bad"}}}) == 0.0
    assert insights.discovery_cost(None) == 0.0 and insights.discovery_cost({"max_leads": 5}) == 0.0
    assert insights.profession_info("plumbing") == ("plumber", "Plumber")
    assert insights.profession_info("basket weaving") == ("basket weaving", "basket weaving")


# ------------------------------------------------------------------------------------------------ Stripe test mode
async def seed_test_mode(sf: async_sessionmaker[AsyncSession], *, currency: str = "usd",
                         real: bool = True) -> World:
    """Leads paid for real (P1), in Stripe test mode only (P2) and in both modes (P3, the test payment newer), an
    unmatched test payment, and checkouts opened with a live key, a test key and before the mode was stored."""
    world = World()
    async with sf() as session:
        campaign = make_campaign(name="Plumbers in Exampleville", profession="plumber")
        session.add(campaign)
        world.campaigns["P"] = campaign
        leads = [add_lead(session, world, f"P{i}", campaign, i, qualified(3)) for i in (1, 2, 3)]
        await session.flush()

        def event(kind: ConversionKind, at: datetime, lead: BusinessLead | None, external_id: str,
                  payload: dict[str, Any]) -> None:
            session.add(ConversionEvent(kind=kind, created_at=at, lead_id=lead.id if lead else None,
                                        campaign_id=lead.campaign_id if lead else None, source="stripe",
                                        external_id=external_id, payload=payload))

        def pay(lead: BusinessLead | None, at: datetime, name: str, amount: int, *, livemode: bool) -> None:
            event(ConversionKind.PAYMENT, at, lead, f"stripe:{name}", payment_payload(amount, currency,
                                                                                      livemode=livemode))

        if real:
            pay(leads[0], day(1), "evt_live_1", 49900, livemode=True)
            pay(leads[2], day(2), "evt_live_3", 29900, livemode=True)
        pay(leads[1], day(1, h=1), "evt_test_2", 49900, livemode=False)
        pay(leads[2], NOW - timedelta(hours=1), "evt_test_3", 100, livemode=False)
        pay(None, NOW - timedelta(hours=2), "evt_test_unmatched", 1000, livemode=False)
        for n, mode in enumerate(("live", "test", None)):
            payload = {"offer": "starter", "checkout_mode": "payment"} | ({"mode": mode} if mode else {})
            event(ConversionKind.CHECKOUT_STARTED, day(2, m=n), leads[n], f"stripe:cs_fixture_{n}", payload)
        await session.commit()
    return world


async def test_stripe_test_mode_payments_are_not_counted_as_revenue(
        api: Running, session_factory: async_sessionmaker[AsyncSession]) -> None:
    """Regression: test-mode payments (``livemode: false``) were added to revenue, paying customers, the paid series
    and the average sale. They are reported apart, in their own ``test_*`` fields."""
    world = await seed_test_mode(session_factory)
    leads = world.leads

    revenue = await api.get("/api/revenue")
    assert {k: v for k, v in revenue.items() if k != "items"} == {
        "total_cents": 79800, "currency": "USD", "paid_count": 2, "checkouts_started": 2,
        "average_sale_cents": 39900, "average_sale_count": 2,
        "test_total_cents": 51000, "test_paid_count": 3, "test_checkouts_started": 1,
        "gross_cents": 79800, "refunded_cents": 0, "chargeback_cents": 0, "renewal_count": 0,
        "renewal_cents": 0, "active_subscriptions": 0, "mrr_cents": 0, "refunded_customers": 0,
        "unverified_payments": 0}
    assert [(i["amount_cents"], i["test_mode"], i["lead_name"]) for i in revenue["items"]] == [
        (100, True, "Example Plumbing 3"), (1000, True, None), (49900, True, "Example Plumbing 2"),
        (49900, False, "Example Plumbing 1"), (29900, False, "Example Plumbing 3")]

    overview = await api.get("/api/overview", days=7)
    totals = overview["totals"]
    assert (totals["revenue_cents"], totals["currency"], totals["test_payments"], totals["test_revenue_cents"]) == (
        79800, "USD", 3, 51000)
    by_date = {p["date"]: p for p in overview["series"]}
    assert (by_date[iso_day(2)]["paid"], by_date[iso_day(2)]["revenue_cents"]) == (1, 29900)
    assert (by_date[iso_day(1)]["paid"], by_date[iso_day(1)]["revenue_cents"]) == (1, 49900)
    assert (by_date[iso_day(0)]["paid"], by_date[iso_day(0)]["revenue_cents"]) == (0, 0)
    assert sum(p["paid"] for p in overview["series"]) == 2
    assert sum(p["revenue_cents"] for p in overview["series"]) == 79800

    customers = {i["lead_id"]: i for i in (await api.get("/api/attention"))["items"] if i["kind"] == "new_customer"}
    assert set(customers) == {leads["P1"].id, leads["P2"].id, leads["P3"].id}
    assert all(i["priority"] == "high" and i["action"] == "mark_delivered" for i in customers.values())
    assert customers[leads["P1"].id]["title"] == "New customer: deliver the website for Example Plumbing 1"
    tested = customers[leads["P2"].id]
    assert tested["title"] == "Test payment from Example Plumbing 2: no money was received"
    assert tested["detail"] == ("Stripe test mode (499.00 USD). If you were trying out payments, mark it delivered "
                                "to clear it.")
    both = customers[leads["P3"].id]  # a real payment wins over a newer test one
    assert both["title"] == "New customer: deliver the website for Example Plumbing 3"
    assert both["detail"].startswith("Paid 299.00 USD.") and parse(both["at"]) == day(2)

    payments = {i["title"]: i["detail"] for i in (await api.get("/api/activity", limit=200))["items"]
                if i["kind"] == "payment"}
    assert payments == {
        "Payment received from Example Plumbing 1": "499.00 USD",
        "Payment received from Example Plumbing 3": "299.00 USD",
        "Test payment from Example Plumbing 2 (Stripe test mode)": "499.00 USD, not real money",
        "Test payment from Example Plumbing 3 (Stripe test mode)": "1.00 USD, not real money",
        "Test payment from an unmatched customer (Stripe test mode)": "10.00 USD, not real money"}


async def test_only_test_mode_payments_leave_revenue_at_zero(
        api: Running, session_factory: async_sessionmaker[AsyncSession]) -> None:
    await seed_test_mode(session_factory, currency="eur", real=False)
    revenue = await api.get("/api/revenue")
    assert {k: v for k, v in revenue.items() if k != "items"} == {
        "total_cents": 0, "currency": "EUR", "paid_count": 0, "checkouts_started": 2, "test_total_cents": 51000,
        "average_sale_cents": None, "average_sale_count": 0,
        "test_paid_count": 3, "test_checkouts_started": 1,
        "gross_cents": 0, "refunded_cents": 0, "chargeback_cents": 0, "renewal_count": 0,
        "renewal_cents": 0, "active_subscriptions": 0, "mrr_cents": 0, "refunded_customers": 0,
        "unverified_payments": 0}
    assert len(revenue["items"]) == 3 and all(i["test_mode"] for i in revenue["items"])
    totals = (await api.get("/api/overview"))["totals"]
    assert (totals["revenue_cents"], totals["currency"], totals["test_payments"]) == (0, "EUR", 3)
    assert totals["test_revenue_cents"] == 51000


async def test_a_test_mode_stripe_webhook_is_not_revenue(
        settings: Settings, session_factory: async_sessionmaker[AsyncSession], tmp_path: Path) -> None:
    """End to end through ``POST /api/webhooks/stripe``: a test-mode checkout adds no revenue; a live one does."""
    async with session_factory() as session:
        campaign = make_campaign(profession="plumber")
        session.add(campaign)
        world = World()
        tester = add_lead(session, world, "T", campaign, 1, [*qualified(3), (_S.PITCHED, day(2))])
        buyer = add_lead(session, world, "B", campaign, 2, [*qualified(3), (_S.PITCHED, day(2))])
        await session.commit()
    configured = dataclasses.replace(settings, stripe_webhook_secret=STRIPE_SECRET)

    async def post_paid(running: Running, event_id: str, lead: BusinessLead, cents: int, *, livemode: bool) -> None:
        event = {"id": event_id, "type": "checkout.session.completed", "livemode": livemode,
                 "data": {"object": {"id": f"cs_{event_id}", "payment_status": "paid",
                                     "client_reference_id": lead.slug, "amount_total": cents, "currency": "usd"}}}
        raw = json.dumps(event).encode()
        headers = {"Stripe-Signature": stripe_signature(raw, STRIPE_SECRET, int(clock.time())),
                   "Content-Type": "application/json"}
        response = await running.client.post("/api/webhooks/stripe", content=raw, headers=headers)
        # A test-mode payment for a real business is recorded but closes nothing (wse.app.outreach.payments).
        want = "paid" if livemode else "test_payment"
        assert response.status_code == 200 and response.json()["status"] == want, response.text

    async with serve(configured, session_factory, tmp_path) as running:
        await post_paid(running, "evt_fixture_test", tester, 49900, livemode=False)
        revenue = await running.get("/api/revenue")
        assert (revenue["total_cents"], revenue["paid_count"]) == (0, 0)
        assert (revenue["test_total_cents"], revenue["test_paid_count"]) == (49900, 1)
        assert [i["test_mode"] for i in revenue["items"]] == [True]
        assert (await running.get("/api/overview"))["totals"]["revenue_cents"] == 0

        await post_paid(running, "evt_fixture_live", buyer, 29900, livemode=True)
        revenue = await running.get("/api/revenue")
        assert (revenue["total_cents"], revenue["paid_count"], revenue["test_paid_count"]) == (29900, 1, 1)
        assert (await running.get("/api/overview"))["totals"]["revenue_cents"] == 29900


# ------------------------------------------------------------------------------------------------ failed campaigns
def discovery_failed(exc: BaseException) -> str:
    """The error the pipeline stores when discovery fails (wse.app.pipeline._discover)."""
    return f"discovery failed: {safe_error(exc)}"


@pytest.mark.parametrize(("error", "region", "reason", "advice"), [
    (discovery_failed(RegionNotFound("no geocoding result for 'Nowhere, ZZ'")), "Nowhere, ZZ",
     'The area "Nowhere, ZZ" could not be found on the map.', insights.NEW_AREA_ADVICE),
    (discovery_failed(RegionNotFound("no geocoding result for 'Nowhere, ZZ' (cached)")), "Nowhere, ZZ",
     'The area "Nowhere, ZZ" could not be found on the map.', insights.NEW_AREA_ADVICE),
    ("The region could not be found (fixture).", "Demo City, CO",
     'The area "Demo City, CO" could not be found on the map.', insights.NEW_AREA_ADVICE),
    (discovery_failed(RegionTooLarge("Ohio, United States", 12.5, 4.0)), "Ohio",
     'The area "Ohio" is too big to search in one campaign.', insights.SMALLER_AREA_ADVICE),
    (discovery_failed(GeocodeError("region text is empty")), "",
     "The area could not be used for a search.", insights.NEW_AREA_ADVICE),
    (discovery_failed(GeocodeUnavailable("Nominatim HTTP 503")), "Exampleville, OH",
     'The map service did not answer, so the area "Exampleville, OH" could not be looked up.',
     insights.RETRY_ADVICE),
    (discovery_failed(DiscoveryError("every discovery source failed (overture: timeout); cost USD 0.0")), "X",
     "Every source of business listings failed to answer.", insights.RETRY_ADVICE),
    (discovery_failed(DiscoveryError("no discovery source is enabled")), "X",
     "No source of business listings was switched on for it.", insights.SOURCES_ADVICE),
    (discovery_failed(KeyError("basket weaving")), "X", "Its trade or limits could not be used.",
     insights.SETUP_ADVICE),
    ("internal error: OperationalError: database is locked", "X",
     "internal error: OperationalError: database is locked.", insights.RESUME_ADVICE),
    ("internal error: OperationalError: database is locked.", "X",
     "internal error: OperationalError: database is locked.", insights.RESUME_ADVICE),
    ("Stopped: is the network down?", "X", "Stopped: is the network down?", insights.RESUME_ADVICE),
    ("x" * 400, "X", "x" * 197 + "...", insights.RESUME_ADVICE),
    (None, "X", None, insights.RESUME_ADVICE),
    ("   ", "X", None, insights.RESUME_ADVICE),
])
def test_campaign_failure_reason_and_advice(error: str | None, region: str, reason: str | None,
                                            advice: str) -> None:
    assert insights.campaign_failure(error, region) == (reason, advice)


async def test_failed_campaign_text_has_one_period_and_the_right_next_step(
        api: Running, session_factory: async_sessionmaker[AsyncSession]) -> None:
    """Regression: the attention detail read "...found (fixture).. Open it ..., then resume it." for a region that
    does not exist, where resuming fails the same way again."""
    async with session_factory() as session:
        unknown = make_campaign(name="Roofers in Demo City", profession="roofer", region_query="Demo City, CO",
                                region_label=None, status=CampaignStatus.FAILED, created_at=day(2),
                                started_at=day(2), finished_at=day(2, h=1),
                                error="The region could not be found (fixture).")
        flaky = make_campaign(name="Plumbers in Exampleville", profession="plumber", status=CampaignStatus.FAILED,
                              created_at=day(1), started_at=day(1), finished_at=day(1, h=1),
                              error="internal error: OperationalError: database is locked.")
        session.add_all([unknown, flaky])
        await session.commit()
    items = {i["campaign_id"]: i for i in (await api.get("/api/attention"))["items"]}
    assert items[unknown.id]["detail"] == ('The area "Demo City, CO" could not be found on the map. Start a new '
                                           "campaign with a city, county or ZIP code that exists.")
    assert "resume" not in items[unknown.id]["detail"].lower()
    assert items[flaky.id]["detail"] == ("internal error: OperationalError: database is locked. Open it to see what "
                                         "happened, then resume it.")
    feed = (await api.get("/api/activity", limit=200))["items"]
    failed = {i["campaign_id"]: i["detail"] for i in feed if i["kind"] == "campaign_failed"}
    assert failed == {unknown.id: 'The area "Demo City, CO" could not be found on the map.',
                      flaky.id: "internal error: OperationalError: database is locked."}
    for text in [i["detail"] for i in items.values()] + list(failed.values()):
        assert ".." not in text.replace("...", ""), text


# ------------------------------------------------------------------------------------------------ auth
async def test_every_insights_route_needs_the_token(settings: Settings,
                                                    session_factory: async_sessionmaker[AsyncSession],
                                                    tmp_path: Path) -> None:
    async with serve(dataclasses.replace(settings, api_token=TOKEN), session_factory, tmp_path) as running:
        for path in ENDPOINTS:
            missing = await running.client.get(path)
            assert missing.status_code == 401 and missing.headers["www-authenticate"] == "Bearer", path
            wrong = await running.client.get(path, headers={"Authorization": "Bearer wrong"})
            assert wrong.status_code == 401, path
            ok = await running.client.get(path, headers={"Authorization": f"Bearer {TOKEN}"})
            assert ok.status_code == 200, path
            remote = await running.as_client(REMOTE).get(path, headers={"Authorization": f"Bearer {TOKEN}"})
            assert remote.status_code == 200, path


async def test_without_a_token_only_this_machine_is_served(api: Running) -> None:
    remote = api.as_client(REMOTE)
    for path in ENDPOINTS:
        refused = await remote.get(path)
        assert refused.status_code == 403 and "API_TOKEN" in refused.json()["detail"], path
        assert (await api.client.get(path)).status_code == 200, path


# ------------------------------------------------------------------------------------------------ SQL portability
def _no_execution(*args: Any, **kwargs: Any) -> None:
    return None


def dialect_for(url: str) -> Dialect:
    return create_mock_engine(url, _no_execution).dialect


POSTGRESQL = dialect_for("postgresql+asyncpg://")
SQLITE = dialect_for("sqlite+aiosqlite://")


class _NoRows(list[Any]):
    def all(self) -> list[Any]:
        return []

    def first(self) -> None:
        return None


class CompilingSession:
    """Stands in for an AsyncSession: compiles every statement for a dialect and answers with no rows."""

    def __init__(self, dialect: Dialect) -> None:
        self.dialect = dialect
        self.sql: list[str] = []

    def _compile(self, stmt: Any) -> None:
        self.sql.append(str(stmt.compile(dialect=self.dialect)))

    async def execute(self, stmt: Any, *args: Any, **kwargs: Any) -> _NoRows:
        self._compile(stmt)
        return _NoRows()

    async def scalars(self, stmt: Any, *args: Any, **kwargs: Any) -> _NoRows:
        self._compile(stmt)
        return _NoRows()

    async def scalar(self, stmt: Any, *args: Any, **kwargs: Any) -> None:
        self._compile(stmt)

    async def rollback(self) -> None:
        return None


def test_day_buckets_compile_for_sqlite_and_postgresql() -> None:
    start = datetime(2026, 11, 1, tzinfo=UTC)
    statements = [insights.series_discovered_stmt(start), insights.series_stages_stmt(start),
                  insights.series_cost_stmt(start)]
    for stmt in statements:
        pg = str(stmt.compile(dialect=POSTGRESQL))
        assert "to_char((" in pg and "AT TIME ZONE 'UTC', 'YYYY-MM-DD')" in pg and "substr" not in pg
        lite = str(stmt.compile(dialect=SQLITE))
        assert "substr(" in lite and "to_char" not in lite and "AT TIME ZONE" not in lite
    pg_stages = str(insights.series_stages_stmt(start).compile(dialect=POSTGRESQL))
    assert "min(lead_transitions.at)" in pg_stages and "GROUP BY lead_transitions.lead_id" in pg_stages
    for stmt in (insights.funnel_stmt(), insights.grouped_stages_stmt(Campaign.profession, [_S.PITCHED])):
        assert "count(distinct(lead_transitions.lead_id))" in str(stmt.compile(dialect=POSTGRESQL))
    # The checkout mode is read from the JSON payload with each dialect's own operator.
    assert "conversion_events.payload ->>" in str(insights.checkouts_stmt().compile(dialect=POSTGRESQL))
    assert "JSON_EXTRACT(conversion_events.payload" in str(insights.checkouts_stmt().compile(dialect=SQLITE))


async def test_every_insights_query_renders_for_postgresql(settings: Settings) -> None:
    """Each statement the six endpoints run compiles with the asyncpg dialect (no SQLite-only function)."""
    fake = CompilingSession(POSTGRESQL)
    session = cast(AsyncSession, fake)
    await insights.overview(session, days=30)
    await insights.activity(session, limit=10, before=NOW)
    await insights.activity(session, limit=10)
    await insights.attention(session, dataclasses.replace(settings, dry_run=False))
    await insights.leads_page(session, states=[_S.PITCHED], q="example", profession="plumber",
                              campaign_id="0" * 32, sort="name")
    await insights.messages_page(session, statuses=[OutreachStatus.QUEUED], channels=[Channel.EMAIL],
                                 campaign_id="0" * 32)
    await insights.revenue(session)
    assert len(fake.sql) >= 30
    joined = "\n".join(fake.sql)
    assert "substr(" not in joined and "json_extract" not in joined.lower() and "strftime" not in joined
    assert joined.count("AT TIME ZONE 'UTC'") >= 3


# ------------------------------------------------------------------------------------------------ performance
async def seed_many(sf: async_sessionmaker[AsyncSession], total: int) -> None:
    """``total`` leads over ten campaigns with realistic transition histories, inserted in bulk."""
    ladder = (_S.DISCOVERED, _S.VERIFYING, _S.ACTIVE_NO_SITE, _S.PREVIEW_BUILT, _S.ENRICHED, _S.OUTREACH_QUEUED,
              _S.PITCHED, _S.REPLIED, _S.CLOSED)
    profs = ("plumber", "electrician", "hvac", "roofer", "dentist")
    async with sf() as session:
        campaigns = [make_campaign(name=f"Fixture campaign {n}", profession=profs[n % len(profs)],
                                   region_label=f"Fixture area {n % 4}", status=CampaignStatus.COMPLETED,
                                   created_at=day(60 - n), started_at=day(60 - n), finished_at=day(59 - n))
                     for n in range(10)]
        session.add_all(campaigns)
        await session.flush()
        leads: list[dict[str, Any]] = []
        transitions: list[dict[str, Any]] = []
        for i in range(total):
            campaign = campaigns[i % len(campaigns)]
            depth = 1 + (i * 7) % len(ladder)
            start = day(i % 90, m=i % 600)
            lead_id = new_id()
            leads.append({"id": lead_id, "campaign_id": campaign.id, "source": "fixture", "source_id": f"perf-{i}",
                          "dedupe_key": f"perf:{i}", "name": f"Example Business {i}", "slug": f"perf-{i}",
                          "socials": [], "provenance": {}, "state": ladder[depth - 1],
                          "state_changed_at": start + timedelta(minutes=depth), "website_status": "NO_SITE",
                          "retry_count": 0, "created_at": start, "updated_at": start + timedelta(minutes=depth),
                          "commercial_score": i % 100, "phone": f"(614) 555-01{i % 100:02d}"})
            previous: LeadState | None = None
            for n, state in enumerate(ladder[:depth]):
                transitions.append({"id": new_id(), "lead_id": lead_id, "from_state": previous, "to_state": state,
                                    "reason_code": "MANUAL", "detail": {}, "at": start + timedelta(minutes=n)})
                previous = state
        await session.execute(insert(BusinessLead), leads)
        await session.execute(insert(LeadTransition), transitions)
        await session.commit()


async def test_overview_over_5000_leads_answers_in_under_a_second(
        api: Running, session_factory: async_sessionmaker[AsyncSession]) -> None:
    await seed_many(session_factory, 5000)
    started = clock.perf_counter()
    body = await api.get("/api/overview", days=365)
    elapsed = clock.perf_counter() - started
    assert body["totals"]["leads"] == 5000 and body["funnel"]["discovered"] == 5000
    assert sum(p["discovered"] for p in body["series"]) == 5000
    assert len(body["by_profession"]) == 5 and len(body["by_region"]) == 4
    assert elapsed < 1.0, f"/api/overview took {elapsed:.3f}s over 5000 leads"
    started = clock.perf_counter()
    leads = await api.get("/api/leads", q="business 49", sort="name", limit=50)
    assert leads["total"] == 111 and clock.perf_counter() - started < 1.0
    started = clock.perf_counter()
    assert len((await api.get("/api/activity", limit=50))["items"]) >= 50
    assert clock.perf_counter() - started < 1.0
