"""Evidence-backed release gates (wse.app.release_gates): live outreach needs recorded proof, not just settings."""
from __future__ import annotations

import json
from dataclasses import replace
from datetime import timedelta

import httpx
import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from tests.app.test_phase5_support import STRIPE_SECRET, Recorder, dry_settings, seed_lead, stripe_signature
from wse.app import backups, release_gates
from wse.app.models import ConversionEvent, ConversionKind, SystemState, utcnow
from wse.app.outreach.payments import SELF_TEST_SOURCE, create_checkout, handle_stripe_event
from wse.app.outreach.pitch import current_live_blockers
from wse.app.settings import Settings
from wse.app.states import LeadState

pytestmark = pytest.mark.usefixtures("real_release_gates")

PASSING = {"status": "ok", "threshold": {"passes": True, "why": "within", "max_false_absence": 0.1},
           "false_absence_overall": {"n": 60, "ci95": [0.0, 0.06]}}


def _txt(records: dict[str, list[str]]) -> release_gates.TxtLookup:
    async def lookup(name: str) -> list[str]:
        return records.get(name, [])
    return lookup


AUTHENTICATED = _txt({"example.com": ["v=spf1 include:_spf.example.net ~all"],
                      "_dmarc.example.com": ["v=DMARC1; p=quarantine"]})


async def _evidence(session: AsyncSession, *, backup_age: timedelta = timedelta(hours=2)) -> None:
    await release_gates.record_calibration(session, PASSING, b"worksheet")
    session.add(SystemState(key=backups.STATE_KEY, value={"last_at": (utcnow() - backup_age).isoformat()},
                            version=1, updated_at=utcnow()))
    await session.commit()


def _live(settings: Settings, *, stripe_secret_key: str | None = None) -> Settings:
    return replace(dry_settings(settings), dry_run=False, operator_reply_email="owner@example.com",
                   stripe_secret_key=stripe_secret_key)


@pytest.mark.sqlite_only  # the backup gate applies to SQLite only (PostgreSQL backups are the host's job)
async def test_every_gate_blocks_without_evidence(session: AsyncSession, settings: Settings) -> None:
    blockers = await release_gates.evidence_blockers(session, _live(settings), txt=_txt({}))
    assert len(blockers) == 3
    assert blockers[0].startswith("lead accuracy is not measured")
    assert blockers[1].startswith("no backup has finished yet")
    assert "example.com has no SPF or DMARC record" in blockers[2]


async def test_gates_clear_with_evidence(session: AsyncSession, settings: Settings) -> None:
    await _evidence(session)
    assert await release_gates.evidence_blockers(session, _live(settings), txt=AUTHENTICATED) == []


@pytest.mark.sqlite_only
async def test_failed_or_stale_audits_and_old_backups_block(session: AsyncSession, settings: Settings) -> None:
    await _evidence(session, backup_age=timedelta(hours=40))
    failing = {**PASSING, "threshold": {"passes": False, "why": "needs at least 5 decided known-site controls"}}
    await release_gates.record_calibration(session, failing, b"worksheet v2")
    await session.commit()
    blockers = await release_gates.evidence_blockers(session, _live(settings), txt=AUTHENTICATED)
    assert blockers == ["the last lead-accuracy audit did not pass: needs at least 5 decided known-site controls",
                        "the newest backup is older than 36 hours: check the System page"]
    await release_gates.record_calibration(session, PASSING, b"worksheet v3", now=utcnow() - timedelta(days=91))
    await session.commit()
    blockers = await release_gates.evidence_blockers(session, _live(settings), txt=AUTHENTICATED)
    assert blockers[0] == "the last passing lead-accuracy audit is older than 90 days: audit again"


async def test_a_rejected_worksheet_never_passes(session: AsyncSession) -> None:
    stored = await release_gates.record_calibration(session, {"status": "rejected", "errors": {"A1": ["x"]}}, b"w")
    assert stored["passes"] is False and stored["why"].startswith("the worksheet was rejected")


async def test_stripe_needs_a_signed_test_payment_once_configured(session: AsyncSession, settings: Settings) -> None:
    await _evidence(session)
    live = replace(_live(settings, stripe_secret_key="sk_test_fixture0000000000"),
                   stripe_webhook_secret=STRIPE_SECRET)
    assert await release_gates.stripe_blocker(session, live) is not None
    for source in ("self_test", "stripe"):
        session.add(ConversionEvent(kind=ConversionKind.PAYMENT, source=source,
                                    external_id=f"{source}:evt_test",
                                    payload={"livemode": False, "currency": "usd", "amount_total": 100}))
    await session.commit()
    assert await release_gates.stripe_blocker(session, live) is not None

    # A test-key session created by the engine, completed by the signed webhook path.
    # This is an offline regression test, not real provider readiness evidence.
    lead = await seed_lead(session, state=LeadState.PITCHED, source=SELF_TEST_SOURCE)
    recorder = Recorder(lambda request: httpx.Response(200, json={
        "id": "cs_test_verified_fixture", "url": "https://checkout.stripe.com/c/pay/cs_test_verified_fixture"}))
    await create_checkout(session, lead, live, http=recorder.client())
    now = int(utcnow().timestamp())
    body = json.dumps({"id": "evt_test_verified_fixture", "type": "checkout.session.completed",
                       "livemode": False, "data": {"object": {"id": "cs_test_verified_fixture",
                       "client_reference_id": lead.slug, "payment_status": "paid", "mode": "payment",
                       "amount_total": 49900, "currency": "usd",
                       "metadata": {"offer": "starter", "lead_id": lead.id}}}}).encode()
    await handle_stripe_event(session, body, stripe_signature(body, STRIPE_SECRET, now), live, now=now)
    await session.commit()
    assert await release_gates.stripe_blocker(session, live) is None
    assert await release_gates.stripe_blocker(
        session, replace(live, public_base_url="https://other.example.com")) is not None
    assert await release_gates.stripe_blocker(session, live, now=utcnow() + timedelta(days=31)) is not None


async def test_live_pitching_reports_the_missing_evidence(session: AsyncSession, settings: Settings,
                                                          monkeypatch: pytest.MonkeyPatch) -> None:
    """The real live check (used by campaign pitching, the autopilot and the go-live switch) includes the gates."""
    monkeypatch.setattr(release_gates, "aiodns_txt", AUTHENTICATED)
    blockers = await current_live_blockers(session, _live(settings))
    assert any(b.startswith("lead accuracy is not measured") for b in blockers)
    await _evidence(session)
    assert not any("lead accuracy" in b or "backup" in b for b in await current_live_blockers(session, _live(settings)))


async def test_backup_gate_is_skipped_for_postgresql(session: AsyncSession, settings: Settings) -> None:
    """The engine cannot see a database host's backups, so with PostgreSQL the gate does not apply."""
    postgres = replace(settings, database_url="postgresql+asyncpg://engine@db.invalid/wse")
    assert await release_gates.backup_blocker(session, postgres, now=utcnow()) is None
