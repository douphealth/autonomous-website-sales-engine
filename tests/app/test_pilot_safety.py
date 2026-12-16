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


async def test_practice_mode_never_offers_a_live_payment_link(session: AsyncSession, settings: Settings) -> None:
    import dataclasses

    from wse.app.outreach.errors import ConfigError
    from wse.app.outreach.payments import create_checkout, payment_link_mode

    assert payment_link_mode("https://buy.stripe.com/test_00abc") == "test"
    assert payment_link_mode("https://buy.stripe.com/00abc") == "live"
    lead = await seed_lead(session)
    practice = dataclasses.replace(settings, dry_run=True, stripe_secret_key=None,
                                   stripe_payment_link="https://buy.stripe.com/aBc123")
    with pytest.raises(ConfigError, match="DRY_RUN"):
        await create_checkout(session, lead, practice)
    test_link = dataclasses.replace(practice, stripe_payment_link="https://buy.stripe.com/test_aBc123")
    assert (await create_checkout(session, lead, test_link)).provider == "payment_link"
    live = dataclasses.replace(practice, dry_run=False)
    assert (await create_checkout(session, lead, live)).url.startswith("https://buy.stripe.com/aBc123")


def test_paid_spend_defaults_to_zero_when_unset() -> None:
    def load(env: dict[str, str]) -> Settings:
        return Settings.from_env(env, dotenv_path="nonexistent.env")

    assert Settings(database_url="sqlite+aiosqlite:///x.db").paid_spend_cap_usd_per_day == 0.0
    assert load({}).paid_spend_cap_usd_per_day == 0.0
    assert load({"PAID_SPEND_CAP_USD_PER_DAY": ""}).paid_spend_cap_usd_per_day == 0.0
    assert load({"PAID_SPEND_CAP_USD_PER_DAY": "2.5"}).paid_spend_cap_usd_per_day == 2.5


def test_the_daily_email_limit_has_a_ceiling() -> None:
    from wse.app.settings import MAX_DAILY_SEND_CAP, parse_dashboard_value

    assert parse_dashboard_value("DAILY_SEND_CAP", str(MAX_DAILY_SEND_CAP)) == MAX_DAILY_SEND_CAP
    with pytest.raises(ValueError, match="DAILY_SEND_CAP"):
        parse_dashboard_value("DAILY_SEND_CAP", str(MAX_DAILY_SEND_CAP + 1))
    with pytest.raises(ValueError, match="DAILY_SEND_CAP"):
        Settings.from_env({"DAILY_SEND_CAP": "100000"}, dotenv_path="nonexistent.env")


async def test_loosening_a_safety_switch_alerts_the_owner(
        settings: Settings, session_factory: object, tmp_path: object, monkeypatch: pytest.MonkeyPatch) -> None:
    import dataclasses

    from tests.app.test_phase6_api import serve
    from wse.app import settings_store

    sent: list[object] = []
    monkeypatch.setattr(settings_store, "notify_after_commit", lambda session, s, alert: sent.append(alert))
    base = dataclasses.replace(settings, require_approval=True, daily_send_cap=25)
    async with serve(base, session_factory, tmp_path) as api:  # type: ignore[arg-type]
        ok = await api.client.patch("/api/settings", json={"values": {"DAILY_SEND_CAP": 20}})
        assert ok.status_code == 200 and sent == []  # tightening is not news
        ok = await api.client.patch("/api/settings", json={"values": {"DAILY_SEND_CAP": 60,
                                                                      "REQUIRE_APPROVAL": False}})
        assert ok.status_code == 200, ok.text
    (alert,) = sent
    assert alert.kind == "safety"  # type: ignore[attr-defined]
    assert "raised from 20 to 60" in alert.message and "Approve before sending" in alert.message  # type: ignore[attr-defined]


def test_going_live_with_smtp_needs_the_mailbox_read(settings: Settings) -> None:
    from wse.app.outreach.pitch import live_blockers

    assert not any("IMAP_HOST" in b for b in live_blockers(live_settings(settings), published_previews=1))
    blockers = live_blockers(live_settings(settings, imap_host=None), published_previews=1)
    assert any(b.startswith("set IMAP_HOST") for b in blockers)
