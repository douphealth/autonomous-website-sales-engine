"""More confirmed leads, sooner: the faults and losses found in the efficiency review, one test each.

Every test about a fault fails on the code before the review. Offline: the loopback web server, the scripted resolver
and synthetic businesses (555-01xx numbers) of the other app tests.
"""
from __future__ import annotations

import asyncio
import gzip
import inspect
import io
import re
import time
from collections.abc import AsyncIterator, Sequence
from datetime import timedelta
from pathlib import Path
from typing import Any, get_args

import httpcore
import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from api.routes.insights import AttentionKind
from tests.app.factories import make_campaign, make_lead
from tests.app.test_phase3_support import UNRELATED_PAGE, FakeResolver, LocalWeb, Route, business_page, make_client
from tests.app.test_phase6_api import BROWSER, add_campaign, add_lead, serve
from tests.app.test_phase6_pipeline import seeded_campaign, seeded_lead
from tests.app.test_poor_sites import MODERN_PAGE, NAME, OLD_PAGE, PHONE, SITE
from wse.app import autopilot, insights, pipeline, worklist
from wse.app.models import (
    AppEvent,
    AutopilotRun,
    BusinessLead,
    Campaign,
    CampaignStatus,
    Channel,
    OutreachMessage,
    OutreachStatus,
    Suppression,
    SuppressionKind,
    VerificationEvidence,
    WebsiteStatus,
    utcnow,
)
from wse.app.outreach.guards import has_independent_absence_check
from wse.app.outreach.views import record_view
from wse.app.settings import Settings
from wse.app.states import InvalidTransition, LeadState, ReasonCode, transition
from wse.app.verify import candidates, domainbook, verify_lead
from wse.app.verify.candidates import Candidate, CandidateScan, scan_candidates
from wse.app.verify.scoring import Target, decide
from wse.app.verify.service import LEAD_RETRY_STEPS_S, lead_retry_delay_s
from wse.app.verify.sites import BusinessFacts, ListedCheck, ListedKind, SiteProbe, Verdict, probe_site

FACTS = BusinessFacts(name=NAME, city="Exampleville", region="OH", trade="plumbing", profession="plumber",
                      phone_key="6145550101")


@pytest.fixture
async def web() -> AsyncIterator[LocalWeb]:
    server = LocalWeb(https="eof")  # https fails without saying anything about the site
    await server.start()
    yield server
    await server.stop()


class Index:
    """A local index that knows fixed names."""

    def __init__(self, *domains: str) -> None:
        self.domains = domains

    async def lookup(self, labels: Sequence[tuple[str, str]]) -> list[Candidate]:
        return [Candidate(d, d.split(".")[0], "fixture", "cc_index") for d in self.domains]


# ------------------------------------------------------------------------------------------------ faults
def test_limits_accept_what_discovery_and_verification_read(app_env: Path) -> None:
    """Regression: the documented campaign over an imported file, and ``poor_sites``, were refused as unknown."""
    limits = {"sources": ["import"], "import_file": "pilot.json", "poor_sites": False}
    assert pipeline.validate_limits(limits) == limits
    for bad in ({"sources": ["import"]}, {"import_file": "../app.sqlite3"}, {"poor_sites": 1}):
        with pytest.raises(ValueError):
            pipeline.validate_limits(bad)


async def test_the_attention_list_survives_a_twice_opened_preview(
        settings: Settings, session_factory: async_sessionmaker[AsyncSession], tmp_path: Path) -> None:
    """Regression: ``preview_viewed`` was not among the response's kinds, so the whole list answered 500 as soon as a
    business had opened its preview in two different hours: just when the owner should have called."""
    async with serve(settings, session_factory, tmp_path) as api:
        lead = await add_lead(api.sf, await add_campaign(api.sf), 1, state=LeadState.PITCHED, phone="+16145550101")
        async with api.sf() as session:
            session.add(OutreachMessage(lead_id=lead.id, campaign_id=lead.campaign_id, channel=Channel.EMAIL, touch=1,
                                        status=OutreachStatus.SENT, dry_run=False, to_address="owner@example.invalid",
                                        subject="s", body="b", idempotency_key=f"eff-{lead.id}",
                                        sent_at=utcnow() - timedelta(hours=3)))
            await session.commit()
            fresh = await session.get(BusinessLead, lead.id)
            assert fresh is not None
            for hours in (0, 1):
                assert await record_view(session, fresh, BROWSER, now=utcnow() + timedelta(hours=hours))
            await session.commit()
        response = await api.client.get("/api/attention")
        assert response.status_code == 200, response.text
        assert "preview_viewed" in {item["kind"] for item in response.json()["items"]}


def test_every_attention_kind_is_part_of_the_response_model() -> None:
    made = set(re.findall(r'_attention\(\s*f?"[^"]*",\s*"([a-z_]+)"', inspect.getsource(insights)))
    assert len(made) >= 8 and made <= set(get_args(AttentionKind))


def test_a_newer_good_site_beats_the_old_one() -> None:
    """Regression: the surest identity won whatever its quality, so an abandoned old site (with the phone number) beat
    the business's new one and the business was offered a redesign it does not need."""
    old = SiteProbe(target=SITE, verdict=Verdict.FIRST_PARTY, via="listed", identity="verified_first_party",
                    final_url=f"http://{SITE}/", quality={"score": 40, "poor": True, "issues": []})
    new = SiteProbe(target="new.test", verdict=Verdict.FIRST_PARTY, via="candidate", identity="probable_first_party",
                    final_url="https://new.test/", quality={"score": 100, "poor": False, "issues": []})
    decision = decide(ListedCheck(kind=ListedKind.SITE, url=f"http://{SITE}/", probe=old), CandidateScan(probes=[new]),
                      None, facts=FACTS, has_profiles=False)
    assert (decision.status, decision.target) == (WebsiteStatus.VERIFIED_SITE, Target.DISQUALIFY)
    assert decision.website_url == "https://new.test/"


@pytest.mark.poor_sites
async def test_an_outdated_listed_site_still_gets_the_domain_check(session: AsyncSession, settings: Settings,
                                                                   web: LocalWeb) -> None:
    """Regression: the checks stopped at any listed first-party site, so the business's newer one was never looked
    for."""
    web.page(SITE, OLD_PAGE)
    web.page("new-site.test", MODERN_PAGE)
    campaign = make_campaign()
    lead = make_lead(campaign, 1, email=None, listed_website=f"http://{SITE}/")
    session.add_all([campaign, lead])
    await session.commit()
    async with make_client(settings, web, FakeResolver()) as client:
        outcome = await verify_lead(session, lead, settings, client=client, search=False,
                                    domain_index=Index("new-site.test"))
        await session.commit()
    assert (outcome.state, outcome.reason) == (LeadState.DISQUALIFIED, ReasonCode.HAS_WEBSITE)


HANGING_PORT = 3


class _DroppingWeb(LocalWeb):
    """A server whose firewall drops connections to port 443 (they time out) while plain http works."""

    @property
    def https_port(self) -> int:
        return HANGING_PORT


class _DroppingBackend(httpcore.AnyIOBackend):
    async def connect_tcp(  # type: ignore[override]  # passes every other argument on
            self, host: str, port: int, **kw: Any) -> httpcore.AsyncNetworkStream:
        if port == HANGING_PORT:
            raise httpcore.ConnectTimeout("timed out")
        return await super().connect_tcp(host, port, **kw)


async def test_a_dropped_https_port_does_not_hide_a_working_http_site(settings: Settings) -> None:
    """Regression: https timing out on the bare and on the www name used up both slow attempts, so plain http was never
    tried: a business whose site works stayed "unresolved" and went through every retry."""
    server = _DroppingWeb()
    await server.start()
    try:
        for host in (SITE, f"www.{SITE}"):
            server.page(host, MODERN_PAGE)
        async with make_client(settings, server, FakeResolver(), network_backend=_DroppingBackend()) as client:
            probe = await probe_site(client, FACTS, SITE)
        assert probe.verdict is Verdict.FIRST_PARTY and probe.final_url == f"http://{SITE}/"
        assert probe.quality is not None and probe.quality["https"] is None  # a timeout proves nothing about https
    finally:
        await server.stop()


async def test_a_request_without_an_answer_is_not_repeated_at_once(settings: Settings, web: LocalWeb) -> None:
    """Regression: a host that never answers was asked again at once for each address, until the 24 seconds of a fetch
    were used up: 48 seconds a check, and nothing new learned. Quick failures are still retried."""
    web.add("slow.test", "/", Route(delay_s=5.0, body="late"))
    web.add("busy.test", "/", [Route(status=503), Route(body=UNRELATED_PAGE)])
    async with make_client(settings, web, FakeResolver(), timeout_s=0.2, max_retries=3) as client:
        slow = await probe_site(client, FACTS, "slow.test")
        assert slow.verdict is Verdict.TRANSIENT and web.hits("slow.test") == 1
        busy = await probe_site(client, FACTS, "busy.test")
        assert busy.verdict is Verdict.UNRELATED and web.hits("busy.test") == 2


async def test_resume_reads_the_failed_leads_in_blocks(session_factory: async_sessionmaker[AsyncSession],
                                                       engine: AsyncEngine) -> None:
    """Regression: one query per failed lead, inside the write transaction."""
    campaign = await seeded_campaign(session_factory, CampaignStatus.COMPLETED)
    for i in range(1, 7):
        await seeded_lead(session_factory, campaign, i, state=LeadState.ACTIVE_NO_SITE,
                          provenance={"pipeline": {"failures": 9, "last_error": {"step": "preview"}}})
    reads: list[str] = []

    def count(_conn: Any, _cursor: Any, statement: str, *_args: Any) -> None:
        if statement.startswith("SELECT") and "business_leads" in statement:
            reads.append(statement)

    sa.event.listen(engine.sync_engine, "before_cursor_execute", count)
    try:
        async with session_factory() as session:
            assert await pipeline.resume_campaign(session, campaign.id)
            await session.commit()
    finally:
        sa.event.remove(engine.sync_engine, "before_cursor_execute", count)
    assert len(reads) <= 2
    async with session_factory() as session:
        for lead in await session.scalars(sa.select(BusinessLead)):
            assert "failures" not in lead.provenance["pipeline"] and lead.provenance["pipeline"]["last_error"]


# ------------------------------------------------------------------------------------------------ sooner
async def test_the_scan_stops_at_the_businesss_own_site(settings: Settings, web: LocalWeb) -> None:
    web.page(SITE, MODERN_PAGE)
    web.add("slow.test", "/", Route(delay_s=8.0, body="late"))
    async with make_client(settings, web, FakeResolver(), timeout_s=8.0) as client:
        started = time.monotonic()
        scan = await scan_candidates(client, client.resolver, FACTS, index=Index("slow.test", SITE))
        assert time.monotonic() - started < 4.0
    assert [p.target for p in scan.probes] == [SITE] and scan.not_needed == 1
    assert scan.detail()["not_needed"] == 1


async def test_absence_still_waits_for_every_candidate(settings: Settings, web: LocalWeb) -> None:
    """Only a found site ends the scan early: with none found, the slowest candidate is read too."""
    web.page("quick.test", UNRELATED_PAGE)
    web.add("slow.test", "/", Route(delay_s=0.6, body=business_page(NAME, phone=PHONE, city="Exampleville")))
    async with make_client(settings, web, FakeResolver()) as client:
        scan = await scan_candidates(client, client.resolver, FACTS, index=Index("quick.test", "slow.test"))
    assert {p.target: p.verdict for p in scan.probes} == {
        "quick.test": Verdict.UNRELATED, "slow.test": Verdict.FIRST_PARTY}
    assert scan.not_needed == 0 and "not_needed" not in scan.detail()


def test_retries_start_soon_and_end_late() -> None:
    for attempt, step in enumerate((*LEAD_RETRY_STEPS_S, LEAD_RETRY_STEPS_S[-1]), start=1):
        assert step * 0.5 - 1 <= lead_retry_delay_s(attempt, {}) <= step + 1
    assert LEAD_RETRY_STEPS_S[0] <= 60
    assert 15 <= lead_retry_delay_s(2, {"verify_retry_base_s": 15}) <= 31  # a campaign's own base still doubles


async def test_the_likeliest_businesses_are_checked_first(session_factory: async_sessionmaker[AsyncSession]) -> None:
    """Regression: unchecked leads were taken in the order of their random ids."""
    campaign = await seeded_campaign(session_factory)
    await seeded_lead(session_factory, campaign, 1, id="0" * 32, listed_website="https://example-1.invalid/")
    await seeded_lead(session_factory, campaign, 2, id="1" * 32, phone=None)
    await seeded_lead(session_factory, campaign, 3, id="2" * 32)
    async with session_factory() as session:
        rows = await pipeline.lead_rows(session, campaign.id)
    assert [row.id[0] for row in rows] == ["2", "1", "0"]


async def test_website_checks_have_slots_of_their_own(settings: Settings,
                                                      session_factory: async_sessionmaker[AsyncSession],
                                                      monkeypatch: pytest.MonkeyPatch) -> None:
    active, most = {"verify": 0, "preview": 0}, {"verify": 0, "preview": 0}
    seen: dict[str, int] = {}

    async def step(run: Any, lead_id: str) -> tuple[str | None, bool, str | None]:
        seen[lead_id] = seen.get(lead_id, 0) + 1
        if seen[lead_id] > 2:
            return None, False, None
        name = "verify" if seen[lead_id] == 1 else "preview"
        active[name] += 1
        most[name] = max(most[name], active[name])
        await asyncio.sleep(0.02)
        active[name] -= 1
        return name, True, None

    monkeypatch.setattr(pipeline, "_advance", step)
    campaign = await seeded_campaign(session_factory)
    run = pipeline._Run(settings, session_factory, campaign.id, pipeline.PipelineDeps())
    ids = [f"lead-{n}" for n in range(12)]
    counts = await pipeline._process_all(run, ids, 2, to_check=set(ids), check_concurrency=6)
    assert most == {"verify": 6, "preview": 2} and counts == {"preview": 12}


async def _settling_campaign(sf: async_sessionmaker[AsyncSession], ready: int, waiting: int) -> str:
    campaign = await seeded_campaign(sf)
    for i in range(1, ready + 1):
        await seeded_lead(sf, campaign, i, preview=True, state=LeadState.ENRICHED,
                          reason_code=ReasonCode.CONTACT_FOUND, website_status=WebsiteStatus.NO_SITE)
    for i in range(ready + 1, ready + waiting + 1):
        await seeded_lead(sf, campaign, i, state=LeadState.VERIFYING, reason_code=ReasonCode.RETRY_TRANSIENT,
                          retry_count=1, next_attempt_at=utcnow() + timedelta(minutes=5))
    async with sf() as session:
        session.add(AutopilotRun(campaign_id=campaign.id, region="Austin, TX", region_key="austin, tx",
                                 profession="plumber", started_at=utcnow()))
        await session.commit()
    return campaign.id


async def test_a_few_stragglers_do_not_hold_up_the_next_campaign(
        settings: Settings, session_factory: async_sessionmaker[AsyncSession], tmp_path: Path) -> None:
    """Regression: one website that did not answer kept its campaign RUNNING, and the autopilot's next campaign
    waiting, until the last retry about 35 minutes later."""
    few = await _settling_campaign(session_factory, ready=4, waiting=1)
    async with session_factory() as session:
        assert await autopilot.running_ids(session) == [few]
        assert await autopilot.holding_ids(session, settings) == []
    async with serve(settings, session_factory, tmp_path) as api:
        body = (await api.client.get(f"/api/campaigns/{few}")).json()
    assert body["status"] == "RUNNING"
    assert (body["settling"]["count"], body["settling"]["ready"]) == (1, 4) and body["settling"]["next_at"]


async def test_an_outage_or_unfinished_work_still_holds_the_next_campaign(
        settings: Settings, session_factory: async_sessionmaker[AsyncSession]) -> None:
    many = await _settling_campaign(session_factory, ready=1, waiting=2)
    async with session_factory() as session:
        assert await autopilot.holding_ids(session, settings) == [many]  # most did not answer: probably our network
        await session.execute(sa.update(BusinessLead).where(BusinessLead.state == LeadState.VERIFYING)
                              .values(state=LeadState.DISCOVERED, next_attempt_at=None))
        await session.commit()
        campaign = await session.get(Campaign, many)
        assert campaign is not None and await pipeline.settling(session, campaign, settings) is None
        assert await autopilot.holding_ids(session, settings) == [many]


# ------------------------------------------------------------------------------------------------ the owner's lists
async def test_today_lists_whom_to_contact_first_and_why(
        settings: Settings, session_factory: async_sessionmaker[AsyncSession], tmp_path: Path) -> None:
    async with serve(settings, session_factory, tmp_path) as api:
        campaign = await add_campaign(api.sf)
        await add_lead(api.sf, campaign, 1, commercial_score=90)
        await add_lead(api.sf, campaign, 2, commercial_score=40, website_status=WebsiteStatus.BROKEN_SITE)
        await add_lead(api.sf, campaign, 3, commercial_score=80, website_status=WebsiteStatus.POOR_SITE, phone=None,
                       provenance={"website_audit": {"issues": [{"description": "Not usable on phones."}]}})
        await add_lead(api.sf, campaign, 4, commercial_score=99, phone=None, email=None)
        contacted = await add_lead(api.sf, campaign, 5, commercial_score=95, state=LeadState.PITCHED)
        opted_out = await add_lead(api.sf, campaign, 6, commercial_score=95)
        await add_lead(api.sf, campaign, 7, commercial_score=95, preview=False)
        async with api.sf() as session:
            session.add(OutreachMessage(lead_id=contacted.id, campaign_id=campaign.id, channel=Channel.EMAIL, touch=1,
                                        status=OutreachStatus.SENT, dry_run=False, to_address="o@example.invalid",
                                        subject="s", body="b", idempotency_key="eff-sent", sent_at=utcnow()))
            session.add(Suppression(kind=SuppressionKind.LEAD, value=opted_out.id, reason="fixture"))
            await session.commit()
        body = (await api.client.get("/api/leads/today")).json()
        assert [item["lead"]["name"][-1] for item in body["items"]] == ["2", "3", "1", "4"]
        assert [item["action"] for item in body["items"]] == ["call", "write", "call", "none"]
        assert body["total"] == 4 and body["to_check"] == 0 and [i["rank"] for i in body["items"]] == [1, 2, 3, 4]
        assert body["items"][0]["why"][0] == "The website in their listing does not open."
        assert body["items"][1]["why"][0] == "Their website is outdated: Not usable on phones."
        assert body["items"][2]["why"][0] == "The free checks found no website."
        assert body["items"][0]["lead"]["preview_url"] and body["items"][0]["lead"]["campaign_id"] == campaign.id
        short = (await api.client.get("/api/leads/today", params={"limit": 1})).json()
        assert len(short["items"]) == 1 and short["total"] >= 1


async def _unsettled(sf: async_sessionmaker[AsyncSession], campaign: Any, i: int, **over: Any) -> BusinessLead:
    lead = await add_lead(sf, campaign, i, preview=False, state=LeadState.DISQUALIFIED, **{
        "reason_code": ReasonCode.LOW_CONFIDENCE, "website_status": WebsiteStatus.NO_SITE, **over})
    async with sf() as session:
        session.add(VerificationEvidence(lead_id=lead.id, kind="decision", source="verifier", outcome="LOW_CONFIDENCE",
                                         detail={"run_id": "r1", "notes": ["no independent check completed"]}))
        await session.commit()
    return lead


async def test_the_owner_settles_what_the_free_checks_could_not(
        settings: Settings, session_factory: async_sessionmaker[AsyncSession], tmp_path: Path) -> None:
    """Regression: a business without a paid search key mostly ended as "too uncertain" for good (19 of 57 in the
    Austin run), although one look settles it."""
    async with serve(settings, session_factory, tmp_path) as api:
        campaign = await add_campaign(api.sf)
        none = await _unsettled(api.sf, campaign, 1)
        has = await _unsettled(api.sf, campaign, 2)
        await _unsettled(api.sf, campaign, 3, reason_code=ReasonCode.HAS_WEBSITE)
        opted_out = await _unsettled(api.sf, campaign, 4, reason_code=ReasonCode.OPTED_OUT)
        blocked = await _unsettled(api.sf, campaign, 5)
        async with api.sf() as session:
            session.add(Suppression(kind=SuppressionKind.LEAD, value=blocked.id, reason="fixture"))
            await session.commit()

        listed = (await api.client.get("/api/leads/to-check")).json()
        assert listed["total"] == 3 and {i["lead"]["id"] for i in listed["items"]} == {none.id, has.id, blocked.id}
        first = next(i for i in listed["items"] if i["lead"]["id"] == none.id)
        assert first["search_url"].startswith("https://www.google.com/search?q=Example+Plumbing+1")
        assert first["why"] == "No website was found, but no independent check could confirm it."

        done = await api.client.post(f"/api/leads/{none.id}/site-check", json={"result": "no_website"})
        assert done.status_code == 200, done.text
        assert done.json() == {"ok": True, "state": "ACTIVE_NO_SITE", "changed": True, "queued": True}
        assert [job[0] for job in api.queue.jobs] == ["preview_rebuild"]
        again = (await api.client.post(f"/api/leads/{none.id}/site-check", json={"result": "no_website"})).json()
        assert (again["changed"], again["queued"]) == (False, False)
        found = await api.client.post(f"/api/leads/{has.id}/site-check",
                                      json={"result": "has_website", "url": "https://example-2.invalid/"})
        assert found.json()["state"] == "DISQUALIFIED"
        for lead in (opted_out, blocked):  # an opt-out can never be undone this way
            assert (await api.client.post(f"/api/leads/{lead.id}/site-check",
                                          json={"result": "no_website"})).status_code == 409
        async with api.sf() as session:
            settled = await session.get(BusinessLead, has.id)
            assert settled is not None and settled.reason_code == ReasonCode.HAS_WEBSITE
            fresh = await session.get(BusinessLead, none.id)
            evidence = list(await session.scalars(sa.select(VerificationEvidence)
                                                  .where(VerificationEvidence.lead_id == none.id)))
            assert fresh is not None and not has_independent_absence_check(fresh, evidence)  # neutral wording stays
            assert await session.scalar(sa.select(sa.func.count()).select_from(AppEvent)
                                        .where(AppEvent.kind == "site_check")) == 2


async def test_the_owner_marks_a_business_from_its_card(
        settings: Settings, session_factory: async_sessionmaker[AsyncSession], tmp_path: Path) -> None:
    async with serve(settings, session_factory, tmp_path) as api:
        assert {"today", "to_check", "settling", "marks"} <= set(
            (await api.client.get("/api/config")).json()["features"])
        campaign = await add_campaign(api.sf)
        lead = await add_lead(api.sf, campaign, 1, state=LeadState.OUTREACH_QUEUED, phone="+16145550101")
        async with api.sf() as session:
            for n, status in enumerate((OutreachStatus.CANCELLED, OutreachStatus.QUEUED)):
                session.add(OutreachMessage(lead_id=lead.id, campaign_id=campaign.id, channel=Channel.CALL, touch=1,
                                            status=status, dry_run=True, to_address="+16145550101",
                                            body=f"script {n}", idempotency_key=f"eff-call-{n}"))
            await session.commit()

        async def card() -> dict[str, Any]:
            return dict((await api.client.get("/api/leads/today")).json()["items"][0])

        async def mark(name: str) -> dict[str, Any]:
            response = await api.client.post(f"/api/leads/{lead.id}/mark", json={"mark": name})
            assert response.status_code == 200, response.text
            return dict(response.json())

        first = await card()
        assert first["marks"] == {"seen_at": None, "called_at": None}
        assert first["message"]["body"] == "script 1" and first["lead"]["absence_check"] == "free_checks_only"
        assert await mark("called") == {"ok": True, "state": "OUTREACH_QUEUED", "changed": True, "suppressed": 0}
        await mark("seen")
        marked = (await card())["marks"]
        assert marked["seen_at"] and marked["called_at"]  # a note only: the business stays on the list
        await mark("none")
        assert (await card())["marks"] == {"seen_at": None, "called_at": None}
        assert (await mark("none"))["changed"] is False

        gone = await mark("not_interested")
        assert gone["state"] == "DISQUALIFIED" and gone["suppressed"] >= 2
        assert (await api.client.get("/api/leads/today")).json()["items"] == []
        async with api.sf() as session:
            assert set(await session.scalars(sa.select(OutreachMessage.status))) == {OutreachStatus.CANCELLED}
        assert (await api.client.post(f"/api/leads/{lead.id}/mark", json={"mark": "sold"})).status_code == 422


async def test_a_call_without_an_answer_comes_back_later(
        settings: Settings, session_factory: async_sessionmaker[AsyncSession], tmp_path: Path) -> None:
    async with serve(settings, session_factory, tmp_path) as api:
        lead = await add_lead(api.sf, await add_campaign(api.sf), 1, state=LeadState.OUTREACH_QUEUED)
        async with api.sf() as session:
            session.add(OutreachMessage(lead_id=lead.id, campaign_id=lead.campaign_id, channel=Channel.CALL, touch=1,
                                        status=OutreachStatus.QUEUED, dry_run=False, to_address="+16145550101",
                                        body="script", idempotency_key="eff-later",
                                        scheduled_at=utcnow() + timedelta(hours=20)))
            await session.commit()
            assert (await worklist.today(session)).total == 0
            assert (await worklist.today(session, now=utcnow() + timedelta(hours=21))).total == 1


async def test_every_lead_row_says_how_absence_was_checked(
        settings: Settings, session_factory: async_sessionmaker[AsyncSession], tmp_path: Path) -> None:
    """Without it the dashboard opened every lead to know whether "no website" had really been checked."""
    async with serve(settings, session_factory, tmp_path) as api:
        campaign = await add_campaign(api.sf)
        free = await add_lead(api.sf, campaign, 1)
        searched = await add_lead(api.sf, campaign, 2)
        parked = await add_lead(api.sf, campaign, 3, website_status=WebsiteStatus.PARKED)
        async with api.sf() as session:
            session.add_all([
                VerificationEvidence(lead_id=free.id, kind="decision", source="verifier", outcome="NO_WEBSITE_EVIDENCE",
                                     detail={"run_id": "a"}),
                VerificationEvidence(lead_id=searched.id, kind="search_query", source="serper", outcome="ok",
                                     detail={"run_id": "b"})])
            await session.commit()
        for path in ("/api/leads", f"/api/campaigns/{campaign.id}/leads", "/api/leads/today"):
            items = (await api.client.get(path)).json()["items"]
            rows = [item.get("lead", item) for item in items]
            assert {row["id"]: row["absence_check"] for row in rows} == {
                free.id: "free_checks_only", searched.id: "web_search", parked.id: "not_applicable"}, path
        assert (await api.client.get("/api/leads", params={"limit": 2000})).status_code == 200


async def test_nothing_automatic_leaves_disqualified(session: AsyncSession) -> None:
    campaign = make_campaign()
    lead = make_lead(campaign, 1, state=LeadState.DISQUALIFIED, reason_code=ReasonCode.LOW_CONFIDENCE)
    session.add_all([campaign, lead])
    await session.commit()
    with pytest.raises(InvalidTransition):
        await transition(session, lead, LeadState.ACTIVE_NO_SITE, ReasonCode.NO_WEBSITE_EVIDENCE)
    lead.reason_code = ReasonCode.OPTED_OUT
    await session.commit()
    with pytest.raises(worklist.SiteCheckRefused):
        await worklist.record_site_check(session, lead, "no_website")


# ------------------------------------------------------------------------------------------------ domain book
def _graph(*names: str) -> bytes:
    lines = [f"{n}\t{'.'.join(reversed(name.split('.')))}\t{n % 5 + 1}\n" for n, name in enumerate(names)]
    return gzip.compress("".join(lines).encode())


GRAPH = _graph("smithbrothersplumbingaustin.com", "smithbrothers.com", "smithbrothers.plumbing",
               "austinsmithbrothersdrain.org", "north-star-electric.com", "mainstreetbakery.com", "shop.plumbing.com",
               "smithbrothersplumbing.de", *(f"millerplumbing{n}.com" for n in range(13)))
SMITH = BusinessFacts(name="Smith Brothers Plumbing LLC", city="Austin", region="TX", trade="plumbing",
                      profession="plumber")


@pytest.fixture
def book(app_env: Path) -> Any:
    report = domainbook.build(io.BytesIO(GRAPH), domainbook.book_path())
    assert report["lines_read"] == 21
    opened = domainbook.DomainBook(domainbook.book_path())
    yield opened
    opened.close()


def test_the_domain_book_finds_names_around_the_business_name(book: domainbook.DomainBook) -> None:
    found, covered = book.matches(SMITH)
    assert covered and [c.domain for c in found] == [
        "smithbrothers.plumbing", "austinsmithbrothersdrain.org", "smithbrothersplumbingaustin.com"]
    star = BusinessFacts(name="North Star Electric", city="Dayton", region="OH", trade="electrical",
                         profession="electrician")
    assert [c.domain for c in book.matches(star)[0]] == ["north-star-electric.com"]


def test_the_domain_book_says_which_businesses_it_cannot_settle(book: domainbook.DomainBook) -> None:
    def covered(name: str, trade: str = "plumbing", profession: str = "plumber") -> bool:
        return book.matches(BusinessFacts(name=name, city="Austin", region="TX", trade=trade,
                                          profession=profession))[1]

    assert covered("Quiet Harbor Plumbing")
    assert not covered("A1 Plumbing")  # too short to look up
    assert not covered("Miller Plumbing")  # too many to look at
    assert not covered("Quiet Harbor Diner", trade="", profession="restaurant")  # no trade word to go by


def test_a_broken_download_keeps_the_present_book(book: domainbook.DomainBook) -> None:
    path = domainbook.book_path()
    before = path.read_bytes()
    for bad in (GRAPH[:-20], b"<html>not found</html>", b"", _graph("mainstreetbakery.com")):
        with pytest.raises(ValueError, match="the present book was kept"):
            domainbook.build(io.BytesIO(bad), path)
        assert path.read_bytes() == before and not list(path.parent.glob("*.tmp"))


def test_the_book_is_used_as_soon_as_it_exists(app_env: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(candidates, "_BOOK", None)
    assert candidates.default_domain_index() is None
    domainbook.build(io.BytesIO(GRAPH), domainbook.book_path())
    index = candidates.default_domain_index()
    assert isinstance(index, domainbook.DomainBook) and candidates.default_domain_index() is index
    index.close()


async def _verify_smith(session: AsyncSession, settings: Settings, web: LocalWeb, index: Any, name: str) -> Any:
    campaign = make_campaign(profession="plumber")
    lead = make_lead(campaign, 1, name=name, profession="plumber", city="Austin", region="TX", email=None)
    session.add_all([campaign, lead])
    await session.commit()
    async with make_client(settings, web, FakeResolver()) as client:
        outcome = await verify_lead(session, lead, settings, client=client, search=False, domain_index=index)
        await session.commit()
    return outcome


async def test_the_book_confirms_a_business_the_free_checks_dropped(
        session: AsyncSession, settings: Settings, web: LocalWeb, book: domainbook.DomainBook) -> None:
    """Regression: without a paid search provider a business with no listed website and no guessed domain always ended
    as "too uncertain", however thorough the free checks were."""
    without = await _verify_smith(session, settings, web, None, "Quiet Harbor Plumbing")
    assert (without.state, without.reason) == (LeadState.DISQUALIFIED, ReasonCode.LOW_CONFIDENCE)
    settled = await _verify_smith(session, settings, web, book, "Quiet Harbor Plumbing")
    assert (settled.state, settled.website_status) == (LeadState.ACTIVE_NO_SITE, WebsiteStatus.NO_SITE)
    unknown = await _verify_smith(session, settings, web, book, "Miller Plumbing")  # not covered: no claim
    assert (unknown.state, unknown.reason) == (LeadState.DISQUALIFIED, ReasonCode.LOW_CONFIDENCE)


async def test_the_book_finds_a_website_the_guesses_miss(
        session: AsyncSession, settings: Settings, web: LocalWeb, book: domainbook.DomainBook) -> None:
    web.page("austinsmithbrothersdrain.org",
             business_page("Smith Brothers Plumbing", phone="(614) 555-0101", city="Austin"))
    outcome = await _verify_smith(session, settings, web, book, "Smith Brothers Plumbing LLC")
    assert (outcome.state, outcome.reason) == (LeadState.DISQUALIFIED, ReasonCode.HAS_WEBSITE)


# ------------------------------------------------------------------------------------------------ area cache
def test_the_next_trade_in_an_area_reads_the_kept_rows(tmp_path: Path) -> None:
    pytest.importorskip("pyarrow")
    from tests.app import test_phase2_overture as overture_tests
    from tests.app.test_phase2_support import BBOX
    from wse.app.discovery import area_cache, overture
    from wse.app.taxonomy import sources_for

    reads: list[str] = []
    rows = [*overture_tests.ROWS, overture_tests.overture_row(7, "bank")]

    def source(bbox: Any, release: str) -> Any:
        reads.append(release)
        return overture_tests.table_reader(rows)(bbox, release)

    def scan(trade: str, release: str = "r1") -> tuple[list[str], str]:
        cache = area_cache.AreaCache(tmp_path / "areas", source, overture.COLUMNS, overture._candidate_indices)
        found = overture.scan_places(BBOX, release, sources_for(trade), cache)
        direct = overture.scan_places(BBOX, release, sources_for(trade),
                                      overture_tests.table_reader(rows))
        assert found.rows == direct.rows  # the same businesses, kept or not
        return [str(r["id"]) for r in found.rows], cache.state

    assert scan("plumber") == (["ovt-1", "ovt-2", "ovt-3", "ovt-6"], "stored")
    assert scan("electrician")[1] == "hit" and reads == ["r1"]
    assert scan("plumber", "r2")[1] == "stored" and reads == ["r1", "r2"]  # a new release is read afresh
    kept = next(iter((tmp_path / "areas").glob("*.parquet")))
    for path in (tmp_path / "areas").glob("*.parquet"):
        path.write_bytes(b"damaged")
    assert scan("plumber")[1] == "stored" and len(reads) == 3 and kept.exists()
