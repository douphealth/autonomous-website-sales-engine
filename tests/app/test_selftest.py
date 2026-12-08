"""Self-test: the owner's own test business goes through every stage over HTTP, on the real pipeline and handlers.

Only the outside world is simulated (their reply, their Stripe test-mode payment). The tests also pin the safety
rules: nothing is ever sent for real, no follow-up is drafted, a live pitch is refused, the overview leaves the test
out, its payment is test money, there is one self-test at a time and deleting it leaves nothing behind.
"""
from __future__ import annotations

import dataclasses
from collections.abc import AsyncIterator
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from tests.app.test_phase6_api import Api, serve
from wse.app import insights
from wse.app.models import (
    AppEvent,
    BusinessLead,
    Campaign,
    ConversionEvent,
    LeadTransition,
    OutreachMessage,
    OutreachStatus,
    PreviewSite,
    Suppression,
    VerificationEvidence,
)
from wse.app.outreach.orchestrator import schedule_followups, send_due
from wse.app.outreach.pitch import LiveNotReady, pitch_campaign
from wse.app.pipeline import PipelineDeps, run_campaign
from wse.app.settings import Settings
from wse.app.states import utcnow

OWNER = {"business_name": "Sunrise Plumbing", "profession": "plumber", "city": "Austin", "region": "TX",
         "email": "owner@sunriseplumbing.com", "phone": "(512) 555-0142"}
OFFLINE = PipelineDeps(search=False, domain_index=None, screenshots=False)


@pytest.fixture
async def api(settings: Settings, session_factory: async_sessionmaker[AsyncSession], tmp_path: Path
              ) -> AsyncIterator[Api]:
    async with serve(settings, session_factory, tmp_path) as running:
        yield running


async def _start(api: Api, **over: Any) -> dict[str, Any]:
    response = await api.client.post("/api/self-test", json={**OWNER, **over})
    assert response.status_code == 201, response.text
    body: dict[str, Any] = response.json()
    assert body["active"] is True and body["next"] == "working"
    assert api.queue.jobs[-1][1] == f"campaign_run:{body['campaign_id']}"
    return body


async def _run(api: Api, campaign_id: str) -> dict[str, Any]:
    report = await run_campaign(api.settings, api.sf, campaign_id, deps=OFFLINE)
    assert report.status == "COMPLETED", report.as_dict()
    response = await api.client.get("/api/self-test")
    assert response.status_code == 200
    status: dict[str, Any] = response.json()
    return status


async def _post(api: Api, path: str, body: dict[str, Any] | None = None, *, expect: int = 200) -> dict[str, Any]:
    response = await api.client.post(f"/api/self-test/{path}", json=body)
    assert response.status_code == expect, response.text
    answer: dict[str, Any] = response.json()
    return answer


async def test_self_test_walks_every_stage(api: Api) -> None:
    assert (await api.client.get("/api/self-test")).json() == {"active": False}
    started = await _start(api)
    status = await _run(api, started["campaign_id"])

    # The real pipeline built the demo site, found the contact details and wrote the pitch (held for approval).
    assert status["next"] == "send_pitch" and status["problem"] is None
    assert status["preview_url"] and status["preview_url"].endswith("/" + status["preview_url"].rsplit("/", 1)[-1])
    page = await api.client.get("/preview/" + status["preview_url"].rstrip("/").rsplit("/", 1)[-1] + "/")
    assert page.status_code == 200 and "Sunrise Plumbing" in page.text
    pitch = status["pitch"]
    assert pitch["status"] == "QUEUED" and pitch["to"] == OWNER["email"]
    assert status["preview_url"] in pitch["body"]
    done = {s["key"] for s in status["stages"] if s["done"]}
    assert done == {"found", "checked", "preview", "contact", "written"}

    status = await _post(api, "send-pitch")
    assert status["next"] == "reply" and status["pitch"]["status"] == "SENT_DRY_RUN"
    await _post(api, "send-pitch", expect=409)  # once only

    status = await _post(api, "reply", {"kind": "interested"})
    assert status["next"] == "pay" and status["state"] == "REPLIED"
    assert status["reply"]["intent"] == "INTERESTED" and "interested" in status["reply"]["text"]

    status = await _post(api, "pay")
    assert status["state"] == "CLOSED" and status["next"] == "send_welcome"
    assert status["welcome"]["status"] == "QUEUED" and status["welcome"]["to"] == OWNER["email"]

    status = await _post(api, "send-welcome")
    assert status["welcome"]["status"] == "SENT_DRY_RUN" and status["next"] == "deliver"
    status = await _post(api, "deliver")
    assert status["next"] == "done"
    assert all(s["done"] for s in status["stages"]), status["stages"]

    async with api.sf() as session:
        lead = await session.scalar(select(BusinessLead).where(BusinessLead.source == "self_test"))
        assert lead is not None
        moves = [(t.from_state, t.to_state, t.reason_code) for t in await session.scalars(
            select(LeadTransition).where(LeadTransition.lead_id == lead.id).order_by(LeadTransition.at))]
        assert [m[1] for m in moves] == ["DISCOVERED", "VERIFYING", "ACTIVE_NO_SITE", "PREVIEW_BUILT", "ENRICHED",
                                         "OUTREACH_QUEUED", "PITCHED", "REPLIED", "CLOSED"]
        assert [m[2] for m in moves[:3]] == ["SELF_TEST"] * 3
        assert {m.status for m in await session.scalars(select(OutreachMessage))} == {OutreachStatus.SENT_DRY_RUN}
        assert all(m.dry_run for m in await session.scalars(select(OutreachMessage)))

        # Real numbers stay real: the overview leaves the test out and its payment is test money.
        overview = await insights.overview(session)
        assert overview["funnel"]["discovered"] == 0 and overview["funnel"].get("closed", 0) == 0
        revenue = await insights.revenue(session)
        assert revenue["paid_count"] == 0 and revenue["total_cents"] == 0
        assert revenue["test_paid_count"] == 1 and revenue["test_total_cents"] > 0
        assert await session.scalar(select(func.count()).select_from(Suppression)) == 0

        # The activity feed shows the test, and every line about it says so.
        feed = (await insights.activity(session))["items"]
        assert feed and all(item["title"].startswith(("Self-test: ", "Campaign started: Self-test",
                                                      "Campaign finished: Self-test")) for item in feed)
    assert not api.trap.requests  # no provider was contacted at any step


async def test_a_question_reply_also_leads_to_payment(api: Api) -> None:
    started = await _start(api)
    await _run(api, started["campaign_id"])
    await _post(api, "pay", expect=409)  # not before the pitch is sent
    await _post(api, "send-pitch")
    status = await _post(api, "reply", {"kind": "question"})
    assert status["reply"]["intent"] == "QUESTIONS" and status["state"] == "REPLIED"
    assert (await api.client.post("/api/self-test/reply", json={"kind": "stop"})).status_code == 422


async def test_self_test_is_never_sent_live_followed_up_or_pitched_live(api: Api) -> None:
    started = await _start(api)
    await _run(api, started["campaign_id"])
    live = dataclasses.replace(
        api.settings, dry_run=False, require_approval=False, operator_business_name="Owner LLC",
        operator_postal_address="1 Main St, Austin, TX 78701", operator_reply_email="replies@owner-llc.com")
    async with api.sf() as session:
        message = await session.scalar(select(OutreachMessage))
        assert message is not None
        message.status = OutreachStatus.APPROVED  # even an approved message is never sent for real
        await session.commit()
        # A Wednesday, 11:00 in New York: inside the live send window, so only the self-test rule can hold it back
        # (without it this dry-run-rendered message would be BLOCKED, since approval is off).
        now = utcnow()
        wednesday = (now + timedelta(days=(2 - now.weekday()) % 7 or 7)).replace(hour=16, minute=0)
        sent = await send_due(session, live, now=wednesday)
        assert sent.sent == 0 and sent.needs_approval == 0 and sent.blocked == 0 and sent.failed == 0
        await session.refresh(message)
        assert message.status == OutreachStatus.APPROVED and message.sent_at is None
    await _post(api, "send-pitch")  # the self-test itself sends it, in practice mode
    async with api.sf() as session:
        drafted = await schedule_followups(session, api.settings, now=utcnow() + timedelta(days=30))
        assert drafted == []
    with pytest.raises(LiveNotReady, match="self-test"):
        await pitch_campaign(api.sf, started["campaign_id"], live, mode="live")
    response = await api.client.post(f"/api/campaigns/{started['campaign_id']}/pitch", json={"mode": "live"})
    assert response.status_code == 409


def _plant_screenshots(slug: str) -> Path:
    """Stand in for a demo website's screenshots, where the pipeline stores them."""
    from wse import config as engine_config

    folder: Path = engine_config.data_dir() / "preview" / slug
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "screenshot-desktop.png").write_bytes(b"png")
    return folder


async def _screenshot_folder(api: Api) -> Path:
    async with api.sf() as session:
        slug = await session.scalar(select(PreviewSite.slug))
    assert slug
    return _plant_screenshots(slug)


async def test_one_self_test_at_a_time_and_delete_leaves_nothing(api: Api) -> None:
    other = _plant_screenshots("a-real-business-0001")  # a real business's screenshots are never touched
    first = await _start(api)
    await _run(api, first["campaign_id"])
    await _post(api, "send-pitch")
    first_shots = await _screenshot_folder(api)
    second = await _start(api, business_name="Bright Electric", profession="electrician")
    assert second["campaign_id"] != first["campaign_id"]
    assert not first_shots.exists()
    async with api.sf() as session:
        assert await session.scalar(select(func.count()).select_from(Campaign)) == 1
        assert await session.scalar(select(func.count()).select_from(BusinessLead)) == 1
    await _run(api, second["campaign_id"])
    second_shots = await _screenshot_folder(api)
    response = await api.client.delete("/api/self-test")
    assert response.status_code == 200 and response.json() == {"ok": True, "removed": True}
    assert not second_shots.exists() and other.is_dir()
    async with api.sf() as session:
        for model in (Campaign, BusinessLead, LeadTransition, PreviewSite, OutreachMessage, ConversionEvent,
                      VerificationEvidence):
            assert await session.scalar(select(func.count()).select_from(model)) == 0, model.__name__
        kinds = [e.keys for e in await session.scalars(select(AppEvent).where(AppEvent.kind == "self_test"))]
        assert kinds == [["deleted"]]  # the audit line stays; the test's own events went with it
    assert (await api.client.get("/api/self-test")).json() == {"active": False}
    assert (await api.client.post("/api/self-test/pay")).status_code == 404


@pytest.mark.parametrize(("field", "value"), [("email", "not-an-email"), ("profession", "astronaut"),
                                              ("phone", "12"), ("business_name", "x")])
async def test_start_refuses_unusable_details(api: Api, field: str, value: str) -> None:
    response = await api.client.post("/api/self-test", json={**OWNER, field: value})
    assert response.status_code == 422, response.text
    assert field in response.text


async def test_self_test_runs_in_practice_even_when_live(settings: Settings,
                                                         session_factory: async_sessionmaker[AsyncSession],
                                                         tmp_path: Path) -> None:
    live = dataclasses.replace(
        settings, dry_run=False, require_approval=False, operator_business_name="Owner LLC",
        operator_postal_address="1 Main St, Austin, TX 78701", operator_reply_email="replies@owner-llc.com")
    async with serve(live, session_factory, tmp_path) as api:
        started = await _start(api)
        status = await _run(api, started["campaign_id"])
        assert status["pitch"]["status"] == "QUEUED"  # approval required for the self-test whatever the setting
        status = await _post(api, "send-pitch")
        assert status["pitch"]["status"] == "SENT_DRY_RUN"
        async with api.sf() as session:
            assert all(m.dry_run for m in await session.scalars(select(OutreachMessage)))
        assert not api.trap.requests
