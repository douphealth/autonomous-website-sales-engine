"""Safety rails for the move from practice mode to a live pilot: stale website verdicts, practice backlogs, Payment
Links in practice mode, the default paid-spend cap and the daily send-cap ceiling."""
from __future__ import annotations

from datetime import timedelta

import httpx
import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from wse.app.models import BusinessLead, OutreachMessage, OutreachStatus, VerificationEvidence
from wse.app.outreach import guards, orchestrator, queue_outreach, send_due
from wse.app.settings import Settings

from .test_phase5_support import LIVE_NOW, HttpEmailStandIn, Recorder, live_settings, seed_lead


@pytest.fixture
def deliverable(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(guards, "is_reserved_destination", lambda address, channel: False)


async def _evidence(session: AsyncSession, lead: BusinessLead, at: object) -> None:
    session.add(VerificationEvidence(lead_id=lead.id, kind="search", source="test", outcome="no_match",
                                     detail={}, created_at=at))
    await session.flush()


async def test_a_live_first_pitch_on_a_stale_verdict_is_held_and_rechecked(
        session: AsyncSession, settings: Settings, deliverable: None, real_verdict_age: None) -> None:
    s = live_settings(settings)
    lead = await seed_lead(session)
    await _evidence(session, lead, LIVE_NOW - timedelta(days=30))
    message = await queue_outreach(session, lead, s)
    await session.commit()
    recorder = Recorder(lambda request: httpx.Response(200, json={"id": "re-stale-1"}))
    report = await send_due(session, s, channel=HttpEmailStandIn("k", http=recorder.client()), now=LIVE_NOW)
    assert report.sent == 0 and recorder.requests == []
    assert orchestrator.STALE_VERDICT_NOTE in report.problems
    held = await session.get(BusinessLead, lead.id, populate_existing=True)
    assert held is not None and (held.provenance or {})["reverify"]["reason"] == "stale_verdict"
    kept = await session.get(OutreachMessage, message.id, populate_existing=True)
    assert kept is not None and kept.status == OutreachStatus.APPROVED and kept.sent_at is None

    # A fresh check (the re-verification clears the flag and records new evidence) lets it go out.
    await _evidence(session, held, LIVE_NOW - timedelta(days=1))
    held.provenance = {k: v for k, v in (held.provenance or {}).items() if k != "reverify"}
    await session.commit()
    report = await send_due(session, s, channel=HttpEmailStandIn("k", http=recorder.client()), now=LIVE_NOW)
    assert report.sent == 1


async def test_a_recent_verdict_is_sent_without_a_recheck(
        session: AsyncSession, settings: Settings, deliverable: None, real_verdict_age: None) -> None:
    s = live_settings(settings)
    lead = await seed_lead(session)
    await _evidence(session, lead, LIVE_NOW - timedelta(days=20))
    await queue_outreach(session, lead, s)
    await session.commit()
    recorder = Recorder(lambda request: httpx.Response(200, json={"id": "re-fresh-1"}))
    report = await send_due(session, s, channel=HttpEmailStandIn("k", http=recorder.client()), now=LIVE_NOW)
    assert report.sent == 1
